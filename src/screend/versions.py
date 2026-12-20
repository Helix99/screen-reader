"""Screen versions: the recognised screen, published only when it changes (docs/API.md, "Screen versions").

The Tracker gets one recognised Screen per frame. A reading must be the same in two consecutive frames before it
is published, so half-drawn frames never appear. A cell keeps its published character when the new reading is
uncertain and its runner-up is that character (hysteresis). The same screen read with fewer uncertain cells is a
new version (a look-alike settling), so a wait can see it become certain; more uncertain cells is not. The cursor's
blinking changes `cursor_visible` but
creates no version; the cursor moving does. Losing or regaining the signal creates a version.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from .cp437 import TO_UNICODE
from .recognise import Screen

COLOUR_NAMES = ("black", "blue", "green", "cyan", "red", "magenta", "brown", "lightgray", "darkgray", "lightblue",
                "lightgreen", "lightcyan", "lightred", "lightmagenta", "yellow", "white")
CURSOR_GONE_S = 1.5       # a cursor not seen for this long is hidden (it blinks about 4 times a second)
UNKNOWN_SHARE = 0.2       # more uncertain glyph cells than this and the screen is not text we know
MAX_MARKS = 10000


@dataclass
class Version:
    seq: int
    time: float                      # wall clock, when first seen
    mono: float
    signal: bool
    mode: str                        # "dos80x25", "unknown" or "none"
    codes: np.ndarray                # (rows, cols) int16, -1 unreadable
    fg: np.ndarray
    bg: np.ndarray
    cursor: tuple[int, int] | None
    low: list[dict] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return self.codes.shape[0]

    @property
    def cols(self) -> int:
        return self.codes.shape[1]

    def lines(self) -> list[str]:
        """One string per row, always `cols` long. Unreadable cells are spaces."""
        return ["".join(TO_UNICODE[c] if c >= 0 else " " for c in row) for row in self.codes]

    def key(self) -> tuple:
        return (self.signal, self.mode, self.codes.tobytes(), self.fg.tobytes(), self.bg.tobytes(), self.cursor)

    def attrs(self) -> list[dict]:
        """Runs of cells whose colours differ from the screen's main pair. A space has no foreground (-1): it joins
        any run on its background, and a run of spaces alone has "fg": null."""
        have_bg = self.bg >= 0
        if not have_bg.any():
            return []
        vals, counts = np.unique(self.bg[have_bg], return_counts=True)
        main_bg = int(vals[np.argmax(counts)])
        fgs = self.fg[(self.bg == main_bg) & (self.fg >= 0)]
        main_fg = int(np.bincount(fgs).argmax()) if fgs.size else -1
        out = []
        for r in range(self.rows):
            c = 0
            while c < self.cols:
                b, f = int(self.bg[r, c]), int(self.fg[r, c])
                if b < 0 or (b == main_bg and f in (main_fg, -1)):
                    c += 1
                    continue
                n = 1
                while c + n < self.cols and self.bg[r, c + n] == b and (
                        self.fg[r, c + n] < 0 or f < 0 or self.fg[r, c + n] == f):
                    f = f if f >= 0 else int(self.fg[r, c + n])
                    n += 1
                out.append({"row": r, "col": c, "len": n, "fg": COLOUR_NAMES[f] if f >= 0 else None,
                            "bg": COLOUR_NAMES[b]})
                c += n
        return out

    def to_json(self, *, attrs: bool = False, cursor_visible: bool | None = None) -> dict:
        d = {
            "seq": self.seq,
            "time": _iso(self.time),
            "signal": self.signal,
            "mode": {"name": self.mode, "cols": self.cols, "rows": self.rows,
                     "unreadable_cols": [int(c) for c in np.flatnonzero((self.codes < 0).all(axis=0))]},
            "lines": self.lines(),
            "cursor": None if self.cursor is None else {
                "row": self.cursor[0], "col": self.cursor[1],
                "visible": True if cursor_visible is None else cursor_visible},
            "low_confidence": self.low,
        }
        if attrs:
            d["attrs"] = self.attrs()
        return d


@dataclass
class Mark:
    seq: int                         # the version current when it was made
    time: float
    mono: float
    label: str

    def to_json(self) -> dict:
        return {"seq": self.seq, "time": _iso(self.time), "mark": self.label}


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


class Tracker:
    def __init__(self, rows: int = 25, cols: int = 80, history_s: float = 1800.0):
        self.rows, self.cols = rows, cols
        self.history_s = history_s
        self.history: deque[Version] = deque()
        self.marks: deque[Mark] = deque()
        self.cond = threading.Condition()
        self._seq = 0
        self._pending: tuple | None = None       # the last frame's proposed reading, for the 2-frame rule
        self._cursor: tuple[int, int] | None = None
        self._cursor_seen = 0.0
        self.cursor_visible = False
        self.current: Version | None = None

    # ---- input -------------------------------------------------------------------------------------------------

    def update(self, screen: Screen, wall: float | None = None, mono: float | None = None) -> Version | None:
        """Feed one recognised frame. Returns the new version if this frame published one."""
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if mono is None else mono
        codes, fg, bg = screen.codes.copy(), screen.fg.copy(), screen.bg.copy()
        unc = screen.uncertain
        cur = self.current
        if cur is not None and cur.signal and cur.codes.shape == codes.shape:
            # hysteresis: an uncertain new reading whose runner-up is the published character keeps it
            keep = unc & (codes != cur.codes) & (screen.alt == cur.codes)
            codes[keep], fg[keep], bg[keep] = cur.codes[keep], cur.fg[keep], cur.bg[keep]
            unc = unc & ~keep

        if screen.cursor is not None:
            self._cursor, self._cursor_seen, self.cursor_visible = screen.cursor, mono, True
        else:
            self.cursor_visible = False
            if self._cursor is not None and mono - self._cursor_seen > CURSOR_GONE_S:
                self._cursor = None

        glyphs = (codes >= 0) & (screen.score < 1.0)
        mode = "dos80x25"
        if glyphs.sum() >= 20 and (unc & glyphs).sum() > UNKNOWN_SHARE * glyphs.sum():
            mode = "unknown"
        low = [{"row": int(r), "col": int(c), "char": TO_UNICODE[codes[r, c]], "score": round(float(screen.score[r, c]), 3),
                "alt": TO_UNICODE[screen.alt[r, c]] if screen.alt[r, c] >= 0 else None,
                "alt_score": round(float(screen.alt_score[r, c]), 3)} for r, c in np.argwhere(unc)]
        proposal = Version(0, wall, mono, True, mode, codes, fg, bg, self._cursor, low)
        key = proposal.key()
        doubts = frozenset((d["row"], d["col"]) for d in low)
        stable = self._pending is not None and self._pending == (key, doubts)
        self._pending = (key, doubts)
        if not stable:
            return None
        if cur is not None and cur.key() == key:
            # the same screen: a new version only if it became surer (a cell settled), never for the reverse
            if not doubts < frozenset((d["row"], d["col"]) for d in cur.low):
                return None
        return self._publish(proposal)

    def signal_lost(self, wall: float | None = None, mono: float | None = None) -> Version | None:
        """No frames: publish a version with signal false, keeping the last screen's text."""
        cur = self.current
        self._pending = None
        self.cursor_visible = False
        if cur is not None and not cur.signal:
            return None
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if mono is None else mono
        if cur is None:
            blank = np.full((self.rows, self.cols), 0x20, np.int16)
            codes, fg, bg = blank, np.full_like(blank, -1, np.int8), np.full_like(blank, -1, np.int8)
        else:
            codes, fg, bg = cur.codes, cur.fg, cur.bg
        return self._publish(Version(0, wall, mono, False, "none", codes, fg, bg, None, []))

    def _publish(self, v: Version) -> Version:
        with self.cond:
            self._seq += 1
            v.seq = self._seq
            self.current = v
            self.history.append(v)
            while self.history and v.mono - self.history[0].mono > self.history_s and len(self.history) > 1:
                self.history.popleft()
            while self.marks and v.mono - self.marks[0].mono > self.history_s:
                self.marks.popleft()
            self.cond.notify_all()
        return v

    def mark(self, label: str, wall: float | None = None, mono: float | None = None) -> Mark:
        """A client's label, placed after the version current now."""
        wall = time.time() if wall is None else wall
        with self.cond:
            m = Mark(self._seq, wall, time.monotonic() if mono is None else mono, label)
            self.marks.append(m)
            while len(self.marks) > MAX_MARKS:
                self.marks.popleft()
        return m

    # ---- output ------------------------------------------------------------------------------------------------

    @property
    def seq(self) -> int:
        return self._seq

    def since(self, seq: int) -> tuple[list[Version], bool]:
        """Versions with seq >= `seq`, and whether some of those asked for were already dropped."""
        with self.cond:
            hist = list(self.history)
        if not hist:
            return [], False
        truncated = seq < hist[0].seq
        return [v for v in hist if v.seq >= seq], truncated

    def marks_between(self, first: int, last: int) -> list[Mark]:
        """Marks placed after versions first..last (inclusive)."""
        with self.cond:
            return [m for m in self.marks if first <= m.seq <= last]
