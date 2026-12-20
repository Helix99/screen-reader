"""Waiting on the screen (docs/API.md, POST /v1/wait): match, gone, stable, change.

The text searched is the region's rows with trailing spaces removed, joined with "\\n", so `$` (with flag m) works
at the visible end of a row.

Certainty. A cell recognised with low confidence holds its best guess; its runner-up could be the truth. And a
column the capture doesn't hold (column 79 with some adapters) reads as spaces that may not be. So:
- a match whose text covers such a cell is "uncertain";
- a pattern that doesn't match the best guesses, but matches when the uncertain cells take their runner-up, is not
  certainly absent ("uncertain" for `gone`, and for `match` at the timeout).
An uncertain `match` keeps waiting up to UNCERTAIN_GRACE_S for a version where the match is certain (a look-alike
settling), then reports "uncertain"; a caller should not pass or fail on it.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from .versions import Tracker, Version

MAX_TIMEOUT_S = 600.0
UNCERTAIN_GRACE_S = 3.0
UNTIL = ("match", "gone", "stable", "change")


class WaitError(ValueError):
    """A bad request: code is bad_request, bad_pattern or bad_region."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


@dataclass
class WaitRequest:
    until: str
    pattern: str | None = None
    flags: str = ""
    region: list[int] | None = None
    since: int | None = None
    timeout_s: float = 30.0
    stable_ms: float = 1000.0
    attrs: bool = False
    fail_on_no_signal: bool = False
    regex: re.Pattern | None = field(default=None, repr=False)

    @classmethod
    def from_json(cls, d: dict) -> WaitRequest:
        if not isinstance(d, dict):
            raise WaitError("bad_request", "the body must be a JSON object")
        known = {"until", "pattern", "flags", "region", "since", "timeout_s", "stable_ms", "attrs",
                 "fail_on_no_signal"}
        extra = set(d) - known
        if extra:
            raise WaitError("bad_request", f"unknown fields {sorted(extra)}")
        try:
            r = cls(until=d["until"], pattern=d.get("pattern"), flags=d.get("flags", "") or "",
                    region=d.get("region"), since=d.get("since"), timeout_s=float(d.get("timeout_s", 30)),
                    stable_ms=float(d.get("stable_ms", 1000)), attrs=bool(d.get("attrs", False)),
                    fail_on_no_signal=bool(d.get("fail_on_no_signal", False)))
        except KeyError:
            raise WaitError("bad_request", "until is required (match, gone, stable or change)") from None
        except (TypeError, ValueError) as e:
            raise WaitError("bad_request", str(e)) from None
        r.validate()
        return r

    def validate(self) -> None:
        if self.until not in UNTIL:
            raise WaitError("bad_request", f"until must be one of {', '.join(UNTIL)}")
        if not 0 <= self.timeout_s <= MAX_TIMEOUT_S:
            raise WaitError("bad_request", f"timeout_s must be between 0 and {MAX_TIMEOUT_S:.0f}")
        if self.stable_ms < 0:
            raise WaitError("bad_request", "stable_ms must not be negative")
        if self.since is not None and (not isinstance(self.since, int) or isinstance(self.since, bool)):
            raise WaitError("bad_request", "since must be an integer seq")
        if self.until in ("match", "gone"):
            if not isinstance(self.pattern, str) or not self.pattern:
                raise WaitError("bad_request", f"pattern is required for {self.until}")
            if set(self.flags) - set("im"):
                raise WaitError("bad_request", "flags may only contain i and m")
            f = (re.IGNORECASE if "i" in self.flags else 0) | (re.MULTILINE if "m" in self.flags else 0)
            try:
                self.regex = re.compile(self.pattern, f)
            except re.error as e:
                raise WaitError("bad_pattern", f"{self.pattern!r}: {e}") from None
        if self.region is not None:
            if (not isinstance(self.region, list) or len(self.region) != 4
                    or not all(isinstance(v, int) and not isinstance(v, bool) for v in self.region)):
                raise WaitError("bad_region", "region must be [top, left, bottom, right]")


# ---- searching one version ----------------------------------------------------------------------------------------

@dataclass
class Found:
    seq: int
    row: int
    col: int
    text: str
    groups: list
    certain: bool

    def to_json(self) -> dict:
        return {"seq": self.seq, "row": self.row, "col": self.col, "text": self.text, "groups": self.groups}


def check_region(region, rows: int, cols: int) -> tuple[int, int, int, int]:
    top, left, bottom, right = region if region is not None else (0, 0, rows - 1, cols - 1)
    if not (0 <= top <= bottom < rows and 0 <= left <= right < cols):
        raise WaitError("bad_region", f"region {[top, left, bottom, right]} is outside the {cols}x{rows} screen")
    return top, left, bottom, right


UNKNOWN = "\ufffd"   # stands for an unreadable cell's unknown content


def _text(rows: list[str], top: int, left: int, right: int) -> tuple[str, list[tuple[int, int]]]:
    """The region's rows (trailing spaces removed) joined with newlines, and for each character its (row, col)
    (a newline maps to (row, -1))."""
    parts, where = [], []
    for i, line in enumerate(rows):
        seg = line[left:right + 1].rstrip()
        parts.append(seg)
        where += [(top + i, left + k) for k in range(len(seg))] + [(top + i, -1)]
    return "\n".join(parts), where[:-1]


def search(v: Version, req: WaitRequest) -> tuple[Found | None, bool]:
    """(the first match in this version, whether the pattern might match if the doubtful cells hold something else).

    A match is certain when it covers no low-confidence cell and doesn't depend on the unreadable columns: it is
    the same match when those columns hold an unknown character instead of spaces (so `OK$` at the end of a row
    that runs into column 79 is not certain, but `OK` is)."""
    top, left, bottom, right = check_region(req.region, v.rows, v.cols)
    lines = v.lines()[top:bottom + 1]
    text, where = _text(lines, top, left, right)
    doubtful = {(d["row"], d["col"]) for d in v.low}
    unreadable = [c for c in np.flatnonzero((v.codes < 0).all(axis=0)).tolist() if left <= c <= right]

    def variant(alts: bool) -> tuple[str, list[tuple[int, int]]]:
        rows = [list(x) for x in lines]
        for row in rows:
            for c in unreadable:
                row[c] = UNKNOWN
        if alts:
            for d in v.low:
                if top <= d["row"] <= bottom and d["alt"] is not None:
                    rows[d["row"] - top][d["col"]] = d["alt"]
        return _text(["".join(x) for x in rows], top, left, right)

    m = req.regex.search(text)
    found = None
    if m is not None:
        cells = [where[i] for i in range(m.start(), m.end()) if where[i][1] >= 0]
        certain = not any(c in doubtful for c in cells)
        if certain and unreadable:
            t2, w2 = variant(False)
            m2 = req.regex.search(t2)
            certain = (m2 is not None and m2.group(0) == m.group(0)
                       and (w2[m2.start()] if m2.start() < len(w2) else None)
                       == (where[m.start()] if m.start() < len(where) else None))
        r, c = where[m.start()] if m.start() < len(where) else (bottom, -1)
        found = Found(v.seq, r, c if c >= 0 else left + len(lines[r - top][left:right + 1].rstrip()),
                      m.group(0), list(m.groups()), certain)
    maybe = False
    if v.low or unreadable:
        maybe = req.regex.search(variant(True)[0]) is not None
    return found, maybe


# ---- waiting ------------------------------------------------------------------------------------------------------

@dataclass
class WaitResult:
    result: str                 # matched, timeout, no_signal, uncertain
    version: Version | None
    elapsed_s: float
    found: Found | None = None
    history_truncated: bool = False

    def to_json(self, attrs: bool, cursor_visible: bool | None) -> dict:
        return {
            "result": self.result,
            "seq": self.version.seq if self.version else None,
            "elapsed_s": round(self.elapsed_s, 3),
            "match": self.found.to_json() if self.found else None,
            "history_truncated": self.history_truncated,
            "screen": self.version.to_json(attrs=attrs, cursor_visible=cursor_visible) if self.version else None,
        }


def wait(tracker: Tracker, req: WaitRequest, stop: threading.Event | None = None,
         now=time.monotonic) -> WaitResult:
    """Block until the request's condition holds, it times out, or (with fail_on_no_signal) the signal is lost."""
    t0 = now()
    deadline = t0 + req.timeout_s
    check_region(req.region, tracker.rows, tracker.cols)
    since = tracker.seq if req.since is None else req.since
    truncated = tracker.since(since)[1] if req.until == "match" else False
    next_seq = since                     # the next version not yet examined
    doubtful: Found | None = None        # an uncertain match, waiting for a certain one
    doubtful_until = 0.0
    gone_doubt = False

    def done(result, v, found=None):
        return WaitResult(result, v, now() - t0, found, truncated)

    while True:
        latest = tracker.current
        if req.fail_on_no_signal and latest is not None and not latest.signal:
            return done("no_signal", latest)
        if latest is None:
            pass                         # nothing read yet
        elif req.until == "match":
            for v in tracker.since(next_seq)[0]:
                next_seq = v.seq + 1
                if not v.signal:         # it holds the last screen seen, already searched
                    continue
                found, _ = search(v, req)
                if found is not None and found.certain:
                    return done("matched", latest, found)
                if found is not None and doubtful is None:
                    doubtful, doubtful_until = found, now() + UNCERTAIN_GRACE_S
            if doubtful is not None and now() >= doubtful_until:
                return done("uncertain", latest, doubtful)
        elif req.until == "change":
            newer = tracker.since(since + 1)[0]
            if newer:
                return done("matched", newer[-1])
        elif req.until == "gone":
            if latest.seq >= since and latest.signal:
                found, maybe = search(latest, req)
                if found is None and not maybe:
                    return done("matched", latest)
                gone_doubt = found is None or not found.certain
        elif req.until == "stable":
            if latest.seq >= since and (now() - latest.mono) * 1000 >= req.stable_ms:
                return done("matched", latest)

        remaining = deadline - now()
        if remaining <= 0:
            latest = tracker.current
            if req.until == "match":
                if doubtful is not None:
                    return done("uncertain", latest, doubtful)
                if latest is not None and latest.signal and search(latest, req)[1]:
                    return done("uncertain", latest)
            if req.until == "gone" and gone_doubt:
                return done("uncertain", latest)
            return done("timeout", latest)
        if stop is not None and stop.is_set():
            return done("timeout", tracker.current)
        step = min(remaining, 0.5)
        if latest is None:
            with tracker.cond:
                if tracker.current is None:
                    tracker.cond.wait(step)
            continue
        if req.until == "stable" and latest.seq >= since:
            step = min(step, max(0.005, req.stable_ms / 1000 - (now() - latest.mono)))
        if doubtful is not None:
            step = min(step, max(0.005, doubtful_until - now()))
        # sleep until a version we haven't looked at (stable: until the time is up, or a version resets it)
        want = {"match": next_seq, "change": since + 1, "gone": max(since, latest.seq + 1),
                "stable": max(since, latest.seq + 1)}[req.until]
        with tracker.cond:
            if tracker.seq < want:
                tracker.cond.wait(step)
