"""The latest frame, frame-rate measurement and the no-signal watchdog. No GStreamer here, so it is unit-testable."""

from __future__ import annotations

import collections
import threading
import time

import numpy as np


class FrameStore:
    """Holds a copy of the newest YUY2 frame. Written by the GStreamer streaming thread, read by anyone.

    The frame is copied out of the GStreamer buffer at once, so no capture buffer is held: holding them can starve
    v4l2src's buffer pool and stall the capture.
    """

    def __init__(self, width: int, height: int):
        self.width, self.height = width, height
        self._lock = threading.Lock()
        self._bufs = [np.zeros((height, width * 2), np.uint8) for _ in range(2)]
        self._front = 0
        self._have = False
        self.frames = 0
        self.last_frame_mono: float | None = None
        self.last_frame_wall: float | None = None
        self._times: collections.deque[float] = collections.deque(maxlen=121)

    def put(self, data, now_mono: float | None = None) -> None:
        """data: a buffer-protocol object of exactly width*height*2 bytes."""
        now = time.monotonic() if now_mono is None else now_mono
        back = 1 - self._front
        src = np.frombuffer(data, np.uint8)
        if src.size != self.width * self.height * 2:
            raise ValueError(f"frame of {src.size} bytes, expected {self.width * self.height * 2}")
        np.copyto(self._bufs[back], src.reshape(self.height, self.width * 2))
        with self._lock:
            self._front = back
            self._have = True
            self.frames += 1
            self.last_frame_mono = now
            self.last_frame_wall = time.time()
            self._times.append(now)

    def latest(self) -> tuple[np.ndarray, float] | None:
        """A private copy of the newest frame and its wall-clock time, or None if no frame has arrived yet."""
        with self._lock:
            if not self._have:
                return None
            return self._bufs[self._front].copy(), self.last_frame_wall

    def fps(self, now_mono: float | None = None) -> float:
        """Frames per second over the last ~2 s; 0 when frames have stopped."""
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            t = [x for x in self._times if now - x <= 2.0]
        if len(t) < 2:
            return 0.0
        return (len(t) - 1) / (t[-1] - t[0]) if t[-1] > t[0] else 0.0

    def age_ms(self, now_mono: float | None = None) -> float | None:
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            return None if self.last_frame_mono is None else (now - self.last_frame_mono) * 1000.0


class Watchdog:
    """Decides the capture state from frame arrival times, and when to rebuild the pipeline.

    States: starting (pipeline up, no frame yet), live, no_signal. The owner adds restarting and device_missing.
    With no frames, the pipeline is rebuilt after restart_after_s, then with doubling gaps up to backoff_max_s:
    a source that is simply switched off costs a rebuild a minute, and a hung device recovers in seconds.
    """

    def __init__(self, no_signal_s: float = 0.5, restart_after_s: float = 3.0, backoff_max_s: float = 60.0):
        self.no_signal_s = no_signal_s
        self.restart_after_s = restart_after_s
        self.backoff_max_s = backoff_max_s
        self.reset(time.monotonic())
        self._failures = 0

    def reset(self, now: float) -> None:
        """Call when a (re)built pipeline starts."""
        self._started = now
        self._last_frame: float | None = None
        self.state = "starting"

    def frame(self, now: float) -> None:
        self._last_frame = now
        self._failures = 0

    def next_gap(self) -> float:
        return min(self.restart_after_s * (2 ** self._failures), self.backoff_max_s)

    def tick(self, now: float) -> str | None:
        """Updates self.state; returns "restart" when the pipeline should be rebuilt, else None."""
        ref = self._last_frame if self._last_frame is not None else self._started
        quiet = now - ref
        if self._last_frame is not None and quiet < self.no_signal_s:
            self.state = "live"
            return None
        # "starting" only for the first no_signal_s after a (re)build; after that, no frames means no signal.
        if quiet >= self.no_signal_s:
            self.state = "no_signal"
        # The restart clock runs from the later of the last frame and the pipeline start.
        if now - max(ref, self._started) >= self.next_gap():
            self._failures += 1
            return "restart"
        return None
