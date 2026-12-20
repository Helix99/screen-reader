# screen-reader (`screend`)

Reads the screen of a DOS PC through an HDMI capture device, shows it live in a preview window, recognises the text, and serves it over a local HTTP API and MCP. A small standard-library client (`src/screenclient.py`) lets test scripts wait for text to appear on the DOS screen. See [docs/API.md](docs/API.md) for the API.

Features:
- Live preview with a cell grid and an unwrapped view.
- Text recognition (80x25, CP437, 16 foreground and 8 background colours, cursor), learned from a calibration screen.
- Waits, history, marks and a disk log.
- HTTP JSON API, an MCP endpoint, a CLI and `screenclient.py`.

Not yet: keyboard input (the `/v1/keys` and `/v1/type` endpoints are reserved), and BIOS screens.

## Hardware

```
DOS PC ── VGA ──► Lindy VGA to HDMI converter ── HDMI ──► VXIS FHD Capture (USB) ──► Linux PC running screend
```

- **VGA to HDMI:** [Lindy VGA & Audio to HDMI Converter, part no. 38284](https://int.lindy.com/audio-video-c2/converters-scalers-c105/vga-audio-to-hdmi-converter-p14131).
- **Capture:** a VXIS FHD Capture USB device, read through V4L2 at a fixed 1920x1080 YUY2, 60 fps. Requesting another size stalled this device, so screend never asks for one. Other capture devices can be set with `device` in the settings.

### How the Lindy converter handles DOS video modes

The DOS 80x25 colour text mode is 720x400 at 70 Hz on VGA, with 9x16 pixel characters. The converter passes it through as a 640x416, 70 Hz HDMI signal, and the capture device scales that to 1920x1080 at 60 Hz. Measured on the capture (details in [tests/frames/calib_v1_adapter2.md](tests/frames/calib_v1_adapter2.md)):

- **Cell size:** each character cell is 24.04 x 36.17 pixels in the 1080p frame, about 2.26 pixels per VGA scanline. The numbers stay the same after replugging either cable or rebooting the DOS PC.
- **Column 79 is lost.** The converter crops the picture on the right, and its position can't be adjusted, so the last text column never reaches the capture. screend reports it in `mode.unreadable_cols`, and a wait that depends on it comes back `uncertain`.
- **The picture wraps vertically.** The capture holds the whole 449-line VGA frame (400 visible lines and 49 lines of blanking), shifted so that the top of row 0 appears at the bottom of the frame and the rest at the top. screend puts row 0 back together, both in recognition and in the preview.
- **70 Hz to 60 Hz:** the capture runs slower than the DOS PC, so frames alternate between a fresh and a stale copy of the wrapped strip. Recognition uses only the scanlines that are valid in every frame, and a new screen version is published only when a reading holds for two frames.
- **Other modes:** standard VGA graphics modes are scaled to fill the frame and don't match the text-mode calibration. The preview then shows the frame as captured and reports `NOT THE CALIBRATED LAYOUT`. The converter failed to show the 640x200, 70 Hz mode, which is why `CALIB.COM` never changes the video mode.

Another converter, or a different video card in the DOS PC, gives a different geometry. Run the calibration again after changing either (see [Reading the screen](#reading-the-screen)).


## Setup

```sh
uv venv --python /usr/bin/python3 --system-site-packages .venv   # the system Python, for gi/GStreamer/GTK/cairo
uv pip install -e '.[dev]'
```

## Run

It's a desktop application. Add a menu entry once with:

```sh
.venv/bin/screend install-desktop      # writes ~/.local/share/applications/screend.desktop (--remove to undo)
```

- **One instance per session.** Choosing it from the menu again just brings the window to the front.
- **Closing the window quits it.** The capture device is released and the API stops; clients then get `ScreenUnavailable`.
- **Log:** `~/.local/state/screend/screend.log`.

From a terminal:

```sh
.venv/bin/screend run                  # same as the menu: capture + preview window + API on http://127.0.0.1:8765
.venv/bin/screend run --no-preview     # headless
.venv/bin/screend run --source test    # GStreamer test pattern, no hardware
.venv/bin/screend run --source file:tests/frames/freedos_boot_lenovo.yuyv   # a saved frame, repeated live
```

Only one program can open the capture device. Stop `screend` before using `gst-launch`, ffmpeg or `v4l2-ctl` on it.

**Preview window keys:**

| Key | Action |
|---|---|
| `g` | Cell grid on/off |
| `u` | Unwrapped screen / the frame as captured (once calibrated) |
| `h` | Highlights on/off: the dead area in magenta and the red boxes on uncertain cells (off: black, no boxes) |
| `s` | Status footer on/off |
| `f` | Fullscreen |

The video area is sized to 1920×1080 physical pixels, so the capture is shown 1:1.

Once calibrated, the preview shows the text screen **unwrapped**: a GL shader on the GPU puts row 0 back together and centres the 25 rows. Dark magenta marks what the capture doesn't hold: column 79, and a thin band in row 0 (scanlines the adapter delivers only in some frames). Only the preview is unwrapped; recognition reads the raw frames. Press `u` to see the frame as captured.

The unwrap only fits the DOS text mode it was calibrated on. When the PC shows something else, such as a standard VGA mode that the capture scales to fill the frame, the preview shows the frame as captured, with an even grid and no boxes, and the footer says `NOT THE CALIBRATED LAYOUT`. It tells by the calibrated layout's vertical blanking and the strip right of column 79, which are always black in the DOS mode: picture there for 3 frames in a row switches the view, and 3 frames without it switch back. A mostly dark screen can't be told apart, so it stays unwrapped. Recognition and the API are unchanged.

**Talking to it:**

```sh
.venv/bin/screend status                          # JSON; exit 1 if there is no signal
.venv/bin/screend read                            # the screen as text (--json for everything, --attrs for colours)
.venv/bin/screend snapshot out.png --scale 0.5    # --region top,left,bottom,right (cells), --overlay (grid)
curl -s localhost:8765/v1/screen
```

A region snapshot is cut out cell by cell using the calibration, so row 0 comes out whole even though the new adapter splits it. Pixels the capture doesn't have (column 79, and some of row 0's scanlines in some frames) are dark magenta. Without a region, the frame comes as captured.

## Reading the screen

screend reads text only after it has learned the host's font and colours from the calibration screen. Do it once per host and adapter, and again after changing either:

1. On the DOS PC run `A:\CALIB` (see below).
2. With screend running: `.venv/bin/screend calibrate` (optionally `--name <profile>`; the default name is `default`).

It learns from 8 frames in under a second, checks itself by reading CALIB back (it refuses below 99% right; on the author's setup it gets every cell), saves the profile and starts using it. Then press a key on the DOS PC to leave CALIB.

- **Profiles** live in `~/.local/state/screend/profiles/<name>/`, each with the CALIB frames it was learned from. `current` names the one in use; `profile = "<name>"` in the settings overrides it.
- **Offline:** `screend calibrate --frames a.yuyv b.yuyv` learns from saved raw frames, and `screend read --frame f.yuyv` reads one without the daemon.
- **What it reads:** every CP437 character, the 16 foreground and 8 background colours, and the cursor (default underline cursor). A cell it is unsure of keeps its best guess, is listed in `low_confidence` with the runner-up, and is boxed in red in the preview.
- **What the screen versions do:** a new version (`seq`) only when the text, colours or cursor position change and the new reading holds for two frames. Cursor blinking doesn't count.
- **Limits with the Lindy converter (640×416 at 70 Hz):** column 79 is not captured at all, and row 0 is pieced together from the top and the bottom of the frame (see `tests/frames/calib_v1_adapter2.md`). A flat cell in colours 0–7 reads as a space in that background, even if it is really `█` in that colour: the two look identical.

Other projects copy `src/screenclient.py`, which uses only the Python standard library.

## Waiting and history

Every change on screen is a numbered version (`seq`). Wait on the server instead of polling:

```sh
.venv/bin/screend wait match "TEST1 (PASSED|FAILED)" --since 1842 --timeout 900
.venv/bin/screend wait gone "Please wait" --timeout 60
.venv/bin/screend wait stable --stable-ms 1000
.venv/bin/screend mark "TEST1 start"                 # a label in the history
.venv/bin/screend history --since 1842             # each version's changed rows, and the marks (--json for all)
```

**`screend wait` exit codes:**

| Code | Meaning |
|---|---|
| 0 | Matched |
| 1 | Timeout, or no signal |
| 3 | Uncertain |
| 4 | Error |

- **`--since`:** a `match` also searches every version from that one on, so a message that came and went still counts.
- **Uncertain:** the answer hangs on cells screend can't be sure of, either low-confidence look-alikes or column 79. Look at a snapshot instead of trusting it.
- **Disk log:** every version and mark is also logged to `~/.local/state/screend/history-YYYY-MM-DD.jsonl`, kept for 30 days.

From Python (`screenclient.py`): `wait_for`, `wait_gone`, `wait_stable`, `wait_change`, `history`, `mark` and `save_evidence` (text + PNG into a trace directory). See [docs/API.md](docs/API.md).

**MCP clients** reach the same operations as tools (`screen_read`, `screen_wait`, `screen_history`, `screen_snapshot`, `screen_mark`, `screen_status`) at `http://127.0.0.1:8765/mcp` (Streamable HTTP, stateless).

## Calibration screen (`dos/CALIB.COM`)

Recognition learns each host's font and colours from a known screen. `CALIB.COM` (1 KB, source `dos/CALIB.ASM`, `nasm -f bin -o CALIB.COM CALIB.ASM`) draws it on the DOS host:

```
CALIB          shows the pattern until a key is pressed
CALIB 20       ... or for 20 seconds (1-3600), so a script can use it without a keyboard
```

- **What it shows:** all 256 characters, the 16 foreground and 8 background colours, and sample text in inverse, bright and white-on-blue.
- **What it leaves alone:** it never changes the video mode, and refuses (exit code 2) unless the screen is already 80×25 colour text. It hides the cursor while showing, then restores the screen and cursor.
- **Exit codes:** 0 closed by a key, 1 closed after the time given, 2 refused.
- **The layout** is defined in `src/screend/calib_layout.py`. The tests run CALIB.COM under MS-DOS 6.22 in QEMU and compare text memory with it byte for byte.
- **Run it again** whenever the host, its video card or the VGA-to-HDMI adapter changes: the adapter's scaling changes how every glyph looks.

Copy `dos/CALIB.COM` onto a DOS boot disk and run it from there. For example, with mtools: `mcopy -o -i disk.img dos/CALIB.COM ::/CALIB.COM`.

## Settings

Settings are optional, in `~/.config/screend/config.toml`. The defaults are in `src/screend/config.py`.

```toml
port = 8765
overlay_grid = true
preview_unwrap = true   # unwrap the screen in the preview once calibrated
profile = ""        # calibration profile; empty: the last one calibrated
read_max_hz = 30    # frames recognised per second at most (a still screen costs almost nothing)
history_window_s = 1800   # screen versions kept in memory, for waits and history
history_days = 30   # days of history-*.jsonl kept on disk; 0: no disk log
[window]            # physical pixels; the primary monitor is at 0,0
x = 40
y = 80
```

## Behaviour

| Event | What screend does |
|---|---|
| No frame for 500 ms | State `no_signal`; the preview shows NO SIGNAL |
| Still no frames | Rebuilds the pipeline after 3 s, then at doubling gaps up to 60 s |
| A pipeline error (e.g. the USB resets the device sometimes do) | Rebuilds after 1 s |
| The device node disappears | State `device_missing` until it returns, then rebuilds |
| The pipeline won't stop within 3 s (a hung device) | Restarts itself in place (re-exec), up to 5 times per session; after that it exits with code 3 |
| Signal lost | A screen version with `signal: false`, keeping the last text |
| About 1 s of black frames after the capture locks on | Ignored by the reader |

The capture size is fixed at 1920×1080, 60 fps, YUY2: switching sizes stalled the device in testing.

## Tests

```sh
.venv/bin/python -m pytest -q
```

They need no hardware. They include the real GStreamer pipeline, run headless on a saved frame, recognition of real captures (CALIB and the MS-DOS startup menu through the current adapter), and `CALIB.COM` under MS-DOS 6.22 in QEMU. The QEMU tests need nasm, mtools, qemu-system-i386 and a DOS boot floppy image (`$SCREEND_DOS_FLOPPY`); they are skipped without one. `tests/frames/` holds raw captures with their transcriptions.

## Licence

Copyright (C) 2026 Helix99

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. See [LICENSE](LICENSE).
