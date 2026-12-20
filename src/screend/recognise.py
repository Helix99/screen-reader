"""Text recognition: learn the host's glyphs and colours from the CALIB screen, then read any 80x25 text screen.

Every cell is sampled onto the same 32x24 grid (geometry.py) in Y, U and V. A text cell holds two colours, so its
samples lie on a line in colour space between background and foreground; the glyph's shape is the projection onto
that line (the cell's principal axis). Chroma is blurred about 3 px more than luma by the capture chain, so it is
weighted down: the shape comes from luma unless the two colours have almost the same luma (red on blue, say).

Learning (`learn`), from frames of a known screen (CALIB):
- the swatch palette: the mean colour of CALIB's swatches; it is used for flat cells (spaces and full blocks);
- glyph templates: each code's luma shape, 0 (background) to 1 (foreground), averaged over the labelled examples in
  neutral colours (black, greys, white), where luma carries all the contrast;
- the text palettes: thin strokes don't reach the swatch colour (yellow text is brighter in luma than the yellow
  swatch, blue text darker), so the foreground and background palettes for text are the mean colours fitted, as
  below, on all the labelled text in each colour.

Reading (`Reader.read`): the shape is compared with every template by normalised correlation; a negative correlation
is the same glyph in inverse video. Then the colours are fitted as `colour = bg + (fg - bg) * template` (luma), and
the same with the template blurred like chroma (U, V), and snapped to the text palettes. Cells with almost no
variation are a space (or a full block in a colour that can't be a background). Glyphs that are each other's inverse,
like ▀ and ▄, are told apart by the background of their neighbours.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import calib_layout as L
from .cp437 import TO_UNICODE
from .geometry import SAMPLES_X, SAMPLES_Y, Geometry, detect_calib

PROFILE_VERSION = 1
GLYPH, BLANK, FULL = 0, 1, 2
UNIFORM_VAR = 40.0       # below this total variance (Y+U+V, levels squared) a cell is one flat colour
MIN_EXPLAINED = 120.0    # a glyph must explain at least this much variance, or the cell is blank with ringing
MIN_VALID = 0.5          # a cell needs this fraction of its samples inside the picture
LOW_SCORE = 0.75         # a best match this poor is uncertain whatever the runner-up
LOW_MARGIN = 0.3         # nor when it leads by less than this share of the most two such glyphs can differ
IDENTICAL = 0.995        # templates more alike than this are the same glyph
CHROMA_WEIGHT = 0.1      # weight of U and V against Y when finding a cell's colour axis
CHROMA_BLUR = 6.0        # sigma (px) of the extra horizontal blur of chroma
NEUTRAL = {0, 7, 8, 15}  # colours whose text teaches glyph shapes
INVERSE = -0.97          # templates more anti-alike than this are each other's inverse
DEFAULT_BG_COLOURS = 8   # with blink on, attribute bit 7 blinks and only colours 0-7 can be a background
NEIGHBOURS = 8           # how far along the row to look for context
CHANGED = 12.0           # a cell is read again when any sample moved by more than this (noise is ~2)

# The cell's core, away from the blur of its neighbours: flatness is judged here. No glyph lives only outside it.
_CORE = np.zeros((SAMPLES_Y, SAMPLES_X), bool)
_CORE[2:SAMPLES_Y - 2, 3:SAMPLES_X - 3] = True
CORE = _CORE.ravel()

# The BIOS default cursor in 16-line cells: scanlines 13-14 (samples 26-29), the width of the cell. "_" is scanline 13
# only, so scanline 14 tells them apart. A cell is re-read without scanlines 12-15 when it may hold the cursor.
CURSOR_TEST = (slice(28, 30), slice(4, SAMPLES_X - 4))
_KEEP = np.ones((SAMPLES_Y, SAMPLES_X), bool)
_KEEP[24:32] = False
CURSOR_KEEP = _KEEP.ravel()
CURSOR_CONTRAST = 40.0   # the bar must differ this much (Y, U, V distance) from the top of the cell


def yuyv_planes(frame: np.ndarray) -> np.ndarray:
    """(h, 2w) uint8 YUY2 -> (3, h, w) float32 Y, U, V (chroma repeated for both pixels of a pair)."""
    h, w2 = frame.shape
    f = frame.reshape(h, w2 // 4, 4)
    out = np.empty((3, h, w2 // 2), np.float32)
    out[0] = frame[:, 0::2]
    out[1] = np.repeat(f[:, :, 1], 2, axis=1)
    out[2] = np.repeat(f[:, :, 3], 2, axis=1)
    return out


# ---- the profile ------------------------------------------------------------------------------------------------

@dataclass
class Profile:
    geometry: Geometry
    templates: np.ndarray     # (256, SAMPLES_Y*SAMPLES_X) float32 shape, 0 background .. 1 foreground; NaN if unseen
    kind: np.ndarray          # (256,) GLYPH, BLANK or FULL
    canonical: np.ndarray     # (256,) the code reported for each code (identical glyphs share one)
    palette: np.ndarray       # (16, 3) Y, U, V of each colour's swatch: flat cells
    fg_palette: np.ndarray    # (16, 3) fitted colour of text in each colour
    bg_palette: np.ndarray    # (16, 3) fitted colour of the background behind text
    meta: dict = field(default_factory=dict)

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(self.meta, profile_version=PROFILE_VERSION, geometry=self.geometry.to_dict())
        tmp = path.with_suffix(".tmp.npz")
        np.savez_compressed(tmp, templates=self.templates, kind=self.kind, canonical=self.canonical,
                            palette=self.palette, fg_palette=self.fg_palette, bg_palette=self.bg_palette,
                            meta=np.array(json.dumps(meta)))
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> Profile:
        with np.load(path) as z:
            meta = json.loads(str(z["meta"]))
            if meta.get("profile_version") != PROFILE_VERSION:
                raise ValueError(f"{path}: profile version {meta.get('profile_version')}, need {PROFILE_VERSION}")
            geometry = Geometry.from_dict(meta.pop("geometry"))
            return cls(geometry, z["templates"], z["kind"], z["canonical"], z["palette"], z["fg_palette"],
                       z["bg_palette"], meta)


def palette_from_calib(cells: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """Mean colour of each of CALIB's swatches: foreground i at row 2+i, columns 58-61; background i (0-7) at
    columns 68-71. The middle of each swatch only, away from its edges' blur."""
    pal = np.zeros((16, 3), np.float64)
    cnt = np.zeros(16)
    core = (slice(None), slice(6, SAMPLES_Y - 6), slice(4, SAMPLES_X - 4))
    for i in range(16):
        spans = [(L.FG_SWATCH_COL, L.FG_SWATCH_COL + 4)] + ([(L.BG_SWATCH_COL, L.BG_SWATCH_COL + 4)] if i < 8 else [])
        for c0, c1 in spans:
            for c in range(c0, c1):
                x, v = cells[L.GRID_ROW + i, c][core], valid[L.GRID_ROW + i, c][core[1:]]
                if v.all():
                    pal[i] += x.mean(axis=(1, 2))
                    cnt[i] += 1
    if (cnt == 0).any():
        raise ValueError(f"no swatch seen for colours {np.flatnonzero(cnt == 0).tolist()}")
    return (pal / cnt[:, None]).astype(np.float32)


def chroma_templates(t: np.ndarray) -> np.ndarray:
    """Templates (k, S) blurred horizontally the way the capture blurs chroma."""
    r = int(3 * CHROMA_BLUR)
    w = np.exp(-0.5 * (np.arange(-r, r + 1) / CHROMA_BLUR) ** 2)
    w /= w.sum()
    k = np.pad(t.reshape(-1, SAMPLES_Y, SAMPLES_X), ((0, 0), (0, 0), (r, r)), mode="edge")
    out = sum(w[i] * k[:, :, i:i + SAMPLES_X] for i in range(2 * r + 1))
    return out.reshape(t.shape).astype(np.float32)


def fit_colours(x: np.ndarray, tt: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Least squares x = bg + (fg - bg) * tt for each cell and channel. x, tt (n, 3, m) -> fg, bg (n, 3)."""
    xm, tm = x.mean(axis=2), tt.mean(axis=2)
    tc = tt - tm[..., None]
    b = ((x - xm[..., None]) * tc).sum(axis=2) / np.maximum((tc * tc).sum(axis=2), 1e-6)
    a = xm - b * tm
    return a + b, a


def _per_channel(t: np.ndarray, tc: np.ndarray) -> np.ndarray:
    """Luma template for Y, chroma template for U and V: (n, m) twice -> (n, 3, m)."""
    return np.stack([t, tc, tc], axis=1)


def learn(frames: list[np.ndarray], *, geometry: Geometry | None = None, labels=None, use=None,
          name: str = "") -> Profile:
    """Learn a profile from captured YUY2 frames of the CALIB screen.

    labels: rows of (code, attribute), the CALIB layout by default (the palette always comes from CALIB's swatches).
    use(row, col) -> bool picks which labelled cells teach glyph shapes (all of them by default).
    """
    labels = labels if labels is not None else L.cells()
    planes = [yuyv_planes(f) for f in frames]
    if geometry is None:
        geometry = detect_calib([p[0] for p in planes])
    S = SAMPLES_Y * SAMPLES_X
    sampled = [geometry.sample(p, geometry.is_fresh(p[0])) for p in planes]
    pal = np.mean([palette_from_calib(c, v) for c, v in sampled], axis=0).astype(np.float32)
    vis = geometry.visible_cols()
    where = [(r, c) for r in range(geometry.rows) for c in range(geometry.cols) if vis[c]]

    # glyph shapes, from luma, in neutral colours
    tsum = np.zeros((256, S))
    tcnt = np.zeros((256, S))
    for cells, valid in sampled:
        for r, c in where:
            code, attr = labels[r][c]
            f, b = attr & 15, attr >> 4
            dy = float(pal[f, 0] - pal[b, 0])
            if f not in NEUTRAL or b not in NEUTRAL or abs(dy) < 60 or (use is not None and not use(r, c)):
                continue
            t = (cells[r, c, 0].ravel() - pal[b, 0]) / dy
            v = valid[r, c].ravel()
            tsum[code, v] += t[v]
            tcnt[code, v] += 1
    with np.errstate(invalid="ignore", divide="ignore"):
        templates = (tsum / tcnt).astype(np.float32)
    seen = (tcnt > 0).all(axis=1)
    templates[~seen] = np.nan

    kind = np.full(256, GLYPH, np.int8)
    for code in np.flatnonzero(seen):
        t = templates[code][CORE]
        if t.std() < 0.06:
            kind[code] = FULL if t.mean() > 0.5 else BLANK
    canonical = np.arange(256, dtype=np.int16)
    canonical[kind == BLANK] = 0x20
    canonical[kind == FULL] = 0xDB
    g = np.flatnonzero(seen & (kind == GLYPH))
    tn = _normalise(templates[g])
    corr = tn @ tn.T
    for i, a in enumerate(g):
        same = g[corr[i] > IDENTICAL]
        canonical[a] = min(same, key=lambda k: (not 0x20 < k < 0x7F, k))

    # text palettes: the colours fitted on every labelled glyph, against its own template
    tchroma = chroma_templates(np.nan_to_num(templates))
    fg_acc = [[] for _ in range(16)]
    bg_acc = [[] for _ in range(16)]
    for cells, valid in sampled:
        pick = [(r, c) for r, c in where if valid[r, c].all() and kind[labels[r][c][0]] == GLYPH
                and seen[labels[r][c][0]]
                and np.linalg.norm(pal[labels[r][c][1] & 15] - pal[labels[r][c][1] >> 4]) >= 40]
        if not pick:
            continue
        rr, cc = np.array(pick).T
        codes = np.array([labels[r][c][0] for r, c in pick])
        attrs = np.array([labels[r][c][1] for r, c in pick])
        fgc, bgc = fit_colours(cells[rr, cc].reshape(len(pick), 3, S),
                               _per_channel(templates[codes], tchroma[codes]))
        for i, a in enumerate(attrs):
            fg_acc[a & 15].append(fgc[i])
            bg_acc[a >> 4].append(bgc[i])
    fg_pal = np.array([np.mean(v, axis=0) if v else pal[i] for i, v in enumerate(fg_acc)], np.float32)
    bg_pal = np.array([np.mean(v, axis=0) if v else pal[i] for i, v in enumerate(bg_acc)], np.float32)

    meta = {
        "name": name,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "layout_version": L.LAYOUT_VERSION,
        "frames": len(frames),
        "unseen": [int(c) for c in np.flatnonzero(~seen)],
        "identical": sorted({tuple(int(k) for k in g[corr[i] > IDENTICAL]) for i in range(len(g))
                             if (corr[i] > IDENTICAL).sum() > 1}),
        "text_colours_fitted": {"fg": [len(v) for v in fg_acc], "bg": [len(v) for v in bg_acc]},
    }
    return Profile(geometry, templates, kind, canonical, pal, fg_pal, bg_pal, meta)


def _results(R: int, C: int) -> dict[str, np.ndarray]:
    """Per-cell results of one read. "inv*" is the reading as the inverse glyph with the colours swapped."""
    return {k: np.zeros((R, C), t) for k, t in (
        ("code", np.int16), ("fg", np.int8), ("bg", np.int8), ("score", np.float32), ("gap", np.float32),
        ("margin", np.float32), ("alt", np.int16), ("alt_score", np.float32), ("flat", bool),
        ("inv", np.int16), ("inv_fg", np.int8), ("inv_bg", np.int8))}


def _nearest(palette: np.ndarray, colours: np.ndarray) -> np.ndarray:
    """Index of the nearest palette entry for each colour: (n, 3) -> (n,)."""
    return np.argmin(((colours[:, None, :] - palette[None, :, :]) ** 2).sum(axis=2), axis=1)


def _normalise(t: np.ndarray) -> np.ndarray:
    t = t - t.mean(axis=-1, keepdims=True)
    n = np.linalg.norm(t, axis=-1, keepdims=True)
    return t / np.where(n > 0, n, 1)


# ---- reading ----------------------------------------------------------------------------------------------------

@dataclass
class Screen:
    """One recognised frame. Arrays are (rows, cols). code -1: not readable (outside the picture)."""
    codes: np.ndarray
    fg: np.ndarray
    bg: np.ndarray
    score: np.ndarray      # |correlation| with the chosen glyph, 1.0 for flat cells
    gap: np.ndarray        # how far ahead of the runner-up (the best glyph that reads differently)
    margin: np.ndarray     # gap / (1 - correlation of the two templates): 1 means as clear as it can be
    alt: np.ndarray        # the runner-up's code, -1 for none
    alt_score: np.ndarray
    fresh: bool
    cursor: tuple[int, int] | None = None   # where the cursor is drawn in this frame (it blinks)

    @property
    def uncertain(self) -> np.ndarray:
        return (self.codes >= 0) & ((self.score < LOW_SCORE) | (self.margin < LOW_MARGIN))

    def lines(self, unreadable: str = " ") -> list[str]:
        return ["".join(TO_UNICODE[c] if c >= 0 else unreadable for c in row).rstrip() for row in self.codes]

    def text(self) -> str:
        return "\n".join(self.lines())


class Reader:
    def __init__(self, profile: Profile, bg_colours: int = DEFAULT_BG_COLOURS):
        self.p = profile
        self.g = profile.geometry
        self.bg_colours = bg_colours
        ok = (profile.kind == GLYPH) & ~np.isnan(profile.templates).any(axis=1)
        self.codes = np.flatnonzero(ok)
        self.raw = profile.templates[self.codes].astype(np.float32)
        self.rawc = chroma_templates(self.raw)
        self.canon = profile.canonical[self.codes]
        tn = _normalise(self.raw)
        corr = tn @ tn.T
        # index (into self.codes) of each glyph's inverse, or -1
        self.inverse = np.where((corr < INVERSE).any(axis=1), np.argmin(corr, axis=1), -1)
        self._weights = np.array([1.0, CHROMA_WEIGHT, CHROMA_WEIGHT], np.float32)[None, :, None]
        self._masked: dict[bytes, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        self._cache: dict | None = None

    def _templates_for(self, mask: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        key = np.packbits(mask).tobytes()
        if key not in self._masked:
            raw = self.raw[:, mask]
            self._masked[key] = (raw, self.rawc[:, mask], _normalise(raw))
        return self._masked[key]

    def read(self, frame: np.ndarray) -> Screen:
        """A YUY2 frame (h, 2w) -> Screen. Cells whose pixels haven't changed since the last call keep their result."""
        planes = yuyv_planes(frame)
        fresh = self.g.is_fresh(planes[0])
        cells, valid = self.g.sample(planes, fresh)
        R, C = self.g.rows, self.g.cols
        S = SAMPLES_Y * SAMPLES_X
        cells = cells.reshape(R, C, 3, S)
        valid = valid.reshape(R, C, S)
        readable = (valid.mean(axis=2) >= MIN_VALID) & self.g.visible_cols()[None, :]
        c = self._cache
        if c is None or c["valid"].shape != valid.shape:
            c = self._cache = _results(R, C)
            c["cells"] = np.full_like(cells, np.inf)
            c["valid"] = np.zeros_like(valid)
        changed = (np.abs(cells - c["cells"]).max(axis=(2, 3)) > CHANGED) | (valid != c["valid"]).any(axis=2)
        todo = readable & changed
        keys = np.packbits(valid, axis=2)
        groups: dict[bytes, list[tuple[int, int]]] = {}
        for r, cc in zip(*np.nonzero(todo)):
            groups.setdefault(keys[r, cc].tobytes(), []).append((r, cc))
        for members in groups.values():
            rr, cc = np.array(members).T
            self._read_cells(cells[rr, cc], valid[rr[0], cc[0]], c, rr, cc)
        c["cells"][todo] = cells[todo]
        c["valid"][todo] = valid[todo]

        codes = np.where(readable, c["code"], -1).astype(np.int16)
        fg = np.where(readable, c["fg"], -1).astype(np.int8)
        bg = np.where(readable, c["bg"], -1).astype(np.int8)
        score = np.where(readable, c["score"], 0).astype(np.float32)
        gap = np.where(readable, c["gap"], 0).astype(np.float32)
        margin = np.where(readable, c["margin"], 0).astype(np.float32)
        alt = np.where(readable, c["alt"], -1).astype(np.int16)
        alt_score = np.where(readable, c["alt_score"], 0).astype(np.float32)
        flat = readable & c["flat"]
        codes[flat], fg[flat], bg[flat] = -1, -1, -1
        amb = readable & ~flat & (c["inv"] >= 0)
        ambiguous = [(r, k, int(c["inv"][r, k]), int(c["inv_fg"][r, k]), int(c["inv_bg"][r, k]))
                     for r, k in zip(*np.nonzero(amb))]
        self._resolve_inverse(codes, fg, bg, ambiguous)
        flats = [(r, k, int(c["fg"][r, k])) for r, k in zip(*np.nonzero(flat))]
        self._resolve_flat(codes, fg, bg, flats)
        screen = Screen(codes, fg, bg, score, gap, margin, alt, alt_score, fresh)
        screen.cursor = self._find_cursor(cells, valid, readable, screen)
        return screen

    def _find_cursor(self, cells, valid, readable, sc: Screen) -> tuple[int, int] | None:
        """Find the cell with the cursor bar, and read the glyph under it. Updates the arrays for that cell."""
        R, C = sc.codes.shape
        x = cells.reshape(R, C, 3, SAMPLES_Y, SAMPLES_X)
        band = x[:, :, :, CURSOR_TEST[0], CURSOR_TEST[1]]
        top = x[:, :, :, 1:5, CURSOR_TEST[1]]
        below = x[:, :, :, 31:32, CURSOR_TEST[1]]    # scanline 15: background again under a cursor
        bm, tm, um = band.mean(axis=(3, 4)), top.mean(axis=(3, 4)), below.mean(axis=(3, 4))
        whole = valid.reshape(R, C, SAMPLES_Y, SAMPLES_X)[:, :, 1:32, CURSOR_TEST[1]].all(axis=(2, 3))
        contrast = np.linalg.norm(bm - tm, axis=2)
        flat_x = band[:, :, 0].mean(axis=2).std(axis=2) < 15      # uniform along the row (it fades downwards)
        # A bar between background above and below. Colour bleeding up from the next row (a blue background
        # under white text, say) also brightens scanline 14, but scanline 15 even more.
        cand = (readable & whole & flat_x & (top[:, :, 0].mean(axis=2).std(axis=2) < 15)
                & (contrast > CURSOR_CONTRAST) & (np.linalg.norm(um - tm, axis=2) < contrast / 2))
        if not cand.any():
            return None
        rr, cc = np.nonzero(cand)
        tmp = _results(R, C)
        self._read_cells(cells[rr, cc], valid[rr[0], cc[0]] & CURSOR_KEEP, tmp, rr, cc)
        best = None
        for r, c in zip(rr.tolist(), cc.tolist()):
            if not tmp["flat"][r, c]:
                t = self.p.templates[tmp["code"][r, c]].reshape(SAMPLES_Y, SAMPLES_X)
                if t[CURSOR_TEST].mean() > 0.3 or t[1:5, CURSOR_TEST[1]].mean() > 0.3:
                    continue    # the glyph has ink there (▄, █), or the top isn't background (▀) to compare with
            if best is None or contrast[r, c] > contrast[best]:
                best = (r, c)
        if best is None:
            return None
        r, c = best
        for k in ("score", "gap", "margin", "alt", "alt_score"):
            getattr(sc, k)[r, c] = tmp[k][r, c]
        if tmp["flat"][r, c]:
            k = int(tmp["fg"][r, c])
            sc.codes[r, c], sc.fg[r, c] = 0x20, -1
            if k < self.bg_colours:
                sc.bg[r, c] = k
        else:
            sc.codes[r, c], sc.fg[r, c], sc.bg[r, c] = tmp["code"][r, c], tmp["fg"][r, c], tmp["bg"][r, c]
        return best

    def _read_cells(self, x: np.ndarray, mask: np.ndarray, out: dict, rr: np.ndarray, cc: np.ndarray) -> None:
        """Recognise cells that share one validity mask. x (n, 3, S); results go into out[...][rr, cc].
        For a flat cell, out["fg"] holds its colour until _resolve_flat decides."""
        x = x[:, :, mask]                                         # (n, 3, m)
        n, _, m = x.shape
        mean = x.mean(axis=2)
        xc = x - mean[:, :, None]
        total = (xc * xc).sum(axis=(1, 2)) / m
        core = CORE[mask]
        xk = x[:, :, core]
        kmean = xk.mean(axis=2)
        core_total = ((xk - kmean[:, :, None]) ** 2).sum(axis=(1, 2)) / max(int(core.sum()), 1)
        xw = xc * self._weights
        cov = xw @ xw.transpose(0, 2, 1) / m
        e = np.linalg.eigh(cov)[1][:, :, -1]                     # each cell's colour axis
        proj = (e[:, None, :] @ xw)[:, 0]
        pn = proj / np.maximum(np.linalg.norm(proj, axis=1, keepdims=True), 1e-6)
        raw, rawc, tn = self._templates_for(mask)
        a = np.abs(pn @ tn.T)                                     # (n, K)
        idx = np.arange(n)
        best = np.argmax(a, axis=1)
        sbest = a[idx, best]
        rival = np.where(self.canon[None, :] != self.canon[best][:, None], a, -1.0)
        second = rival.argmax(axis=1)
        ssecond = np.maximum(rival[idx, second], 0.0)
        # the most this pair can differ: 1 - |correlation| of their templates (inverse pairs count as alike)
        room = np.maximum(1.0 - np.abs((tn[best] * tn[second]).sum(axis=1)), 1e-3)
        fgc, bgc = fit_colours(x, _per_channel(raw[best], rawc[best]))
        flat = (core_total < UNIFORM_VAR) | (total * sbest ** 2 < MIN_EXPLAINED)
        inv = self.inverse[best]

        out["flat"][rr, cc] = flat
        out["code"][rr, cc] = np.where(flat, 0x20, self.canon[best])
        out["fg"][rr, cc] = np.where(flat, _nearest(self.p.palette, kmean), _nearest(self.p.fg_palette, fgc))
        out["bg"][rr, cc] = np.where(flat, -1, _nearest(self.p.bg_palette, bgc))
        out["score"][rr, cc] = np.where(flat, 1.0, sbest)
        out["gap"][rr, cc] = np.where(flat, 1.0, sbest - ssecond)
        out["margin"][rr, cc] = np.where(flat, 1.0, np.minimum((sbest - ssecond) / room, 1.0))
        out["alt"][rr, cc] = np.where(flat, -1, self.canon[second])
        out["alt_score"][rr, cc] = np.where(flat, 0.0, ssecond)
        out["inv"][rr, cc] = np.where(flat | (inv < 0), -1, self.canon[np.maximum(inv, 0)])
        out["inv_fg"][rr, cc] = _nearest(self.p.fg_palette, bgc)
        out["inv_bg"][rr, cc] = _nearest(self.p.bg_palette, fgc)

    @staticmethod
    def _context_bg(bg, r: int, c: int, skip) -> int | None:
        """The most common background among the nearest glyph cells in the row, or None."""
        near = [int(bg[r, k]) for d in range(1, NEIGHBOURS + 1) for k in (c - d, c + d)
                if 0 <= k < bg.shape[1] and (r, k) not in skip and bg[r, k] >= 0][:4]
        return max(set(near), key=near.count) if near else None

    def _resolve_flat(self, codes, fg, bg, flats) -> None:
        """A flat cell is a space in its colour, or a full block (█) in it: the two look the same. It reads as a
        space, unless its colour can't be a background; a block's background is taken from the glyphs around it."""
        skip = {(r, c) for r, c, _ in flats}
        for r, c, k in flats:
            if k >= self.bg_colours:
                ctx = self._context_bg(bg, r, c, skip)
                codes[r, c], fg[r, c], bg[r, c] = 0xDB, k, -1 if ctx is None else ctx
            else:
                codes[r, c], bg[r, c] = 0x20, k

    def _resolve_inverse(self, codes, fg, bg, ambiguous) -> None:
        """A glyph whose inverse is also a glyph (▀/▄, ▌/▐) reads either way round with the colours swapped. Keep
        the reading whose background can be a background, and failing that, the one matching the neighbours."""
        amb = {(r, c) for r, c, *_ in ambiguous}
        for r, c, alt, alt_fg, alt_bg in ambiguous:
            cur_ok, alt_ok = bg[r, c] < self.bg_colours, alt_bg < self.bg_colours
            if cur_ok != alt_ok:
                swap = alt_ok
            else:
                common = self._context_bg(bg, r, c, amb)
                if common is not None:
                    swap = alt_bg == common and bg[r, c] != common
                else:   # no context: the darker background
                    swap = self.p.bg_palette[alt_bg][0] < self.p.bg_palette[bg[r, c]][0]
            if swap:
                codes[r, c], fg[r, c], bg[r, c] = alt, alt_fg, alt_bg
