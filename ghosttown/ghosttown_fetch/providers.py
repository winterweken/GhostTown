"""Declarative municipal open data provider registry.

Supports cities around Lake Ontario, Southern Ontario, and Windsor with municipal
ArcGIS REST layers for parcels, buildings, ground, and trees, and Quebec City from the City's open data
files and the province's services.
"""
import numpy as np
import shapely
from shapely.geometry import Point

from . import buildings, parcels, trees
from .frame import Frame
from .geom import feature_geometry, polygons, to_local
from .net import SourceError
from .sources import arcgis, ortho, quebec, quebec_lidar, toronto


class MunicipalProvider:
    def __init__(self, id, name, box, *, boundary=None, parcels_spec=None,
                 buildings_spec=None, ground_specs=None, trees_specs=None, photo_spec=None):
        self.id = id
        self.name = name
        self.source_key = id
        self.box = box  # (lat_min, lat_max, lon_min, lon_max)
        self.boundary = boundary
        self.parcels_spec = parcels_spec
        self.buildings_spec = buildings_spec
        self.ground_specs = ground_specs or {}
        self.trees_specs = trees_specs or []
        self.photo_spec = photo_spec
        self._notes = []

    # What a provider says about its own data beyond the usual (assemble adds these to the context's notes),
    # and the source keys its buildings and photo come from when they aren't the city's own.
    buildings_source = None
    buildings_label = None
    parcels_note = None        # said whenever a site asks for parcels: what its lot lines are, or why it has none

    def notes(self):
        """The notes gathered since the last call, as (level, code, text), and forget them."""
        out, self._notes = self._notes, []
        return out

    def in_box(self, lat, lon):
        lat_min, lat_max, lon_min, lon_max = self.box
        return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max

    def fetch_boundary(self, net):
        if not self.boundary:
            return None
        url = self.boundary.get("url")
        where = self.boundary.get("where", "1=1")
        params = {"where": where, "outFields": "*", "returnGeometry": "true", "outSR": "4326", "f": "geojson"}
        parts = []
        for feature in arcgis.query(net, url, params, source=self.source_key, source_name=self.name):
            geom = feature_geometry(feature)
            if geom is not None:
                geom = shapely.make_valid(geom)
                parts += [p for p in shapely.get_parts(geom) if p.geom_type in ("Polygon", "MultiPolygon")]
        if not parts:
            raise SourceError(f"The {self.name} boundary came back empty; try again in a minute.")
        return shapely.union_all(parts)

    def fetch_parcels(self, net, lat, lon, radius_m):
        if not self.parcels_spec:
            return []
        spec = self.parcels_spec
        order_by = spec.get("order_by", "OBJECTID" if spec.get("id_field") != "FID" else "FID")
        params = arcgis.radius_params(lat, lon, radius_m,
                                      out_fields=spec.get("out_fields", "*"),
                                      where=spec.get("where", "1=1"),
                                      order_by=order_by)
        return arcgis.query(net, spec["url"], params, source=self.source_key, source_name=self.name)

    def build_parcels(self, features, frame, terrain, radius_m):
        if not self.parcels_spec or not features:
            return []
        spec = self.parcels_spec
        return parcels.from_features(features, frame, terrain, radius_m,
                                     source_key=self.source_key,
                                     id_field=spec.get("id_field", "OBJECTID"),
                                     name_fn=spec.get("name_fn"))

    def fetch_buildings(self, net, lat, lon, radius_m):
        if not self.buildings_spec:
            return []
        spec = self.buildings_spec
        margin = spec.get("margin_m", 250.0)
        order_by = spec.get("order_by", "OBJECTID" if spec.get("id_field") != "FID" else "FID")
        params = arcgis.radius_params(lat, lon, radius_m + margin,
                                      out_fields=spec.get("out_fields", "*"),
                                      where=spec.get("where", "1=1"),
                                      order_by=order_by)
        return arcgis.query(net, spec["url"], params, source=self.source_key, source_name=self.name)

    def build_buildings(self, features, frame, terrain, radius_m):
        if not self.buildings_spec or not features:
            return []
        spec = self.buildings_spec
        return buildings.from_features(features, frame, terrain, radius_m,
                                       source_key=self.source_key,
                                       height_fn=spec.get("height_fn"),
                                       id_fn=spec.get("id_fn"),
                                       filter_fn=spec.get("filter_fn"))

    def fetch_ground(self, net, lat, lon, radius_m, frame, kinds=None, skipped=None):
        pieces = {}
        for kind, layers in self.ground_specs.items():
            if kinds is not None and kind not in kinds:
                continue
            for spec in layers:
                url = spec["url"]
                where = spec.get("where", "1=1")
                buffer_m = spec.get("buffer_m")
                # ArcGIS Online refuses a query ordered by a field its layer doesn't have (seen 2026-11-05), so a
                # layer without an OBJECTID names its own field in "order_by".
                params = arcgis.radius_params(lat, lon, radius_m, out_fields="*", where=where,
                                              order_by=spec.get("order_by", "OBJECTID"))
                for feature in arcgis.query(net, url, params, source=self.source_key, source_name=self.name):
                    geom = feature_geometry(feature)
                    if geom is None:
                        continue
                    try:
                        local = to_local(geom, frame)
                        if local.geom_type in ("LineString", "MultiLineString") and buffer_m:
                            local = local.buffer(buffer_m, cap_style="flat")
                        found = polygons(local)
                    except shapely.errors.GEOSException:
                        if skipped is not None:
                            skipped.append((kind, (feature.get("properties") or {}).get("OBJECTID")))
                        continue
                    if found:
                        pieces.setdefault(kind, []).extend(found)
        return pieces

    def fetch_trees(self, net, lat, lon, radius_m):
        features = []
        for spec in self.trees_specs:
            url = spec["url"]
            where = spec.get("where", "1=1")
            params = arcgis.radius_params(lat, lon, radius_m, out_fields="*", where=where)
            features.extend(arcgis.query(net, url, params, source=self.source_key, source_name=self.name))
        return features

    def build_trees(self, features, frame, terrain):
        if not features:
            return []
        height_field = self.trees_specs[0].get("height_field") if self.trees_specs else None
        return trees.from_features(features, frame, terrain, source_key=self.source_key, height_field=height_field)

    def fetch_photo(self, net, frame, radius_m, out_dir):
        if self.photo_spec:
            spec = self.photo_spec
            url = spec["url"]
            year = spec.get("year")
            source_key = spec.get("source_key", self.source_key)
            return ortho.fetch(net, url, frame, radius_m, out_dir, source_key=source_key, year=year)
        if ortho.in_ontario(frame.lat0, frame.lon0):
            return ortho.fetch(net, ortho.ONTARIO_IMAGERY_URL, frame, radius_m, out_dir, source_key="ontario")
        return None


def _windsor_height(p):
    top, grd = p.get("Bld_Ht_Top"), p.get("Bld_Ht_Grd")
    if top is not None and grd is not None:
        try:
            diff = float(top) - float(grd)
            if diff >= 0.5:
                return diff
        except (ValueError, TypeError):
            pass
    return None


WINDSOR = MunicipalProvider(
    id="windsor",
    name="City of Windsor",
    box=(42.22, 42.36, -83.12, -82.88),
    boundary={
        "url": "https://mappmycity.ca/arcgis/rest/services/Boundaries/MapServer/11/query",
        "where": "1=1",
    },
    parcels_spec={
        "url": "https://mappmycity.ca/arcgis/rest/services/PropertyParcels/MapServer/4/query",
        "where": "1=1",
        "out_fields": "OBJECTID,LEGAL1,STATUS",
        "id_field": "OBJECTID",
        "name_fn": lambda p: (p.get("LEGAL1") or "").strip(),
    },
    buildings_spec={
        "url": "https://mappmycity.ca/arcgis/rest/services/PropertyParcels/MapServer/3/query",
        "where": "1=1",
        "out_fields": "OBJECTID,Bld_Ht_Top,Bld_Ht_Grd",
        "height_fn": _windsor_height,
        "id_fn": lambda p: f"obj{p.get('OBJECTID')}",
    },
    ground_specs={
        "water": [
            {"url": "https://mappmycity.ca/arcgis/rest/services/Boundaries/MapServer/2/query", "where": "1=1"},
            {"url": "https://mappmycity.ca/arcgis/rest/services/ParksEnvironment/MapServer/6/query", "where": "1=1"},
            {"url": "https://mappmycity.ca/arcgis/rest/services/Infrastructure/MapServer/26/query", "where": "1=1"},
            {"url": "https://mappmycity.ca/arcgis/rest/services/ParksEnvironment/MapServer/9/query", "where": "1=1", "buffer_m": 3.0},
        ],
        "road": [
            {"url": "https://mappmycity.ca/arcgis/rest/services/Transportation/MapServer/16/query", "where": "1=1", "buffer_m": 4.5, "order_by": "OBJECTID_1"},
            {"url": "https://mappmycity.ca/arcgis/rest/services/Transportation/MapServer/7/query", "where": "1=1"},
        ],
        "green": [
            {"url": "https://mappmycity.ca/arcgis/rest/services/ParksEnvironment/MapServer/4/query", "where": "1=1"},
            {"url": "https://mappmycity.ca/arcgis/rest/services/ParksEnvironment/MapServer/5/query", "where": "1=1"},
        ],
        "sidewalk": [
            {"url": "https://mappmycity.ca/arcgis/rest/services/Transportation/MapServer/13/query", "where": "1=1", "buffer_m": 1.5},
        ],
    },
    trees_specs=[
        {"url": "https://mappmycity.ca/arcgis/rest/services/ParksEnvironment/MapServer/2/query", "where": "1=1"},
        {"url": "https://mappmycity.ca/arcgis/rest/services/ParksEnvironment/MapServer/3/query", "where": "1=1"},
    ],
    photo_spec={
        "url": "https://mappmycity.ca/arcgis/rest/services/WINDSOR_AERIAL/Windsor_2024/MapServer/export",
        "year": 2024,
        "source_key": "windsor",
    },
)


MISSISSAUGA = MunicipalProvider(
    id="mississauga",
    name="City of Mississauga",
    box=(43.48, 43.76, -79.80, -79.52),
    parcels_spec={
        "url": "https://services6.arcgis.com/hM5ymMLbxIyWTjn2/arcgis/rest/services/Parcel/FeatureServer/0/query",
        "where": "1=1",
        "out_fields": "FID,CITY_PIN,GIS_AREA",
        "id_field": "CITY_PIN",
        "order_by": "FID",
        "name_fn": lambda p: f"PIN {p.get('CITY_PIN')}" if p.get("CITY_PIN") else "",
    },
    buildings_spec={
        "url": "https://services6.arcgis.com/hM5ymMLbxIyWTjn2/arcgis/rest/services/BldgRoof/FeatureServer/0/query",
        "where": "1=1",
        "out_fields": "FID,FtType,ZArea",
        "order_by": "FID",
        "id_fn": lambda p: f"obj{p.get('FID')}",
    },
    ground_specs={
        "water": [
            {"url": "https://services6.arcgis.com/hM5ymMLbxIyWTjn2/arcgis/rest/services/Waterbody/FeatureServer/0/query", "where": "1=1", "order_by": "FID"},
        ],
        "road": [
            {"url": "https://services6.arcgis.com/hM5ymMLbxIyWTjn2/arcgis/rest/services/StreetCentreline/FeatureServer/0/query", "where": "1=1", "buffer_m": 4.5, "order_by": "FID"},
        ],
        "green": [
            {"url": "https://services6.arcgis.com/hM5ymMLbxIyWTjn2/arcgis/rest/services/Park_Boundary/FeatureServer/1/query", "where": "1=1"},
        ],
    },
)


MARKHAM = MunicipalProvider(
    id="markham",
    name="City of Markham",
    box=(43.79, 44.02, -79.46, -79.18),
    parcels_spec={
        "url": "https://services3.arcgis.com/OWiFbQmr7Eu5DHn1/arcgis/rest/services/Parcels/FeatureServer/0/query",
        "where": "1=1",
        "out_fields": "OBJECTID,ADDRESS,STREET",
        "id_field": "OBJECTID",
        "name_fn": lambda p: f"{p.get('ADDRESS', '')} {p.get('STREET', '')}".strip() or str(p.get("OBJECTID", "")),
    },
    ground_specs={
        "road": [
            {"url": "https://services3.arcgis.com/OWiFbQmr7Eu5DHn1/arcgis/rest/services/StreetRoads/FeatureServer/0/query", "where": "1=1", "buffer_m": 4.5},
        ],
        # No parks: Park_Areas, the City's one layer by that name, is four districts that cover the whole city (seen
        # 2026-11-05), and a site would come out green from edge to edge.
    },
)


HAMILTON = MunicipalProvider(
    id="hamilton",
    name="City of Hamilton",
    box=(43.14, 43.37, -80.06, -79.68),
    parcels_spec={
        "url": "https://services.arcgis.com/rYz782eMbySr2srL/arcgis/rest/services/Hamilton_Assessment_Parcel/FeatureServer/0/query",
        "where": "1=1",
        "out_fields": "OBJECTID",
        "id_field": "OBJECTID",
    },
    ground_specs={
        "water": [
            {"url": "https://services.arcgis.com/rYz782eMbySr2srL/arcgis/rest/services/Waterbodies/FeatureServer/1/query", "where": "1=1"},
        ],
        "road": [
            {"url": "https://services.arcgis.com/rYz782eMbySr2srL/arcgis/rest/services/Street_Centreline/FeatureServer/14/query", "where": "1=1", "buffer_m": 4.5},
        ],
        "green": [
            {"url": "https://services.arcgis.com/rYz782eMbySr2srL/arcgis/rest/services/Parks_OD/FeatureServer/6/query", "where": "1=1"},
        ],
    },
)


# Quebec City
TREE_HEIGHT_CM = (4.0, 0.22, 25.0)   # with no LiDAR: 4 m plus 0.22 m per cm of trunk diameter, at most 25 m
ROAD_WIDTHS_M = {"Autoroute": 9.0, "Artère principale": 7.5, "Artère secondaire": 6.5, "Collecteur principal": 6.0,
                 "Collecteur secondaire": 5.5}
ROAD_WIDTH_M = 4.5                   # half widths, as the Ontario cities' buffer_m
ROAD_TYPES = ("Tronçon", "Autre (rue privée)")
WALK_TYPES = ("Trottoir hors rue", "Lien piétonnier", "Lien piétonnier (privé)", "Rampe")
WALK_WIDTH_M = 1.5
# The City's pedestrian network, as half widths: street sidewalks, public stairs (draped, without steps), trails,
# park paths, links between streets and footbridges (draped like the other bridges)
PATH_WIDTHS_M = {"Trottoir": 0.9, "Escalier public": 1.0, "Sentier": 0.75, "Allée sentier de parc": 1.0,
                 "Allée lien piétonnier": 1.0, "Passerelle": 1.25}
GREEN_CODES = ("PEV", "FB")          # land use: parcs et espaces verts, forêt
LAND_USE_COLUMNS = ["NO_SEQUENCE", "CODE_USAGE", "DESCRIPTION_USAGE"]
ROOF_PERCENTILE = 90                 # a flat top at this share of the LiDAR heights inside the outline
ROOF_INSET_M = 0.7                   # sampled this far inside the outline, clear of the eaves and the street
MIN_MEASURED_M = 2.0                 # less LiDAR than this inside an outline is no building there now (gone, or a shed)
REACH_M = 250.0                      # outlines are fetched this far beyond the circle, like Toronto's


class QuebecCityProvider(MunicipalProvider):
    """The Ville de Québec: the City's files for ground and trees, the province's building outlines with heights from
    its LiDAR canopy height model, and the province's aerial photo. Quebec publishes no lot lines."""

    buildings_source = quebec.PROVINCE
    buildings_label = "Buildings: Gouvernement du Québec building outlines, heights from the province's LiDAR."
    parcels_note = ("Lot lines: the Ville de Québec's land-use units, which follow the lots but are not the "
                    "cadastre (Quebec publishes none).")

    def __init__(self):
        super().__init__(id=quebec.CITY, name="Ville de Québec", box=(46.70, 47.00, -71.56, -71.10),
                         buildings_spec={"wfs": quebec.BUILDING_LAYER}, parcels_spec={"file": "land_use"})
        self.ground_specs = {"road": True, "sidewalk": True, "rail": True, "water": True, "green": True}
        self.trees_specs = [{"file": "trees"}]
        self.photo_spec = {"source_key": quebec.PROVINCE}

    def fetch_boundary(self, net):
        return quebec.boundary(net)

    def fetch_buildings(self, net, lat, lon, radius_m):
        frame = Frame(lat, lon)
        features = quebec.buildings(net, frame, radius_m + REACH_M)
        if not features:
            return []   # so the site falls back to OpenStreetMap's buildings
        return {"features": features, "heights": self._heights(net, frame, features, radius_m, radius_m + REACH_M)}

    def _heights(self, net, frame, features, radius_m, reach):
        """The LiDAR heights under the outlines that will be built (those touching the circle; the others only
        help resolve overlaps), or None with a note saying why."""
        site = Point(0.0, 0.0).buffer(radius_m)
        local = [to_local(g, frame) for g in (feature_geometry(f) for f in features) if g is not None]
        local = [g for g in local if g.intersects(site)]
        if not local:
            return None
        minx, miny, maxx, maxy = shapely.union_all(local).bounds
        bounds = [max(minx - 2, -reach), max(miny - 2, -reach), min(maxx + 2, reach), min(maxy + 2, reach)]
        try:
            return quebec_lidar.fetch(net, frame, bounds)
        except quebec_lidar.NoLidar as e:
            self._notes.append(("info", "quebec_buildings", f"{e} The buildings have a guessed height."))
        except SourceError as e:
            self._notes.append(("warn", "quebec_buildings", f"{e} The buildings have a guessed height."))
        return None

    def build_buildings(self, found, frame, terrain, radius_m):
        features, heights = found["features"], found["heights"]
        if not features:
            return []
        if heights is not None:
            for feature in features:
                geom = feature_geometry(feature)
                h = roof_height(heights, to_local(geom, frame)) if geom is not None else None
                feature.setdefault("properties", {})["_HEIGHT"] = h
        return buildings.from_features(features, frame, terrain, radius_m, source_key=quebec.PROVINCE,
                                       height_fn=lambda p: p.get("_HEIGHT"),
                                       id_fn=lambda p: f"bati{p.get('IDENTIFIANT')}")

    def fetch_ground(self, net, lat, lon, radius_m, frame, kinds=None, skipped=None):
        want = set(kinds if kinds is not None else self.ground_specs)
        pieces = {}

        def add(kind, feature, buffer_m=None):
            geom = feature_geometry(feature)
            if geom is None:
                return
            try:
                local = to_local(geom, frame)
                if local.geom_type in ("LineString", "MultiLineString"):
                    local = local.buffer(buffer_m or ROAD_WIDTH_M, cap_style="flat")
                found = polygons(local)
            except shapely.errors.GEOSException:
                if skipped is not None:
                    skipped.append((kind, (feature.get("properties") or {}).get("ID")))
                return
            if found:
                pieces.setdefault(kind, []).extend(found)

        if want & {"road", "sidewalk"}:
            for f in quebec.city_features(net, "roads", ["TYPE", "CLASSIFICATION_ROUTIERE"], frame, radius_m):
                p = f["properties"]
                if p["TYPE"] in ROAD_TYPES and "road" in want:
                    add("road", f, ROAD_WIDTHS_M.get(p["CLASSIFICATION_ROUTIERE"], ROAD_WIDTH_M))
                elif p["TYPE"] in WALK_TYPES and "sidewalk" in want:
                    add("sidewalk", f, WALK_WIDTH_M)
        if "sidewalk" in want:
            for f in quebec.city_features(net, "walkways", ["DESCRIPTION"], frame, radius_m,
                                          keep=lambda r: r["DESCRIPTION"] in PATH_WIDTHS_M):
                add("sidewalk", f, PATH_WIDTHS_M[f["properties"]["DESCRIPTION"]])
        if "rail" in want:
            for f in quebec.city_geojson(net, "rail", frame, radius_m):
                add("rail", f, toronto.RAIL_HALF_WIDTH_M)
        if "water" in want:
            for f in quebec.city_features(net, "water", ["ID"], frame, radius_m):
                add("water", f)
        if "green" in want:
            for f in quebec.city_features(net, "land_use", ["CODE_USAGE"], frame, radius_m, geometry="geometry",
                                          keep=lambda r: r["CODE_USAGE"] in GREEN_CODES, perimeter="PERIMETRE"):
                add("green", f)
        return pieces

    def fetch_trees(self, net, lat, lon, radius_m):
        frame = Frame(lat, lon)
        features = quebec.trees(net, frame, radius_m)
        if not features:
            return []
        try:   # the buildings' heights read the same rows, so these usually come from the cache
            heights = quebec_lidar.fetch(net, frame, (-radius_m, -radius_m, radius_m, radius_m))
        except SourceError:   # NoLidar too: the trees then take their height from the trunk
            heights = None
        return {"features": features, "heights": heights}

    def build_trees(self, found, frame, terrain):
        features, heights = found["features"], found["heights"]
        if not features:
            return []
        measured = None
        if heights is not None:
            xy = [frame.to_local(*f["geometry"]["coordinates"]) for f in features]
            measured = heights.sample([p[0] for p in xy], [p[1] for p in xy])
        base, per_cm, top = TREE_HEIGHT_CM
        for i, f in enumerate(features):
            p = f["properties"]
            h = float(measured[i]) if measured is not None and np.isfinite(measured[i]) else None
            if h is None or not 3.0 <= h <= 40.0:   # a crown under a roof or over a road reads wrong; fall back
                try:
                    h = min(top, base + per_cm * float(p.get("DIAMETRE") or 0))
                except ValueError:
                    h = None
            p["HEIGHT"] = h
            p["OBJECTID"] = p.get("ID")
        return trees.from_features(features, frame, terrain, source_key=quebec.CITY, height_field="HEIGHT")

    def fetch_parcels(self, net, lat, lon, radius_m):
        """The land-use file's units, one per property in the City's inventory: the nearest thing to lot lines
        Quebec City publishes."""
        return quebec.city_features(net, "land_use", LAND_USE_COLUMNS, Frame(lat, lon), radius_m,
                                    geometry="geometry", perimeter="PERIMETRE")

    def build_parcels(self, features, frame, terrain, radius_m):
        return parcels.from_features(features, frame, terrain, radius_m, source_key=quebec.CITY,
                                     id_field="NO_SEQUENCE", name_fn=lambda p: p.get("DESCRIPTION_USAGE") or "")

    def fetch_photo(self, net, frame, radius_m, out_dir):
        return quebec.photo(net, frame, radius_m, out_dir)


def roof_height(heights, shape):
    """The flat top of an outline from the LiDAR heights inside it: their ROOF_PERCENTILE-th percentile at 1 m
    spacing, ROOF_INSET_M inside the edge (the centroid alone for an outline too small for that); None where the
    LiDAR has nothing or less than MIN_MEASURED_M, so the building gets a guessed height."""
    inner = shape.buffer(-ROOF_INSET_M)
    target = inner if not inner.is_empty and inner.area >= 4.0 else shape
    minx, miny, maxx, maxy = target.bounds
    gx, gy = np.meshgrid(np.arange(minx + 0.5, maxx, 1.0), np.arange(miny + 0.5, maxy, 1.0))
    gx, gy = gx.ravel(), gy.ravel()
    inside = shapely.contains_xy(target, gx, gy)
    xs, ys = gx[inside], gy[inside]
    if len(xs) < 3:
        c = shape.representative_point()
        xs, ys = np.array([c.x]), np.array([c.y])
    values = heights.sample(xs, ys)
    values = values[np.isfinite(values)]
    if len(values) == 0:
        return None
    top = float(np.percentile(values, ROOF_PERCENTILE))
    return top if top >= MIN_MEASURED_M else None


QUEBEC_CITY = QuebecCityProvider()


PROVIDERS = {
    "quebec_city": QUEBEC_CITY,
    "windsor": WINDSOR,
    "mississauga": MISSISSAUGA,
    "markham": MARKHAM,
    "hamilton": HAMILTON,
}


def provider_by_id(provider_id):
    return PROVIDERS.get(provider_id)


def find_candidate_provider(lat, lon):
    for provider in PROVIDERS.values():
        if provider.in_box(lat, lon):
            return provider
    return None
