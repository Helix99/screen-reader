"""The live reader: a thread that recognises the newest frame and feeds the version tracker.

It reads at most max_hz frames a second. A frame whose pixels match the last one read is not recognised again: the
last result is fed to the tracker instead, so a still screen costs a few milliseconds a frame. "Match" allows for
the capture's frame-to-frame noise, measured at up to ~60 luma levels on a few pixels of a still CALIB screen; the
smallest real change (a cursor blink, a full stop) moves dozens of pixels by more than 80. The fully black frames the capture sends for about a second after
it locks onto the signal are skipped.

It also tells whether the signal still has the calibrated layout (unwrap.matches): when the PC shows a standard VGA
mode instead of the DOS text mode, the preview shows the frame as captured rather than unwrapping it. The answer
changes only after LAYOUT_FRAMES frames in a row disagree with it.
"""

from __future__ import annotations

import logging
import threading
import time

import numpy as np

from . import profiles, unwrap
from .frames import FrameStore
from .recognise import Profile, Reader, Screen
from .versions import Tracker

log = logging.getLogger(__name__)

PIXEL_CHANGE = 80        # luma levels
MIN_CHANGED = 8          # pixels that must change by more than that
LAYOUT_FRAMES = 3        # frames in a row before the layout is taken to have changed
BLACK_MAX = 8            # a frame whose luma never exceeds this is the capture re-locking, not the screen


def is_black(frame: np.ndarray) -> bool:
    return int(frame[::4, 0::8].max()) <= BLACK_MAX


class LiveReader:
    def __init__(self, store: FrameStore, state, profile: Profile | None, *, max_hz: float = 30.0,
                 history_s: float = 1800.0, on_version=None, on_layout=None):
        """state(): the capture state ("live", "no_signal", ...). on_version(version) and on_layout(matches) are
        called from this thread."""
        self.store = store
        self.state = state
        self.max_hz = max_hz
        self.on_version = on_version
        self.on_layout = on_layout
        self.layout_ok = True            # the signal has the calibrated layout (or looks as if it could)
        self._layout_votes = 0
        self.tracker = Tracker(history_s=history_s)
        self.profile: Profile | None = None
        self._reader: Reader | None = None
        self._regions: list[tuple[int, int]] = []
        self.set_profile(profile)
        self.reads = 0
        self.skipped = 0
        self.last_screen: Screen | None = None
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def set_profile(self, profile: Profile | None) -> None:
        """Swap the profile (any thread). The next frame is read with it from scratch."""
        reader = Reader(profile) if profile is not None else None
        regions = []
        if profile is not None:
            g = profile.geometry
            regions.append((0, int(np.ceil(g.active_bottom))))
            if g.wrap is not None:
                regions.append((int(g.wrap.strip_top), int(g.wrap.stale_end) - 4))  # not the ringing at its end
        self._reader, self._regions, self.profile = reader, regions, profile
        self._prev_luma = None
        self._layout_votes = 0
        if not self.layout_ok:
            self.layout_ok = True
            if self.on_layout:
                self.on_layout(True)

    def _check_layout(self, luma: np.ndarray) -> None:
        prof = self.profile
        if prof is None:
            return
        if unwrap.matches(prof.geometry, luma) == self.layout_ok:
            self._layout_votes = 0
            return
        self._layout_votes += 1
        if self._layout_votes >= LAYOUT_FRAMES:
            self._layout_votes = 0
            self.layout_ok = not self.layout_ok
            log.info("signal %s the calibrated layout", "has" if self.layout_ok else "no longer has")
            if self.on_layout:
                self.on_layout(self.layout_ok)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _changed(self, luma: np.ndarray) -> bool:
        prev = self._prev_luma
        if prev is None:
            return True
        for y0, y1 in self._regions:
            d = np.abs(luma[y0:y1].astype(np.int16) - prev[y0:y1].astype(np.int16))
            if np.count_nonzero(d > PIXEL_CHANGE) >= MIN_CHANGED:
                return True
        return False

    def _run(self) -> None:
        last_n = -1
        period = 1.0 / self.max_hz
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                last_n = self._step(last_n)
            except Exception as e:  # keep reading: one bad frame must not stop the reader
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("recognition failed")
            time.sleep(max(0.002, period - (time.monotonic() - t0)))

    def _step(self, last_n: int) -> int:
        state = self.state()
        if state != "live":
            if state in ("no_signal", "device_missing") and self.tracker.signal_lost() is not None \
                    and self.on_version:
                self.on_version(self.tracker.current)
            self._prev_luma = None
            return last_n
        reader = self._reader
        if reader is None or self.store.frames == last_n:
            return last_n
        n = self.store.frames
        got = self.store.latest()
        if got is None:
            return last_n
        frame, wall = got
        if is_black(frame):
            return n
        luma = frame[:, 0::2]
        self._check_layout(luma)
        if self._changed(luma) or self.last_screen is None:
            screen = reader.read(frame)
            self.reads += 1
            self._prev_luma = luma.copy()
            self.last_screen = screen
        else:
            screen = self.last_screen
            self.skipped += 1
        v = self.tracker.update(screen, wall, time.monotonic())
        if v is not None and self.on_version:
            self.on_version(v)
        return n

    # ---- calibration (called from an HTTP worker thread) --------------------------------------------------------

    def collect(self, n: int = 8, timeout_s: float = 3.0) -> list[np.ndarray]:
        """The next n distinct non-black frames."""
        frames, seen = [], self.store.frames
        deadline = time.monotonic() + timeout_s
        while len(frames) < n and time.monotonic() < deadline:
            if self.store.frames != seen:
                seen = self.store.frames
                got = self.store.latest()
                if got is not None and not is_black(got[0]):
                    frames.append(got[0])
            time.sleep(0.004)
        return frames

    def calibrate(self, name: str, n: int = 8) -> dict:
        frames = self.collect(n)
        if len(frames) < 2:
            raise LookupError("no frames from the capture")
        prof, check = profiles.calibrate(frames, name)
        # keep one frame of each kind (fresh and stale strip) for learning again later
        g = prof.geometry
        kept, kinds = [], set()
        for f in frames:
            k = g.is_fresh(f[:, 0::2])
            if k not in kinds:
                kinds.add(k)
                kept.append(f)
        where = profiles.save(prof, kept)
        self.set_profile(prof)
        log.info("calibrated profile %r from %d frames: %s", name, len(frames), check)
        return {"profile": name, "path": str(where), "frames": len(frames), "check": check,
                "geometry": g.to_dict()}
