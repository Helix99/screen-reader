import io
import zlib
from pathlib import Path

import numpy as np
import pytest

from screend.image import cell_box, draw_grid, encode_png, scale_rgb, yuy2_to_rgb

FRAMES = Path(__file__).parent / "frames"


def yuy2(y0, u, y1, v, w=2, h=1):
    return np.tile(np.array([y0, u, y1, v], np.uint8), (h, w // 2))


def test_grey_and_black_stay_neutral():
    rgb = yuy2_to_rgb(yuy2(0, 128, 200, 128))
    assert rgb[0, 0].tolist() == [0, 0, 0]
    assert rgb[0, 1].tolist() == [200, 200, 200]


def test_red_dos_text_converts_to_red():
    # Measured on the capture: red DOS text has Y about 80 with V well above 128.
    r, g, b = yuy2_to_rgb(yuy2(80, 110, 80, 170))[0, 0].tolist()
    assert r > 120 and g < 80 and b < 80


def test_cell_box_matches_measured_dos_grid():
    # 80x25 fills 1920x1080: 24 x 43.2 px per cell.
    assert cell_box([0, 0, 24, 79], 80, 25, 1920, 1080) == (0, 0, 1080, 1920)
    assert cell_box([9, 27, 9, 31], 80, 25, 1920, 1080) == (389, 648, 432, 768)
    with pytest.raises(ValueError):
        cell_box([0, 0, 25, 79], 80, 25, 1920, 1080)
    with pytest.raises(ValueError):
        cell_box([3, 0, 2, 79], 80, 25, 1920, 1080)


def test_scale_integer_factor_averages_blocks():
    rgb = np.zeros((4, 4, 3), np.uint8)
    rgb[0, 0] = 200
    out = scale_rgb(rgb, 0.5)
    assert out.shape == (2, 2, 3)
    assert out[0, 0].tolist() == [50, 50, 50]


def test_scale_other_factor_and_bounds():
    assert scale_rgb(np.zeros((1080, 1920, 3), np.uint8), 0.3).shape == (324, 576, 3)
    with pytest.raises(ValueError):
        scale_rgb(np.zeros((2, 2, 3), np.uint8), 0)


def test_draw_grid_marks_cell_edges_only():
    out = draw_grid(np.zeros((1080, 1920, 3), np.uint8), 80, 25)
    assert out[10, 24].any() and out[43, 10].any()  # column line at x=24, row line at y=43
    assert not out[10, 12].any()


def decode_png(data: bytes) -> np.ndarray:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, w, h = 8, b"", 0, 0
    while pos < len(data):
        n = int.from_bytes(data[pos:pos + 4], "big")
        tag, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        crc = int.from_bytes(data[pos + 8 + n:pos + 12 + n], "big")
        assert zlib.crc32(tag + body) & 0xFFFFFFFF == crc
        if tag == b"IHDR":
            w, h = int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big")
            assert body[8:10] == b"\x08\x02"
        elif tag == b"IDAT":
            idat += body
        pos += 12 + n
    raw = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(h, 1 + w * 3)
    assert (raw[:, 0] == 0).all()
    return raw[:, 1:].reshape(h, w, 3)


def test_png_round_trip():
    rgb = (np.arange(5 * 7 * 3) % 256).astype(np.uint8).reshape(5, 7, 3)
    assert (decode_png(encode_png(rgb)) == rgb).all()


def test_png_opens_in_pillow():
    PIL = pytest.importorskip("PIL.Image")
    rgb = np.zeros((10, 20, 3), np.uint8)
    rgb[:, :, 1] = 255
    img = PIL.open(io.BytesIO(encode_png(rgb)))
    assert img.size == (20, 10) and img.getpixel((3, 3)) == (0, 255, 0)


def test_saved_dos_frame_text_is_bright_on_black():
    raw = np.fromfile(FRAMES / "freedos_boot_lenovo.yuyv", np.uint8).reshape(1080, 3840)
    rgb = yuy2_to_rgb(raw)
    y0, x0, y1, x1 = cell_box([12, 0, 12, 42], 80, 25, 1920, 1080)  # "unable to load an appropriate CD/DVD driver"
    red = rgb[y0:y1, x0:x1].reshape(-1, 3)
    ink = red[red.max(axis=1) > 100]
    assert len(ink) > 500
    assert (ink[:, 0].astype(int) - ink[:, 1]).mean() > 60  # red text is red
    assert rgb[540:560, 1800:1900].max() < 40               # empty area is black
