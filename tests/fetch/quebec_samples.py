"""Stand-ins for Quebec's servers: a canopy height sheet built in memory, served by byte ranges."""
import struct
import zlib

import numpy as np

from ghosttown_fetch.net import SourceError

CHATEAU = (46.8119, -71.2047)


def make_sheet(grid, x0, y0, *, nodata=-9999.0, epsg=2949, compression=8, bits=32):
    """A little-endian GeoTIFF like the province's MHC: float32 rows, one deflated row to a strip."""
    grid = np.asarray(grid, dtype="<f4")
    height, width = grid.shape
    strips = [zlib.compress(row.tobytes()) for row in grid]
    keys = (1, 1, 0, 3, 1024, 0, 1, 1, 1025, 0, 1, 1, 3072, 0, 1, epsg)
    nodata_text = f"{nodata:g}".encode() + b"\x00"
    entries = []   # (tag, type, count, payload bytes)

    def add(tag, kind, values, code):
        entries.append((tag, kind, len(values), struct.pack(f"<{len(values)}{code}", *values)))

    add(256, 3, [width], "H"); add(257, 3, [height], "H"); add(258, 3, [bits], "H"); add(259, 3, [compression], "H")
    add(262, 3, [1], "H"); add(273, 4, [0] * height, "I"); add(277, 3, [1], "H"); add(278, 3, [1], "H")
    add(279, 4, [len(s) for s in strips], "I"); add(284, 3, [1], "H"); add(317, 3, [1], "H"); add(339, 3, [3], "H")
    add(33550, 12, [1.0, 1.0, 0.0], "d"); add(33922, 12, [0.0, 0.0, 0.0, x0, y0, 0.0], "d")
    add(34735, 3, list(keys), "H")
    entries.append((42113, 2, len(nodata_text), nodata_text))
    ifd_at = 8
    data_at = ifd_at + 2 + 12 * len(entries) + 4
    blobs, places = b"", {}
    for tag, kind, count, payload in entries:
        if len(payload) > 4:
            places[tag] = data_at + len(blobs)
            blobs += payload + (b"\x00" if len(payload) % 2 else b"")
    strip_at = data_at + len(blobs)
    offsets, at = [], strip_at
    for s in strips:
        offsets.append(at)
        at += len(s)
    head = bytearray(b"II*\x00" + struct.pack("<I", ifd_at) + struct.pack("<H", len(entries)))
    body = bytearray(blobs)
    for tag, kind, count, payload in entries:
        if tag == 273:
            payload = struct.pack(f"<{height}I", *offsets)
            if len(payload) > 4:
                body[places[tag] - data_at:places[tag] - data_at + len(payload)] = payload
        if len(payload) > 4:
            head += struct.pack("<HHII", tag, kind, count, places[tag])
        else:
            head += struct.pack("<HHI", tag, kind, count) + payload.ljust(4, b"\x00")
    head += b"\x00\x00\x00\x00"
    return bytes(head) + bytes(body) + b"".join(strips)


class RangeNet:
    """Serves files by URL suffix, honouring Range headers; a URL with no file answers 404."""

    def __init__(self, files):
        self.files = files
        self.calls = []

    def get(self, url, *, source, data=None, check=None, timeout=120, keep=True, headers=None, key=None,
            max_age_days=None):
        rng = (headers or {}).get("Range")
        self.calls.append((url, rng))
        body = next((b for suffix, b in self.files.items() if url.endswith(suffix)), None)
        if body is None:
            raise SourceError("Quebec answered HTTP 404; try again in a minute.", status=404)
        if rng:
            a, b = (int(v) for v in rng.split("=")[1].split("-"))
            body = body[a:b + 1]
        if check is not None:
            check(body)
        return body


def jpeg(width=64, height=64, colour=(90, 120, 60)):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(out, "JPEG")
    return out.getvalue() + b"\x00" * 1100 if len(out.getvalue()) <= 1024 else out.getvalue()


def city_csv(header, rows):
    """A City file as the Données Québec download is: UTF-8 with a byte order mark, comma separated."""
    import csv
    import io
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows(rows)
    return ("﻿" + out.getvalue()).encode("utf-8")


def square_wkt(lon, lat, d=0.0002):
    return (f"POLYGON (({lon - d} {lat - d},{lon + d} {lat - d},{lon + d} {lat + d},{lon - d} {lat + d},"
            f"{lon - d} {lat - d}))")
