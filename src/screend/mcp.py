"""MCP (Model Context Protocol) at /mcp, so MCP clients can read the DOS screen as tools.

A minimal Streamable HTTP server, written here rather than with the `mcp` SDK, whose dependencies would have to
live alongside the system's site packages (the venv sees them for GStreamer). It is stateless: each POST carries
one JSON-RPC message (or a batch) and gets a JSON reply; there is no SSE stream (GET is 405) and no session id.

Tools return text laid out for reading (row numbers down the left), and snapshots as PNG images. They call the same
daemon methods as the HTTP API.
"""

from __future__ import annotations

import base64
import json
import logging
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__
from .waits import WaitError, WaitRequest

log = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
MCP_MAX_WAIT_S = 600

INSTRUCTIONS = """\
screend reads the text screen of the DOS test PC through an HDMI capture (80x25, CP437 shown as Unicode).
Every change to the screen is a numbered version (seq). Typical use: screen_read to see it now; screen_wait to \
block until text appears (until=match), disappears (gone), the screen settles (stable) or anything changes \
(change), passing since=<a seq you saw> so nothing in between is missed; screen_snapshot to look at the picture \
when the text is in doubt. Column 79 is not captured with some capture adapters and then always reads as spaces. A result of \
"uncertain" means the text depended on cells recognised with low confidence: look at a snapshot rather than \
trusting it. Keyboard input is not available yet: ask the user to type."""

REGION = {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4,
          "description": "[top_row, left_col, bottom_row, right_col], inclusive, zero-based cells"}

TOOLS = [
    {
        "name": "screen_read",
        "title": "Read the DOS screen",
        "description": "The DOS PC's screen as text now: one line per row with its row number, the cursor, the "
                       "version number (seq) and any cells recognised with low confidence.",
        "inputSchema": {"type": "object", "properties": {
            "region": REGION,
            "attrs": {"type": "boolean", "description": "Also list the runs of text in non-default colours "
                                                        "(highlights, menus)", "default": False},
        }},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "screen_wait",
        "title": "Wait for the DOS screen",
        "description": "Block until the screen meets a condition, then return the result and the screen. "
                       "until=match: the regex pattern is on screen (searched in every version from `since`, so "
                       "text that came and went still counts); gone: it is not; stable: no change for stable_ms; "
                       "change: any version after `since`. Results: matched, timeout, no_signal, uncertain.",
        "inputSchema": {"type": "object", "required": ["until"], "properties": {
            "until": {"type": "string", "enum": ["match", "gone", "stable", "change"]},
            "pattern": {"type": "string", "description": "Python regex; rows are joined with newlines and their "
                                                         "trailing spaces removed. Required for match and gone"},
            "flags": {"type": "string", "description": "i: ignore case; m: ^ and $ match at each row",
                      "default": ""},
            "region": REGION,
            "since": {"type": "integer", "description": "A seq from an earlier read or wait. Default: the "
                                                        "current one"},
            "timeout_s": {"type": "number", "default": 30, "maximum": MCP_MAX_WAIT_S},
            "stable_ms": {"type": "number", "default": 1000},
            "fail_on_no_signal": {"type": "boolean", "default": False},
        }},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "screen_history",
        "title": "DOS screen history",
        "description": "What the screen showed since a seq: each version with only the rows that changed, and the "
                       "labels clients marked. The last 30 minutes are kept.",
        "inputSchema": {"type": "object", "required": ["since"], "properties": {
            "since": {"type": "integer"},
            "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
        }},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "screen_snapshot",
        "title": "Picture of the DOS screen",
        "description": "A PNG of the captured screen, or of a region of cells (put back together and cut out "
                       "cell by cell). Dark magenta marks pixels the capture doesn't have. Use it when the text is "
                       "uncertain, or for graphics.",
        "inputSchema": {"type": "object", "properties": {
            "region": REGION,
            "scale": {"type": "number", "default": 0.5, "minimum": 0.1, "maximum": 1},
            "overlay": {"type": "boolean", "default": False,
                        "description": "Draw the cell grid, and box low-confidence cells in red"},
        }},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "screen_mark",
        "title": "Mark the screen history",
        "description": "Put a label into the screen history (memory and the disk log), e.g. before a step of a "
                       "test, so the record can be lined up with it later.",
        "inputSchema": {"type": "object", "required": ["label"], "properties": {
            "label": {"type": "string", "maxLength": 500},
        }},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                        "openWorldHint": False},
    },
    {
        "name": "screen_status",
        "title": "screend status",
        "description": "The capture's state (live, no_signal, ...), frame rate, calibration and reader counters.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


class ToolError(Exception):
    """A tool failed in a way the model should see (isError), not a protocol error."""


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ---- formatting ---------------------------------------------------------------------------------------------------

def format_screen(s: dict, region=None, *, header: bool = True) -> str:
    """A Screen (docs/API.md) as text with row numbers."""
    top, left, bottom, right = region or (0, 0, s["mode"]["rows"] - 1, s["mode"]["cols"] - 1)
    out = []
    if header:
        cur = s.get("cursor")
        cursor = "no cursor" if cur is None else \
            f"cursor row {cur['row']} col {cur['col']}{'' if cur['visible'] else ' (hidden)'}"
        sig = "" if s["signal"] else "  NO SIGNAL (the last screen seen)"
        out.append(f"seq {s['seq']}  {s['time']}  {s['mode']['name']}  {cursor}{sig}")
        bad = [c for c in s["mode"]["unreadable_cols"] if left <= c <= right]
        if bad:
            out.append(f"column {', '.join(map(str, bad))} not captured: reads as spaces")
        if region:
            out.append(f"region rows {top}-{bottom}, columns {left}-{right}")
    out += _rows({r: s["lines"][r][left:right + 1].rstrip() for r in range(top, bottom + 1)})
    low = [d for d in s["low_confidence"] if top <= d["row"] <= bottom and left <= d["col"] <= right]
    if low:
        out.append("low confidence: " + "; ".join(
            f"row {d['row']} col {d['col']} {d['char']!r}" + (f" (or {d['alt']!r})" if d["alt"] else "")
            for d in low[:40]) + (f"; and {len(low) - 40} more" if len(low) > 40 else ""))
    if s.get("attrs"):
        out.append("colours: " + "; ".join(
            f"row {a['row']} col {a['col']}-{a['col'] + a['len'] - 1} {a['fg'] or '-'} on {a['bg']}"
            for a in s["attrs"]))
    return "\n".join(out)


def _rows(rows: dict[int, str]) -> list[str]:
    """Numbered rows; a run of three or more blank rows is one line."""
    out, run = [], []

    def flush():
        if len(run) >= 3:
            out.append(f"    (rows {run[0]}-{run[-1]} blank)")
        else:
            out.extend(f"{r:2d}|" for r in run)
        run.clear()

    for r, text in rows.items():
        if text:
            flush()
            out.append(f"{r:2d}|{text}")
        else:
            run.append(r)
    flush()
    return out


def format_wait(w: dict, region=None) -> str:
    out = [f"result: {w['result']} after {w['elapsed_s']:.1f} s"]
    m = w.get("match")
    if m:
        out.append(f"match in seq {m['seq']} at row {m['row']} col {m['col']}: {m['text']!r}"
                   + (f" groups {m['groups']}" if m["groups"] else ""))
    if w.get("history_truncated"):
        out.append("(history before the oldest version held was not searched)")
    if w.get("screen"):
        out.append("")
        out.append(format_screen(w["screen"], region))
    return "\n".join(out)


def format_history(h: dict) -> str:
    out, prev = [], None
    if h["history_truncated"]:
        out.append("(older versions were no longer held)")
    for item in h["versions"]:
        if "mark" in item:
            out.append(f"--- mark at seq {item['seq']} {item['time']}: {item['mark']}")
            continue
        changed = [r for r, line in enumerate(item["lines"]) if prev is None or prev[r] != line]
        state = "" if item["signal"] else "  NO SIGNAL"
        cur = item.get("cursor")
        cursor = f"  cursor {cur['row']},{cur['col']}" if cur else ""
        if prev is None:
            out.append(f"=== seq {item['seq']} {item['time']} {item['mode']['name']}{cursor}{state} (whole screen)")
        else:
            out.append(f"=== seq {item['seq']} {item['time']}{cursor}{state}"
                       + ("" if changed else " (no text change: colours or cursor)"))
        out += _rows({r: item["lines"][r].rstrip() for r in changed})
        prev = item["lines"]
    if h["more"]:
        out.append("(more: ask again with since = the last seq + 1)")
    return "\n".join(out) if out else "no versions since then"


# ---- tools --------------------------------------------------------------------------------------------------------

def _region(args: dict):
    reg = args.get("region")
    if reg is None:
        return None
    if not (isinstance(reg, list) and len(reg) == 4 and all(isinstance(v, int) for v in reg)):
        raise ToolError("region must be [top_row, left_col, bottom_row, right_col]")
    top, left, bottom, right = reg
    if not (0 <= top <= bottom <= 24 and 0 <= left <= right <= 79):
        raise ToolError(f"region {reg} is outside the 80x25 screen")
    return reg


def call_tool(daemon, name: str, args: dict) -> list[dict]:
    """Run a tool (blocking). Returns MCP content blocks; raises ToolError for the model to see."""
    try:
        if name == "screen_read":
            reg = _region(args)
            return [_text(format_screen(daemon.screen_json(bool(args.get("attrs"))), reg))]
        if name == "screen_wait":
            body = {k: v for k, v in args.items() if k != "attrs"}
            try:
                req = WaitRequest.from_json(body)
            except WaitError as e:
                raise ToolError(str(e)) from None
            return [_text(format_wait(daemon.wait(req), _region(args)))]
        if name == "screen_history":
            since, limit = args.get("since"), args.get("limit", 50)
            if not isinstance(since, int) or not isinstance(limit, int) or not 1 <= limit <= 500:
                raise ToolError("since must be an integer seq, and limit between 1 and 500")
            return [_text(format_history(daemon.history(since, limit, False)))]
        if name == "screen_snapshot":
            reg = _region(args)
            scale = args.get("scale", 0.5)
            if not isinstance(scale, (int, float)) or not 0.1 <= scale <= 1:
                raise ToolError("scale must be between 0.1 and 1")
            got = daemon.snapshot_png(reg, float(scale), bool(args.get("overlay")))
            if got is None:
                raise ToolError("no frame has arrived from the capture device")
            png, _, seq = got
            return [_text(f"snapshot at seq {seq}" + (f", region {reg}" if reg else "")),
                    {"type": "image", "data": base64.b64encode(png).decode("ascii"), "mimeType": "image/png"}]
        if name == "screen_mark":
            label = args.get("label")
            if not isinstance(label, str) or not label.strip() or len(label) > 500:
                raise ToolError("label must be a non-empty string of at most 500 characters")
            m = daemon.mark(label)
            return [_text(f"marked at seq {m['seq']} ({m['time']})")]
        if name == "screen_status":
            return [_text(json.dumps(daemon.status(), indent=1))]
    except LookupError as e:
        code, detail = e.args if len(e.args) == 2 else ("unavailable", str(e))
        raise ToolError(f"{code}: {detail}") from None
    except ValueError as e:                  # a bad wait request, or a region outside the grid
        raise ToolError(str(e)) from None
    raise RpcError(-32602, f"unknown tool {name!r}")


def _text(t: str) -> dict:
    return {"type": "text", "text": t}


# ---- JSON-RPC -----------------------------------------------------------------------------------------------------

def handle(daemon, msg) -> dict | None:
    """One JSON-RPC message; the response, or None for a notification or a response."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _err(None, -32600, "not a JSON-RPC 2.0 message")
    mid = msg.get("id")
    method = msg.get("method")
    if method is None:                       # a response to something we never send
        return None
    if "id" not in msg:                      # notification (notifications/initialized, cancelled, ...)
        return None
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _ok(mid, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "screend", "title": "screend", "version": __version__},
                "instructions": INSTRUCTIONS,
            })
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(args, dict):
                raise RpcError(-32602, "tools/call needs name and arguments")
            try:
                return _ok(mid, {"content": call_tool(daemon, name, args), "isError": False})
            except ToolError as e:
                return _ok(mid, {"content": [_text(str(e))], "isError": True})
        if method in ("resources/list", "prompts/list"):
            return _ok(mid, {method.split("/")[0]: []})
        raise RpcError(-32601, f"method {method!r} not found")
    except RpcError as e:
        return _err(mid, e.code, str(e))
    except Exception as e:  # noqa: BLE001 - a bug in a tool must not take the endpoint down
        log.exception("MCP %s failed", method)
        return _err(mid, -32603, f"internal error: {e}")


def _ok(mid, result) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def origin_ok(origin: str | None) -> bool:
    """Only pages from this machine may call (DNS rebinding protection). Clients that aren't browsers send none."""
    if origin is None:
        return True
    try:
        return urlsplit(origin).hostname in {h.strip("[]") for h in LOCAL_HOSTS}
    except ValueError:
        return False


def endpoint(daemon):
    async def mcp(request: Request):
        if not origin_ok(request.headers.get("origin")):
            return JSONResponse(_err(None, -32000, "forbidden origin"), status_code=403)
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        pv = request.headers.get("mcp-protocol-version")
        if pv is not None and pv not in PROTOCOL_VERSIONS:
            return JSONResponse(_err(None, -32000, f"unsupported MCP-Protocol-Version {pv}"), status_code=400)
        try:
            msg = json.loads(await request.body())
        except ValueError:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        if isinstance(msg, list):
            if not msg:
                return JSONResponse(_err(None, -32600, "empty batch"), status_code=400)
            replies = [r for r in [await run_in_threadpool(handle, daemon, m) for m in msg] if r is not None]
            return JSONResponse(replies) if replies else Response(status_code=202)
        reply = await run_in_threadpool(handle, daemon, msg)
        return JSONResponse(reply) if reply is not None else Response(status_code=202)

    return mcp
