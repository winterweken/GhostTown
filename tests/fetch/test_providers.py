import json
from pathlib import Path
import pytest
import shapely

# pyrefly: ignore[missing-import]
from ghosttown_fetch import assemble, providers, terrain
from ghosttown_fetch.frame import Frame
from ghosttown_fetch.net import SourceError
from fakes import FakeNet, form
from toronto_samples import square, page


def _w_poly(x0, y0, size, frame, **props):
    p0 = frame.to_lonlat(x0, y0)
    p1 = frame.to_lonlat(x0 + size, y0)
    p2 = frame.to_lonlat(x0 + size, y0 + size)
    p3 = frame.to_lonlat(x0, y0 + size)
    ring = [[p0[0], p0[1]], [p1[0], p1[1]], [p2[0], p2[1]], [p3[0], p3[1]], [p0[0], p0[1]]]
    return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]}, "properties": props}


def test_provider_lookup_and_in_box():
    assert providers.find_candidate_provider(42.317, -83.036).id == "windsor"
    assert providers.find_candidate_provider(43.589, -79.644).id == "mississauga"
    assert providers.find_candidate_provider(43.856, -79.337).id == "markham"
    assert providers.find_candidate_provider(43.256, -79.869).id == "hamilton"
    assert providers.find_candidate_provider(35.68, 139.76) is None


def test_windsor_building_height_computation():
    fn = providers.WINDSOR.buildings_spec["height_fn"]
    assert fn({"Bld_Ht_Top": 187.5, "Bld_Ht_Grd": 183.0}) == pytest.approx(4.5)
    assert fn({"Bld_Ht_Top": 183.0, "Bld_Ht_Grd": 183.0}) is None
    assert fn({"Bld_Ht_Top": 180.0, "Bld_Ht_Grd": 183.0}) is None
    assert fn({"Bld_Ht_Top": 187.5, "Bld_Ht_Grd": 187.2}) is None
    assert fn({"Bld_Ht_Top": 12.0}) is None
    assert fn({"Bld_Ht_Top": 0.2}) is None
    assert fn({"Bld_Ht_Top": "invalid"}) is None


def test_windsor_parcels_build():
    frame = Frame(42.317, -83.036)
    t = terrain.FlatTerrain()
    poly = _w_poly(0, 0, 20, frame, OBJECTID=42, LEGAL1="LOT 10 PLAN 50", STATUS="ACTIVE")
    prov = providers.WINDSOR
    els = prov.build_parcels([poly], frame, t, 150)
    assert len(els) == 1
    el = els[0]
    assert el["id"] == "windsor:parcel:42"
    assert el["kind"] == "parcel"
    assert el["name"] == "LOT 10 PLAN 50"
    assert len(el["lines"]) == 1
    assert el["lines"][0]["kind"] == "parcel"


def test_windsor_buildings_build():
    frame = Frame(42.317, -83.036)
    t = terrain.FlatTerrain()
    poly = _w_poly(0, 0, 15, frame, OBJECTID=101, Bld_Ht_Top=18.5, Bld_Ht_Grd=10.0)
    prov = providers.WINDSOR
    els = prov.build_buildings([poly], frame, t, 150)
    assert len(els) == 1
    el = els[0]
    assert el["id"] == "windsor:building:obj101"
    assert el["kind"] == "building"
    assert len(el["solids"]) == 1
    solid = el["solids"][0]
    assert solid["kind"] == "building"
    assert solid["height_source"] == "windsor_derived"
    assert solid["z1"] == pytest.approx(8.5)


def test_windsor_trees_build():
    frame = Frame(42.317, -83.036)
    t = terrain.FlatTerrain()
    pt = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-83.036, 42.317]},
        "properties": {"OBJECTID": 555}
    }
    prov = providers.WINDSOR
    els = prov.build_trees([pt], frame, t)
    assert len(els) == 1
    assert els[0]["id"] == "tree:windsor:555"
    assert els[0]["kind"] == "tree"
    assert len(els[0]["meshes"]) == 2  # trunk and crown


def test_mississauga_parcels_build():
    frame = Frame(43.589, -79.644)
    t = terrain.FlatTerrain()
    poly = _w_poly(0, 0, 25, frame, FID=1, CITY_PIN="12345678")
    prov = providers.MISSISSAUGA
    els = prov.build_parcels([poly], frame, t, 150)
    assert len(els) == 1
    assert els[0]["id"] == "mississauga:parcel:12345678"
    assert els[0]["name"] == "PIN 12345678"


def test_assemble_windsor_end_to_end():
    req = {
        "centre": {"lat": 42.317, "lon": -83.036},
        "radius_m": 150,
        "layers": ["buildings", "parcels", "trees", "roads", "water", "green", "terrain"],
        "cache_dir": "/tmp/test_cache",
        "out_dir": "/tmp/test_out",
    }
    frame = Frame(42.317, -83.036)
    bldg = _w_poly(0, 0, 15, frame, OBJECTID=1, Bld_Ht_Top=25.0, Bld_Ht_Grd=10.0)
    parcel = _w_poly(0, 0, 25, frame, OBJECTID=2, LEGAL1="CON 1 LOT 5")
    tree = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-83.036, 42.317]}, "properties": {"OBJECTID": 3}}
    park = _w_poly(30, 30, 20, frame, OBJECTID=4)
    bdy = _w_poly(-300, -300, 600, frame, OBJECTID=5)

    def dispatch(url, data):
        if "PropertyParcels" in url and "/3/" in url:
            return page(bldg)
        if "PropertyParcels" in url and "/4/" in url:
            return page(parcel)
        if "ParksEnvironment" in url and ("/2/" in url or "/3/" in url):
            return page(tree)
        if "ParksEnvironment" in url and ("/4/" in url or "/5/" in url):
            return page(park)
        if "Boundaries" in url and "/11/" in url:
            return page(bdy)
        return page()

    net = FakeNet({
        "windsor": dispatch,
        "nrcan": json.dumps({"elevation": 10.0}).encode(),
    })

    doc = assemble.assemble(req, net)
    assert doc["region"] == "windsor"
    assert any(s["key"] == "windsor" for s in doc["sources"])
    assert any(el["kind"] == "building" for el in doc["elements"])
    assert any(el["kind"] == "parcel" for el in doc["elements"])
    assert any(el["kind"] == "tree" for el in doc["elements"])
    assert any(n["text"] == "Buildings: City of Windsor." for n in doc["notes"])


def test_markham_parcels_build():
    frame = Frame(43.856, -79.337)
    t = terrain.FlatTerrain()
    poly = _w_poly(0, 0, 30, frame, OBJECTID=999)
    prov = providers.MARKHAM
    els = prov.build_parcels([poly], frame, t, 150)
    assert len(els) == 1
    assert els[0]["id"] == "markham:parcel:999"


def test_hamilton_parcels_build():
    frame = Frame(43.256, -79.869)
    t = terrain.FlatTerrain()
    poly = _w_poly(0, 0, 30, frame, OBJECTID=888)
    prov = providers.HAMILTON
    els = prov.build_parcels([poly], frame, t, 150)
    assert len(els) == 1
    assert els[0]["id"] == "hamilton:parcel:888"


def test_assemble_boundary_crossing_warning():
    req = {
        "centre": {"lat": 42.317, "lon": -83.036},
        "radius_m": 500,
        "layers": ["parcels", "terrain"],
        "cache_dir": "/tmp/test_cache",
        "out_dir": "/tmp/test_out",
    }
    frame = Frame(42.317, -83.036)
    # Boundary is only 200m across, so a 500m circle crosses it!
    bdy = _w_poly(-100, -100, 200, frame, OBJECTID=5)
    parcel = _w_poly(0, 0, 25, frame, OBJECTID=2, LEGAL1="CON 1 LOT 5")

    def dispatch(url, data):
        if "Boundaries" in url and "/11/" in url:
            return page(bdy)
        if "PropertyParcels" in url and "/4/" in url:
            return page(parcel)
        return page()

    net = FakeNet({
        "windsor": dispatch,
        "nrcan": json.dumps({"elevation": 10.0}).encode(),
    })
    doc = assemble.assemble(req, net)
    assert doc["region"] == "windsor"
    assert any("outside the City of Windsor" in n["text"] for n in doc["notes"] if n["level"] == "warn")


def test_municipal_ground_specs_cover_roads_water_green():
    assert "road" in providers.WINDSOR.ground_specs
    assert "water" in providers.WINDSOR.ground_specs
    assert "green" in providers.WINDSOR.ground_specs
    assert "sidewalk" in providers.WINDSOR.ground_specs

    assert "road" in providers.MISSISSAUGA.ground_specs
    assert "water" in providers.MISSISSAUGA.ground_specs
    assert "green" in providers.MISSISSAUGA.ground_specs

    assert "road" in providers.HAMILTON.ground_specs
    assert "water" in providers.HAMILTON.ground_specs
    assert "green" in providers.HAMILTON.ground_specs

    assert "road" in providers.MARKHAM.ground_specs
    assert "green" not in providers.MARKHAM.ground_specs     # no layer of the City's parks is known


# The field names of every city layer the providers ask, as each layer's description gave them on 2026-11-05. Four of
# them, all on ArcGIS Online, have no OBJECTID field: their features' ids follow FID. So do those of Markham's
# StreetRoads, which has an OBJECTID field as well and is ordered by it.
LAYER_FIELDS = json.loads((Path(__file__).parent / "fixtures" / "municipal_layer_fields.json").read_text(encoding="utf-8"))
# ArcGIS Online's answer to a query ordered by a field its layer doesn't have (seen 2026-11-05), byte for byte.
REFUSAL = b'{"error":{"code":400,"message":"","details":["\'OBJECTID\' parameter is invalid"]}}'


def _layer(url):
    return url.split("/services/")[1].removesuffix("/query")


def _named(query):
    """The fields a query names: the one it is ordered by and those it asks for ("*" asks for them all)."""
    names = [query.get("orderByFields"), *(query.get("outFields") or "").split(",")]
    return {name for name in names if name and name != "*"}


def _city_server(*features):
    """A FakeNet answer that is strict about field names. It refuses a query that names a field its layer doesn't
    have, whether to be ordered by (as ArcGIS Online does, seen 2026-11-05) or to be sent back (as the City of
    Toronto's server does, seen 2026-11-04), in the words of the first; otherwise it gives a page of `features`."""
    def answer(url, data):
        return REFUSAL if _named(form(data)) - set(LAYER_FIELDS[_layer(url)]) else page(*features)
    return answer


def _asked(prov, lat, lon):
    """{layer: its query's form} for every parcel, building, ground and tree layer `prov` asks."""
    frame, net = Frame(lat, lon), FakeNet({prov.source_key: _city_server()})
    prov.fetch_parcels(net, lat, lon, 300)
    prov.fetch_buildings(net, lat, lon, 300)
    prov.fetch_ground(net, lat, lon, 300, frame)
    prov.fetch_trees(net, lat, lon, 300)
    return {_layer(url): form(data) for url, _, data in net.calls}


def _orders(prov, lat, lon):
    """{layer: the field its query is ordered by}."""
    return {layer: query.get("orderByFields") for layer, query in _asked(prov, lat, lon).items()}


# The cities served from ArcGIS layers; Quebec City reads files and other services (test_quebec_provider.py).
ARCGIS = {k: p for k, p in providers.PROVIDERS.items() if not isinstance(p, providers.QuebecCityProvider)}


@pytest.mark.parametrize("prov", list(ARCGIS.values()), ids=list(ARCGIS))
def test_every_query_a_city_is_sent_names_only_fields_its_layer_has(prov):
    lat, lon = (prov.box[0] + prov.box[1]) / 2, (prov.box[2] + prov.box[3]) / 2
    asked = _asked(prov, lat, lon)      # a refusal would be raised here
    assert asked and all(query.get("orderByFields") in LAYER_FIELDS[layer] and _named(query) <= set(LAYER_FIELDS[layer])
                         for layer, query in asked.items())


def test_the_recorded_fields_are_of_the_layers_the_providers_name_and_of_no_others():
    def named(prov):
        specs = [prov.boundary, prov.parcels_spec, prov.buildings_spec, *prov.trees_specs,
                 *(spec for layers in prov.ground_specs.values() for spec in layers)]
        return {_layer(spec["url"]) for spec in specs if spec}
    assert set().union(*(named(prov) for prov in ARCGIS.values())) == set(LAYER_FIELDS)


def test_mississaugas_ground_is_fetched_though_two_of_its_layers_have_no_objectid():
    lat, lon = 43.589, -79.644
    frame = Frame(lat, lon)
    net = FakeNet({"mississauga": _city_server(_w_poly(0, 0, 20, frame, FID=1))})
    assert set(providers.MISSISSAUGA.fetch_ground(net, lat, lon, 300, frame)) == {"water", "road", "green"}


def test_the_ground_layers_that_have_no_objectid_are_ordered_by_fid():
    orders = _orders(providers.MISSISSAUGA, 43.589, -79.644)
    assert orders["Waterbody/FeatureServer/0"] == "FID" and orders["StreetCentreline/FeatureServer/0"] == "FID"


def test_markham_is_not_asked_for_the_layer_that_is_not_its_parks():
    # Park_Areas, the layer first asked for Markham's parks, is four districts that cover the whole city (seen
    # 2026-11-05): with it a Markham site is green from edge to edge. No layer of the City's parks is known.
    lat, lon = 43.856, -79.337
    frame = Frame(lat, lon)
    net = FakeNet({"markham": _city_server(_w_poly(0, 0, 20, frame, FID=1))})
    kinds = set(providers.MARKHAM.fetch_ground(net, lat, lon, 300, frame))
    assert "road" in kinds and "green" not in kinds
    assert not any("Park_Areas" in url for url, _, _ in net.calls)


def test_windsors_road_centrelines_are_ordered_by_the_field_their_ids_follow():
    # The layer has an OBJECTID too, null on every feature (seen 2026-11-05): its features' ids follow OBJECTID_1.
    assert _orders(providers.WINDSOR, 42.317, -83.036)["Transportation/MapServer/16"] == "OBJECTID_1"


def test_a_ground_layer_whose_spec_names_no_order_field_is_ordered_by_objectid():
    prov = providers.MunicipalProvider("anytown", "City of Anytown", (0.0, 1.0, 0.0, 1.0), ground_specs={
        "green": [{"url": "https://example.org/arcgis/rest/services/Parks/FeatureServer/0/query"}]})
    net = FakeNet({"anytown": page()})
    prov.fetch_ground(net, 0.5, 0.5, 300, Frame(0.5, 0.5))
    assert [form(data).get("orderByFields") for _, _, data in net.calls] == ["OBJECTID"]


def test_windsor_photo_fetch(tmp_path):
    from photo_samples import JPEG
    prov = providers.WINDSOR
    net = FakeNet({"windsor": JPEG})
    res = prov.fetch_photo(net, Frame(42.317, -83.036), 150, str(tmp_path))
    assert res is not None
    assert res["file"] == "photo.jpg"
    assert res["year"] == 2024
    assert res["source"] == "windsor"
    assert (tmp_path / "photo.jpg").read_bytes() == JPEG


def test_mississauga_photo_fallback_ontario(tmp_path):
    from photo_samples import JPEG
    prov = providers.MISSISSAUGA
    net = FakeNet({"ontario": JPEG})
    res = prov.fetch_photo(net, Frame(43.589, -79.644), 150, str(tmp_path))
    assert res is not None
    assert res["file"] == "photo.jpg"
    assert res["source"] == "ontario"
    assert (tmp_path / "photo.jpg").read_bytes() == JPEG


def test_assemble_windsor_with_photo_and_roads(tmp_path):
    from photo_samples import JPEG
    req = {
        "centre": {"lat": 42.317, "lon": -83.036},
        "radius_m": 150,
        "layers": ["parcels", "roads", "water", "photo"],
        "cache_dir": str(tmp_path / "cache"),
        "out_dir": str(tmp_path / "out"),
    }
    frame = Frame(42.317, -83.036)
    bdy = _w_poly(-300, -300, 600, frame, OBJECTID=1)
    road_line = {
        "type": "Feature",
        "geometry": {
            "type": "LineString",
            "coordinates": [[-83.038, 42.317], [-83.034, 42.317]],
        },
        "properties": {"OBJECTID": 10},
    }

    def dispatch(url, data):
        if "Boundaries" in url and "/11/" in url:
            return page(bdy)
        if "Transportation" in url and "/16/" in url:
            return page(road_line)
        if "/export?" in url:
            return JPEG
        return page()

    net = FakeNet({
        "windsor": dispatch,
    })
    doc = assemble.assemble(req, net)
    assert doc["region"] == "windsor"
    assert doc["photo"]["file"] == "photo.jpg"
    assert doc["photo"]["year"] == 2024
    assert any(n["code"] == "windsor_photo" and n["level"] == "info" for n in doc["notes"])
    assert (tmp_path / "out" / "photo.jpg").is_file()


def test_region_in_toronto_box_outside_toronto_uses_candidate_provider():
    # Markham is inside TORONTO_BOX (near_toronto = True), but outside Toronto municipal boundary.
    lat, lon = 43.856, -79.337
    frame = Frame(lat, lon)
    # Fake Toronto boundary centered at 43.65, -79.38 (far from Markham)
    toronto_bdy = _w_poly(-1000, -1000, 2000, Frame(43.65, -79.38), OBJECTID=1)
    net = FakeNet({
        "toronto": page(toronto_bdy),
    })
    where, note = assemble._region(net, frame, 150)
    assert where == "markham"






def _geos_error(net):
    raise shapely.errors.GEOSException("TopologyException: found non-noded intersection")


@pytest.mark.parametrize("broken", ["down", "unreadable"])
def test_a_toronto_boundary_failure_still_finds_the_municipal_provider(broken, monkeypatch):
    # Markham is inside TORONTO_BOX, so Toronto's boundary is asked for first; its failure mustn't cost Markham's data.
    if broken == "unreadable":
        monkeypatch.setattr("ghosttown_fetch.region.fetch_boundary", _geos_error)
    net = FakeNet({"toronto": SourceError("City of Toronto answered HTTP 503; try again in a minute.")})
    where, note = assemble._region(net, Frame(43.856, -79.337), 150)
    assert where == "markham"
    assert note[:2] == ("warn", "region") and "outside Toronto" in note[2]
