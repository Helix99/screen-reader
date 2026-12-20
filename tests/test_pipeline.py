"""The real GStreamer pipeline, headless, on a saved frame: no capture hardware needed."""

import threading
import time
from pathlib import Path

import numpy as np
import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from screend.capture import Capture, pipeline_description  # noqa: E402
from screend.config import Config  # noqa: E402
from screend.frames import FrameStore  # noqa: E402

FRAME = Path(__file__).parent / "frames" / "freedos_boot_lenovo.yuyv"

pytestmark = pytest.mark.gst


def test_descriptions_parse():
    Gst.init(None)
    for src in ("test", f"file:{FRAME}"):
        for preview in (False, True):
            Gst.parse_launch(pipeline_description(Config(source=src), preview))


def test_v4l2_description_uses_fixed_caps():
    d = pipeline_description(Config(), False)
    assert 'device="/dev/v4l/by-id/usb-VXIS_Inc_FHD_Capture-video-index0"' in d
    assert "format=YUY2,width=1920,height=1080,framerate=60/1" in d
    assert "glimagesink" not in d


def run_loop(seconds: float, setup):
    Gst.init(None)
    loop = GLib.MainLoop()
    ctx = setup()
    GLib.timeout_add(int(seconds * 1000), lambda: (loop.quit(), False)[1])
    loop.run()
    return ctx


def test_file_source_runs_live_at_60fps():
    cfg = Config(source=f"file:{FRAME}", preview=False)
    store = FrameStore(cfg.width, cfg.height)
    hangs = []

    def setup():
        cap = Capture(cfg, store, hangs.append)
        cap.start()
        return cap

    cap = run_loop(2.0, setup)
    state, fps = cap.state, store.fps()
    cap.stop()
    assert not hangs
    assert state == "live"
    assert 50 <= fps <= 65
    frame, _ = store.latest()
    assert (frame.ravel() == np.fromfile(FRAME, np.uint8)).all()


def test_missing_device_is_reported_and_not_built(tmp_path):
    cfg = Config(source="v4l2", device=str(tmp_path / "video-missing"), preview=False)
    store = FrameStore(cfg.width, cfg.height)

    def setup():
        cap = Capture(cfg, store, lambda why: None)
        cap.start()
        return cap

    cap = run_loop(0.5, setup)
    cap.stop()
    assert cap.state == "device_missing" and cap.pipeline is None
