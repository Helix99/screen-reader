"""Frame helpers: YUY2 to RGB, cell regions, scaling, grid drawing and PNG encoding (numpy and stdlib only)."""

from __future__ import annotations

import struct
import zlib

import numpy as np


def yuy2_to_rgb(frame: np.ndarray) -> np.ndarray:
    """(h, w*2) uint8 YUY2 -> (h, w, 3) uint8 RGB.

    The capture device sends full-range values (black measured at 0-9, white at 255), so this is full-range BT.601.
    Chroma is shared by each pixel pair and repeated for both.
    """
    h, w2 = frame.shape
    f = frame.reshape(h, w2 // 4, 4).astype(np.float32)
    y = np.empty((h, w2 // 2), np.float32)
    y[:, 0::2] = f[:, :, 0]
    y[:, 1::2] = f[:, :, 2]
    u = np.repeat(f[:, :, 1] - 128.0, 2, axis=1)
    v = np.repeat(f[:, :, 3] - 128.0, 2, axis=1)
    rgb = np.empty((h, w2 // 2, 3), np.float32)
    rgb[..., 0] = y + 1.402 * v
    rgb[..., 1] = y - 0.344136 * u - 0.714136 * v
    rgb[..., 2] = y + 1.772 * u
    return np.clip(rgb + 0.5, 0, 255).astype(np.uint8)


def cell_box(region, cols: int, rows: int, width: int, height: int) -> tuple[int, int, int, int]:
    """Region [top, left, bottom, right] (inclusive cells) -> pixel box (y0, x0, y1, x1), end exclusive."""
    top, left, bottom, right = (int(v) for v in region)
    if not (0 <= top <= bottom < rows and 0 <= left <= right < cols):
        raise ValueError(f"region {list(region)} is outside the {cols}x{rows} grid")
    cw, ch = width / cols, height / rows
    return (round(top * ch), round(left * cw), round((bottom + 1) * ch), round((right + 1) * cw))


def scale_rgb(rgb: np.ndarray, scale: float) -> np.ndarray:
    """Downscale by `scale` (0 < scale <= 1). Integer factors average blocks; others sample the nearest pixel."""
    if not 0 < scale <= 1:
        raise ValueError("scale must be in (0, 1]")
    if scale == 1:
        return rgb
    h, w = rgb.shape[:2]
    k = 1 / scale
    if abs(k - round(k)) < 1e-6 and round(k) > 1:
        k = round(k)
        hh, ww = h // k, w // k
        blocks = rgb[: hh * k, : ww * k].reshape(hh, k, ww, k, 3).astype(np.float32)
        return (blocks.mean(axis=(1, 3)) + 0.5).astype(np.uint8)
    nh, nw = max(1, round(h * scale)), max(1, round(w * scale))
    ys = ((np.arange(nh) + 0.5) * h / nh).astype(int)
    xs = ((np.arange(nw) + 0.5) * w / nw).astype(int)
    return rgb[ys][:, xs]


def draw_grid(rgb: np.ndarray, cols: int, rows: int, colour=(0, 200, 255), alpha: float = 0.35) -> np.ndarray:
    """Blend the cell grid onto a full-frame RGB image (a copy is returned)."""
    out = rgb.astype(np.float32)
    h, w = rgb.shape[:2]
    c = np.array(colour, np.float32)
    xs = sorted({min(w - 1, round(i * w / cols)) for i in range(cols + 1)})
    ys = sorted({min(h - 1, round(j * h / rows)) for j in range(rows + 1)})
    out[:, xs] = out[:, xs] * (1 - alpha) + c * alpha
    out[ys, :] = out[ys, :] * (1 - alpha) + c * alpha
    return out.astype(np.uint8)


def encode_png(rgb: np.ndarray, level: int = 3) -> bytes:
    """RGB uint8 (h, w, 3) -> PNG bytes. Filter type 0 on every row; good enough for mostly-black text screens."""
    rgb = np.ascontiguousarray(rgb, dtype=np.uint8)
    h, w = rgb.shape[:2]
    raw = np.empty((h, 1 + w * 3), np.uint8)
    raw[:, 0] = 0
    raw[:, 1:] = rgb.reshape(h, w * 3)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw.tobytes(), level))
        + chunk(b"IEND", b"")
    )
