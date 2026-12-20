from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient

from screend.config import Config
from screend.daemon import Daemon
from screend.server import build_app

from .test_image import decode_png

FRAMES = Path(__file__).parent / "frames"


@pytest.fixture
def daemon():
    d = Daemon(Config(source="test", preview=False))
    return d


@pytest.fixture
def client(daemon):
    return TestClient(build_app(daemon))


def load_frame(d: Daemon):
    d.store.put(np.fromfile(FRAMES / "freedos_boot_lenovo.yuyv", np.uint8))


def test_status_before_frames(client):
    st = client.get("/v1/status").json()
    assert st["state"] == "starting" and st["signal"] is False and st["frames"] == 0
    assert st["capture"] == {"width": 1920, "height": 1080, "format": "YUY2", "framerate": 60}


def test_snapshot_without_frame_is_503(client):
    r = client.get("/v1/snapshot.png")
    assert r.status_code == 503 and r.json()["error"] == "no_frame"


def test_full_snapshot(client, daemon):
    load_frame(daemon)
    r = client.get("/v1/snapshot.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.headers["x-screend-time"].endswith("Z")
    assert decode_png(r.content).shape == (1080, 1920, 3)


def test_region_and_scale(client, daemon):
    load_frame(daemon)
    r = client.get("/v1/snapshot.png", params={"region": "9,27,9,31", "scale": "0.5"})
    assert r.status_code == 200
    assert decode_png(r.content).shape == (21, 60, 3)  # 43 x 120 px region (row 9: y 389..432), halved


def test_overlay_draws_grid(client, daemon):
    load_frame(daemon)
    plain = decode_png(client.get("/v1/snapshot.png").content)
    grid = decode_png(client.get("/v1/snapshot.png", params={"overlay": "1"}).content)
    assert (grid[540, 24] != plain[540, 24]).any()


@pytest.mark.parametrize("params,code", [
    ({"region": "1,2,3"}, "bad_region"),
    ({"region": "a,b,c,d"}, "bad_region"),
    ({"region": "0,0,25,79"}, "bad_region"),
    ({"scale": "2"}, "bad_request"),
    ({"scale": "x"}, "bad_request"),
])
def test_bad_requests(client, daemon, params, code):
    load_frame(daemon)
    r = client.get("/v1/snapshot.png", params=params)
    assert r.status_code == 400 and r.json()["error"] == code


def test_unknown_path_is_json_404(client):
    r = client.get("/v1/keys")
    assert r.status_code == 404 and r.json()["error"] == "not_found"


# ---- screen reading: calibrate from CALIB frames, then read (no hardware: frames are put into the store) ----------

def frame_bytes(name: str) -> np.ndarray:
    return np.fromfile(FRAMES / f"{name}.yuyv", np.uint8)


@pytest.fixture
def reading(monkeypatch, tmp_path):
    """A daemon with a live reader driven by hand, profiles in a temporary state directory."""
    import threading

    from screend import config
    from screend.live import LiveReader

    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    d = Daemon(Config(source="test", preview=False))
    d.live = LiveReader(d.store, lambda: "live", None)
    feeding = {"frames": None, "stop": threading.Event()}

    def feed():  # keeps putting the chosen frames, as the capture would
        i = 0
        while not feeding["stop"].is_set():
            fs = feeding["frames"]
            if fs:
                d.store.put(fs[i % len(fs)])
                i += 1
            feeding["stop"].wait(1 / 60)

    t = threading.Thread(target=feed, daemon=True)
    t.start()
    yield d, TestClient(build_app(d)), feeding
    feeding["stop"].set()
    t.join()


def test_screen_needs_calibration(reading):
    _, client, _ = reading
    r = client.get("/v1/screen")
    assert r.status_code == 503 and r.json()["error"] == "not_calibrated"
    assert client.get("/v1/status").json()["calibration"] is None


def test_calibrate_refuses_another_screen(reading):
    _, client, feeding = reading
    feeding["frames"] = [frame_bytes("dosmenu_adapter2_cursor_off")]
    r = client.post("/v1/calibrate", json={"name": "default"})
    assert r.status_code == 422 and r.json()["error"] == "not_calibrated"


def test_calibrate_then_read(reading, tmp_path):
    d, client, feeding = reading
    feeding["frames"] = [frame_bytes("calib_v1_adapter2_fresh"), frame_bytes("calib_v1_adapter2_stale")]
    r = client.post("/v1/calibrate", json={"name": "default"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["check"]["wrong"] == 0 and body["check"]["columns_not_visible"] == [79]
    assert (tmp_path / "profiles" / "current").read_text().strip() == "default"
    assert len(list((tmp_path / "profiles" / "default").glob("calib-*.yuyv"))) == 2   # one fresh, one stale

    feeding["frames"] = [frame_bytes("dosmenu_adapter2_cursor_on")]
    n = -1
    for _ in range(200):  # drive the reader by hand until a version is published
        n = d.live._step(n)
        if d.live.tracker.current is not None:
            break
    s = client.get("/v1/screen", params={"attrs": "1"}).json()
    want = (FRAMES / "dosmenu_adapter2.txt").read_text().split("\n")[:25]
    assert [x.rstrip() for x in s["lines"]] == [w.rstrip() for w in want]
    assert s["signal"] and s["mode"]["name"] == "dos80x25" and s["low_confidence"] == []
    assert s["mode"]["unreadable_cols"] == [79]
    assert s["cursor"] == {"row": 11, "col": 15, "visible": True}
    assert {"row": 4, "col": 5, "len": 47, "fg": "white", "bg": "lightgray"} in s["attrs"]
    st = client.get("/v1/status").json()
    assert st["seq"] == s["seq"] and st["calibration"]["profile"] == "default"

    png = decode_png(client.get("/v1/snapshot.png", params={"region": "0,0,1,9"}).content)
    assert png.shape[0] == pytest.approx(2 * 36.17, abs=2) and png.shape[1] == pytest.approx(10 * 24.04, abs=2)
    assert (png[0] == [48, 0, 48]).all()   # the strip line the capture doesn't hold is marked, not made up
