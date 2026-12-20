# screend HTTP API (v1)

`screend` serves this API on the machine that has the capture device. Scripts (through `screenclient.py`), the `screend` CLI and `curl` use it. MCP clients reach the same operations at `/mcp` on the same server. The MCP tools call the same functions, so the two behave identically.

Status: everything here is implemented except the phase 2 input endpoints, which return `404`.

## Basics

| | |
|---|---|
| Address | `http://127.0.0.1:8765` by default. Set with `port` in `~/.config/screend/config.toml`. The client reads `SCREEND_URL` |
| Binding | Loopback only. Never on other interfaces |
| Format | JSON in and out (`Content-Type: application/json`), UTF-8. Snapshots are `image/png` |
| Versioning | Everything is under `/v1`. Fields may be added within v1; none are removed or renamed |
| Authentication | None for reading. Phase 2 input endpoints need `Authorization: Bearer <token>`, with the token in `~/.config/screend/token` (mode 0600) |
| Clients | Any number may read and wait at once. Clients never slow the capture or the preview |

## Screen versions

The recogniser publishes a new **screen version** only when the screen changes. Each version gets the next `seq`, a 64-bit integer that only increases (it restarts at 1 when `screend` restarts; see `boot_id`).

**These create a new version:**
- any character changing;
- a foreground or background colour changing, including a highlight moving with the text unchanged;
- the cursor moving to a new position;
- the signal being lost or coming back;
- the screen mode changing;
- the same screen read with fewer low-confidence cells (a look-alike settling), so a wait can see it become certain. Fewer certain cells is not a new version.

**These don't:**
- **Cursor blink.** It's tracked in `cursor.visible` but doesn't create a version.
- **Noise on look-alike characters.** A cell keeps its previous character unless the new one wins by a clear margin (hysteresis).
- **Half-drawn frames.** A screen is published only once it reads the same in two consecutive frames (about 33 ms at 60 fps). Content shown for less than that may not appear.

The recogniser checks every frame and matches again only the cells whose pixels changed. Fast scrolling therefore produces one version for each settled state, up to about 30 a second.

**History:**
- **In memory:** the last 30 minutes of versions (`history_window_s`, configurable), for `since` and `/v1/history`.
- **On disk:** every version (as a Screen with `attrs`) and every mark is a line in `~/.local/state/screend/history-YYYY-MM-DD.jsonl` (local date). Each line has `boot_id` too, since `seq` restarts with screend. Files are kept for 30 days (`history_days`; 0 turns the disk log off).
- **Too-old `since`:** a request for a `seq` older than the memory window gets `"history_truncated": true` in the reply and is answered from the oldest version still held.

## Objects

### Screen

```json
{
  "seq": 1842,
  "time": "2026-12-06T19:04:11.218Z",
  "signal": true,
  "mode": {"name": "dos80x25", "cols": 80, "rows": 25, "unreadable_cols": [79]},
  "lines": ["C:\\>A:\\TESTS\\TEST1", "TEST1 START", "..."],
  "cursor": {"row": 4, "col": 0, "visible": true},
  "low_confidence": [{"row": 2, "col": 17, "char": "l", "score": 0.91, "alt": "I", "alt_score": 0.90}],
  "attrs": [{"row": 9, "col": 27, "len": 5, "fg": "yellow", "bg": "black"}]
}
```

| Field | Meaning |
|---|---|
| `seq` | Version number (see above) |
| `time` | When this version was first seen, UTC, ISO 8601 with milliseconds |
| `signal` | `false` when no frames are arriving. `lines` then holds the last screen seen, and `mode.name` is `"none"` |
| `mode` | The detected screen mode: `dos80x25`, `bios100x37`, …, or `unknown` when no calibrated grid fits. `unreadable_cols` lists columns the capture doesn't hold at all (`[79]` with the current adapter); they read as spaces in `lines`, so don't conclude anything from them |
| `lines` | One string per row, always `cols` long (padded with spaces). CP437 is mapped to Unicode: box drawing to U+2500…, `0x00`/`0xFF` to a space. A cell recognised with low confidence still holds its best guess |
| `cursor` | Cursor position, and whether it's visible in this version. `null` if no cursor was found |
| `low_confidence` | Cells whose best match scored below 0.75, or beat the runner-up by less than 30% of the most those two glyphs can differ. Each has its best guess `char`, `score`, and the runner-up `alt`, `alt_score`. Empty when sure |
| `attrs` | Only with `attrs=1`/`"attrs": true`. Runs of cells sharing a colour pair other than the screen's main pair. Colours are the 16 VGA names: `black blue green cyan red magenta brown lightgray darkgray lightblue lightgreen lightcyan lightred lightmagenta yellow white` |

### Region

`[top_row, left_col, bottom_row, right_col]`, inclusive and zero-based, in character cells of the current mode. `[0, 0, 24, 79]` is the whole 80×25 screen.

## Endpoints

### `GET /v1/status`

```json
{
  "version": "0.1.0",
  "boot_id": "6f1c…",
  "uptime_s": 5231.4,
  "state": "live",
  "signal": true,
  "fps": 60.0,
  "frames": 313884,
  "last_frame_age_ms": 12,
  "device": "/dev/v4l/by-id/usb-VXIS_Inc_FHD_Capture-video-index0",
  "capture": {"width": 1920, "height": 1080, "format": "YUY2", "framerate": 60},
  "pipeline_restarts": 2,
  "last_error": "v4l2src: Could not read from resource. (2026-12-06T17:17:12Z)",
  "seq": 1842,
  "mode": "dos80x25",
  "calibration": {"profile": "default", "created": "2026-12-07T19:44:05+0000", "glyphs": 256,
                  "columns_not_visible": [79], "wrapped": true},
  "reader": {"reads": 1, "unchanged": 455, "last_error": null},
  "preview": true
}
```

`calibration` is `null` before any calibration. `reader` counts the frames recognised, and the frames skipped because nothing on screen changed.

`state` is one of:

| State | Meaning |
|---|---|
| `starting` | Pipeline coming up |
| `live` | Frames arriving |
| `no_signal` | No frame for 500 ms |
| `restarting` | Pipeline being rebuilt |
| `device_missing` | The capture device isn't present |

`boot_id` changes each time `screend` starts; a change means `seq` has restarted.

### `GET /v1/screen`

Query: `attrs=1` to include colours. Returns a **Screen**. `503 not_calibrated` until a calibration profile exists, and `503 no_frame` until the first screen has been read.

### `POST /v1/calibrate`

```json
{"name": "default"}
```

Learns the host's glyphs and colours from the CALIB screen (`A:\CALIB`, `dos/CALIB.COM`), which must be showing. It takes the next 8 frames and reads CALIB back with the new profile. It saves the profile only if at least 99% of the cells read right (in practice all of them do), and then uses it at once. `name` (default `default`): letters, digits, `.`, `_`, `-`; one profile per host and adapter.

```json
{"profile": "default", "path": "…/profiles/default/profile.npz", "frames": 8,
 "check": {"cells": 15800, "wrong": 0, "accuracy": 1.0, "first_wrong": [], "columns_not_visible": [79]},
 "geometry": {"col_x0": -4.16, "col_w": 24.04, "row_y0": -22.0, "row_h": 36.17, "...": "..."}}
```

`422 not_calibrated` if the screen isn't CALIB or doesn't read back right (the current profile is kept). `503 no_frame` without frames.

### `POST /v1/wait`

Blocks until a condition holds, the timeout ends, or the signal is lost.

```json
{
  "until": "match",
  "pattern": "XFER START",
  "flags": "",
  "region": [0, 0, 24, 79],
  "since": 1842,
  "timeout_s": 120,
  "stable_ms": 1000,
  "attrs": false,
  "fail_on_no_signal": false
}
```

| Field | Default | Meaning |
|---|---|---|
| `until` | (required) | `match`: the pattern is present. `gone`: the pattern is absent. `stable`: no new version for `stable_ms`. `change`: any version after `since` |
| `pattern` | (required for `match`, `gone`) | Python regex, searched in the region's rows with their trailing spaces removed, joined with `\n` |
| `flags` | `""` | Any of `i` (ignore case), `m` (multiline, so `^`/`$` work per row) |
| `region` | whole screen | Region to search |
| `since` | the current `seq` | For `match`: also searches every version from `since` on, so text that appeared and went before the call arrived still counts. For `gone`/`stable`/`change`: the version to measure from |
| `timeout_s` | 30 | At most 600. Longer waits are looped by the client |
| `stable_ms` | 1000 | For `stable` |
| `attrs` | `false` | Include `attrs` in the returned screen |
| `fail_on_no_signal` | `false` | Return `no_signal` at once if the signal is lost during the wait, instead of waiting it out |

Reply (always `200` once the request is valid):

```json
{
  "result": "matched",
  "seq": 1851,
  "elapsed_s": 4.82,
  "match": {"seq": 1851, "row": 3, "col": 0, "text": "XFER START", "groups": []},
  "history_truncated": false,
  "screen": { "...": "Screen at the reply time" }
}
```

| `result` | Meaning |
|---|---|
| `matched` | The condition held. For `match`, `match` names the version where it was first found (which may be older than `screen`) and the position of the first match |
| `timeout` | The timeout ended. `screen` is the latest version, for logging |
| `no_signal` | The signal was lost and `fail_on_no_signal` was set |
| `uncertain` | The answer depends on cells screend can't be sure of. A caller should not pass or fail on this; ask a person, or snapshot and look |

A `match` with a pattern whose text matches across rows reports the row and column where the match starts.

**When a result is `uncertain`.** Two kinds of cell are doubtful: `low_confidence` cells (their runner-up could be right), and `unreadable_cols` (column 79 could hold anything).
- **`match`:** the match covers a low-confidence cell, or it changes when the unreadable columns hold a character instead of spaces. For example, `OK$` with flag `m` at the end of a row that reaches column 78 is uncertain, but `OK` is not. screend then keeps waiting up to 3 s for a version where the match is certain (a look-alike settling) before answering `uncertain`. It also answers `uncertain` at the timeout if the pattern would match with the doubtful cells read differently.
- **`gone`:** the pattern is absent as read, but would be present with the doubtful cells read differently.

**Other rules:**
- Versions with `signal: false` hold the last screen seen. They are not searched again, and don't count as `gone`.
- A wait made before the first screen has been read waits for it.
- Waits in progress end with `timeout` when screend stops.

### `GET /v1/history`

Query: `since=<seq>` (required), `limit=<n>` (default 500, at most 5000), `attrs=1`.

```json
{"history_truncated": false, "versions": [{"seq": 1843, "time": "...", "lines": ["..."], "...": "..."}], "more": false}
```

Each version is a full **Screen**. `more` is `true` when `limit` cut the list short (`limit` counts versions, not marks). Page by asking again with `since` set to the last `seq` + 1. Labels from `/v1/mark` appear in order as `{"seq": 1843, "time": "...", "mark": "TEST1 start"}`, after the version with that `seq`. `400` without `since`; `503 not_calibrated` as for `/v1/screen`.

### `GET /v1/snapshot.png`

Query:

| Parameter | Default | Meaning |
|---|---|---|
| `region` | whole frame | `top,left,bottom,right` in cells. With a calibration, the region is cut out cell by cell, and a wrapped row 0 is put back together. Pixels the capture doesn't hold are dark magenta (48, 0, 48). Without a calibration, 80×25 cells evenly over the frame |
| `scale` | `1` | Between 0.1 and 1 |
| `overlay` | `0` | `1` draws the cell grid, and in a region the low-confidence cells boxed in red |

Returns the latest frame as a PNG (`image/png`). The headers `X-Screend-Seq` and `X-Screend-Time` say which version it belongs to. Returns `503` if no frame has ever arrived.

### `POST /v1/mark`

```json
{"label": "TEST1 start"}
```

Writes a label (1–500 characters) into the screen history, both the in-memory window and the disk log, so a script's steps line up with the screen record. Replies with `{"seq": 1842, "time": "..."}`, where `seq` is the version current at the time.

### MCP: `/mcp`

Point any MCP client that supports Streamable HTTP at `http://127.0.0.1:8765/mcp`.

**Transport.** MCP over Streamable HTTP, stateless, written in screend itself (`mcp.py`) rather than with the `mcp` SDK:
- Each `POST` carries one JSON-RPC message (or a batch) and gets a JSON reply, or `202` for a notification.
- There is no SSE stream: `GET` is `405`.
- Protocol versions 2024-11-05 to 2025-11-25.
- A request with an `Origin` header from anywhere but this machine gets `403`.

**Tools.** They call the same code as the HTTP endpoints. They answer in text laid out for reading: row numbers down the left, trailing spaces removed, runs of blank rows folded into one line, and the low-confidence cells listed.

| Tool | Arguments | Same as |
|---|---|---|
| `screen_read` | `region`, `attrs` | `GET /v1/screen` |
| `screen_wait` | as `POST /v1/wait` (except `attrs`) | `POST /v1/wait` |
| `screen_history` | `since`, `limit` (default 50, at most 500) | `GET /v1/history`, showing only the rows each version changed |
| `screen_snapshot` | `region`, `scale` (default 0.5), `overlay` | `GET /v1/snapshot.png`, as an image |
| `screen_mark` | `label` | `POST /v1/mark` |
| `screen_status` | | `GET /v1/status` |

Errors such as `not_calibrated` come back as tool results with `isError: true`, so the model sees them.

### Phase 2: input

These need the bearer token. They also need a **lock**, so that two clients never type at the same time. `POST /v1/lock {"owner": "my-script", "ttl_s": 600}` takes it; `DELETE /v1/lock` releases it.

| Endpoint | Body |
|---|---|
| `POST /v1/keys` | `{"keys": ["ctrl+alt+del"]}` or `{"keys": ["enter", "f8", "down", "down", "enter"]}` |
| `POST /v1/type` | `{"text": "CALL A:\\TESTS\\TEST1\r", "layout": "uk", "char_delay_ms": 20}` |

## Errors

Errors are JSON: `{"error": "<code>", "detail": "<text>"}`.

| Status | `error` | When |
|---|---|---|
| `400` | `bad_request`, `bad_pattern`, `bad_region` | Invalid input |
| `401` | `unauthorized` | Phase 2 input without the token |
| `404` | `not_found` | Unknown path, or an endpoint not built yet |
| `409` | `locked` | Phase 2 input while another owner holds the lock |
| `503` | `device_missing`, `restarting`, `no_frame` | No frame available to work from |
| `503` | `not_calibrated` | Screen reads need a calibrated glyph set for this host |

A wait that times out or sees no signal is **not** an error: it's a `200` with `result` saying what happened.

## `screenclient.py`

One file, Python standard library only, to copy into your own project.

```python
from screenclient import Screen, ScreenUnavailable

scr = Screen()                      # SCREEND_URL or http://127.0.0.1:8765
scr.status()                        # dict
s = scr.read(attrs=False)           # ScreenState: .seq .lines .text .mode .cursor .low_confidence .attrs
start = s.seq
scr.mark("TEST1 start")
r = scr.wait_for(r"TEST1 (PASSED|FAILED)", since=start, timeout=900)
r.result, r.match, r.screen         # WaitResult; also r.matched, r.uncertain, r.timed_out
scr.wait_gone(r"Please wait", timeout=60)
scr.wait_stable(ms=1000, timeout=30)
scr.wait_change(since=start, timeout=10)
h = scr.history(since=start)        # History: .versions (ScreenState) .marks (Mark) .items .truncated; pages itself
png = scr.snapshot(region=(0, 0, 24, 79), scale=0.5)
scr.save_evidence(trace_dir, "TEST1_end", r)   # TEST1_end.txt + TEST1_end.png
```

- An unreachable daemon or a `503` raises `ScreenUnavailable`. Callers can catch it to fall back to another way of checking.
- Waits longer than 600 s are split into several requests, each passing the same `since`.
- `save_evidence` returns the two paths. The PNG is `None` when there is no frame.
