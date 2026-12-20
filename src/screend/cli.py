"""screend command line: run the daemon, or talk to a running one."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path


def _run(args) -> int:
    from . import config
    from .daemon import Daemon

    import logging.handlers

    # Started from the menu there is no terminal, so always log to a file as well.
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(),
                logging.handlers.RotatingFileHandler(config.STATE_DIR / "screend.log", maxBytes=2_000_000,
                                                     backupCount=3)]
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        cfg = config.load(Path(args.config) if args.config else None,
                          source=args.source, port=args.port,
                          preview=False if args.no_preview else None)
    except (ValueError, OSError) as e:
        logging.error("configuration: %s", e)
        return 2
    return Daemon(cfg).run()


def _client(args):
    from screenclient import Screen  # installed alongside screend (src/screenclient.py)

    return Screen(args.url)


def _status(args) -> int:
    from screenclient import ScreenUnavailable

    try:
        st = _client(args).status()
    except ScreenUnavailable as e:
        print(f"screend unavailable: {e}", file=sys.stderr)
        return 1
    print(json.dumps(st, indent=2))
    return 0 if st.get("signal") else 1


def _snapshot(args) -> int:
    from screenclient import ScreenError

    region = tuple(int(v) for v in args.region.split(",")) if args.region else None
    try:
        png = _client(args).snapshot(region=region, scale=args.scale, overlay=args.overlay)
    except ScreenError as e:
        print(f"snapshot failed: {e}", file=sys.stderr)
        return 1
    Path(args.out).write_bytes(png)
    print(f"{args.out}: {len(png)} bytes")
    return 0


def _read(args) -> int:
    if args.frame:   # offline: a raw frame file and a saved profile
        import numpy as np

        from . import profiles
        from .recognise import Reader

        prof = profiles.load(args.profile)
        if prof is None:
            print("no calibration profile: run `screend calibrate` first", file=sys.stderr)
            return 1
        g = prof.geometry
        frame = np.fromfile(args.frame, np.uint8).reshape(g.height, g.width * 2)
        sc = Reader(prof).read(frame)
        print(sc.text())
        unc = [(int(r), int(c)) for r, c in np.argwhere(sc.uncertain)]
        print(f"-- cursor {sc.cursor}, uncertain cells {unc}", file=sys.stderr)
        return 0
    from screenclient import ScreenError

    try:
        s = _client(args).read(attrs=args.attrs)
    except ScreenError as e:
        print(f"read failed: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(s.__dict__, indent=2, ensure_ascii=False))
        return 0
    print(s.text)
    extra = [f"seq {s.seq}", s.mode, "signal" if s.signal else "NO SIGNAL"]
    if s.cursor:
        extra.append(f"cursor {s.cursor['row']},{s.cursor['col']}")
    if s.low_confidence:
        extra.append("unsure: " + ", ".join(f"{d['row']},{d['col']} {d['char']!r}/{d['alt']!r}"
                                            for d in s.low_confidence[:8]))
    print("-- " + "  ".join(extra), file=sys.stderr)
    return 0


def _calibrate(args) -> int:
    if args.frames:   # offline: learn from saved CALIB frames
        import numpy as np

        from . import profiles

        frames = [np.fromfile(f, np.uint8).reshape(1080, 3840) for f in args.frames]
        try:
            prof, check = profiles.calibrate(frames, args.name)
        except ValueError as e:
            print(f"calibration failed: {e}", file=sys.stderr)
            return 1
        where = profiles.save(prof, frames)
        print(json.dumps({"profile": args.name, "path": str(where), "check": check}, indent=2))
        print("restart screend to use it", file=sys.stderr)
        return 0
    from screenclient import ScreenError

    try:
        r = _client(args).calibrate(args.name)
    except ScreenError as e:
        print(f"calibration failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r, indent=2))
    return 0


WAIT_EXIT = {"matched": 0, "timeout": 1, "no_signal": 1, "uncertain": 3}   # 4: could not ask


def _region_arg(text: str | None):
    return [int(v) for v in text.split(",")] if text else None


def _wait(args) -> int:
    from screenclient import ScreenError

    if args.until in ("match", "gone") and not args.pattern:
        print(f"wait {args.until} needs a pattern", file=sys.stderr)
        return 4
    try:
        r = _client(args).wait(args.until, args.pattern, flags=args.flags, region=_region_arg(args.region),
                               since=args.since, timeout=args.timeout, stable_ms=args.stable_ms,
                               fail_on_no_signal=args.fail_on_no_signal)
    except ScreenError as e:
        print(f"wait failed: {e}", file=sys.stderr)
        return 4
    if args.json:
        d = dict(r.__dict__)
        d["screen"] = r.screen.__dict__ if r.screen else None
        print(json.dumps(d, indent=2, ensure_ascii=False))
    else:
        print(f"{r.result} after {r.elapsed_s:.1f} s" + (f" (seq {r.seq})" if r.seq is not None else ""))
        if r.match:
            m = r.match
            print(f"match in seq {m['seq']} at row {m['row']} col {m['col']}: {m['text']!r}")
        if r.screen and not args.quiet:
            print(r.screen.text)
    return WAIT_EXIT.get(r.result, 4)


def _mark(args) -> int:
    from screenclient import ScreenError

    try:
        m = _client(args).mark(args.label)
    except ScreenError as e:
        print(f"mark failed: {e}", file=sys.stderr)
        return 1
    print(f"marked at seq {m['seq']} ({m['time']})")
    return 0


def _history(args) -> int:
    from screenclient import ScreenError

    from .mcp import format_history

    try:
        d = _client(args)._json("GET", "/v1/history", query={"since": args.since, "limit": args.limit,
                                                             "attrs": int(args.json)})
    except ScreenError as e:
        print(f"history failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(d, indent=2, ensure_ascii=False) if args.json else format_history(d))
    return 0


DESKTOP_ENTRY = """[Desktop Entry]
Type=Application
Name=screend
GenericName=HDMI capture viewer and screen reader
Comment=Live view of a DOS PC's screen, with text recognition and an HTTP/MCP API
Exec={exe} run
Icon=video-display
Terminal=false
Categories=Development;Electronics;
Keywords=screend;capture;HDMI;DOS;
StartupNotify=true
StartupWMClass=screend
"""


def _desktop_path() -> Path:
    import os

    data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return data / "applications" / "screend.desktop"


def _install_desktop(args) -> int:
    import shutil
    import subprocess

    path = _desktop_path()
    if args.remove:
        path.unlink(missing_ok=True)
        print(f"removed {path}")
        return 0
    exe = Path(sys.argv[0]).resolve()
    if exe.name != "screend":
        exe = Path(sys.executable).with_name("screend")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DESKTOP_ENTRY.format(exe=exe))
    print(f"wrote {path} (Exec={exe} run)")
    if shutil.which("desktop-file-validate"):
        r = subprocess.run(["desktop-file-validate", str(path)], capture_output=True, text=True)
        if r.returncode or r.stdout.strip():
            print(r.stdout.strip() or r.stderr.strip())
            return 1
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(path.parent)], check=False)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="screend", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the daemon (capture, preview, HTTP API)")
    r.add_argument("--config", help="config file (default ~/.config/screend/config.toml)")
    r.add_argument("--source", help="v4l2, test, or file:<raw 1920x1080 YUY2 frame>")
    r.add_argument("--port", type=int)
    r.add_argument("--no-preview", action="store_true", help="run headless, without the preview window")
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(func=_run)

    for name, func, helptext in (("status", _status, "print the daemon's status (exit 1 without a signal)"),
                                 ("snapshot", _snapshot, "save a PNG of the screen")):
        c = sub.add_parser(name, help=helptext)
        c.add_argument("--url", help="default $SCREEND_URL or http://127.0.0.1:8765")
        if name == "snapshot":
            c.add_argument("out")
            c.add_argument("--region", help="top,left,bottom,right in cells")
            c.add_argument("--scale", type=float, default=1.0)
            c.add_argument("--overlay", action="store_true", help="draw the cell grid")
        c.set_defaults(func=func)

    c = sub.add_parser("read", help="print the screen as text")
    c.add_argument("--url", help="default $SCREEND_URL or http://127.0.0.1:8765")
    c.add_argument("--attrs", action="store_true", help="include colour runs (with --json)")
    c.add_argument("--json", action="store_true", help="the whole screen version as JSON")
    c.add_argument("--frame", help="read a raw 1920x1080 YUY2 frame file instead of asking screend")
    c.add_argument("--profile", help="with --frame: the profile to use (default: the current one)")
    c.set_defaults(func=_read)

    c = sub.add_parser("calibrate", help="learn the host's font and colours from A:\\CALIB on the DOS screen")
    c.add_argument("--url", help="default $SCREEND_URL or http://127.0.0.1:8765")
    c.add_argument("--name", default="default", help="profile name (default "default"): one per host and adapter")
    c.add_argument("--frames", nargs="+", help="learn from saved raw frames of CALIB instead of the live screen")
    c.set_defaults(func=_calibrate)

    c = sub.add_parser("wait", help="wait for the screen: match, gone, stable or change "
                                    "(exit 0 matched, 1 timeout or no signal, 3 uncertain, 4 error)")
    c.add_argument("until", choices=["match", "gone", "stable", "change"])
    c.add_argument("pattern", nargs="?", help="Python regex (match, gone)")
    c.add_argument("--url", help="default $SCREEND_URL or http://127.0.0.1:8765")
    c.add_argument("--flags", default="", help="i: ignore case, m: ^/$ per row")
    c.add_argument("--region", help="top,left,bottom,right in cells")
    c.add_argument("--since", type=int, help="seq to search or measure from (default: the current one)")
    c.add_argument("--timeout", type=float, default=30.0, help="seconds (default 30; longer waits are split)")
    c.add_argument("--stable-ms", type=float, default=1000.0)
    c.add_argument("--fail-on-no-signal", action="store_true")
    c.add_argument("--json", action="store_true")
    c.add_argument("-q", "--quiet", action="store_true", help="don't print the screen")
    c.set_defaults(func=_wait)

    c = sub.add_parser("mark", help="put a label into the screen history")
    c.add_argument("label")
    c.add_argument("--url", help="default $SCREEND_URL or http://127.0.0.1:8765")
    c.set_defaults(func=_mark)

    c = sub.add_parser("history", help="the screen versions since a seq (changed rows only, or --json)")
    c.add_argument("--since", type=int, required=True)
    c.add_argument("--limit", type=int, default=500)
    c.add_argument("--json", action="store_true", help="the full versions as JSON, with colours")
    c.add_argument("--url", help="default $SCREEND_URL or http://127.0.0.1:8765")
    c.set_defaults(func=_history)

    d = sub.add_parser("install-desktop", help="add screend to the desktop menu (--remove to take it out)")
    d.add_argument("--remove", action="store_true")
    d.set_defaults(func=_install_desktop)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
