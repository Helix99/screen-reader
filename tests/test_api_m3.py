"""Milestone 3 over HTTP: /v1/wait, /v1/history, /v1/mark, the disk log, MCP at /mcp, and screenclient against a
real uvicorn. The daemon's reader is replaced by a Tracker fed synthetic screens."""

import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from starlette.testclient import TestClient

from screend import historylog
from screend.config import Config
from screend.daemon import Daemon
from screend.geometry import Geometry
from screend.server import build_app
from screend.versions import Tracker

from .test_versions import screen

FRAMES = Path(__file__).parent / "frames"


def put(d: Daemon, lines, **kw):
    sc = screen(lines, **kw)
    d.live.tracker.update(sc)
    v = d.live.tracker.update(sc)
    if v is not None:
        d._on_version(v)       # as the reader thread does: the disk log
    return v


@pytest.fixture
def bench(monkeypatch, tmp_path):
    from screend import config

    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    d = Daemon(Config(source="test", preview=False))
    prof = SimpleNamespace(geometry=Geometry.plain(), templates=np.zeros((256, 4)),
                           meta={"name": "test", "created": "now"})
    d.live = SimpleNamespace(profile=prof, tracker=Tracker(), reads=0, skipped=0, last_error=None)
    put(d, ["C:\\>"])
    yield d, TestClient(build_app(d))
    d._stopping.set()
    d.history_log.close()


def later(delay, fn, *args):
    th = threading.Timer(delay, fn, args)
    th.start()
    return th


# ---- HTTP ---------------------------------------------------------------------------------------------------------

def test_wait_matched(bench):
    d, client = bench
    later(0.2, put, d, ["C:\\>", "XFER START"])
    r = client.post("/v1/wait", json={"until": "match", "pattern": "XFER (\\w+)", "timeout_s": 5})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["result"] == "matched" and j["match"] == {"seq": 2, "row": 1, "col": 0, "text": "XFER START",
                                                       "groups": ["START"]}
    assert j["screen"]["seq"] == 2 and "attrs" not in j["screen"]


def test_wait_timeout_is_200(bench):
    _, client = bench
    j = client.post("/v1/wait", json={"until": "match", "pattern": "never", "timeout_s": 0.1,
                                      "attrs": True}).json()
    assert j["result"] == "timeout" and j["match"] is None and j["screen"]["attrs"] == []


@pytest.mark.parametrize("body,code", [
    ({"until": "match", "pattern": "("}, "bad_pattern"),
    ({"until": "match", "pattern": "x", "region": [0, 0, 30, 79]}, "bad_region"),
    ({"until": "later"}, "bad_request"),
])
def test_wait_bad_requests(bench, body, code):
    _, client = bench
    r = client.post("/v1/wait", json=body)
    assert r.status_code == 400 and r.json()["error"] == code


def test_wait_body_not_json(bench):
    _, client = bench
    r = client.post("/v1/wait", content=b"until=match")
    assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_needs_calibration(bench):
    d, client = bench
    d.live.profile = None
    for r in (client.post("/v1/wait", json={"until": "change", "timeout_s": 0}),
              client.get("/v1/history", params={"since": 1}),
              client.post("/v1/mark", json={"label": "x"})):
        assert r.status_code == 503 and r.json()["error"] == "not_calibrated"


def test_history_with_marks(bench):
    d, client = bench
    assert client.post("/v1/mark", json={"label": "E6H start"}).json()["seq"] == 1
    put(d, ["C:\\>E6H"])
    client.post("/v1/mark", json={"label": "typed"})
    put(d, ["C:\\>E6H", "E6H START"])
    j = client.get("/v1/history", params={"since": 1}).json()
    kinds = [x.get("mark") or x["seq"] for x in j["versions"]]
    assert kinds == [1, "E6H start", 2, "typed", 3]
    assert j["more"] is False and j["history_truncated"] is False
    j = client.get("/v1/history", params={"since": 1, "limit": 2}).json()
    assert [x.get("mark") or x["seq"] for x in j["versions"]] == [1, "E6H start", 2, "typed"] and j["more"]
    assert client.get("/v1/history").status_code == 400
    assert client.get("/v1/history", params={"since": 1, "limit": 5001}).status_code == 400
    assert client.post("/v1/mark", json={"label": ""}).status_code == 400


def test_disk_log(bench, tmp_path):
    d, client = bench
    client.post("/v1/mark", json={"label": "step 1"})
    put(d, ["C:\\>DIR"])
    d.history_log.close()
    files = list(tmp_path.glob("history-*.jsonl"))
    assert len(files) == 1
    recs = [json.loads(x) for x in files[0].read_text().splitlines()]
    assert [r.get("mark") or r["seq"] for r in recs] == [1, "step 1", 2]
    assert all(r["boot_id"] == d.boot_id for r in recs) and "attrs" in recs[0]


def test_disk_log_prunes_old_days(tmp_path):
    for day in ("2026-10-01", "2026-11-30", "2026-12-06"):
        (tmp_path / f"history-{day}.jsonl").write_text("{}\n")
    (tmp_path / "history-notes.txt").write_text("keep")
    log = historylog.HistoryLog(tmp_path, "b", keep_days=30)
    gone = log.prune(now=time.mktime((2026, 12, 7, 12, 0, 0, 0, 0, -1)))
    assert [p.name for p in gone] == ["history-2026-10-01.jsonl"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["history-2026-11-30.jsonl", "history-2026-12-06.jsonl",
                                                          "history-notes.txt"]


def test_snapshot_seq_header(bench):
    d, client = bench
    d.store.put(np.fromfile(FRAMES / "freedos_boot_lenovo.yuyv", np.uint8))
    r = client.get("/v1/snapshot.png")
    assert r.status_code == 200 and r.headers["x-screend-seq"] == "1"


def test_wait_ends_when_screend_stops(bench):
    d, client = bench
    later(0.3, d._stopping.set)
    t0 = time.monotonic()
    j = client.post("/v1/wait", json={"until": "match", "pattern": "never", "timeout_s": 60}).json()
    assert j["result"] == "timeout" and time.monotonic() - t0 < 2


# ---- MCP ----------------------------------------------------------------------------------------------------------

def rpc(client, method, params=None, mid=1, **headers):
    msg = {"jsonrpc": "2.0", "method": method, "id": mid}
    if params is not None:
        msg["params"] = params
    return client.post("/mcp", json=msg, headers={"Accept": "application/json, text/event-stream", **headers})


def call(client, name, **args):
    r = rpc(client, "tools/call", {"name": name, "arguments": args})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_mcp_handshake(bench):
    _, client = bench
    r = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "test", "version": "1"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-06-18" and res["serverInfo"]["name"] == "screend"
    assert "tools" in res["capabilities"] and "Column 79" in res["instructions"]
    assert rpc(client, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] \
        == "2025-11-25"
    n = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert n.status_code == 202 and n.content == b""
    assert rpc(client, "ping").json()["result"] == {}
    names = [t["name"] for t in rpc(client, "tools/list").json()["result"]["tools"]]
    assert names == ["screen_read", "screen_wait", "screen_history", "screen_snapshot", "screen_mark",
                     "screen_status"]


def test_mcp_transport_rules(bench):
    _, client = bench
    assert client.get("/mcp").status_code == 405
    assert rpc(client, "ping", Origin="https://evil.example").status_code == 403
    assert rpc(client, "ping", Origin="http://localhost:3000").status_code == 200
    assert rpc(client, "ping", **{"MCP-Protocol-Version": "2020-01-01"}).status_code == 400
    assert client.post("/mcp", content=b"{nope").json()["error"]["code"] == -32700
    assert rpc(client, "nothing/here").json()["error"]["code"] == -32601
    batch = client.post("/mcp", json=[{"jsonrpc": "2.0", "method": "ping", "id": 7},
                                      {"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert batch.json() == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


def test_mcp_read_and_wait(bench):
    d, client = bench
    put(d, ["C:\\>", "  E6H START"], unsure=[((1, 2), "B")])
    res = call(client, "screen_read")
    text = res["content"][0]["text"]
    assert not res["isError"] and text.startswith("seq 2 ") and "\n 1|  E6H START\n" in text
    assert "low confidence: row 1 col 2 'E' (or 'B')" in text
    assert text.endswith("\n    (rows 2-24 blank)\nlow confidence: row 1 col 2 'E' (or 'B')")
    later(0.2, put, d, ["C:\\>", "  E6H START", "E6H ALL EXIT CODES AS EXPECTED"])
    res = call(client, "screen_wait", until="match", pattern="ALL EXIT", since=2, timeout_s=5)
    text = res["content"][0]["text"]
    assert text.startswith("result: matched") and "match in seq 3 at row 2 col 4: 'ALL EXIT'" in text
    res = call(client, "screen_wait", until="match", pattern="(", timeout_s=1)
    assert res["isError"] and "missing )" in res["content"][0]["text"]
    res = call(client, "screen_read", region=[1, 2, 2, 10])
    assert res["content"][0]["text"].endswith("region rows 1-2, columns 2-10\n 1|E6H START\n 2|H ALL EXI")


def test_mcp_history_mark_status(bench):
    d, client = bench
    assert call(client, "screen_mark", label="before")["content"][0]["text"].startswith("marked at seq 1")
    put(d, ["C:\\>", "line two"])
    text = call(client, "screen_history", since=1)["content"][0]["text"]
    assert "=== seq 1 " in text and "--- mark at seq 1" in text and "=== seq 2 " in text
    assert text.endswith(" 1|line two")
    st = json.loads(call(client, "screen_status")["content"][0]["text"])
    assert st["seq"] == 2 and st["calibration"]["profile"] == "test"


def test_mcp_errors_are_tool_results(bench):
    d, client = bench
    d.live.profile = None
    res = call(client, "screen_read")
    assert res["isError"] and res["content"][0]["text"].startswith("not_calibrated")
    res = call(client, "screen_snapshot")
    assert res["isError"] and "no frame" in res["content"][0]["text"]
    assert rpc(client, "tools/call", {"name": "screen_type", "arguments": {}}).json()["error"]["code"] == -32602


def test_mcp_snapshot(bench):
    d, client = bench
    d.store.put(np.fromfile(FRAMES / "freedos_boot_lenovo.yuyv", np.uint8))
    res = call(client, "screen_snapshot", region=[0, 0, 1, 9], scale=1)
    assert res["content"][0]["text"] == "snapshot at seq 1, region [0, 0, 1, 9]"
    img = res["content"][1]
    assert img["type"] == "image" and img["mimeType"] == "image/png"
    import base64
    assert base64.b64decode(img["data"]).startswith(b"\x89PNG")


# ---- screenclient against a real server ---------------------------------------------------------------------------

@pytest.fixture
def served(bench):
    import uvicorn

    d, _ = bench
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(build_app(d), host="127.0.0.1", port=port, log_level="warning",
                                           lifespan="off", ws="none"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.01)
    yield d, f"http://127.0.0.1:{port}"
    server.should_exit = True
    th.join(5)


def test_client_waits(served, tmp_path):
    from screenclient import Screen

    d, url = served
    scr = Screen(url)
    start = scr.read().seq
    assert scr.mark("E6H start")["seq"] == start
    later(0.2, put, d, ["C:\\>", "E6H STOPPED"])
    r = scr.wait_for(r"E6H (ALL EXIT CODES AS EXPECTED|STOPPED)", since=start, timeout=5)
    assert r.matched and r.match["groups"] == ["STOPPED"] and r.screen.find("STOPPED") == (1, 4)
    g = scr.wait_gone("STOPPED", timeout=0.2)
    assert g.timed_out and not g.matched
    later(0.1, put, d, ["C:\\>"])
    assert scr.wait_gone("STOPPED", timeout=5).matched
    assert scr.wait_stable(ms=200, timeout=5).matched
    assert scr.wait_change(since=start, timeout=1).matched
    h = scr.history(since=start, limit=1)               # paged one version at a time
    assert [v.seq for v in h.versions] == [1, 2, 3] and [m.label for m in h.marks] == ["E6H start"]
    assert not h.truncated
    txt, png = scr.save_evidence(tmp_path / "trace", "E6H_end", r)
    assert png is None                                  # no frame in the store
    body = txt.read_text()
    assert body.startswith("wait result: matched") and "\nC:\\>\n" in body


def test_client_long_wait_is_split(served, monkeypatch):
    import screenclient
    from screenclient import Screen

    d, url = served
    monkeypatch.setattr(screenclient, "MAX_WAIT_S", 0.3)
    later(0.8, put, d, ["C:\\>", "late"])
    t0 = time.monotonic()
    r = Screen(url).wait_for("late", timeout=3)
    assert r.matched and 0.7 < time.monotonic() - t0 < 2 and r.elapsed_s > 0.7


def test_client_unreachable():
    from screenclient import Screen, ScreenUnavailable

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(ScreenUnavailable):
        Screen(f"http://127.0.0.1:{port}", timeout=1).wait_for("x", timeout=1)
