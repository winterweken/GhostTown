"""Quebec's LiDAR: heights above ground around a site, from the province's canopy height model.

The Ministère des Ressources naturelles et des Forêts publishes lidar-derived models per 1:20 000 map
sheet under CC BY 4.0, among them the MHC (modèle de hauteur de canopée): the height of whatever stands
on the ground, at 1 m, on NAD83(CSRS) / MTM zone 7 (EPSG:2949). Its classification has no building
class, so buildings stand in it like trees: it is the province's surface minus terrain, the same thing
Ontario's two models give, with no datum question.

A sheet is one GeoTIFF of about 1.1 GB, deflate-compressed one row to a strip, served with byte ranges.
Only the rows a site needs are read, in blocks of BLOCK_ROWS so that two requests over the same ground
(the building heights, then the roofs) share what is cached. The models are no older than their sheet's
survey, which the file doesn't say, so no year is given.
"""
import math
import struct
import zlib

import numpy as np

from .. import survey
from ..net import SourceError
from ..terrain import bilinear

ROOT = "https://diffusion.mffp.gouv.qc.ca/Diffusion/DonneeGratuite/Foret/IMAGERIE/Produits_derives_LiDAR"
SOURCE = "quebec"
BOX = (44.9, 52.0, -79.8, -57.0)   # lat_min, lat_max, lon_min, lon_max: southern Quebec, where the sheets are
EPSG = 2949
HEADER_BYTES = 131072              # the first range read: the TIFF's directory and its small tags
BLOCK_ROWS = 128
TIMEOUT_S = 180
NONE_HERE = "Quebec has no LiDAR heights here."
GRID = survey.MTM7


class NoLidar(SourceError):
    """The site is outside the province's LiDAR sheets."""


def covers(lat, lon):
    lat_min, lat_max, lon_min, lon_max = BOX
    return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


def cell_for(radius_m):
    """The model's own 1 m at every radius."""
    return 1.0


# National Topographic System sheets. A 1:250 000 area is 1° × 2°, lettered A-P in a serpentine from the
# south-east corner of its 4° × 8° block; a 1:50 000 sheet is 15' × 30', numbered 1-16 the same way; a
# 1:20 000 sheet is a quarter of that, NO, NE, SO or SE (French for NW, NE, SW, SE).
def _serpentine(row, col_from_east):
    return row * 4 + (col_from_east if row % 2 == 0 else 3 - col_from_east)


def sheet(lat, lon):
    """The 1:20 000 sheet a point is on, as the province names it ('21L14SE'), for 40° ≤ lat < 68° in the
    western hemisphere."""
    west = -lon
    block_row, block_col = int((lat - 40.0) // 4), int((west - 48.0) // 8)
    series = block_col * 10 + block_row
    lat0, west0 = 40.0 + 4 * block_row, 48.0 + 8 * block_col
    r, c = int(lat - lat0), int((west - west0) // 2)
    letter = "ABCDEFGHIJKLMNOP"[_serpentine(r, c)]
    lat1, west1 = lat0 + r, west0 + 2 * c
    r50, c50 = int((lat - lat1) // 0.25), int((west - west1) // 0.5)
    number = _serpentine(r50, c50) + 1
    north = (lat - lat1 - 0.25 * r50) >= 0.125
    east = (west - west1 - 0.5 * c50) < 0.25
    return f"{series:03d}{letter}{number:02d}{'N' if north else 'S'}{'E' if east else 'O'}".lstrip("0")


def sheet_url(name):
    return f"{ROOT}/{name[:3]}/{name}/MHC_{name}.tif"


def sheets_for(frame, bounds_m):
    """The sheets under local bounds, sampled finer than a sheet so none is missed."""
    xmin, ymin, xmax, ymax = bounds_m
    names = []
    for x in np.linspace(xmin, xmax, 9):
        for y in np.linspace(ymin, ymax, 9):
            lon, lat = frame.to_lonlat(float(x), float(y))
            name = sheet(float(lat), float(lon))
            if name not in names:
                names.append(name)
    return names


def to_grid(lat, lon):
    """MTM zone 7 (easting, northing) for arrays of latitude and longitude: survey.project, vectorised."""
    a, f = GRID.ellipsoid
    n = f / (2 - f)
    big_a = a / (1 + n) * (1 + n**2 / 4 + n**4 / 64 + n**6 / 256)
    e = 2 * math.sqrt(n) / (1 + n)
    phi = np.radians(np.asarray(lat, dtype=float))
    lam = np.radians(np.asarray(lon, dtype=float) - GRID.lon0)
    t = np.sinh(np.arctanh(np.sin(phi)) - e * np.arctanh(e * np.sin(phi)))
    xi1, eta1 = np.arctan2(t, np.cos(lam)), np.arctanh(np.sin(lam) / np.sqrt(1 + t * t))
    xi, eta = xi1.copy(), eta1.copy()
    for j, alpha in enumerate(survey._alphas(n), start=1):
        xi += alpha * np.sin(2 * j * xi1) * np.cosh(2 * j * eta1)
        eta += alpha * np.cos(2 * j * xi1) * np.sinh(2 * j * eta1)
    return GRID.false_easting + GRID.k0 * big_a * eta, GRID.false_northing + GRID.k0 * big_a * xi


# The TIFF, read by parts.
_TYPES = {1: ("B", 1), 2: ("s", 1), 3: ("H", 2), 4: ("I", 4), 12: ("d", 8), 16: ("Q", 8)}


class Layout:
    """What a sheet's header says: size, georeference, strips."""

    def __init__(self, width, height, x0, y0, dx, dy, nodata, offsets, counts):
        self.width, self.height = width, height
        self.x0, self.y0, self.dx, self.dy = x0, y0, dx, dy
        self.nodata = nodata
        self.offsets, self.counts = offsets, counts


def _unreadable(why):
    return SourceError(f"Quebec's LiDAR heights came in a form Ghost Town can't read ({why}).")


def read_layout(header, more):
    """A Layout from the first bytes of the file; more(start, length) reads further bytes for tags that lie
    beyond them."""
    if header[:4] != b"II*\x00":
        raise _unreadable("not a little-endian TIFF")

    def take(start, nbytes):
        return header[start:start + nbytes] if start + nbytes <= len(header) else more(start, nbytes)

    at = struct.unpack_from("<I", header, 4)[0]
    count = struct.unpack("<H", take(at, 2))[0]
    directory = take(at + 2, 12 * count)
    tags = {}
    for i in range(count):
        tag, kind, n, raw = struct.unpack_from("<HHI4s", directory, 12 * i)
        if kind not in _TYPES:
            continue
        code, size = _TYPES[kind]
        nbytes = size * n
        if nbytes <= 4:
            data = raw[:nbytes]
        else:
            data = take(struct.unpack("<I", raw)[0], nbytes)
        tags[tag] = data.decode("latin-1").rstrip("\x00") if kind == 2 else struct.unpack(f"<{n}{code}", data)

    def one(tag):
        if tag not in tags:
            raise _unreadable(f"tag {tag} is missing")
        return tags[tag][0]

    if one(258) != 32 or tags.get(339, (1,))[0] != 3:
        raise _unreadable("not 32-bit floating point")
    if one(259) != 8 or tags.get(317, (1,))[0] != 1 or tags.get(284, (1,))[0] != 1:
        raise _unreadable("not deflate rows without a predictor")
    if tags.get(277, (1,))[0] != 1 or tags.get(278, (one(257),))[0] != 1:
        raise _unreadable("not one band, one row to a strip")
    keys = tags.get(34735, ())
    epsg = {keys[i]: keys[i + 3] for i in range(4, len(keys) - 3, 4)}.get(3072)
    if epsg != EPSG:
        raise _unreadable(f"its grid is EPSG:{epsg}, not EPSG:{EPSG}")
    scale, tie = tags[33550], tags[33922]
    nodata = float(tags[42113]) if 42113 in tags else None
    offsets, counts = tags[273], tags[279]
    if any(b <= a for a, b in zip(offsets, offsets[1:])):
        raise _unreadable("its rows aren't stored in order")
    return Layout(one(256), one(257), tie[3] - tie[0] * scale[0], tie[4] + tie[1] * scale[1], scale[0], scale[1],
                  nodata, offsets, counts)


def _check_header(body):
    if body[:4] != b"II*\x00":
        raise _unreadable("not a TIFF")


class Heights:
    """Heights above ground on the model's grid, sampled at local points like ontario_lidar.Heights."""

    def __init__(self, grid, x0, y0, cell, frame):
        self.grid, self.x0, self.y0, self.dx, self.dy = grid, x0, y0, cell, cell
        self.frame = frame

    def sample(self, xs, ys):
        lon, lat = self.frame.to_lonlat(np.asarray(xs, dtype=float), np.asarray(ys, dtype=float))
        e, n = to_grid(lat, lon)
        return bilinear(self.grid, self.x0, self.y0, self.dx, self.dy, e, n)


def _ranged(net, url, start, length):
    def whole(body):   # a part cut short is refused before the net keeps it for 30 days
        if len(body) != length:
            raise _unreadable(f"the server sent {len(body)} bytes of the {length} asked for")
    return net.get(url, source=SOURCE, headers={"Range": f"bytes={start}-{start + length - 1}"}, check=whole,
                   timeout=TIMEOUT_S)


def _layout(net, url):
    try:
        header = net.get(url, source=SOURCE, headers={"Range": f"bytes=0-{HEADER_BYTES - 1}"}, check=_check_header,
                         timeout=TIMEOUT_S)
    except SourceError as e:
        if e.status == 404:
            return None
        raise
    return read_layout(header, lambda start, length: _ranged(net, url, start, length))


def _rows(net, url, layout, r0, r1, c0, c1):
    """Rows r0..r1 and columns c0..c1 (inclusive) of the sheet, read a block of rows at a time."""
    out = np.full((r1 - r0 + 1, c1 - c0 + 1), np.nan, dtype=np.float32)
    for b0 in range(r0 - r0 % BLOCK_ROWS, r1 + 1, BLOCK_ROWS):
        b1 = min(b0 + BLOCK_ROWS, layout.height) - 1
        start = layout.offsets[b0]
        body = _ranged(net, url, start, layout.offsets[b1] + layout.counts[b1] - start)
        for r in range(max(b0, r0), min(b1, r1) + 1):
            at = layout.offsets[r] - start
            try:
                row = np.frombuffer(zlib.decompress(body[at:at + layout.counts[r]]), dtype="<f4")
            except zlib.error as e:
                raise _unreadable(f"a row didn't decompress: {e}") from None
            if len(row) != layout.width:
                raise _unreadable(f"a row held {len(row)} values, not {layout.width}")
            out[r - r0] = row[c0:c1 + 1]
    if layout.nodata is not None:
        out[out == layout.nodata] = np.nan
    return out


def fetch(net, frame, bounds_m, cell_m=1.0):
    """Heights over local bounds, joined from every sheet under them. Raises NoLidar where the province has
    no sheet or the sheets have nothing there, SourceError when the service fails."""
    xmin, ymin, xmax, ymax = bounds_m
    corners = [frame.to_lonlat(x, y) for x in (xmin, xmax) for y in (ymin, ymax)]
    es, ns = to_grid([c[1] for c in corners], [c[0] for c in corners])
    e0, e1 = math.floor(float(np.min(es))) - 2, math.ceil(float(np.max(es))) + 2
    n0, n1 = math.floor(float(np.min(ns))) - 2, math.ceil(float(np.max(ns))) + 2
    grid = np.full((n1 - n0, e1 - e0), np.nan, dtype=np.float32)   # 1 m cells, top-left corner at (e0, n1)
    found = False
    for name in sheets_for(frame, bounds_m):
        url = sheet_url(name)
        layout = _layout(net, url)
        if layout is None:
            continue
        if layout.dx != 1.0 or layout.dy != 1.0:
            raise _unreadable(f"its cells are {layout.dx} m, not 1 m")
        c0 = max(0, math.floor(e0 - layout.x0)); c1 = min(layout.width - 1, math.ceil(e1 - layout.x0) - 1)
        r0 = max(0, math.floor(layout.y0 - n1)); r1 = min(layout.height - 1, math.ceil(layout.y0 - n0) - 1)
        if c1 < c0 or r1 < r0:
            continue
        part = _rows(net, url, layout, r0, r1, c0, c1)
        gc0 = int(round(layout.x0 + c0 - e0)); gr0 = int(round(n1 - (layout.y0 - r0)))
        target = grid[gr0:gr0 + part.shape[0], gc0:gc0 + part.shape[1]]
        part = part[:target.shape[0], :target.shape[1]]
        np.copyto(target, part, where=np.isnan(target) & ~np.isnan(part))
        found = True
    if not found or np.isnan(grid).all():
        raise NoLidar(NONE_HERE)
    return Heights(grid.astype(float), float(e0), float(n1), 1.0, frame)
