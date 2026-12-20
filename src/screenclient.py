"""Client for screend (docs/API.md). One file, Python standard library only: copy it into a project that needs it.

    from screenclient import Screen, ScreenUnavailable
    scr = Screen()                  # SCREEND_URL or http://127.0.0.1:8765
    scr.status()
    s = scr.read()                  # ScreenState: .seq .lines .text .mode .cursor .low_confidence .attrs
    scr.mark("E6H start")
    r = scr.wait_for(r"E6H (ALL EXIT CODES AS EXPECTED|STOPPED)", since=s.seq, timeout=900)
    if r.matched: ...               # WaitResult: .result .match .screen (also .uncertain, .timed_out)
    scr.wait_gone(r"Please wait", timeout=60)
    scr.wait_stable(ms=1000, timeout=30)
    h = scr.history(since=s.seq)    # History: .versions .marks .items .truncated
    png = scr.snapshot(region=(0, 0, 24, 79), scale=0.5)
    scr.save_evidence(trace_dir, "E6H_end", r)   # E6H_end.txt + E6H_end.png

A wait's "uncertain" result means the answer hung on characters recognised with low confidence: neither pass nor
fail on it; save evidence and ask a person. Waits longer than 600 s are split into several requests with the same
`since`, so nothing shown in between is missed.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["Screen", "ScreenState", "WaitResult", "History", "Mark", "ScreenUnavailable", "ScreenError"]

DEFAULT_URL = "http://127.0.0.1:8765"
MAX_WAIT_S = 600.0          # the most one /v1/wait request may wait


class ScreenError(Exception):
    """screend answered with an error (4xx)."""

    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(f"{status} {code}: {detail}" if detail else f"{status} {code}")
        self.status, self.code, self.detail = status, code, detail


class ScreenUnavailable(ScreenError):
    """screend is not running, not reachable, or has no picture to work from (503). Fall back to asking a person."""


@dataclass
class ScreenState:
    """One screen version (docs/API.md "Screen")."""
    seq: int
    time: str
    signal: bool
    mode: str
    lines: list[str]
    cursor: dict | None = None
    low_confidence: list[dict] = field(default_factory=list)
    attrs: list[dict] | None = None

    @classmethod
    def from_json(cls, d: dict) -> ScreenState:
        return cls(d["seq"], d["time"], d["signal"], d["mode"]["name"], d["lines"], d.get("cursor"),
                   d.get("low_confidence", []), d.get("attrs"))

    @property
    def text(self) -> str:
        """The rows joined with newlines, trailing spaces removed."""
        return "\n".join(line.rstrip() for line in self.lines)

    def find(self, needle: str) -> tuple[int, int] | None:
        """(row, col) of the first occurrence of `needle` within a row, or None."""
        for r, line in enumerate(self.lines):
            c = line.find(needle)
            if c >= 0:
                return r, c
        return None


@dataclass
class WaitResult:
    """The answer to a wait (docs/API.md POST /v1/wait)."""
    result: str                     # matched, timeout, no_signal, uncertain
    seq: int | None
    elapsed_s: float
    match: dict | None              # {seq, row, col, text, groups} for until=match
    history_truncated: bool
    screen: ScreenState | None      # the screen when the wait ended

    @classmethod
    def from_json(cls, d: dict) -> WaitResult:
        return cls(d["result"], d.get("seq"), d.get("elapsed_s", 0.0), d.get("match"),
                   d.get("history_truncated", False),
                   ScreenState.from_json(d["screen"]) if d.get("screen") else None)

    @property
    def matched(self) -> bool:
        return self.result == "matched"

    @property
    def uncertain(self) -> bool:
        return self.result == "uncertain"

    @property
    def timed_out(self) -> bool:
        return self.result == "timeout"


@dataclass
class Mark:
    seq: int
    time: str
    label: str


@dataclass
class History:
    items: list                     # ScreenState and Mark, in order
    truncated: bool                 # versions before the oldest one held were asked for

    @property
    def versions(self) -> list[ScreenState]:
        return [x for x in self.items if isinstance(x, ScreenState)]

    @property
    def marks(self) -> list[Mark]:
        return [x for x in self.items if isinstance(x, Mark)]


class Screen:
    def __init__(self, url: str | None = None, timeout: float = 10.0):
        self.url = (url or os.environ.get("SCREEND_URL") or DEFAULT_URL).rstrip("/")
        self.timeout = timeout

    # ---- transport ----------------------------------------------------------------------------------------------
    def _request(self, method: str, path: str, query: dict | None = None, body: dict | None = None,
                 timeout: float | None = None) -> tuple[bytes, dict]:
        url = self.url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                info = json.loads(raw)
                code, detail = info.get("error", "error"), info.get("detail", "")
            except ValueError:
                code, detail = "error", raw[:200].decode("utf-8", "replace")
            cls = ScreenUnavailable if e.code == 503 else ScreenError
            raise cls(e.code, code, detail) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise ScreenUnavailable(0, "unreachable", f"{self.url}: {reason}") from None

    def _json(self, method: str, path: str, **kw) -> dict:
        raw, _ = self._request(method, path, **kw)
        return json.loads(raw)

    # ---- API ----------------------------------------------------------------------------------------------------
    def status(self) -> dict:
        return self._json("GET", "/v1/status")

    def available(self) -> bool:
        """True if screend answers and frames are arriving."""
        try:
            return bool(self.status().get("signal"))
        except ScreenUnavailable:
            return False

    def read(self, attrs: bool = False) -> ScreenState:
        """The current screen. Raises ScreenUnavailable (503) when there is none: not calibrated, or no frames."""
        return ScreenState.from_json(self._json("GET", "/v1/screen", query={"attrs": int(attrs)}))

    def calibrate(self, name: str = "default") -> dict:
        """Learn the host's font and colours from the CALIB screen now showing (run A:\\CALIB first)."""
        return self._json("POST", "/v1/calibrate", body={"name": name}, timeout=max(self.timeout, 30))

    def wait(self, until: str, pattern: str | None = None, *, flags: str = "", region=None, since: int | None = None,
             timeout: float = 30.0, stable_ms: float = 1000.0, attrs: bool = False,
             fail_on_no_signal: bool = False) -> WaitResult:
        """POST /v1/wait, split into requests of at most 600 s. `until`: match, gone, stable or change."""
        if since is None and timeout > MAX_WAIT_S:
            since = self.status().get("seq")     # every part of a long wait measures from the same version
        deadline = time.monotonic() + timeout
        t0 = time.monotonic()
        while True:
            part = max(0.0, min(MAX_WAIT_S, deadline - time.monotonic()))
            body = {"until": until, "flags": flags, "timeout_s": round(part, 3), "stable_ms": stable_ms,
                    "attrs": attrs, "fail_on_no_signal": fail_on_no_signal}
            if pattern is not None:
                body["pattern"] = pattern
            if region is not None:
                body["region"] = [int(v) for v in region]
            if since is not None:
                body["since"] = since
            r = WaitResult.from_json(self._json("POST", "/v1/wait", body=body, timeout=part + 15))
            if r.result != "timeout" or deadline - time.monotonic() <= 0.05:
                r.elapsed_s = round(time.monotonic() - t0, 3)
                return r

    def wait_for(self, pattern: str, **kw) -> WaitResult:
        """Until the regex `pattern` is on screen (in any version since `since`)."""
        return self.wait("match", pattern, **kw)

    def wait_gone(self, pattern: str, **kw) -> WaitResult:
        """Until the regex `pattern` is no longer on screen."""
        return self.wait("gone", pattern, **kw)

    def wait_stable(self, ms: float = 1000.0, **kw) -> WaitResult:
        """Until the screen hasn't changed for `ms` milliseconds."""
        return self.wait("stable", stable_ms=ms, **kw)

    def wait_change(self, since: int | None = None, **kw) -> WaitResult:
        """Until any version after `since` (default: the current one)."""
        return self.wait("change", since=since, **kw)

    def history(self, since: int, attrs: bool = False, limit: int = 500) -> History:
        """Every version (and mark) from `since` on, in order, fetching page after page."""
        items, truncated, first = [], False, True
        while True:
            d = self._json("GET", "/v1/history", query={"since": since, "limit": limit, "attrs": int(attrs)})
            truncated = truncated or (first and d["history_truncated"])
            first = False
            for x in d["versions"]:
                items.append(Mark(x["seq"], x["time"], x["mark"]) if "mark" in x else ScreenState.from_json(x))
            vs = [x for x in d["versions"] if "mark" not in x]
            if not d["more"] or not vs:
                return History(items, truncated)
            since = vs[-1]["seq"] + 1

    def version(self, seq: int, attrs: bool = False) -> ScreenState | None:
        """The screen as it was at version `seq`, if still held in memory (the last 30 minutes)."""
        d = self._json("GET", "/v1/history", query={"since": seq, "limit": 1, "attrs": int(attrs)})
        for x in d["versions"]:
            if "mark" not in x and x["seq"] == seq:
                return ScreenState.from_json(x)
        return None

    def mark(self, label: str) -> dict:
        """A label in the screen history, to line a test script's steps up with the screen record. {"seq", "time"}."""
        return self._json("POST", "/v1/mark", body={"label": label})

    def save_evidence(self, directory, name: str, result: WaitResult | None = None, region=None,
                      scale: float = 1.0) -> tuple[Path, Path | None]:
        """Write <name>.txt (the screen as text, and the wait result if given) and <name>.png into `directory`.
        The PNG is skipped (None) if there is no frame. Returns the two paths."""
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        state = result.screen if result is not None and result.screen is not None else self.read(attrs=True)
        out = []
        if result is not None:
            out.append(f"wait result: {result.result} after {result.elapsed_s:.1f} s")
            if result.match:
                m = result.match
                out.append(f"match in seq {m['seq']} at row {m['row']} col {m['col']}: {m['text']!r}")
        out.append(f"seq {state.seq}  {state.time}  {state.mode}  signal {state.signal}  cursor {state.cursor}")
        out.append("-" * 80)
        out += [line.rstrip() for line in state.lines]
        out.append("-" * 80)
        for low in state.low_confidence:
            out.append(f"low confidence: row {low['row']} col {low['col']} {low['char']!r} or {low['alt']!r}")
        txt = d / f"{name}.txt"
        txt.write_text("\n".join(out) + "\n", encoding="utf-8")
        png = d / f"{name}.png"
        try:
            png.write_bytes(self.snapshot(region=region, scale=scale))
        except ScreenUnavailable:
            png = None
        return txt, png

    def snapshot(self, region=None, scale: float = 1.0, overlay: bool = False) -> bytes:
        """PNG bytes of the newest frame. region: (top, left, bottom, right) in cells, inclusive."""
        q = {"scale": scale, "overlay": int(overlay)}
        if region is not None:
            q["region"] = ",".join(str(int(v)) for v in region)
        raw, _ = self._request("GET", "/v1/snapshot.png", query=q, timeout=max(self.timeout, 20))
        return raw
