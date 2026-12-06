"""Quebec City's open data, and the province's buildings and aerial photos, for a site in the Ville de Québec.

The City publishes its layers on Données Québec as whole-city files only (CSV with a WKT geometry column,
CC BY 4.0), so each file is downloaded once, kept for the cache's 30 days, and cut to the site here. The
province serves its building outlines (Référentiel québécois sur les bâtiments) from a WFS that answers a
box, and its aerial photos (2025, 20 cm in the city) from a WMS; both CC BY 4.0.
"""
import csv
import io
import json
import math
import os
import re
import unicodedata
import urllib.parse

import shapely
from shapely.geometry import box as make_box

from ..cache import atomic_write
from ..net import SourceError
from . import toronto_photo

CITY = "quebec_city"       # source key of the Ville de Québec's files
PROVINCE = "quebec"        # source key of the province's services
CITY_TIMEOUT_S = 600       # the land-use file is 109 MB
_DATA = "https://www.donneesquebec.ca/recherche/dataset"
FILES = {
    "boundary": f"{_DATA}/5ddf584d-b73d-4cd7-b203-28c3b5364d66/resource/99b654d9-089e-4503-8508-fc184368f8af/download/vdq-arrondissement.csv",
    "roads": f"{_DATA}/e4915d10-9c33-47a8-8e06-cf39306ef583/resource/00bac318-9f36-4d29-9ad6-a0dcb5219235/download/vdq-voiepublique.csv",
    "water": f"{_DATA}/5d725484-a008-4c53-a0be-33798b69518d/resource/f3d372d2-6f7f-48af-bc5e-259b141d3143/download/vdq-hydrocourseauxsurface.csv",
    "land_use": f"{_DATA}/9f72df06-1b29-4647-831a-d10faa45a6aa/resource/20d0f1af-6f32-43aa-858c-6c5ba2800140/download/vdq-utilisationdusol.csv",
    "addresses": f"{_DATA}/2567eac8-a3ce-423a-a43d-6b8e74708c1d/resource/cef2c0b7-8eac-4466-9a0b-6987501edace/download/vdq-adresse.csv",
    "trees": f"{_DATA}/34103a43-3712-4a29-92e1-039e9188e915/resource/13a51853-a5b5-4add-8791-02ccba5c1be7/download/vdq-arbrerepertorie.csv",
    "walkways": f"{_DATA}/decb9568-24e5-487d-94ab-0e9b9f5e2196/resource/b4d3f516-2ed3-464a-a795-60564c59ed56/download/vdq-infrastructurepietonne.csv",
    # the rail file's CSV has no geometry column, so it is read as GeoJSON
    "rail": f"{_DATA}/f60a3d1c-b797-4a67-861a-c06234551566/resource/e21709ff-7799-45bc-b6be-0f752fea0fe4/download/vdq-cheminfer.geojson",
}
WFS = "https://servicesvecto3.mern.gouv.qc.ca/geoserver/ReferentielBatiment_Pub/wfs"
BUILDING_LAYER = "ReferentielBatiment_Pub:Empreintes_batiments"
WFS_PAGE = 2000
WMS = "https://servicesmatriciels.mern.gouv.qc.ca/erdas-iws/ogc/wms/Imagerie_Continue"
WMS_LAYER = "Imagerie_GQ"
PHOTO_NATIVE_M = 0.2
PHOTO_YEAR = 2025
PHOTO_TILE_PX = 2048
DEG_MARGIN = 0.0005        # about 40 m of slack on the box a file is cut to


def _unreadable(what):
    return SourceError(f"The Ville de Québec's {what} file came in a form Ghost Town can't read.")


def lonlat_box(frame, reach_m):
    """(lon_min, lat_min, lon_max, lat_max) around the site, a little wider than reach_m."""
    lon0, lat0 = frame.to_lonlat(-reach_m, -reach_m)
    lon1, lat1 = frame.to_lonlat(reach_m, reach_m)
    return lon0 - DEG_MARGIN, lat0 - DEG_MARGIN, lon1 + DEG_MARGIN, lat1 + DEG_MARGIN


def _check_csv(what, columns):
    def check(body):
        first = body[:4096].decode("utf-8-sig", "replace").splitlines()[:1]
        if not first or not all(c in first[0] for c in columns):
            raise _unreadable(what)
    return check


def city_rows(net, what, columns, keep=None):
    """The rows of one of the City's files as dicts, those keep(row) wants (all when None)."""
    body = net.get(FILES[what], source=CITY, check=_check_csv(what, columns), timeout=CITY_TIMEOUT_S)
    csv.field_size_limit(1 << 30)
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig", "replace")))
    return [row for row in reader if keep is None or keep(row)]


_FIRST_POINT = re.compile(r"\(\s*(-?\d+(?:\.\d*)?)\s+(-?\d+(?:\.\d*)?)")


def _may_reach(row, geometry, perimeter, frame, box):
    """False only when a shape cannot touch the box: its first point is further from it than half its perimeter
    (in metres), the most any part of a closed shape can stray from that point. Reading the WKT of each of the
    land-use file's 160,000 shapes takes about 20 s; this test takes a fraction of a second."""
    try:
        half = float(row[perimeter]) / 2.0
        found = _FIRST_POINT.search(row[geometry] or "")
        lon, lat = float(found.group(1)), float(found.group(2))
    except (KeyError, TypeError, ValueError, AttributeError):
        return True
    lon0, lat0, lon1, lat1 = box
    dx = max(0.0, lon0 - lon, lon - lon1) * frame.kx
    dy = max(0.0, lat0 - lat, lat - lat1) * frame.ky
    return dx * dx + dy * dy <= (half + 1.0) ** 2


def city_features(net, what, columns, frame, reach_m, *, geometry="GEOMETRIE", keep=None, perimeter=None):
    """GeoJSON-like features from one of the City's files, cut to the site's box: every row whose shape
    touches it, the other columns as properties. With `perimeter`, the column holding each shape's perimeter
    in metres, shapes too far away to reach the box are dropped before their geometry is read."""
    box = lonlat_box(frame, reach_m)
    rows = city_rows(net, what, columns + [geometry], keep)   # a file without the perimeter is read whole
    if perimeter:
        rows = [row for row in rows if _may_reach(row, geometry, perimeter, frame, box)]
    if not rows:
        return []
    shapes = shapely.from_wkt([row.get(geometry) or "GEOMETRYCOLLECTION EMPTY" for row in rows], on_invalid="ignore")
    site = make_box(*box)
    near = shapely.intersects(shapes, site)
    found = []
    for row, shape, inside in zip(rows, shapes, near):
        if inside and shape is not None and not shape.is_empty:
            props = {k: v for k, v in row.items() if k != geometry}
            found.append({"type": "Feature", "properties": props, "geometry": shapely.geometry.mapping(shape)})
    return found


def _check_geojson(what):
    def check(body):
        if b'"FeatureCollection"' not in body[:4096]:
            raise _unreadable(what)
    return check


def city_geojson(net, what, frame, reach_m):
    """Features from one of the City's GeoJSON files, cut to the site's box like city_features."""
    body = net.get(FILES[what], source=CITY, check=_check_geojson(what), timeout=CITY_TIMEOUT_S)
    try:
        features = json.loads(body)["features"]
    except (ValueError, KeyError, TypeError):
        raise _unreadable(what) from None
    site = make_box(*lonlat_box(frame, reach_m))
    found = []
    for feature in features:
        try:
            shape = shapely.geometry.shape(feature["geometry"])
        except (KeyError, TypeError, AttributeError, ValueError, shapely.errors.GEOSException):
            continue
        if not shape.is_empty and shape.intersects(site):
            found.append({"type": "Feature", "properties": feature.get("properties") or {},
                          "geometry": shapely.geometry.mapping(shape)})
    return found


def boundary(net):
    """The City as one shape, from its six boroughs."""
    rows = city_rows(net, "boundary", ["NOM", "GEOMETRIE"])
    shapes = [s for s in shapely.from_wkt([r["GEOMETRIE"] for r in rows], on_invalid="ignore")
              if s is not None and not s.is_empty]
    if not shapes:
        raise SourceError("The Ville de Québec boundary came back empty; try again in a minute.")
    return shapely.union_all([shapely.make_valid(s) for s in shapes])


def trees(net, frame, radius_m):
    """The City's inventoried trees inside the site circle as point features, trunk diameter (cm) in DIAMETRE."""
    lon0, lat0, lon1, lat1 = lonlat_box(frame, radius_m)

    def near(row):
        try:
            lat, lon = float(row["LATITUDE"]), float(row["LONGITUDE"])
        except (TypeError, ValueError):
            return False
        if not (lat0 <= lat <= lat1 and lon0 <= lon <= lon1):
            return False
        x, y = frame.to_local(lon, lat)
        return math.hypot(x, y) <= radius_m

    found = []
    for row in city_rows(net, "trees", ["ID", "DIAMETRE", "LATITUDE", "LONGITUDE"], near):
        props = {"ID": row["ID"], "DIAMETRE": row.get("DIAMETRE"), "NOM_FRANCAIS": row.get("NOM_FRANCAIS")}
        found.append({"type": "Feature", "properties": props,
                      "geometry": {"type": "Point", "coordinates": [float(row["LONGITUDE"]), float(row["LATITUDE"])]}})
    return found


# The province's building outlines.
def wfs_url(box, start):
    lon0, lat0, lon1, lat1 = box
    return WFS + "?" + urllib.parse.urlencode({
        "service": "WFS", "version": "2.0.0", "request": "GetFeature", "typeNames": BUILDING_LAYER,
        "outputFormat": "application/json", "srsName": "EPSG:4326", "sortBy": "IDENTIFIANT",
        "count": WFS_PAGE, "startIndex": start,
        # WFS 2.0 takes EPSG:4326 boxes latitude first.
        "bbox": f"{lat0:.6f},{lon0:.6f},{lat1:.6f},{lon1:.6f},urn:ogc:def:crs:EPSG::4326"})


def _check_wfs(body):
    try:
        doc = json.loads(body)
    except ValueError:
        raise SourceError("The province's building outlines service didn't send GeoJSON "
                          "(it may be down for maintenance); try again in a minute.") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("features"), list):
        raise SourceError("The province's building outlines service sent an answer Ghost Town can't read.")


def buildings(net, frame, reach_m):
    """The province's building outlines around the site, every page of them."""
    box = lonlat_box(frame, reach_m)
    found, seen, start = [], set(), 0
    while True:
        doc = json.loads(net.get(wfs_url(box, start), source=PROVINCE, check=_check_wfs))
        page = doc["features"]
        before = len(found)
        for feature in page:
            key = (feature.get("properties") or {}).get("IDENTIFIANT")
            if key is None or key not in seen:
                seen.add(key)
                found.append(feature)
        if len(page) < WFS_PAGE:
            return found
        if len(found) == before:   # a server that ignores startIndex would send this page for ever
            raise SourceError("The province's building service sent the same page of outlines twice; "
                              "try again in a minute.")
        start += WFS_PAGE


# The province's aerial photos.
def photo_url(box, width, height=None):
    return WMS + "?" + urllib.parse.urlencode({
        "service": "WMS", "version": "1.3.0", "request": "GetMap", "layers": WMS_LAYER, "styles": "",
        "crs": "EPSG:3857", "bbox": ",".join(f"{v:.3f}" for v in box), "width": width, "height": height or width,
        "format": "image/jpeg"})


def _check_photo(body):
    if len(body) <= 1024 or body[:2] != b"\xff\xd8" or body.rstrip(b"\x00")[-2:] != b"\xff\xd9":
        raise SourceError("The province's aerial photo service didn't send a whole JPEG image.")


def tiles(box, size, tile=None):
    """The (box, width, height, left, top) pieces a size × size image of `box` is fetched in, none wider or taller
    than `tile` pixels: the service refuses images much over 2,500 pixels."""
    tile = tile or PHOTO_TILE_PX
    x0, y0, x1, y1 = box
    per = (x1 - x0) / size, (y1 - y0) / size
    out = []
    for top in range(0, size, tile):
        for left in range(0, size, tile):
            w, h = min(tile, size - left), min(tile, size - top)
            piece = (x0 + left * per[0], y1 - (top + h) * per[1], x0 + (left + w) * per[0], y1 - top * per[1])
            out.append((piece, w, h, left, top))
    return out


def photo(net, frame, radius_m, out_dir):
    """The site's photo, written to <out_dir>/photo.jpg; returns the context's `photo` block."""
    box, bounds = toronto_photo.area(frame, radius_m)
    size = min(toronto_photo.MAX_PX, math.ceil(2 * radius_m / PHOTO_NATIVE_M))
    pieces = tiles(box, size)
    if len(pieces) == 1:
        body = net.get(photo_url(box, size), source=PROVINCE, check=_check_photo)
    else:
        from PIL import Image
        whole = Image.new("RGB", (size, size))
        for piece, w, h, left, top in pieces:
            part = net.get(photo_url(piece, w, h), source=PROVINCE, check=_check_photo)
            with Image.open(io.BytesIO(part)) as img:
                whole.paste(img.convert("RGB").resize((w, h)), (left, top))
        out = io.BytesIO()
        whole.save(out, "JPEG", quality=90)
        body = out.getvalue()
    atomic_write(os.path.join(out_dir, toronto_photo.FILE), body)
    return {"file": toronto_photo.FILE, "year": PHOTO_YEAR, "width_px": size, "height_px": size,
            "bounds_m": bounds, "source": PROVINCE}


# Address search on the City's address file, whose RECHERCHE column reads "40  BOULEVARD HENRI-BOURASSA".
_QUEBEC = re.compile(r"\b(QUEBEC|QC|QUE)\b|\bG[0-9][A-Z]")
LOCALITY = {"QUEBEC", "QC", "QUE", "CANADA", "VILLE", "DE", "CITY"}
_POSTCODE = re.compile(r"[A-Z]\d[A-Z]|\d[A-Z]\d|[A-Z]\d[A-Z]\d[A-Z]\d")


def _plain(text):
    """Upper case, accents off, punctuation but hyphens and apostrophes to spaces, spaces collapsed."""
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").upper()
    return " ".join(re.sub(r"[^A-Z0-9 '\-]", " ", s).split())


def _locality(text):
    """The part of an address after the street: what follows the first comma, else the locality words and
    postcode at its end ('1 rue des Carrieres QC G1R 4P5' gives 'QC G1R 4P5')."""
    head, comma, tail = (text or "").partition(",")
    if comma:
        return _plain(tail)
    tokens, end = _plain(head).split(), []
    while len(tokens) > 2 and (tokens[-1] in LOCALITY or _POSTCODE.fullmatch(tokens[-1])):
        end.insert(0, tokens.pop())
    return " ".join(end)


def is_quebec(text):
    """True when an address's locality names Quebec (Québec, QC) or it has a Quebec City postcode (G...). A
    street named for Quebec does not count: '100 Quebec Avenue, Toronto' is a Toronto address."""
    return bool(_QUEBEC.search(_locality(text)))


def normalise(text):
    """The street address part of what was typed, in the file's spelling: '1 rue des Carrières, Québec, QC
    G1R 4P5' becomes '1 RUE DES CARRIERES'."""
    tokens = _plain((text or "").split(",")[0]).split()
    while len(tokens) > 2 and (tokens[-1] in LOCALITY or _POSTCODE.fullmatch(tokens[-1])):
        tokens.pop()
    return " ".join(tokens)


def search_addresses(net, text, limit=5):
    """Up to `limit` City addresses starting with what was typed, as the Toronto search gives them."""
    norm = normalise(text)
    if not norm:
        return []
    found = []
    for row in city_rows(net, "addresses", ["RECHERCHE", "LATITUDE", "LONGITUDE"]):
        label = _plain(row["RECHERCHE"])
        if label.startswith(norm) and (len(label) == len(norm) or label[len(norm)] == " " or not norm[-1].isdigit()):
            try:
                found.append({"label": f"{_label(label)}, Québec", "lat": float(row["LATITUDE"]),
                              "lon": float(row["LONGITUDE"]), "source": CITY})
            except (TypeError, ValueError):
                continue
    found.sort(key=lambda r: (len(r["label"]), r["label"]))
    seen, unique = set(), []
    for r in found:   # a building's units share its point: keep the address itself
        if (r["lat"], r["lon"]) not in seen:
            seen.add((r["lat"], r["lon"]))
            unique.append(r)
    return unique[:limit]


_PARTICLES = {"De", "Des", "Du", "La", "Le", "Les", "L'", "D'", "Et", "Au", "Aux"}


def _label(text):
    """'2325 RUE DE L'UNIVERSITE' as '2325 Rue de l'Universite'."""
    words = []
    for i, word in enumerate(text.title().split()):
        for p in ("L'", "D'"):
            if word.startswith(p) and len(word) > 2:
                word = p.lower() + word[2:]
        words.append(word.lower() if i > 1 and word in _PARTICLES else word)
    return " ".join(words)
