"""The GStreamer capture pipeline, its watchdog and its rebuilds.

    source ─► tee ─┬─► queue(leaky, 1) ─► glupload ─► glcolorconvert ─► glshader ─► overlaycomposition ─► glimagesink
                   │      (preview, all on the GPU: the shader unwraps the picture, unwrap.py; no Python per frame
                   │       except the overlay draw signal)
                   └─► queue(leaky, 1) ─► appsink(drop, 1) ─► FrameStore         (raw frames for the API / recogniser)

All methods except _on_new_sample and _on_sync_message run in the GLib main thread.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import GLib, Gst, GstVideo  # noqa: E402

from . import unwrap  # noqa: E402
from .config import Config  # noqa: E402
from .frames import FrameStore, Watchdog  # noqa: E402

log = logging.getLogger(__name__)

TICK_MS = 100
ERROR_RESTART_MS = 1000  # after a pipeline error, give a USB device that just reset a moment to come back


def _leaky_queue(name: str) -> str:
    return f"queue name={name} max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream"


def pipeline_description(cfg: Config, preview: bool) -> str:
    w, h, fps = cfg.width, cfg.height, cfg.fps
    caps = f"video/x-raw,format=YUY2,width={w},height={h},framerate={fps}/1"
    if cfg.source == "v4l2":
        src = f'v4l2src name=src device="{cfg.device}" ! {caps}'
    elif cfg.source == "test":
        src = f"videotestsrc name=src is-live=true pattern=smpte ! {caps}"
    else:
        path = cfg.source[len("file:"):]
        src = (f'filesrc name=src location="{path}" blocksize={w * h * 2} num-buffers=1 '
               f"! rawvideoparse width={w} height={h} format=yuy2 framerate={fps}/1 "
               f"! imagefreeze is-live=true ! {caps}")
    parts = [f"{src} ! tee name=t"]
    if preview:
        parts.append(f"t. ! {_leaky_queue('q_view')} ! glupload ! glcolorconvert ! glshader name=unwrap "
                     f"! overlaycomposition name=ovl "
                     f"! glimagesink name=view sync=false force-aspect-ratio=true handle-events=false")
    parts.append(f"t. ! {_leaky_queue('q_read')} "
                 f"! appsink name=frames emit-signals=true max-buffers=1 drop=true sync=false")
    return " ".join(parts)


class Capture:
    """States: starting, live, no_signal (from the watchdog), restarting, device_missing."""

    def __init__(self, cfg: Config, store: FrameStore, on_hang: Callable[[str], None], *,
                 overlay=None, get_xid: Callable[[], int | None] | None = None,
                 on_tick: Callable[[], None] | None = None):
        self.cfg = cfg
        self.store = store
        self.on_hang = on_hang
        self.overlay = overlay
        self.get_xid = get_xid
        self.on_tick = on_tick or (lambda: None)
        self.preview = overlay is not None
        self.watchdog = Watchdog(cfg.no_signal_ms / 1000, cfg.restart_after_s, cfg.restart_backoff_max_s)
        self.pipeline: Gst.Pipeline | None = None
        self.state = "starting"
        self.restarts = 0
        self.last_error: str | None = None
        self._built_at = 0.0
        self._restart_timer: int | None = None
        self._tick_id: int | None = None
        self._unwrap = dict(unwrap.OFF)

    # ---- lifecycle ----------------------------------------------------------------------------------------------
    def start(self) -> None:
        self._tick_id = GLib.timeout_add(TICK_MS, self._tick)
        self._bring_up()

    def stop(self) -> None:
        for attr in ("_tick_id", "_restart_timer"):
            sid = getattr(self, attr)
            if sid is not None:
                GLib.source_remove(sid)
                setattr(self, attr, None)
        self._teardown()

    def restart(self, reason: str, delay_ms: int = 200) -> None:
        """Tear down now, bring up once after delay_ms. Calls while a restart is pending are ignored."""
        if self._restart_timer is not None:
            return
        log.warning("rebuilding the capture pipeline in %d ms: %s", delay_ms, reason)
        self.restarts += 1
        self._teardown()
        self._set_state("restarting")
        self._restart_timer = GLib.timeout_add(delay_ms, self._delayed_bring_up)

    def set_unwrap(self, uniforms: dict[str, float]) -> None:
        """New shader uniforms for the preview (unwrap.uniforms); applied from the next frame."""
        if uniforms == self._unwrap:
            return
        self._unwrap = dict(uniforms)
        pipe = self.pipeline
        if pipe is not None and self.preview:
            pipe.get_by_name("unwrap").set_property(
                "uniforms", Gst.Structure.new_from_string(unwrap.structure_string(self._unwrap)))

    def _delayed_bring_up(self) -> bool:
        self._restart_timer = None
        self._bring_up()
        return False

    def _device_present(self) -> bool:
        return self.cfg.source != "v4l2" or os.path.exists(self.cfg.device)

    def _bring_up(self) -> None:
        if not self._device_present():
            self._set_state("device_missing")
            return
        desc = pipeline_description(self.cfg, self.preview)
        log.debug("pipeline: %s", desc)
        try:
            pipe = Gst.parse_launch(desc)
        except GLib.Error as e:
            self._error(f"the pipeline did not build: {e.message}")
            self.restart("the pipeline did not build", int(self.watchdog.next_gap() * 1000))
            return
        pipe.get_by_name("frames").connect("new-sample", self._on_new_sample)
        if self.preview:
            pipe.get_by_name("ovl").connect("draw", self.overlay.on_draw)
            shader = pipe.get_by_name("unwrap")
            shader.set_property("fragment", unwrap.FRAGMENT)
            shader.set_property("uniforms", Gst.Structure.new_from_string(unwrap.structure_string(self._unwrap)))
        bus = pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        bus.enable_sync_message_emission()
        bus.connect("sync-message::element", self._on_sync_message)
        self.pipeline = pipe
        self._built_at = time.monotonic()
        self.watchdog.reset(self._built_at)
        self._set_state("starting")
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._error("the pipeline would not start")
            self.restart("the pipeline would not start", ERROR_RESTART_MS)

    def _teardown(self) -> None:
        pipe, self.pipeline = self.pipeline, None
        if pipe is None:
            return
        bus = pipe.get_bus()
        bus.remove_signal_watch()
        bus.disable_sync_message_emission()
        # set_state(NULL) can block for ever on a hung device. Run it in a thread and give up after stop_timeout_s.
        done = threading.Event()

        def to_null():
            pipe.set_state(Gst.State.NULL)
            done.set()

        threading.Thread(target=to_null, name="pipeline-stop", daemon=True).start()
        if not done.wait(self.cfg.stop_timeout_s):
            self.on_hang(f"the capture pipeline did not stop within {self.cfg.stop_timeout_s:.0f} s")

    # ---- streaming threads --------------------------------------------------------------------------------------
    def _on_new_sample(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                self.store.put(info.data)
            except ValueError as e:  # wrong size: caps changed under us
                log.error("%s", e)
            finally:
                buf.unmap(info)
        return Gst.FlowReturn.OK

    def _on_sync_message(self, _bus, msg) -> None:
        if GstVideo.is_video_overlay_prepare_window_handle_message(msg) and self.get_xid:
            xid = self.get_xid()
            if xid:
                msg.src.set_window_handle(xid)

    # ---- main thread --------------------------------------------------------------------------------------------
    def _on_message(self, _bus, msg) -> None:
        t = msg.type
        if t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            self._error(f"{msg.src.get_name()}: {err.message}")
            log.debug("debug: %s", dbg)
            self.restart("pipeline error", ERROR_RESTART_MS)
        elif t == Gst.MessageType.EOS:
            self.restart("end of stream", ERROR_RESTART_MS)
        elif t == Gst.MessageType.WARNING:
            w, _ = msg.parse_warning()
            log.warning("%s: %s", msg.src.get_name(), w.message)

    def _error(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.last_error = f"{text} ({stamp})"
        log.error("%s", text)

    def _set_state(self, state: str) -> None:
        if state != self.state:
            log.info("capture state: %s -> %s", self.state, state)
            self.state = state

    def _tick(self) -> bool:
        try:
            self._tick_inner()
        except Exception:  # the watchdog must never die
            log.exception("watchdog tick failed")
        try:
            self.on_tick()
        except Exception:
            log.exception("tick callback failed")
        return True

    def _tick_inner(self) -> None:
        if self._restart_timer is not None:
            return  # a rebuild is scheduled
        now = time.monotonic()
        if not self._device_present():
            if self.state != "device_missing":
                self._error(f"capture device {self.cfg.device} is missing")
                self._teardown()
                self._set_state("device_missing")
            return
        if self.state == "device_missing" or self.pipeline is None:
            self.restart("the capture device is present again", ERROR_RESTART_MS)
            return
        last = self.store.last_frame_mono
        if last is not None and last >= self._built_at:
            self.watchdog.frame(last)
        if self.watchdog.tick(now) == "restart":
            self.restart(f"no frames for {now - max(self._built_at, last or 0.0):.1f} s")
            return
        self._set_state(self.watchdog.state)
