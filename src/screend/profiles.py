"""Calibration profiles on disk: ~/.local/state/screend/profiles/<name>/.

Each profile directory holds profile.npz (geometry, glyph templates, palettes) and the CALIB frames it was learned
from (calib-N.yuyv), so it can be learned again when the recogniser improves, without CALIB on the screen. The file
`current` names the profile screend uses unless the configuration names one.

A profile belongs to one host (its video BIOS font) and one VGA-to-HDMI adapter (its scaling): calibrate again after
changing either.
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np

from . import config
from .recognise import Profile, Reader, learn

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def root() -> Path:
    return config.STATE_DIR / "profiles"


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise ValueError(f"profile name {name!r}: use letters, digits, '.', '_' and '-' (at most 64)")
    return name


def current_name() -> str | None:
    p = root() / "current"
    try:
        name = p.read_text().strip()
    except FileNotFoundError:
        return None
    return name or None


def path(name: str) -> Path:
    return root() / check_name(name) / "profile.npz"


def load(name: str | None = None) -> Profile | None:
    """The named profile, else the current one; None if there is none."""
    name = name or current_name()
    if not name:
        return None
    p = path(name)
    if not p.exists():
        raise FileNotFoundError(f"no calibration profile {name!r} ({p})")
    prof = Profile.load(p)
    prof.meta["name"] = name
    return prof


def save(prof: Profile, frames: list[np.ndarray], *, make_current: bool = True) -> Path:
    name = check_name(prof.meta.get("name") or "default")
    d = root() / name
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob("calib-*.yuyv"):
        old.unlink()
    for i, f in enumerate(frames):
        f.tofile(d / f"calib-{i}.yuyv")
    prof.save(d / "profile.npz")
    if make_current:
        tmp = root() / "current.tmp"
        tmp.write_text(name + "\n")
        tmp.replace(root() / "current")
    return d / "profile.npz"


def check_calib(prof: Profile, frames: list[np.ndarray]) -> dict:
    """Read the CALIB frames back with the profile and count the cells that disagree with the layout."""
    from . import calib_layout as L

    want = L.cells()
    reader = Reader(prof)
    wrong, total = [], 0
    vis = prof.geometry.visible_cols()
    for f in frames:
        sc = reader.read(f)
        for r in range(prof.geometry.rows):
            for c in range(prof.geometry.cols):
                if not vis[c]:
                    continue
                total += 1
                code, attr = want[r][c]
                fg, bg = attr & 15, attr >> 4
                got = int(sc.codes[r, c])
                if fg == bg or prof.kind[code] == 1:          # shows as a blank in its background
                    ok = got == 0x20 and sc.bg[r, c] == bg
                elif prof.kind[code] == 2:                     # █: a block, or a space in a background colour
                    ok = (got == 0xDB and sc.fg[r, c] == fg) or (fg < 8 and got == 0x20 and sc.bg[r, c] == fg)
                else:
                    ok = got == prof.canonical[code] and sc.fg[r, c] == fg and sc.bg[r, c] == bg
                if not ok:
                    wrong.append({"row": r, "col": c, "want": code, "got": got,
                                  "want_attr": attr, "got_fg": int(sc.fg[r, c]), "got_bg": int(sc.bg[r, c])})
    return {"cells": total, "wrong": len(wrong), "first_wrong": wrong[:10],
            "columns_not_visible": [int(c) for c in np.flatnonzero(~vis)]}


def calibrate(frames: list[np.ndarray], name: str = "default", *, min_accuracy: float = 0.99) -> tuple[Profile, dict]:
    """Learn a profile from CALIB frames and check it on them. Raises ValueError if it doesn't read CALIB back."""
    prof = learn(frames, name=check_name(name))
    check = check_calib(prof, frames)
    acc = 1 - check["wrong"] / max(check["cells"], 1)
    check["accuracy"] = round(acc, 4)
    if acc < min_accuracy:
        raise ValueError(f"the profile reads CALIB back only {acc:.1%} right ({check['wrong']} of "
                         f"{check['cells']} cells wrong): is CALIB fully on the screen?")
    prof.meta["check"] = {k: check[k] for k in ("cells", "wrong", "accuracy", "columns_not_visible")}
    return prof, check
