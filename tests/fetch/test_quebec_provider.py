import json

import numpy as np
import pytest
from shapely.geometry import Polygon

from ghosttown_fetch import assemble, providers
from ghosttown_fetch.frame import Frame
from ghosttown_fetch.net import SourceError
from ghosttown_fetch.sources import ontario_lidar, quebec, quebec_lidar
from ghosttown_fetch.terrain import FlatTerrain
from ghosttown_fetch.trees import tree_meshes
from fakes import FakeNet, router
from quebec_samples import CHATEAU, city_csv, jpeg, square_wkt

LAT, LON = CHATEAU
F = Frame(LAT, LON)
QC = providers.QUEBEC_CITY


class Flat:
    """Heights that are `inside` over a local box and `outside` elsewhere."""

    def __init__(self, inside=12.0, box=(-10, -10, 10, 10), outside=0.5):
        self.inside, self.box, self.outside = inside, box, outside

    def sample(self, xs, ys):
        xs, ys = np.asarray(xs, float), np.asarray(ys, float)
        x0, y0, x1, y1 = self.box
        return np.where((xs >= x0) & (xs <= x1) & (ys >= y0) & (ys <= y1), self.inside, self.outside)


def _outline(i, x, y, d):
    lon0, lat0 = F.to_lonlat(x - d, y - d)
    lon1, lat1 = F.to_lonlat(x + d, y + d)
    ring = [[lon0, lat0], [lon1, lat0], [lon1, lat1], [lon0, lat1], [lon0, lat0]]
    return {"type": "Feature", "properties": {"IDENTIFIANT": i}, "geometry": {"type": "Polygon", "coordinates": [ring]}}


def test_quebec_city_is_found_by_its_box():
    assert providers.find_candidate_provider(LAT, LON) is QC
    assert providers.provider_by_id("quebec_city") is QC
    assert providers.find_candidate_provider(43.65, -79.38) is not QC


def test_a_roof_is_the_90th_percentile_inside_the_outline():
    heights = Flat(12.0, box=(-10, -10, 10, 10), outside=3.0)
    assert providers.roof_height(heights, Polygon([(-8, -8), (8, -8), (8, 8), (-8, 8)])) == pytest.approx(12.0)
    tiny = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    assert providers.roof_height(heights, tiny) == pytest.approx(12.0)   # the centroid alone

    class Nothing:
        def sample(self, xs, ys):
            return np.full(len(np.atleast_1d(xs)), np.nan)
    assert providers.roof_height(Nothing(), tiny) is None


def test_buildings_stand_at_their_measured_height():
    found = {"features": [_outline(1, 0, 0, 8), _outline(2, 60, 0, 8)], "heights": Flat(12.0, box=(-10, -10, 10, 10))}

    class Ground:
        def min_under(self, shape):
            return 50.0
    els = {e["id"]: e for e in QC.build_buildings(found, F, Ground(), 300)}
    first, second = els["quebec:building:bati1"], els["quebec:building:bati2"]
    assert first["solids"][0]["z1"] == pytest.approx(62.0) and first["solids"][0]["height_source"] == "quebec_derived"
    assert second["kind"] == "building_guessed"   # 0.5 m of LiDAR: less than a building


def test_no_lidar_leaves_guessed_buildings_and_a_note(monkeypatch):
    def none(net, frame, bounds, cell_m=1.0):
        raise quebec_lidar.NoLidar(quebec_lidar.NONE_HERE)
    monkeypatch.setattr(quebec_lidar, "fetch", none)
    net = FakeNet({quebec.PROVINCE: json.dumps({"features": [_outline(1, 0, 0, 8)]}).encode()})
    found = QC.fetch_buildings(net, LAT, LON, 150)
    assert found["heights"] is None
    assert QC.notes() == [("info", "quebec_buildings", "Quebec has no LiDAR heights here. The buildings have a guessed height.")]
    assert QC.notes() == []


def test_no_outlines_is_nothing_so_the_site_falls_back(monkeypatch):
    net = FakeNet({quebec.PROVINCE: json.dumps({"features": []}).encode()})
    assert QC.fetch_buildings(net, LAT, LON, 150) == []


def _city(**files):
    return router({quebec.FILES[k].rsplit("/", 1)[1]: v for k, v in files.items()})


ROADS = city_csv(["ID", "TYPE", "CLASSIFICATION_ROUTIERE", "GEOMETRIE"], [
    [1, "Tronçon", "Artère principale", f"LINESTRING ({LON - 0.001} {LAT},{LON + 0.001} {LAT})"],
    [2, "Tronçon", "Locale secondaire", f"LINESTRING ({LON - 0.001} {LAT + 0.0009},{LON + 0.001} {LAT + 0.0009})"],
    [3, "Trottoir hors rue", "Non déterminé", f"LINESTRING ({LON - 0.001} {LAT + 0.0005},{LON + 0.001} {LAT + 0.0005})"],
    [4, "Piste cyclable", "Non déterminé", f"LINESTRING ({LON - 0.001} {LAT - 0.0005},{LON + 0.001} {LAT - 0.0005})"],
])
WATER = city_csv(["ID", "GEOMETRIE"], [[1, square_wkt(LON + 0.001, LAT - 0.001)]])
LAND = city_csv(["NO_SEQUENCE", "CODE_USAGE", "DESCRIPTION_USAGE", "geometry"], [
    [1, "PEV", "Parc et espace vert", square_wkt(LON - 0.001, LAT + 0.001)],
    [2, "RF", "Résidentiel faible densité", square_wkt(LON - 0.001, LAT - 0.001)],
    [3, "FB", "Forêt", square_wkt(LON + 0.001, LAT + 0.001)]])


def _line(dlat):
    return f"LINESTRING ({LON - 0.001} {LAT + dlat},{LON + 0.001} {LAT + dlat})"


WALKS = city_csv(["ID", "DESCRIPTION", "GEOMETRIE"], [
    [1, "Trottoir", _line(0.0002)], [2, "Escalier public", _line(0.0003)], [3, "Sentier", _line(0.0004)],
    [4, "Allée sentier de parc", _line(-0.0002)], [5, "Allée lien piétonnier", _line(-0.0003)],
    [6, "Passerelle", _line(-0.0004)], [7, "Quai", _line(-0.0006)]])
RAIL = json.dumps({"type": "FeatureCollection", "features": [
    {"type": "Feature", "properties": {"OBJECTID": 1},
     "geometry": {"type": "LineString", "coordinates": [[LON - 0.001, LAT - 0.0008], [LON + 0.001, LAT - 0.0008]]}},
    {"type": "Feature", "properties": {"OBJECTID": 2},   # far away, cut off with the box
     "geometry": {"type": "LineString", "coordinates": [[LON + 0.2, LAT], [LON + 0.21, LAT]]}}]}).encode()


def test_ground_from_the_citys_files():
    net = FakeNet({quebec.CITY: _city(roads=ROADS, water=WATER, land_use=LAND, walkways=WALKS, rail=RAIL)})
    pieces = QC.fetch_ground(net, LAT, LON, 200, F)
    assert set(pieces) == {"road", "sidewalk", "water", "green", "rail"}
    long = 0.002 * F.kx                                              # each line runs 0.002° east-west
    widths = sorted(round(p.area / long) for p in pieces["road"])
    assert widths == [9, 15]                                         # 4.5 m and an artery's 7.5 m half widths
    assert len(pieces["green"]) == 2                                 # no houses
    # the off-street walk from the roads file, then sidewalks, stairs, trails, park paths, links and a footbridge
    assert len(pieces["sidewalk"]) == 1 + 6                          # no bike path, no quay
    assert [round(p.area / long, 1) for p in pieces["rail"]] == [3.5]   # one track, 3.5 m wide


def test_paths_and_rail_are_only_read_when_asked_for():
    net = FakeNet({quebec.CITY: _city(rail=RAIL)})
    assert set(QC.fetch_ground(net, LAT, LON, 200, F, kinds=["rail"])) == {"rail"}


def test_only_the_kinds_asked_for_are_read():
    net = FakeNet({quebec.CITY: _city(water=WATER)})
    assert set(QC.fetch_ground(net, LAT, LON, 200, F, kinds=["water"])) == {"water"}


def test_trees_take_the_lidar_height_else_one_from_the_trunk():
    features = [{"type": "Feature", "properties": {"ID": "1", "DIAMETRE": "40"},
                 "geometry": {"type": "Point", "coordinates": list(F.to_lonlat(0.0, 0.0))}},
                {"type": "Feature", "properties": {"ID": "2", "DIAMETRE": "40"},
                 "geometry": {"type": "Point", "coordinates": list(F.to_lonlat(50.0, 0.0))}}]

    class Ground:
        def z(self, xs, ys):
            return np.zeros(len(xs))
    els = QC.build_trees({"features": features, "heights": Flat(15.0, box=(-5, -5, 5, 5))}, F, Ground())
    def top(el):
        return max(v[2] for m in el["meshes"] for v in m["verts"])

    def top_of(height):
        return top({"meshes": tree_meshes(0.0, 0.0, 0.0, height)})
    tops = {e["id"]: top(e) for e in els}
    assert tops["tree:quebec_city:1"] == pytest.approx(top_of(15.0))   # measured
    assert tops["tree:quebec_city:2"] == pytest.approx(top_of(12.8))   # 4 + 0.22 × 40 cm


def test_lot_lines_are_the_land_use_units():
    net = FakeNet({quebec.CITY: _city(land_use=LAND)})
    found = QC.fetch_parcels(net, LAT, LON, 200)
    assert sorted(f["properties"]["NO_SEQUENCE"] for f in found) == ["1", "2", "3"]   # every use, not only green
    lots = QC.build_parcels(found, F, FlatTerrain(), 200)
    assert sorted(e["id"] for e in lots) == ["quebec_city:parcel:1", "quebec_city:parcel:2", "quebec_city:parcel:3"]
    names = {e["id"]: e["name"] for e in lots}
    assert names["quebec_city:parcel:2"] == "Résidentiel faible densité"
    assert all(ln["kind"] == "parcel" for e in lots for ln in e["lines"])


def test_lidar_for_a_site_follows_the_province():
    assert assemble.lidar_source("quebec_city", LAT, LON) is quebec_lidar
    assert assemble.lidar_source("toronto", 43.65, -79.38) is ontario_lidar
    assert assemble.lidar_source("world", 48.43, -71.07) is quebec_lidar      # Saguenay, beyond Ontario's services
    assert assemble.lidar_source("world", 51.5, -0.12) is None


def test_assemble_quebec_city_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(quebec_lidar, "fetch", lambda net, frame, bounds, cell_m=1.0: Flat(14.0, box=(-10, -10, 10, 10)))
    boundary = city_csv(["ID", "NOM", "GEOMETRIE"], [[1, "La Cité-Limoilou", square_wkt(LON, LAT, 0.02)]])
    trees = city_csv(["ID", "NOM_FRANCAIS", "DIAMETRE", "LATITUDE", "LONGITUDE"], [[7, "orme", 30, LAT + 0.0003, LON]])
    net = FakeNet({
        quebec.CITY: _city(boundary=boundary, roads=ROADS, water=WATER, land_use=LAND, trees=trees, walkways=WALKS,
                           rail=RAIL),
        quebec.PROVINCE: router({"wfs": json.dumps({"features": [_outline(1, 0, 0, 8)]}).encode(),
                                 "Imagerie_Continue": jpeg()}),
    })
    req = {"centre": {"lat": LAT, "lon": LON}, "radius_m": 150, "cache_dir": str(tmp_path / "c"),
           "out_dir": str(tmp_path), "layers": ["buildings", "roads", "sidewalks", "water", "green", "trees",
                                                "parcels", "photo"]}
    doc = assemble.assemble(req, net)
    assert doc["region"] == "quebec_city" and doc["survey"]["epsg"] == "EPSG:2949"
    assert {s["key"] for s in doc["sources"]} == {"quebec", "quebec_city"}
    kinds = {e["kind"] for e in doc["elements"]}
    assert {"building", "tree", "road", "sidewalk", "water", "green", "parcel"} <= kinds
    texts = [n["text"] for n in doc["notes"]]
    assert QC.buildings_label in texts and QC.parcels_note in texts
    assert "Aerial photo: Gouvernement du Québec, 2025." in texts
    assert doc["photo"]["source"] == "quebec" and (tmp_path / "photo.jpg").exists()
    building = next(e for e in doc["elements"] if e["id"] == "quebec:building:bati1")
    assert building["solids"][0]["z1"] - building["solids"][0]["ground"] == pytest.approx(14.0)
