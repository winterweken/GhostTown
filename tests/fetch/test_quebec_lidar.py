import numpy as np
import pytest

from ghosttown_fetch.frame import Frame
from ghosttown_fetch.net import SourceError
from ghosttown_fetch.sources import quebec_lidar as lidar
from quebec_samples import CHATEAU, RangeNet, make_sheet

F = Frame(*CHATEAU)


@pytest.mark.parametrize("lat, lon, name", [
    (46.8119, -71.2047, "21L14SE"),   # Château Frontenac
    (45.5017, -73.5673, "31H12SE"),   # Montréal
    (45.4042, -71.8929, "21E05NO"),   # Sherbrooke
    (46.3432, -72.5477, "31I07SE"),   # Trois-Rivières
    (48.4284, -71.0686, "22D06NE"),   # Chicoutimi, Saguenay
])
def test_names_the_provinces_1_20000_sheet(lat, lon, name):
    assert lidar.sheet(lat, lon) == name


def test_the_sheet_url_follows_the_provinces_folders():
    assert lidar.sheet_url("21L14SE") == lidar.ROOT + "/21L/21L14SE/MHC_21L14SE.tif"


def test_mtm7_matches_the_survey_projection():
    e, n = lidar.to_grid([46.8119], [-71.2047])
    assert e[0] == pytest.approx(251020.9915, abs=0.001) and n[0] == pytest.approx(5186058.6247, abs=0.001)


def _site_sheet(value=lambda e, n, x0: 10.0, size=120):
    """A sheet covering ±60 m of the Château, in MTM 7, with heights value(e, n, x0) at cell centres."""
    e_c, n_c = lidar.to_grid([CHATEAU[0]], [CHATEAU[1]])
    x0, y0 = int(e_c[0]) - size // 2, int(n_c[0]) + size // 2
    cols = x0 + 0.5 + np.arange(size)
    rows = y0 - 0.5 - np.arange(size)
    grid = np.array([[value(e, n, x0) for e in cols] for n in rows], dtype=float)
    return make_sheet(grid, float(x0), float(y0)), x0, y0


def test_reads_the_heights_at_local_points():
    body, x0, y0 = _site_sheet(lambda e, n, x0: (e - x0) * 0.1)
    net = RangeNet({"MHC_21L14SE.tif": body})
    h = lidar.fetch(net, F, (-30.0, -30.0, 30.0, 30.0))
    e, n = lidar.to_grid([CHATEAU[0]], [CHATEAU[1]])
    assert h.sample([0.0], [0.0])[0] == pytest.approx((e[0] - x0) * 0.1, abs=0.06)
    assert h.sample([10.0], [0.0])[0] - h.sample([0.0], [0.0])[0] == pytest.approx(1.0, abs=0.05)


def test_nodata_is_nan_and_off_the_sheet_is_nan():
    body, x0, y0 = _site_sheet(lambda e, n, x0: -9999.0 if e < x0 + 60 else 5.0)
    h = lidar.fetch(RangeNet({"MHC_21L14SE.tif": body}), F, (-30.0, -30.0, 30.0, 30.0))
    west, east = h.sample([-20.0, 20.0], [0.0, 0.0])
    assert np.isnan(west) and east == pytest.approx(5.0)
    assert np.isnan(h.sample([500.0], [0.0])[0])


def test_only_the_rows_needed_are_read_in_shared_blocks(monkeypatch):
    monkeypatch.setattr(lidar, "BLOCK_ROWS", 16)
    body, x0, y0 = _site_sheet()
    net = RangeNet({"MHC_21L14SE.tif": body})
    lidar.fetch(net, F, (-10.0, -10.0, 10.0, 10.0))
    first = set(net.calls)
    assert all(r is not None for _, r in net.calls)          # never the whole 1 GB file
    lidar.fetch(net, F, (-8.0, -8.0, 8.0, 8.0))
    assert set(net.calls) == first                             # the same blocks, so the cache answers


def test_tags_beyond_the_first_read_are_read_too(monkeypatch):
    monkeypatch.setattr(lidar, "HEADER_BYTES", 40)
    body, *_ = _site_sheet()
    h = lidar.fetch(RangeNet({"MHC_21L14SE.tif": body}), F, (-10.0, -10.0, 10.0, 10.0))
    assert h.sample([0.0], [0.0])[0] == pytest.approx(10.0)


def test_no_sheet_here_is_no_lidar():
    with pytest.raises(lidar.NoLidar, match="no LiDAR"):
        lidar.fetch(RangeNet({}), F, (-10.0, -10.0, 10.0, 10.0))


def test_a_sheet_with_nothing_under_the_site_is_no_lidar():
    body, *_ = _site_sheet(lambda e, n, x0: -9999.0)
    with pytest.raises(lidar.NoLidar):
        lidar.fetch(RangeNet({"MHC_21L14SE.tif": body}), F, (-10.0, -10.0, 10.0, 10.0))


@pytest.mark.parametrize("change, words", [
    ({"epsg": 32198}, "EPSG:32198"), ({"compression": 1}, "deflate"), ({"bits": 16}, "32-bit"),
])
def test_a_sheet_it_cant_read_says_so(change, words):
    body = make_sheet(np.zeros((4, 4)), 251000.0, 5186100.0, **change)
    with pytest.raises(SourceError, match=words):
        lidar.read_layout(body, lambda a, n: body[a:a + n])


def test_covers_southern_quebec_only():
    assert lidar.covers(46.81, -71.20) and lidar.covers(45.50, -73.57)
    assert not lidar.covers(43.65, -79.38) and not lidar.covers(58.0, -68.0)


def test_a_part_cut_short_is_refused_and_not_kept():
    body, *_ = _site_sheet()

    class ShortNet(RangeNet):
        def get(self, url, **kw):
            part = super().get(url, **{**kw, "check": None})
            if kw.get("headers", {}).get("Range", "").startswith("bytes=0-"):
                return part
            short = part[:-7]
            if kw.get("check"):
                kw["check"](short)   # the real net runs the check before it keeps an answer
            return short

    with pytest.raises(SourceError, match="bytes of the"):   # the length check, before the net would keep it
        lidar.fetch(ShortNet({"MHC_21L14SE.tif": body}), F, (-10.0, -10.0, 10.0, 10.0))


def test_a_row_shorter_than_the_sheet_says_so():
    body, *_ = _site_sheet()
    layout = lidar.read_layout(body, lambda a, n: body[a:a + n])
    layout.width += 5   # rows now decompress to fewer values than the sheet claims
    net = RangeNet({"MHC_21L14SE.tif": body})
    with pytest.raises(SourceError, match="row"):
        lidar._rows(net, lidar.sheet_url("21L14SE"), layout, 0, 3, 0, layout.width - 1)
