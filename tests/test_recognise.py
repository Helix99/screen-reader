"""The recogniser on real captures through adapter 2 (tests/frames/*adapter2*): geometry, learning from CALIB,
and reading a DOS screen it never saw while learning."""

from pathlib import Path

import numpy as np
import pytest

from screend import calib_layout as L
from screend import profiles
from screend.cp437 import FROM_UNICODE, TO_UNICODE, from_text, to_text
from screend.geometry import Geometry, GeometryError, detect_calib
from screend.recognise import Profile, Reader, learn

FRAMES = Path(__file__).parent / "frames"


def frame(name: str) -> np.ndarray:
    return np.fromfile(FRAMES / f"{name}.yuyv", np.uint8).reshape(1080, 3840)


@pytest.fixture(scope="module")
def calib():
    return [frame("calib_v1_adapter2_fresh"), frame("calib_v1_adapter2_stale")]


@pytest.fixture(scope="module")
def prof(calib):
    return learn(calib, name="test")


@pytest.fixture(scope="module")
def menu():
    want = (FRAMES / "dosmenu_adapter2.txt").read_text().split("\n")[:25]
    return frame("dosmenu_adapter2_cursor_off"), frame("dosmenu_adapter2_cursor_on"), want


# ---- geometry ---------------------------------------------------------------------------------------------------

def test_geometry_from_calib(calib):
    g = detect_calib([f[:, 0::2] for f in calib])
    assert g.col_w == pytest.approx(24.04, abs=0.02) and g.col_x0 == pytest.approx(-4.16, abs=0.3)
    assert g.row_h == pytest.approx(36.17, abs=0.02) and g.row_y0 == pytest.approx(-22.0, abs=0.3)
    assert g.wrap is not None
    assert g.wrap.period == pytest.approx(1015.2, abs=0.5) and g.wrap.strip_top == pytest.approx(993.2, abs=0.5)
    assert g.wrap.stale_end == pytest.approx(1006.9, abs=1.0)      # seen in the stale frame
    assert g.active_bottom == pytest.approx(882.8, abs=0.5)
    assert np.flatnonzero(~g.visible_cols()).tolist() == [79]       # the adapter crops the last column
    assert g.is_fresh(calib[0][:, 0::2]) and not g.is_fresh(calib[1][:, 0::2])


def test_geometry_without_a_stale_frame_trusts_little_of_the_strip(calib):
    g = detect_calib([calib[0][:, 0::2]])
    assert g.wrap.stale_end < g.wrap.strip_top + 0.35 * g.row_h


def test_geometry_refuses_a_screen_that_is_not_calib(menu):
    with pytest.raises(GeometryError):
        detect_calib([menu[0][:, 0::2]])


def test_geometry_round_trip_and_plain():
    g = Geometry.plain()
    assert Geometry.from_dict(g.to_dict()) == g
    assert g.col_w == 24 and g.row_h == pytest.approx(43.2) and g.visible_cols().all()


def test_region_pixels_put_row_0_back_together(prof):
    g = prof.geometry
    ys, xs, y_ok, x_ok = g.region_pixels([0, 0, 1, 3])
    assert len(ys) == pytest.approx(2 * g.row_h, abs=2) and len(xs) == pytest.approx(4 * g.col_w, abs=2)
    first = ys[: int(-g.row_y0)]
    assert (first >= g.wrap.strip_top - 1).all()      # row 0's top comes from the strip
    assert not y_ok.all() and y_ok[1:10].all()        # lines past the always-valid strip are marked missing
    assert not x_ok[0] and x_ok[10:].all()            # column 0 loses its first few pixels


# ---- learning and reading CALIB ---------------------------------------------------------------------------------

def test_profile_learns_every_glyph(prof):
    assert prof.meta["unseen"] == []
    assert np.flatnonzero(prof.kind == 1).tolist() == [0x00, 0x20, 0xFF]  # blank glyphs
    assert np.flatnonzero(prof.kind == 2).tolist() == [0xDB]             # full block


def test_calib_reads_back_exactly(prof, calib):
    check = profiles.check_calib(prof, calib)
    assert check["wrong"] == 0, check["first_wrong"]
    assert check["cells"] == 2 * 25 * 79


def test_glyphs_learned_from_the_grid_alone_read_everything_else(calib):
    """Shapes from the 256-character grid only (light grey on black): the title on the split row 0, the hex labels,
    the inverse, bright and white-on-blue sample rows, and the coloured text all still read right."""
    grid = {L.grid_cell(c) for c in range(256)}
    p = learn(calib, use=lambda r, c: (r, c) in grid)
    check = profiles.check_calib(p, calib)
    assert check["wrong"] == 0, check["first_wrong"]


def test_profile_save_and_load(prof, calib, tmp_path):
    prof.save(tmp_path / "p.npz")
    q = Profile.load(tmp_path / "p.npz")
    assert q.geometry == prof.geometry and np.array_equal(q.canonical, prof.canonical)
    a, b = Reader(prof).read(calib[1]), Reader(q).read(calib[1])
    assert np.array_equal(a.codes, b.codes) and np.array_equal(a.fg, b.fg)


def test_calibrate_refuses_a_screen_that_is_not_calib(menu):
    with pytest.raises(ValueError):
        profiles.calibrate([menu[0], menu[1]], "x")


# ---- reading a DOS screen ---------------------------------------------------------------------------------------

def test_dos_menu_reads_exactly(prof, menu):
    off, on, want = menu
    for f in (off, on):
        sc = Reader(prof).read(f)
        assert sc.lines() == [w.rstrip() for w in want]
        assert not sc.uncertain.any(), np.argwhere(sc.uncertain).tolist()


def test_dos_menu_colours(prof, menu):
    sc = Reader(prof).read(menu[0])
    # the highlighted choice: bright white on light grey; the rest light grey on black
    assert set(sc.fg[4, 5:51][sc.codes[4, 5:51] != 0x20].tolist()) == {15}
    assert set(sc.bg[4, 5:52].tolist()) == {7}
    assert set(sc.fg[5, 5:51][sc.codes[5, 5:51] != 0x20].tolist()) == {7}
    assert set(sc.bg[5, 5:51].tolist()) == {0}


def test_cursor_found_and_glyph_under_it_read(prof, menu):
    off, on, _ = menu
    r = Reader(prof)
    s_on = r.read(on)
    assert s_on.cursor == (11, 15)
    assert s_on.codes[11, 15] == 0x20 and s_on.fg[11, 15] == -1   # a blank under the cursor, not "_"
    assert r.read(off).cursor is None


def test_no_cursor_on_calib(prof, calib):
    r = Reader(prof)
    assert [r.read(f).cursor for f in calib] == [None, None]


def test_profile_from_fresh_frames_only_still_reads_row_0_of_stale_frames(calib, menu):
    """The menu frames are stale: only the top of the strip is valid. Row 0 is blank there."""
    p = learn([calib[0]])
    sc = Reader(p).read(menu[0])
    assert not sc.fresh
    assert sc.lines()[0] == "" and sc.lines()[1] == " MS-DOS 6.22 Startup Menu"


def test_cached_reads_match_fresh_reads(prof, calib, menu):
    """The reader only re-reads cells whose pixels changed: going between screens must give the same answers."""
    cached = Reader(prof)
    for f in (calib[0], menu[1], calib[1], menu[0], calib[0], menu[1]):
        a, b = cached.read(f), Reader(prof).read(f)
        assert np.array_equal(a.codes, b.codes) and np.array_equal(a.fg, b.fg) and np.array_equal(a.bg, b.bg)
        assert a.cursor == b.cursor


# ---- CP437 ------------------------------------------------------------------------------------------------------

def test_cp437_table():
    assert TO_UNICODE[0x01] == "☺" and TO_UNICODE[0x7F] == "⌂" and TO_UNICODE[0xCD] == "═"
    assert TO_UNICODE[0xDB] == "█" and TO_UNICODE[0x00] == " " and TO_UNICODE[0x20] == " "
    assert FROM_UNICODE[" "] == 0x20
    text = to_text(range(1, 256))
    assert from_text(text) == bytes(range(1, 256))
