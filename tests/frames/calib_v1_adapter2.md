# CALIB v1 through adapter 2 (640x416 @ 70 Hz HDMI) and the VXIS capture

Captured 2026-12-07 from the DOS PC running `A:\CALIB` (layout version 1, `src/screend/calib_layout.py`).

- `calib_v1_adapter2_fresh.yuyv`: the bottom strip (y 993-1080) holds a fresh copy of DOS rows 0-1 and part of row 2.
- `calib_v1_adapter2_stale.yuyv`: the bottom strip holds only the top ~7 scanlines of row 0 (y 993-1008), then stale leftovers.

The two alternate frame by frame (70 Hz to 60 Hz conversion).

Geometry, identical after an HDMI replug, a VGA replug and a host reboot:

| Item | Value |
|---|---|
| Columns | 24.04 px each, col 0 starting at x=-4.16 (its first 4 px are cut); the picture ends at x≈1895, so **column 79 is not captured** |
| Rows | 36.17 px each (2.26 px per VGA scanline); row r starts at y = 36.17*r - 22.0 |
| Row 0 | Lines ~10-15 at y 0-13; lines 0-6 at y 993-1008 (every frame); lines 7-9 only in "fresh" frames |
| Row 24 | Ends at y 881 |
| Vertical blanking | y 882-992 (49 scanlines) |
| Wrap period | 1015.2 px: a line at y < 0 appears again at y + 1015.2 |
| Stale strip | Valid to y≈1007 (the top 6 scanlines of row 0); below that it can hold an old screen |

`screend.geometry.detect_calib` measures all of this from these frames (`tests/test_recognise.py`).
