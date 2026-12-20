"""Screen versions (docs/API.md "Screen versions"), on synthetic recognised screens."""

import numpy as np

from screend.cp437 import from_text
from screend.recognise import Screen
from screend.versions import CURSOR_GONE_S, Tracker


def screen(lines: list[str], cursor=None, unsure=(), fg=7, bg=0) -> Screen:
    codes = np.full((25, 80), 0x20, np.int16)
    for r, line in enumerate(lines):
        codes[r, :len(line)] = list(from_text(line))
    f = np.where(codes == 0x20, -1, fg).astype(np.int8)
    b = np.full((25, 80), bg, np.int8)
    score = np.where(codes == 0x20, 1.0, 0.99).astype(np.float32)
    margin = np.ones((25, 80), np.float32)
    alt = np.full((25, 80), -1, np.int16)
    alt_score = np.zeros((25, 80), np.float32)
    for (r, c), other in unsure:  # an uncertain reading whose runner-up is `other`
        margin[r, c], alt[r, c], alt_score[r, c] = 0.1, ord(other), 0.98
    return Screen(codes, f, b, score, 1 - margin, margin, alt, alt_score, True, cursor)


class Feed:
    def __init__(self):
        self.t = Tracker()
        self.now = 100.0

    def __call__(self, sc: Screen, dt: float = 1 / 30):
        self.now += dt
        return self.t.update(sc, wall=1.7e9 + self.now, mono=self.now)


def test_published_only_after_two_identical_frames():
    f = Feed()
    assert f(screen(["C:\\>"])) is None
    v = f(screen(["C:\\>"]))
    assert v is not None and v.seq == 1 and v.lines()[0].rstrip() == "C:\\>"
    assert f(screen(["C:\\>"])) is None                 # no change, no version


def test_half_drawn_frame_never_published():
    f = Feed()
    f(screen(["A"]))
    f(screen(["A"]))
    f(screen(["A", "half"]))                            # one frame only
    assert f(screen(["A", "half drawn"])) is None
    v = f(screen(["A", "half drawn"]))
    assert v.seq == 2 and v.lines()[1].rstrip() == "half drawn"
    assert [x.seq for x in f.t.since(1)[0]] == [1, 2]


def test_uncertain_lookalike_keeps_the_published_character():
    f = Feed()
    f(screen(["FILE"]))
    f(screen(["FILE"]))
    f(screen(["FlLE"], unsure=[((0, 1), "I")]))
    assert f(screen(["FlLE"], unsure=[((0, 1), "I")])) is None
    assert f.t.current.lines()[0].startswith("FILE")
    f(screen(["FLLE"]))                                 # a sure change goes through
    assert f(screen(["FLLE"])).lines()[0].startswith("FLLE")


def test_cursor_blink_is_not_a_version_but_a_move_is():
    f = Feed()
    f(screen(["C:\\>"], cursor=(0, 4)))
    v = f(screen(["C:\\>"], cursor=(0, 4)))
    assert v.cursor == (0, 4) and f.t.cursor_visible
    for _ in range(8):                                  # blink off and on for ~1 s
        assert f(screen(["C:\\>"])) is None
        assert f.t.cursor_visible is False
    for _ in range(4):
        assert f(screen(["C:\\>"], cursor=(0, 4))) is None
    f(screen(["C:\\>D"], cursor=(0, 5)))
    v = f(screen(["C:\\>D"], cursor=(0, 5)))
    assert v.seq == 2 and v.cursor == (0, 5)
    j = v.to_json(cursor_visible=f.t.cursor_visible)
    assert j["cursor"] == {"row": 0, "col": 5, "visible": True}


def test_cursor_hidden_for_long_is_a_version():
    f = Feed()
    f(screen(["X"], cursor=(0, 1)))
    f(screen(["X"], cursor=(0, 1)))
    f(screen(["X"]), dt=CURSOR_GONE_S + 0.1)
    v = f(screen(["X"]))
    assert v is not None and v.cursor is None


def test_signal_lost_and_back():
    f = Feed()
    f(screen(["DOS"]))
    f(screen(["DOS"]))
    v = f.t.signal_lost(mono=f.now + 1)
    assert v.seq == 2 and not v.signal and v.mode == "none" and v.lines()[0].startswith("DOS")
    assert f.t.signal_lost(mono=f.now + 2) is None      # once only
    f(screen(["DOS"]))
    v = f(screen(["DOS"]))
    assert v.seq == 3 and v.signal and v.mode == "dos80x25"


def test_mode_unknown_when_much_is_uncertain():
    f = Feed()
    junk = ["#" * 40] * 5
    unsure = [((r, c), "*") for r in range(5) for c in range(40)]
    f(screen(junk, unsure=unsure))
    assert f(screen(junk, unsure=unsure)).mode == "unknown"


def test_json_and_attrs():
    f = Feed()
    sc = screen(["  File  Edit", "Hello"])
    sc.fg[0, :], sc.bg[0, :] = 0, 7                     # an inverse menu bar across row 0
    sc.fg[0][sc.codes[0] == 0x20] = -1
    f(sc)
    v = f(sc)
    j = v.to_json(attrs=True)
    assert j["seq"] == 1 and j["time"].endswith("Z")
    assert j["mode"] == {"name": "dos80x25", "cols": 80, "rows": 25, "unreadable_cols": []}
    assert len(j["lines"]) == 25 and all(len(x) == 80 for x in j["lines"])
    assert j["attrs"] == [{"row": 0, "col": 0, "len": 80, "fg": "black", "bg": "lightgray"}]
    assert j["low_confidence"] == []


def test_history_window():
    t = Tracker(history_s=10)
    for i in range(5):
        for _ in range(2):
            t.update(screen([f"line {i}"]), wall=1.7e9 + i * 6, mono=i * 6.0)
    vs, truncated = t.since(1)
    assert truncated and [v.seq for v in vs] == [4, 5]


def test_settling_lookalike_is_a_version_but_doubt_is_not():
    f = Feed()
    f(screen(["FILE"], unsure=[((0, 1), "l")]))
    v = f(screen(["FILE"], unsure=[((0, 1), "l")]))
    assert v.seq == 1 and len(v.low) == 1
    f(screen(["FILE"]))
    v = f(screen(["FILE"]))
    assert v is not None and v.seq == 2 and v.low == []   # surer: a new version
    f(screen(["FILE"], unsure=[((0, 1), "l")]))
    assert f(screen(["FILE"], unsure=[((0, 1), "l")])) is None   # less sure: kept as it was
