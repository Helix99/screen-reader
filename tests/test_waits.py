"""Waiting on the screen (waits.py, docs/API.md POST /v1/wait), on synthetic screens fed to a Tracker."""

import threading
import time

import pytest

from screend import waits
from screend.versions import Tracker
from screend.waits import WaitError, WaitRequest, search, wait

from .test_versions import screen


def put(t: Tracker, lines, **kw):
    """Publish a screen (two identical frames), with the real clock."""
    sc = screen(lines, **kw)
    t.update(sc)
    return t.update(sc)


def req(**kw) -> WaitRequest:
    r = WaitRequest(**kw)
    r.validate()
    return r


def later(delay: float, fn, *args, **kw):
    th = threading.Timer(delay, fn, args, kw)
    th.start()
    return th


@pytest.fixture
def t():
    t = Tracker()
    put(t, ["C:\\>"])
    return t


# ---- requests -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("body,code", [
    ({}, "bad_request"),
    ({"until": "soon"}, "bad_request"),
    ({"until": "match"}, "bad_request"),
    ({"until": "match", "pattern": "("}, "bad_pattern"),
    ({"until": "match", "pattern": "x", "flags": "s"}, "bad_request"),
    ({"until": "match", "pattern": "x", "timeout_s": 601}, "bad_request"),
    ({"until": "match", "pattern": "x", "region": [0, 0, 1]}, "bad_region"),
    ({"until": "stable", "since": "5"}, "bad_request"),
    ({"until": "stable", "colour": 1}, "bad_request"),
])
def test_bad_requests(body, code):
    with pytest.raises(WaitError) as e:
        WaitRequest.from_json(body)
    assert e.value.code == code


def test_region_outside_the_screen(t):
    with pytest.raises(WaitError) as e:
        wait(t, req(until="match", pattern="x", region=[0, 0, 25, 79], timeout_s=0))
    assert e.value.code == "bad_region"


# ---- search -------------------------------------------------------------------------------------------------------

def test_search_positions_rows_and_regions(t):
    v = put(t, ["", "  E6H START", "  done"])
    f, maybe = search(v, req(until="match", pattern=r"START\n\s*done"))
    assert f.row == 1 and f.col == 6 and f.certain and not maybe
    f, _ = search(v, req(until="match", pattern=r"^\s*done$", flags="m"))
    assert (f.row, f.col) == (2, 0)
    assert search(v, req(until="match", pattern="E6H", region=[2, 0, 24, 79]))[0] is None
    f, _ = search(v, req(until="match", pattern=r"^E6H (\w+)", region=[1, 2, 1, 40]))
    assert (f.row, f.col, f.groups) == (1, 2, ["START"])


def test_match_through_a_low_confidence_cell_is_uncertain(t):
    v = put(t, ["FILE.TXT"], unsure=[((0, 1), "l")])
    f, maybe = search(v, req(until="match", pattern="FILE"))
    assert f is not None and not f.certain and not maybe   # (maybe: matches with the runner-ups)
    f, _ = search(v, req(until="match", pattern="TXT"))
    assert f.certain                                    # the doubtful cell is elsewhere
    f, maybe = search(v, req(until="match", pattern="FlLE"))
    assert f is None and maybe                          # absent as read, present if the runner-up is right


def test_unreadable_column(t):
    sc = screen(["x" * 76 + " OK"])                     # "OK" in columns 77-78
    sc.codes[:, 79] = -1
    t.update(sc)
    v = t.update(sc)
    assert search(v, req(until="match", pattern="OK"))[0].certain
    f, maybe = search(v, req(until="match", pattern="OK$", flags="m"))
    assert not f.certain                                # column 79 might continue the row
    f, maybe = search(v, req(until="match", pattern="OK."))
    assert f is None and maybe                          # column 79 could hold any character


# ---- waiting ------------------------------------------------------------------------------------------------------

def test_match_now_and_timeout(t):
    r = wait(t, req(until="match", pattern=r"C:\\>", timeout_s=1))
    assert r.result == "matched" and r.found.seq == 1 and r.elapsed_s < 0.2
    r = wait(t, req(until="match", pattern="nothing", timeout_s=0.3))
    assert r.result == "timeout" and r.version.seq == 1 and 0.25 < r.elapsed_s < 1


def test_match_arrives_later(t):
    later(0.2, put, t, ["C:\\>", "XFER START"])
    r = wait(t, req(until="match", pattern="XFER START", timeout_s=5))
    assert r.result == "matched" and r.found.row == 1 and 0.15 < r.elapsed_s < 2


def test_match_since_finds_text_already_gone(t):
    start = t.seq
    put(t, ["C:\\>", "E6H STOPPED"])
    put(t, ["C:\\>"])
    r = wait(t, req(until="match", pattern="STOPPED", since=start, timeout_s=0))
    assert r.result == "matched" and r.found.seq == 2 and r.version.seq == 3
    assert wait(t, req(until="match", pattern="STOPPED", timeout_s=0)).result == "timeout"


def test_history_truncated():
    t = Tracker(history_s=10)
    for i in range(3):
        sc = screen([f"step {i}"])
        t.update(sc, mono=i * 20.0)
        t.update(sc, mono=i * 20.0)
    r = wait(t, req(until="match", pattern="step", since=1, timeout_s=0))
    assert r.history_truncated and r.found.seq == 3


def test_uncertain_match_waits_for_a_certain_one(t, monkeypatch):
    monkeypatch.setattr(waits, "UNCERTAIN_GRACE_S", 2.0)
    put(t, ["FILE"], unsure=[((0, 1), "l")])
    later(0.3, put, t, ["FILE"])
    r = wait(t, req(until="match", pattern="FILE", timeout_s=5))
    assert r.result == "matched" and r.found.seq == 3


def test_uncertain_match_reported_after_the_grace(t, monkeypatch):
    monkeypatch.setattr(waits, "UNCERTAIN_GRACE_S", 0.3)
    put(t, ["FILE"], unsure=[((0, 1), "l")])
    r = wait(t, req(until="match", pattern="FILE", timeout_s=5))
    assert r.result == "uncertain" and r.found.text == "FILE" and 0.25 < r.elapsed_s < 1


def test_absent_only_as_read_is_uncertain_at_the_timeout(t):
    put(t, ["FlLE"], unsure=[((0, 1), "I")])
    assert wait(t, req(until="match", pattern="FILE", timeout_s=0.1)).result == "uncertain"


def test_gone(t):
    put(t, ["Please wait..."])
    later(0.2, put, t, ["Done"])
    r = wait(t, req(until="gone", pattern="Please wait", timeout_s=5))
    assert r.result == "matched" and r.version.lines()[0].startswith("Done")
    # absent as read, but a doubtful cell could make it present
    put(t, ["Please wajt"], unsure=[((0, 9), "i")])
    assert wait(t, req(until="gone", pattern="Please wait", timeout_s=0.2)).result == "uncertain"


def test_stable(t):
    stop = threading.Event()

    def churn():
        i = 0
        while not stop.is_set() and i < 10:
            put(t, [f"count {i}"])
            i += 1
            time.sleep(0.05)
    th = threading.Thread(target=churn)
    th.start()
    time.sleep(0.02)
    r = wait(t, req(until="stable", stable_ms=300, timeout_s=5))
    stop.set()
    th.join()
    assert r.result == "matched" and r.version.lines()[0].startswith("count 9")
    assert time.monotonic() - r.version.mono >= 0.3
    assert wait(t, req(until="stable", stable_ms=5000, timeout_s=0.2)).result == "timeout"


def test_change(t):
    assert wait(t, req(until="change", timeout_s=0.2)).result == "timeout"
    later(0.1, put, t, ["C:\\>DIR"])
    r = wait(t, req(until="change", timeout_s=5))
    assert r.result == "matched" and r.version.seq == 2
    assert wait(t, req(until="change", since=1, timeout_s=0)).result == "matched"


def test_no_signal(t):
    later(0.1, t.signal_lost)
    r = wait(t, req(until="match", pattern="never", timeout_s=5, fail_on_no_signal=True))
    assert r.result == "no_signal" and r.elapsed_s < 1
    # a no-signal version holds the old text: it is not matched again, nor counted as gone
    assert wait(t, req(until="gone", pattern="C:", timeout_s=0.1)).result == "timeout"


def test_wait_before_any_version():
    t = Tracker()
    later(0.1, put, t, ["READY"])
    assert wait(t, req(until="match", pattern="READY", timeout_s=5)).result == "matched"


def test_stop_ends_a_wait(t):
    stop = threading.Event()
    later(0.2, stop.set)
    r = wait(t, req(until="match", pattern="never", timeout_s=60), stop=stop)
    assert r.result == "timeout" and r.elapsed_s < 1.5


def test_result_json(t):
    r = wait(t, req(until="match", pattern="C:", timeout_s=0))
    j = r.to_json(attrs=False, cursor_visible=None)
    assert j["result"] == "matched" and j["seq"] == 1 and j["history_truncated"] is False
    assert j["match"] == {"seq": 1, "row": 0, "col": 0, "text": "C:", "groups": []}
    assert j["screen"]["lines"][0].startswith("C:\\>")
