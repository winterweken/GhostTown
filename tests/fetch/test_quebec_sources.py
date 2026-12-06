import io
import json
import urllib.parse

import pytest
import shapely

from ghosttown_fetch.frame import Frame
from ghosttown_fetch.net import SourceError
from ghosttown_fetch.sources import quebec
from fakes import FakeNet, router
from quebec_samples import CHATEAU, city_csv, jpeg, square_wkt

LAT, LON = CHATEAU
F = Frame(LAT, LON)


def _files(table):
    return FakeNet({quebec.CITY: router({quebec.FILES[k].rsplit("/", 1)[1]: v for k, v in table.items()})})


def test_city_features_keeps_what_touches_the_site_box():
    body = city_csv(["ID", "TYPE", "GEOMETRIE"], [
        [1, "Tronçon", f"LINESTRING ({LON - 0.001} {LAT},{LON + 0.001} {LAT})"],
        [2, "Tronçon", f"LINESTRING ({LON + 0.05} {LAT},{LON + 0.06} {LAT})"],   # 4 km east
        [3, "Tronçon", ""],                                                        # no shape
    ])
    found = quebec.city_features(_files({"roads": body}), "roads", ["TYPE"], F, 200)
    assert [f["properties"]["ID"] for f in found] == ["1"]
    assert found[0]["properties"] == {"ID": "1", "TYPE": "Tronçon"}
    assert found[0]["geometry"]["type"] == "LineString"


def test_city_features_lets_the_caller_choose_rows_and_the_geometry_column():
    body = city_csv(["NO_SEQUENCE", "CODE_USAGE", "geometry"], [
        [1, "PEV", square_wkt(LON, LAT)], [2, "RF", square_wkt(LON, LAT)], [3, "FB", square_wkt(LON, LAT)]])
    found = quebec.city_features(_files({"land_use": body}), "land_use", ["CODE_USAGE"], F, 200,
                                 geometry="geometry", keep=lambda r: r["CODE_USAGE"] in ("PEV", "FB"))
    assert [f["properties"]["CODE_USAGE"] for f in found] == ["PEV", "FB"]


def test_a_file_without_its_columns_is_refused():
    with pytest.raises(SourceError, match="roads file"):
        quebec.city_features(_files({"roads": b"<html>maintenance</html>"}), "roads", ["TYPE"], F, 200)


def test_trees_are_points_inside_the_circle_with_their_diameter():
    body = city_csv(["ID", "NOM_FRANCAIS", "DIAMETRE", "LATITUDE", "LONGITUDE"], [
        [7, "érable argenté", 55, LAT + 0.0005, LON], [8, "orme", 30, LAT + 0.1, LON], [9, "?", "", "", ""],
        [10, "tilleul", 20, LAT + 0.0016, LON + 0.0023]])   # in the box's corner, 250 m out: outside the circle
    found = quebec.trees(_files({"trees": body}), F, 200)
    assert len(found) == 1 and found[0]["properties"]["DIAMETRE"] == "55"
    assert found[0]["geometry"] == {"type": "Point", "coordinates": [LON, LAT + 0.0005]}


def test_the_boundary_is_the_union_of_the_boroughs():
    body = city_csv(["ID", "NOM", "GEOMETRIE"], [[1, "La Cité-Limoilou", square_wkt(LON, LAT, 0.01)],
                                                 [2, "Beauport", square_wkt(LON + 0.02, LAT, 0.01)]])
    city = quebec.boundary(_files({"boundary": body}))
    assert city.contains(shapely.Point(LON, LAT)) and city.contains(shapely.Point(LON + 0.02, LAT))


def _feature(i):
    return {"type": "Feature", "properties": {"IDENTIFIANT": i},
            "geometry": {"type": "Polygon", "coordinates": [[[LON, LAT], [LON + 1e-4, LAT], [LON, LAT + 1e-4], [LON, LAT]]]}}


def test_buildings_reads_every_page_once(monkeypatch):
    monkeypatch.setattr(quebec, "WFS_PAGE", 2)
    pages = {0: [1, 2], 2: [2, 3], 4: [4]}   # a repeat across pages, as a server that pages unsorted may send

    def answer(url, data):
        start = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["startIndex"][0])
        return json.dumps({"type": "FeatureCollection", "features": [_feature(i) for i in pages[start]]}).encode()

    net = FakeNet({quebec.PROVINCE: answer})
    found = quebec.buildings(net, F, 300)
    assert [f["properties"]["IDENTIFIANT"] for f in found] == [1, 2, 3, 4]
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(net.calls[0][0]).query)
    lat0, lon0, lat1, lon1 = (float(v) for v in query["bbox"][0].split(",")[:4])
    assert lat0 < LAT < lat1 and lon0 < LON < lon1          # latitude first, as WFS 2.0 takes EPSG:4326
    assert query["sortBy"] == ["IDENTIFIANT"] and query["outputFormat"] == ["application/json"]


def test_a_buildings_answer_that_isnt_geojson_says_so():
    with pytest.raises(SourceError, match="building outlines"):
        quebec.buildings(FakeNet({quebec.PROVINCE: b"<ows:ExceptionReport/>"}), F, 300)


def test_a_small_site_photo_is_one_request(tmp_path):
    net = FakeNet({quebec.PROVINCE: jpeg()})
    block = quebec.photo(net, F, 150, str(tmp_path))
    assert len(net.calls) == 1 and block["width_px"] == 1500 and block["source"] == "quebec"
    assert block["bounds_m"] == pytest.approx([-150, -150, 150, 150], abs=0.01) and block["year"] == 2025
    assert "layers=Imagerie_GQ" in net.calls[0][0] and "crs=EPSG%3A3857" in net.calls[0][0]
    assert (tmp_path / "photo.jpg").read_bytes() == jpeg()


def test_a_big_site_photo_is_joined_from_tiles(tmp_path, monkeypatch):
    from PIL import Image
    monkeypatch.setattr(quebec, "PHOTO_TILE_PX", 1000)
    net = FakeNet({quebec.PROVINCE: jpeg()})
    block = quebec.photo(net, F, 250, str(tmp_path))
    assert block["width_px"] == 2500 and len(net.calls) == 9
    with Image.open(tmp_path / "photo.jpg") as img:
        assert img.size == (2500, 2500)


def test_tiles_cover_the_box_exactly():
    box = (0.0, 0.0, 100.0, 100.0)
    pieces = quebec.tiles(box, 10, tile=4)
    assert [(w, h, left, top) for _, w, h, left, top in pieces][:4] == [(4, 4, 0, 0), (4, 4, 4, 0), (2, 4, 8, 0),
                                                                        (4, 4, 0, 4)]
    assert pieces[0][0] == pytest.approx((0.0, 60.0, 40.0, 100.0))       # the top-left tile is the north-west
    assert pieces[-1][0] == pytest.approx((80.0, 0.0, 100.0, 20.0))


def test_a_photo_answer_that_isnt_an_image_says_so(tmp_path):
    with pytest.raises(SourceError, match="aerial photo"):
        quebec.photo(FakeNet({quebec.PROVINCE: b"<ServiceExceptionReport/>"}), F, 150, str(tmp_path))


ADDRESSES = city_csv(["ID", "NO_CIVIQUE", "NOM_VOIE", "RECHERCHE", "LATITUDE", "LONGITUDE"], [
    [1, 1, "DES CARRIÈRES", "1  RUE DES CARRIÈRES", 46.8119, -71.2047],
    [2, 10, "DES CARRIÈRES", "10  RUE DES CARRIÈRES", 46.8121, -71.2049],
    [3, 1, "SAINT-JEAN", "1  RUE SAINT-JEAN", 46.8130, -71.2100],
    [4, 1, "DES CARRIÈRES", "1  RUE DES CARRIÈRES UNITE 4", 46.8119, -71.2047],   # a unit at the same point
    [5, 2325, "DE L'UNIVERSITÉ", "2325  RUE DE L'UNIVERSITÉ", 46.7793, -71.2699],
])


@pytest.mark.parametrize("text, quebec_", [
    ("1 rue des Carrières, Québec", True), ("1 rue des Carrieres QC", True), ("1 rue des Carrières G1R 4P5", True),
    ("320 Bay St, Toronto", False), ("100 Queen St W", False),
    # a street named for Quebec is not the locality
    ("100 Quebec Avenue, Toronto, ON", False), ("100 Quebec Ave", False), ("100 Quebec Ave Toronto", False),
    ("1 rue de Québec, Québec", True), ("1 rue de Québec G1R 2B5", True),
])
def test_an_address_naming_quebec_is_searched_in_quebec(text, quebec_):
    assert quebec.is_quebec(text) is quebec_


def test_the_city_address_search_matches_the_file_spelling():
    net = _files({"addresses": ADDRESSES})
    found = quebec.search_addresses(net, "1 rue des Carrières, Québec, QC G1R 4P5")
    assert found == [{"label": "1 Rue des Carrieres, Québec", "lat": 46.8119, "lon": -71.2047, "source": "quebec_city"}]
    assert quebec.search_addresses(net, "2325 rue de l'Université QC")[0]["label"] == "2325 Rue de l'Universite, Québec"
    assert [r["label"] for r in quebec.search_addresses(net, "rue saint-jean québec")] == []   # a number first
    assert len(quebec.search_addresses(net, "1 RUE")) == 2


def test_buildings_from_a_server_that_ignores_paging_stop_and_say_so(monkeypatch):
    monkeypatch.setattr(quebec, "WFS_PAGE", 2)
    same = json.dumps({"type": "FeatureCollection", "features": [_feature(1), _feature(2)]}).encode()
    with pytest.raises(SourceError, match="same page"):
        quebec.buildings(FakeNet({quebec.PROVINCE: lambda url, data: same}), F, 300)


def test_a_city_geojson_file_is_cut_to_the_site():
    body = json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"OBJECTID": 1}, "geometry": {"type": "LineString",
                                                                         "coordinates": [[LON, LAT], [LON + 1e-3, LAT]]}},
        {"type": "Feature", "properties": {"OBJECTID": 2}, "geometry": {"type": "LineString",
                                                                         "coordinates": [[LON + 1, LAT], [LON + 1.1, LAT]]}},
        {"type": "Feature", "properties": {"OBJECTID": 3}, "geometry": None}]}).encode()
    found = quebec.city_geojson(_files({"rail": body}), "rail", F, 300)
    assert [f["properties"]["OBJECTID"] for f in found] == [1]


def test_a_city_geojson_file_that_isnt_says_so():
    with pytest.raises(SourceError, match="rail"):
        quebec.city_geojson(_files({"rail": b"<html>maintenance</html>"}), "rail", F, 300)


def test_a_shape_too_small_to_reach_the_site_is_not_read():
    far, near = LON + 0.05, LON          # 0.05° is about 3.8 km east
    strip = f"POLYGON (({far} {LAT},{LON} {LAT},{LON} {LAT + 1e-4},{far} {LAT + 1e-4},{far} {LAT}))"
    body = city_csv(["NO_SEQUENCE", "CODE_USAGE", "PERIMETRE", "geometry"], [
        [1, "R", "80", square_wkt(near, LAT)],          # on the site
        [2, "R", "80", square_wkt(far, LAT)],           # small and far: left out without being read
        [3, "R", "7700", strip],                        # starts far but long enough to cross the site
        [4, "R", "", square_wkt(near, LAT + 0.0005)],   # no perimeter: read as before
        [5, "R", "80", "POLYGON ((not wkt"],            # never read, so never refused
    ])
    found = quebec.city_features(_files({"land_use": body}), "land_use", ["NO_SEQUENCE", "PERIMETRE"], F, 300,
                                 geometry="geometry", perimeter="PERIMETRE")
    assert sorted(f["properties"]["NO_SEQUENCE"] for f in found) == ["1", "3", "4"]
