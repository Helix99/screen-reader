"""Settings, from ~/.config/screend/config.toml over built-in defaults."""

from __future__ import annotations

import dataclasses
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "screend" / "config.toml"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "screend"

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@dataclass
class Window:
    # Physical pixels on the X screen. The left monitor (DP-4) is at 0,0, 3840x2160. 1920x1080 shows the capture 1:1.
    x: int = 40
    y: int = 80
    width: int = 1920
    height: int = 1080


@dataclass
class Config:
    # "v4l2" (the capture device), "test" (videotestsrc) or "file:<path>" (a raw 1920x1080 YUY2 frame, repeated live).
    source: str = "v4l2"
    device: str = "/dev/v4l/by-id/usb-VXIS_Inc_FHD_Capture-video-index0"
    # Fixed: changing the output size at run time stalled the device in testing (docs/PLAN.md).
    width: int = 1920
    height: int = 1080
    fps: int = 60

    host: str = "127.0.0.1"
    port: int = 8765

    preview: bool = True
    window: Window = field(default_factory=Window)
    overlay_status: bool = True
    overlay_grid: bool = True
    preview_unwrap: bool = True        # show the text screen whole (row 0 put back together) once calibrated

    # The grid drawn and used for snapshot regions before any calibration: DOS 80x25 filling the frame.
    grid_cols: int = 80
    grid_rows: int = 25

    # Calibration profile (~/.local/state/screend/profiles/<name>); empty: the last one calibrated.
    profile: str = ""
    read_max_hz: float = 30.0          # recognise at most this many frames a second
    history_window_s: float = 1800.0   # screen versions kept in memory
    history_days: int = 30             # days of history-YYYY-MM-DD.jsonl kept on disk; 0: no disk log

    no_signal_ms: int = 500
    restart_after_s: float = 3.0
    restart_backoff_max_s: float = 60.0
    # A pipeline that won't reach NULL in this time means a hung device: the process re-executes itself.
    stop_timeout_s: float = 3.0

    def validate(self) -> None:
        if self.host not in LOOPBACK:
            raise ValueError(f"host must be a loopback address, not {self.host!r}")
        if not (self.source in ("v4l2", "test") or self.source.startswith("file:")):
            raise ValueError(f"source must be v4l2, test or file:<path>, not {self.source!r}")
        if not 1 <= self.read_max_hz <= 60:
            raise ValueError("read_max_hz must be between 1 and 60")
        if self.history_days < 0:
            raise ValueError("history_days must not be negative")
        if self.history_window_s < 10:
            raise ValueError("history_window_s must be at least 10")
        if self.grid_cols <= 0 or self.grid_rows <= 0:
            raise ValueError("grid_cols and grid_rows must be positive")


def load(path: Path | None = None, **overrides) -> Config:
    """Defaults, then the TOML file if it exists, then keyword overrides (from the command line) that are not None."""
    cfg = Config()
    p = path or DEFAULT_PATH
    if p.exists():
        data = tomllib.loads(p.read_text())
        win = data.pop("window", None)
        known = {f.name for f in dataclasses.fields(Config)}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"{p}: unknown settings {sorted(unknown)}")
        cfg = dataclasses.replace(cfg, **data)
        if win:
            cfg.window = dataclasses.replace(cfg.window, **win)
    for k, v in overrides.items():
        if v is not None:
            setattr(cfg, k, v)
    cfg.validate()
    return cfg
