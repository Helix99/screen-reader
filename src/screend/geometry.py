"""Where each text cell lies in the captured frame, and sampling every cell onto one fixed grid.

Coordinates are continuous: pixel i covers [i, i+1) and its value belongs to i + 0.5. Column c covers
[col_x0 + c*col_w, col_x0 + (c+1)*col_w) and row r covers [row_y0 + r*row_h, row_y0 + (r+1)*row_h), before any wrap.

Every cell is resampled (linear interpolation) to SAMPLES_Y x SAMPLES_X points, two per VGA scanline, so that cells
from rows at different sub-pixel phases, and from different adapters, compare directly.

Adapter 2 (640x416 at 70 Hz, see tests/frames/calib_v1_adapter2.md) wraps the picture vertically: row 0 starts above
the frame (row_y0 < 0), and its first scanlines appear again in a strip below the vertical blanking, at
y + wrap.period. The top of that strip ("always" part, up to wrap.stale_end) is valid in every frame. Below it the
strip holds a complete fresh copy of rows 0-1 only in some frames; is_fresh() tells which.

The adapter also crops the picture horizontally: column 79 is not in the frame at all, and column 0 loses ~4 px.
Samples outside the active picture are marked invalid, and a column without enough valid samples is not visible.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

SCANLINES = 16        # VGA 80x25 text: 9x16 cells
SAMPLES_Y = 32        # two samples per scanline
SAMPLES_X = 24
MIN_VISIBLE = 0.75    # a column with less of its width inside the picture is not read
FRESH_MAX_DIFF = 12.0  # mean |difference| of luma between the strip's copy of row 1 and row 1 itself
STALE_GUESS = 0.3      # share of a row trusted in the strip when calibration saw no stale frame


@dataclass
class Wrap:
    period: float       # a source line above the frame (y < 0) appears again at y + period
    strip_top: float    # frame y where the strip starts (row 0, scanline 0)
    stale_end: float    # frame y up to which the strip is valid in every frame


@dataclass
class Geometry:
    width: int
    height: int
    cols: int
    rows: int
    col_x0: float
    col_w: float
    row_y0: float
    row_h: float
    active_left: float    # the picture's horizontal extent in the frame
    active_right: float
    active_bottom: float  # the main picture ends here (the vertical blanking, or the strip, follows)
    wrap: Wrap | None = None

    # ---- construction --------------------------------------------------------------------------------------------

    @classmethod
    def plain(cls, width: int = 1920, height: int = 1080, cols: int = 80, rows: int = 25) -> Geometry:
        """A grid filling the whole frame: the first adapter (24 x 43.2 px cells at 1080p)."""
        return cls(width, height, cols, rows, 0.0, width / cols, 0.0, height / rows, 0.0, float(width),
                   float(height))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Geometry:
        d = dict(d)
        w = d.pop("wrap", None)
        return cls(**d, wrap=Wrap(**w) if w else None)

    # ---- sample positions ----------------------------------------------------------------------------------------

    def xs(self) -> np.ndarray:
        """(cols, SAMPLES_X) frame x of every sample."""
        j = (np.arange(SAMPLES_X) + 0.5) / SAMPLES_X
        return self.col_x0 + (np.arange(self.cols)[:, None] + j[None, :]) * self.col_w

    def ys_unwrapped(self) -> np.ndarray:
        """(rows, SAMPLES_Y) y of every sample before wrapping (negative above the frame)."""
        k = (np.arange(SAMPLES_Y) + 0.5) / SAMPLES_Y
        return self.row_y0 + (np.arange(self.rows)[:, None] + k[None, :]) * self.row_h

    def ys(self, fresh: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """(rows, SAMPLES_Y) frame y of every sample, and whether it holds picture in this frame."""
        y = self.ys_unwrapped()
        valid = (y >= 0.5) & (y <= self.active_bottom - 0.5)
        if self.wrap is not None:
            above = y < 0.5
            yw = y + self.wrap.period
            end = self.height - 0.5 if fresh else self.wrap.stale_end
            ok = above & (yw >= self.wrap.strip_top + 0.5) & (yw <= end)
            y = np.where(above, yw, y)
            valid = np.where(above, ok, valid)
        return y, valid

    def col_valid(self) -> np.ndarray:
        """(cols, SAMPLES_X) whether each sample lies inside the picture."""
        x = self.xs()
        return (x >= self.active_left + 0.5) & (x <= self.active_right - 0.5)

    def visible_cols(self) -> np.ndarray:
        """(cols,) whether each column is read at all."""
        return self.col_valid().mean(axis=1) >= MIN_VISIBLE

    # ---- sampling -----------------------------------------------------------------------------------------------

    def sample(self, planes: np.ndarray, fresh: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """planes (n, height, width) -> cells (rows, cols, n, SAMPLES_Y, SAMPLES_X) float32, and the valid mask
        (rows, cols, SAMPLES_Y, SAMPLES_X)."""
        n, h, w = planes.shape
        y, yv = self.ys(fresh)
        iy, wy = _interp(y.ravel(), h)
        ix, wx = _interp(self.xs().ravel(), w)
        p = planes.astype(np.float32, copy=False)
        rows = p[:, iy] * (1 - wy)[None, :, None] + p[:, iy + 1] * wy[None, :, None]        # (n, R*SY, W)
        cells = rows[:, :, ix] * (1 - wx) + rows[:, :, ix + 1] * wx                          # (n, R*SY, C*SX)
        cells = cells.reshape(n, self.rows, SAMPLES_Y, self.cols, SAMPLES_X).transpose(1, 3, 0, 2, 4)
        valid = yv[:, None, :, None] & self.col_valid()[None, :, None, :]
        return np.ascontiguousarray(cells), valid

    def is_fresh(self, luma: np.ndarray) -> bool:
        """Whether this frame's strip holds a fresh copy of row 0: its copy of row 1 matches row 1 itself."""
        if self.wrap is None:
            return True
        y0 = self.row_y0 + self.row_h + 2
        y1 = self.row_y0 + 2 * self.row_h - 2
        if y1 + self.wrap.period > self.height or y0 < 0:
            return False
        a, b = int(round(y0)), int(round(y1))
        p = int(round(self.wrap.period))
        x0, x1 = int(self.active_left) + 1, int(self.active_right) - 1
        main = luma[a:b, x0:x1].astype(np.float32)
        strip = luma[a + p:b + p, x0:x1].astype(np.float32)
        return float(np.abs(main - strip).mean()) < FRESH_MAX_DIFF

    def region_pixels(self, region, fresh: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Frame pixel rows and columns that make up a region [top, left, bottom, right] (inclusive cells), in
        screen order with row 0 put back together, and whether each holds picture: (ys, xs, y_ok, x_ok)."""
        top, left, bottom, right = (int(v) for v in region)
        if not (0 <= top <= bottom < self.rows and 0 <= left <= right < self.cols):
            raise ValueError(f"region {list(region)} is outside the {self.cols}x{self.rows} grid")
        y0, x0, _, _ = self.cell_rect(top, left)
        _, _, y1, x1 = self.cell_rect(bottom, right)
        ys = np.arange(int(np.floor(y0)), int(np.ceil(y1)))
        xs = np.arange(int(np.floor(x0)), int(np.ceil(x1)))
        y_ok = (ys >= 0) & (ys < self.active_bottom)
        if self.wrap is not None:
            above = ys < 0
            yw = ys + int(round(self.wrap.period))
            end = self.height if fresh else self.wrap.stale_end
            y_ok = np.where(above, (yw >= self.wrap.strip_top) & (yw < end), y_ok)
            ys = np.where(above, yw, ys)
        x_ok = (xs >= self.active_left) & (xs < self.active_right)
        return np.clip(ys, 0, self.height - 1), np.clip(xs, 0, self.width - 1), y_ok, x_ok

    def cell_rect(self, row: int, col: int) -> tuple[float, float, float, float]:
        """(y0, x0, y1, x1) of a cell in frame coordinates, unwrapped (row 0 may start above the frame)."""
        return (self.row_y0 + row * self.row_h, self.col_x0 + col * self.col_w,
                self.row_y0 + (row + 1) * self.row_h, self.col_x0 + (col + 1) * self.col_w)


def _interp(u: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Continuous coordinates -> (index of the lower neighbour, weight of the upper), clamped to the array."""
    f = u - 0.5
    i0 = np.floor(f).astype(np.intp)
    w = (f - i0).astype(np.float32)
    w = np.where(i0 < 0, 0.0, np.where(i0 > n - 2, 1.0, w)).astype(np.float32)
    return np.clip(i0, 0, n - 2), w


# ---- detection from the CALIB screen ----------------------------------------------------------------------------

class GeometryError(ValueError):
    """The frame doesn't look like the CALIB screen."""


def _segments(p: np.ndarray, thr: float) -> list[tuple[float, float]]:
    """Runs of p above thr, as (start, end) in continuous coordinates, interpolated at the threshold crossing.
    A run touching the array's end starts at 0 or ends at len(p)."""
    on = p > thr
    out, start = [], 0.0 if on[0] else None
    for i in range(len(p) - 1):
        if on[i] != on[i + 1]:
            e = i + 0.5 + (thr - p[i]) / (p[i + 1] - p[i])
            if on[i + 1]:
                start = e
            else:
                out.append((start, e))
                start = None
    if start is not None:
        out.append((start, float(len(p))))
    return out


def detect_calib(lumas: list[np.ndarray], cols: int = 80, rows: int = 25) -> Geometry:
    """Measure the geometry from one or more captured frames (luma, h x w) of the CALIB screen (layout 1).

    Vertical, from the corner blocks in column 0: the bottom edges of row 0 and row 24 give the pitch and the
    origin. A block below row 24 means the picture wraps: its top gives the period, and its shortest extent
    over the frames gives the part of the strip that is valid in every frame.
    Horizontal, from row 19 (inverse video from column 2 to 65): its two ends give the pitch and the origin.
    """
    from . import calib_layout as L

    if not lumas:
        raise GeometryError("no frames")
    h, w = lumas[0].shape
    luma = np.mean([np.asarray(f, np.float32) for f in lumas], axis=0)

    # vertical: column 0's visible part, where only the two corner blocks are drawn
    prof = luma[:, 1:12].mean(axis=1)
    lo, hi = np.percentile(prof, 5), prof.max()
    if hi - lo < 60:
        raise GeometryError("no corner marks in column 0: is CALIB on the screen?")
    thr = (lo + hi) / 2
    segs = _segments(prof, thr)
    if len(segs) < 2:
        raise GeometryError(f"expected the row 0 and row 24 corner marks in column 0, found {len(segs)} blocks")
    b0 = segs[0][1]
    # row 24's block: the next one whose height is about a row
    est = None
    for s, e in segs[1:]:
        pitch = (e - b0) / (rows - 1)
        if 0.7 * pitch < e - s < 1.3 * pitch:
            est = (s, e, pitch)
            break
    if est is None:
        raise GeometryError("no row 24 corner mark")
    t24, b24, row_h = est
    row_y0 = b0 - row_h
    if not 20 < row_h < 60:
        raise GeometryError(f"row pitch {row_h:.2f} px is implausible")
    if abs((t24 - row_y0) / row_h - (rows - 1)) > 0.1:
        raise GeometryError("the row 24 mark is not where the row 0 mark puts it")

    wrap = None
    if row_y0 < -0.5:
        # the strip: a block starting below row 24, in every frame
        tops, ends = [], []
        for f in lumas:
            p = np.asarray(f, np.float32)[:, 1:12].mean(axis=1)
            strip = [(s, e) for s, e in _segments(p, thr) if s > b24 + row_h / 2]
            if not strip:
                raise GeometryError("row 0 starts above the frame, but its wrapped copy is not below the picture")
            tops.append(strip[0][0])
            ends.append(strip[0][1])
        strip_top = float(np.median(tops))
        if min(ends) - strip_top > 0.9 * row_h:
            # Every frame had a fresh strip, so where a stale one ends is unknown: assume little of it is good
            # (adapter 2's is 0.38 of a row).
            stale_end = strip_top + STALE_GUESS * row_h
        else:
            stale_end = float(min(ends)) - 2.0   # ringing spoils ~2 px next to the edge where a stale strip ends
        wrap = Wrap(period=float(strip_top - row_y0), strip_top=strip_top, stale_end=float(stale_end))

    # horizontal: row 19's inverse bar, columns 2-65
    r = 19
    y0, y1 = row_y0 + r * row_h, row_y0 + (r + 1) * row_h
    band = luma[int(np.ceil(y0 + 2)):int(y1 - 2)].max(axis=0)
    lo, hi = np.percentile(band, 5), np.percentile(band, 50)
    bars = [(s, e) for s, e in _segments(band, (lo + hi) / 2) if e - s > w / 4]
    if len(bars) != 1:
        raise GeometryError(f"expected one inverse bar on row {r}, found {len(bars)}")
    first, last = L.SAMPLE_COL, L.SAMPLE_COL + len(L.SAMPLE)  # bar covers [first, last)
    col_w = (bars[0][1] - bars[0][0]) / (last - first)
    col_x0 = bars[0][0] - first * col_w
    if not 10 < col_w < 40:
        raise GeometryError(f"column pitch {col_w:.2f} px is implausible")

    # the active picture: where row 24's corner blocks are cut by the frame or by the adapter's crop
    rb = luma[int(np.ceil(t24 + 2)):int(b24 - 2)].mean(axis=0)
    blocks = _segments(rb, (np.percentile(rb, 5) + rb.max()) / 2)
    active_left = 0.0
    if blocks and blocks[0][0] > 0.5:   # col 0's block is whole: the picture starts at or before it
        active_left = float(min(blocks[0][0], max(0.0, col_x0)))
    right_x = col_x0 + cols * col_w
    last_blk = [b for b in blocks if b[1] > col_x0 + (cols - 1) * col_w]
    if last_blk:
        active_right = min(float(w), max(last_blk[-1][1], right_x) if last_blk[-1][1] < w else float(w))
    else:
        active_right = max(0.0, col_x0 + (cols - 1) * col_w)  # the last column's block is missing: cropped
    active_bottom = float(min(h, b24 + 0.5)) if wrap else float(h)
    return Geometry(w, h, cols, rows, float(col_x0), float(col_w), float(row_y0), float(row_h),
                    float(active_left), float(active_right), active_bottom, wrap)
