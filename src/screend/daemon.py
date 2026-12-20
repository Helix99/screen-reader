"""screend: owns the capture device, the preview window and the HTTP server. Runs as a desktop application
(one instance per session; closing the window quits) or headless with --no-preview.

Threads: the GLib/GTK main thread (capture control, watchdog, preview), GStreamer streaming threads (frames into
the FrameStore), the reader thread (recognition and screen versions, live.py), and the uvicorn thread (HTTP). The
HTTP side only reads plain attributes, FrameStore copies and published versions.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
import uuid

import gi
import numpy as np

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from . import __version__  # noqa: E402
from .config import Config  # noqa: E402
from .frames import FrameStore  # noqa: E402
from .image import cell_box, draw_grid, encode_png, scale_rgb, yuy2_to_rgb  # noqa: E402
from .live import LiveReader  # noqa: E402

log = logging.getLogger(__name__)

APP_ID = "local.screend.Screend"
MAX_HANG_RESTARTS = 5


MISSING = np.array([48, 0, 48], np.uint8)   # snapshot pixels the capture doesn't have (cropped or wrapped away)


def _draw_geometry(rgb: np.ndarray, g, colour=(0, 200, 255), alpha: float = 0.35) -> np.ndarray:
    """The calibrated cell grid blended onto the whole frame as captured."""
    out = rgb.astype(np.float32)
    c = np.array(colour, np.float32)
    h, w = rgb.shape[:2]
    xs = [x for x in (round(g.col_x0 + i * g.col_w) for i in range(g.cols + 1)) if 0 <= x < w]
    ys = [y for y in (round(g.row_y0 + j * g.row_h) for j in range(g.rows + 1)) if 0 <= y < h]
    if g.wrap is not None:
        ys += [y for y in (round(g.row_y0 + j * g.row_h + g.wrap.period) for j in range(3)) if 0 <= y < h]
    out[:, xs] = out[:, xs] * (1 - alpha) + c * alpha
    out[ys, :] = out[ys, :] * (1 - alpha) + c * alpha
    return out.astype(np.uint8)


def _draw_region_grid(rgb: np.ndarray, g, region, low) -> np.ndarray:
    """Cell grid on a region cut out by region_pixels, with low-confidence cells boxed in red."""
    top, left, bottom, right = region
    out = rgb.astype(np.float32)
    h, w = rgb.shape[:2]
    y_base = np.floor(g.row_y0 + top * g.row_h)
    x_base = np.floor(g.col_x0 + left * g.col_w)
    ys = [min(h - 1, int(round(g.row_y0 + r * g.row_h - y_base))) for r in range(top, bottom + 2)]
    xs = [min(w - 1, int(round(g.col_x0 + c * g.col_w - x_base))) for c in range(left, right + 2)]
    blue = np.array((0, 200, 255), np.float32)
    out[:, xs] = out[:, xs] * 0.65 + blue * 0.35
    out[ys, :] = out[ys, :] * 0.65 + blue * 0.35
    red = np.array((255, 64, 26), np.float32)
    for r, c in low:
        if top <= r <= bottom and left <= c <= right:
            y0, y1 = ys[r - top], ys[r - top + 1]
            x0, x1 = xs[c - left], xs[c - left + 1]
            for yy in (y0, y0 + 1, y1 - 1, y1):
                out[min(yy, h - 1), x0:x1 + 1] = red
            for xx in (x0, x0 + 1, x1 - 1, x1):
                out[y0:y1 + 1, min(xx, w - 1)] = red
    return out.astype(np.uint8)


def _fmt_uptime(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


class Daemon:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.boot_id = uuid.uuid4().hex
        self.started_mono = time.monotonic()
        self.store = FrameStore(cfg.width, cfg.height)
        self.capture = None
        self.preview = None
        self.overlay = None
        self.live: LiveReader | None = None
        self.profile_error: str | None = None
        self._unwrap_on = cfg.preview_unwrap
        self._highlights_on = True    # the dead area in magenta and red boxes on uncertain cells (h key)
        self._stopping = threading.Event()     # ends waits in progress when screend stops
        self.history_log = None
        if cfg.history_days > 0:
            from . import config
            from .historylog import HistoryLog

            self.history_log = HistoryLog(config.STATE_DIR, self.boot_id, cfg.history_days)
        self._server = None
        self._loop = None
        self._app = None
        self._exit_code = 0

    # ---- read side (any thread) ---------------------------------------------------------------------------------
    def status(self) -> dict:
        cap = self.capture
        state = cap.state if cap else "starting"
        age = self.store.age_ms()
        live = self.live
        cur = live.tracker.current if live else None
        return {
            "version": __version__,
            "boot_id": self.boot_id,
            "uptime_s": round(time.monotonic() - self.started_mono, 1),
            "state": state,
            "signal": state == "live",
            "fps": round(self.store.fps(), 2),
            "frames": self.store.frames,
            "last_frame_age_ms": None if age is None else round(age),
            "source": self.cfg.source,
            "device": self.cfg.device if self.cfg.source == "v4l2" else None,
            "capture": {"width": self.cfg.width, "height": self.cfg.height, "format": "YUY2",
                        "framerate": self.cfg.fps},
            "pipeline_restarts": cap.restarts if cap else 0,
            "last_error": cap.last_error if cap else None,
            "seq": cur.seq if cur else None,
            "mode": cur.mode if cur else None,
            "calibration": self._calibration(),
            "reader": None if live is None else {"reads": live.reads, "unchanged": live.skipped,
                                                 "last_error": live.last_error},
            "preview": self.preview is not None,
        }

    def _calibration(self) -> dict | None:
        prof = self.live.profile if self.live else None
        if prof is None:
            return {"profile": None, "error": self.profile_error} if self.profile_error else None
        g = prof.geometry
        return {"profile": prof.meta.get("name"), "created": prof.meta.get("created"),
                "glyphs": int((~np.isnan(prof.templates).any(axis=1)).sum()),
                "columns_not_visible": [int(c) for c in np.flatnonzero(~g.visible_cols())],
                "wrapped": g.wrap is not None}

    def screen_json(self, attrs: bool = False) -> dict:
        """The current screen version (docs/API.md "Screen"). LookupError(code, detail) when there is none."""
        cur = self._tracker().current
        if cur is None:
            raise LookupError("no_frame", "no screen has been read yet")
        return cur.to_json(attrs=attrs, cursor_visible=self.live.tracker.cursor_visible)

    def _tracker(self):
        """The version tracker, if screen reading is possible. LookupError(code, detail) otherwise."""
        if self.live is None or self.live.profile is None:
            raise LookupError("not_calibrated", self.profile_error or
                              "no calibration profile: show A:\\CALIB on the DOS PC and run `screend calibrate`")
        return self.live.tracker

    def wait(self, req) -> dict:
        """POST /v1/wait (blocks this worker thread)."""
        from . import waits

        tracker = self._tracker()
        result = waits.wait(tracker, req, stop=self._stopping)
        return result.to_json(attrs=req.attrs, cursor_visible=tracker.cursor_visible)

    def history(self, since: int, limit: int = 500, attrs: bool = False) -> dict:
        """GET /v1/history: versions from `since`, with marks in order."""
        tracker = self._tracker()
        versions, truncated = tracker.since(since)
        more = len(versions) > limit
        versions = versions[:limit]
        last = versions[-1].seq if more else tracker.seq
        items = [((v.seq, 0, v.time), v.to_json(attrs=attrs)) for v in versions]
        items += [((m.seq, 1, m.time), m.to_json()) for m in tracker.marks_between(since, last)]
        items.sort(key=lambda kv: kv[0])
        return {"history_truncated": truncated, "versions": [j for _, j in items], "more": more}

    def mark(self, label: str) -> dict:
        """POST /v1/mark: a label in the screen history (memory and disk)."""
        tracker = self._tracker()
        m = tracker.mark(label)
        if self.history_log:
            self.history_log.write(m.to_json(), m.time)
        return {"seq": m.seq, "time": m.to_json()["time"]}

    def calibrate(self, name: str) -> dict:
        """Learn a profile from the CALIB screen now showing, save it and start using it."""
        if self.live is None:
            raise LookupError("no_frame", "the reader is not running")
        result = self.live.calibrate(name)
        self.profile_error = None
        if self.overlay:
            GLib.idle_add(self._sync_overlay)
        return result

    def snapshot_png(self, region=None, scale: float = 1.0, overlay: bool = False
                     ) -> tuple[bytes, float, int | None] | None:
        """PNG of the newest frame (optionally a cell region, scaled, with the grid), the frame's wall time, and the
        screen version current when it was taken (None before any)."""
        cur = self.live.tracker.current if self.live else None
        seq = cur.seq if cur else None
        got = self.store.latest()
        if got is None:
            return None
        frame, wall = got
        rgb = yuy2_to_rgb(frame)
        prof = self.live.profile if self.live else None
        if prof is None:
            cols, rows = self.cfg.grid_cols, self.cfg.grid_rows
            if overlay:
                rgb = draw_grid(rgb, cols, rows)
            if region is not None:
                y0, x0, y1, x1 = cell_box(region, cols, rows, self.cfg.width, self.cfg.height)
                rgb = rgb[y0:y1, x0:x1]
            return encode_png(scale_rgb(rgb, scale)), wall, seq
        g = prof.geometry
        if region is None:   # the frame as captured
            if overlay:
                rgb = _draw_geometry(rgb, g)
            return encode_png(scale_rgb(rgb, scale)), wall, seq
        # a region in cells: cut out by the calibrated geometry, with row 0 put back together
        ys, xs, y_ok, x_ok = g.region_pixels(region, g.is_fresh(frame[:, 0::2]))
        out = rgb[ys][:, xs]
        out[~y_ok] = MISSING
        out[:, ~x_ok] = MISSING
        if overlay:
            cur = self.live.tracker.current
            low = [(d["row"], d["col"]) for d in cur.low] if cur else []
            out = _draw_region_grid(out, g, region, low)
        return encode_png(scale_rgb(out, scale)), wall, seq

    # ---- main thread --------------------------------------------------------------------------------------------
    def _footer_text(self) -> str:
        st = self.status()
        cal = st["calibration"]
        reading = (f"seq {st['seq']}  {st['mode']}" if st["seq"] is not None else "no screen read yet") \
            if cal and cal.get("profile") else "NOT CALIBRATED (run CALIB, then screend calibrate)"
        bits = [st["state"].replace("_", " ").upper(), reading, f"{st['fps']:5.1f} fps",
                f"{self.cfg.width}x{self.cfg.height} YUY2", f"frames {st['frames']}",
                f"restarts {st['pipeline_restarts']}", f"up {_fmt_uptime(st['uptime_s'])}",
                f"http://{self.cfg.host}:{self.cfg.port}"]
        if st["state"] != "live" and st["last_error"]:
            bits.append(st["last_error"])
        if cal and cal.get("profile") and self.live and not self.live.layout_ok:
            bits.insert(2, "NOT THE CALIBRATED LAYOUT: shown as captured")
        bits.append("[g grid  u unwrap  h highlights  s status  f fullscreen]")
        return "   ".join(bits)

    def _on_version(self, v) -> None:
        """Reader thread: a new screen version. The overlay is changed on the main thread."""
        if self.history_log:
            self.history_log.write(v.to_json(attrs=True), v.time)
        if self.overlay:
            GLib.idle_add(self._sync_overlay)

    def _preview_view(self) -> tuple:
        """(geometry to draw the grid and boxes by, unwrap?, shader uniforms). A signal that doesn't have the
        calibrated layout (a standard VGA mode) is shown as captured, with an even grid and no boxes."""
        from . import unwrap

        prof = self.live.profile if self.live else None
        g = prof.geometry if prof else None
        if g is not None and not self.live.layout_ok:
            g = None
        on = self._unwrap_on and g is not None
        return g, on, unwrap.uniforms(g if on else None, show_missing=self._highlights_on)

    def _sync_overlay(self) -> bool:
        g, on, uniforms = self._preview_view()
        if self.overlay.geometry is not g or self.overlay.unwrapped != on:
            self.overlay.set_geometry(g, unwrapped=on)
        if self.capture:
            self.capture.set_unwrap(uniforms)
        self.overlay.set_show_marks(self._highlights_on)
        cur = self.live.tracker.current if self.live else None
        self.overlay.set_marks([(d["row"], d["col"]) for d in cur.low] if cur and cur.signal and g is not None
                               else [])
        return GLib.SOURCE_REMOVE

    def _on_layout(self, _matches: bool) -> None:
        """Reader thread: the signal gained or lost the calibrated layout."""
        if self.overlay:
            GLib.idle_add(self._sync_overlay)

    def _start_reader(self) -> None:
        from . import profiles

        prof = None
        try:
            prof = profiles.load(self.cfg.profile or None)
            if prof is not None and (prof.geometry.width, prof.geometry.height) != (self.cfg.width,
                                                                                    self.cfg.height):
                raise ValueError(f"profile {prof.meta.get('name')!r} is for {prof.geometry.width}x"
                                 f"{prof.geometry.height} frames")
        except (OSError, ValueError, KeyError) as e:
            self.profile_error = f"could not load the calibration profile: {e}"
            log.error("%s", self.profile_error)
            prof = None
        if prof is None and not self.profile_error:
            log.warning("no calibration profile yet: screen reading is off until `screend calibrate`")
        elif prof is not None:
            log.info("calibration profile %r (%s)", prof.meta.get("name"), prof.meta.get("created"))
        self.live = LiveReader(self.store, lambda: self.capture.state if self.capture else "starting", prof,
                               max_hz=self.cfg.read_max_hz, history_s=self.cfg.history_window_s,
                               on_version=self._on_version, on_layout=self._on_layout)
        self.live.start()
        if self.overlay:
            self._sync_overlay()

    def _on_tick(self) -> None:
        if self.preview:
            self.preview.show_state(self.capture.state, self._footer_text())

    def _on_key(self, name: str) -> None:
        if name == "g" and self.overlay:
            log.info("grid overlay %s", "on" if self.overlay.toggle_grid() else "off")
        elif name == "u" and self.overlay:
            self._unwrap_on = not self._unwrap_on
            log.info("preview %s", "unwrapped" if self._unwrap_on else "as captured")
            self._sync_overlay()
        elif name == "h" and self.overlay:
            self._highlights_on = not self._highlights_on
            log.info("highlights (dead area, uncertain cells) %s", "on" if self._highlights_on else "off")
            self._sync_overlay()

    def _on_hang(self, why: str) -> None:
        # A v4l2 ioctl stuck in the kernel can't be cancelled from this process: start afresh in place (exec).
        n = int(os.environ.get("SCREEND_HANG_RESTARTS", "0")) + 1
        if n > MAX_HANG_RESTARTS:
            log.critical("%s; already restarted %d times, giving up", why, MAX_HANG_RESTARTS)
            logging.shutdown()
            os._exit(3)
        log.critical("%s: restarting screend (%d of %d)", why, n, MAX_HANG_RESTARTS)
        logging.shutdown()
        os.environ["SCREEND_HANG_RESTARTS"] = str(n)
        os.execv(sys.executable, [sys.executable, "-m", "screend", *sys.argv[1:]])

    def _quit(self) -> bool:
        log.info("stopping")
        if self._app:
            self._app.quit()
        elif self._loop:
            self._loop.quit()
        return GLib.SOURCE_REMOVE

    def _start_server(self) -> None:
        import uvicorn

        from .server import build_app

        config = uvicorn.Config(build_app(self), host=self.cfg.host, port=self.cfg.port,
                                log_level="warning", lifespan="off", access_log=False,
                                timeout_graceful_shutdown=2,  # waits in progress end with the stop event
                                ws="none")  # no websockets; avoids the system's older websockets package
        self._server = uvicorn.Server(config)
        t = threading.Thread(target=self._server.run, name="http", daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while not self._server.started:
            if not t.is_alive():
                raise RuntimeError(f"the HTTP server failed to start on {self.cfg.host}:{self.cfg.port} "
                                   f"(see the error above; port in use means another screend is running)")
            if time.monotonic() > deadline:
                raise RuntimeError(f"the HTTP server did not start on {self.cfg.host}:{self.cfg.port} within 5 s")
            time.sleep(0.02)
        self._server_thread = t
        log.info("HTTP API on http://%s:%d/v1/", self.cfg.host, self.cfg.port)

    def _start_capture(self) -> None:
        from .capture import Capture

        self.capture = Capture(self.cfg, self.store, self._on_hang, overlay=self.overlay,
                               get_xid=(lambda: self.preview.xid) if self.preview else None,
                               on_tick=self._on_tick)
        if self.overlay and self.live:
            self.capture.set_unwrap(self._preview_view()[2])
        self.capture.start()
        log.info("screend %s running (source %s, preview %s)", __version__, self.cfg.source,
                 "on" if self.preview else "off")

    def _shutdown(self) -> None:
        log.info("shutting down")
        self._stopping.set()
        if self.live:
            self.live.stop()
        if self.capture:
            self.capture.stop()
        if self._server:
            self._server.should_exit = True
            self._server_thread.join(timeout=3)
        if self.history_log:
            self.history_log.close()

    # ---- desktop application ------------------------------------------------------------------------------------
    def _on_activate(self, app) -> None:
        """First launch: build everything. Later launches (from the menu again) only raise the window."""
        if self.preview:
            self.preview.present()
            return
        from gi.repository import Gtk

        from .overlay import Overlay
        from .preview import PreviewWindow

        try:
            self._start_server()
        except RuntimeError as e:
            log.error("%s", e)
            dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                                    text="screend could not start")
            dlg.format_secondary_text(str(e))
            dlg.run()
            dlg.destroy()
            self._exit_code = 2
            return  # no window: the application ends
        w = self.cfg.window
        self.overlay = Overlay(self.cfg.width, self.cfg.height, self.cfg.grid_cols, self.cfg.grid_rows,
                               self.cfg.overlay_grid)
        self.preview = PreviewWindow(app, w.x, w.y, w.width, w.height, self.cfg.overlay_status, self._on_key)
        while Gtk.events_pending():  # realise the video area so its xid exists before the sink asks
            Gtk.main_iteration()
        self._start_reader()
        self._start_capture()

    def run(self) -> int:
        Gst.init(None)
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)
        if not self.cfg.preview:
            self._loop = GLib.MainLoop()
            try:
                self._start_server()
            except RuntimeError as e:
                log.error("%s", e)
                return 2
            self._start_reader()
            self._start_capture()
            try:
                self._loop.run()
            finally:
                self._shutdown()
            return 0

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gio, Gtk

        ok, _ = Gtk.init_check(None)
        if not ok:
            log.error("no display for the preview window (DISPLAY=%r); use --no-preview to run without it",
                      os.environ.get("DISPLAY"))
            return 2
        GLib.set_prgname("screend")  # WM_CLASS, matches StartupWMClass in the menu entry
        GLib.set_application_name("screend")
        # One instance per desktop session: a second launch activates the first (raises its window) and exits.
        self._app = Gtk.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self._app.connect("activate", self._on_activate)
        try:
            status = self._app.run(None)
        finally:
            self._shutdown()
        return self._exit_code or status
