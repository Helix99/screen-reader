"""The preview's unwrap shader (unwrap.py): its mapping, and the real shader run headless through GStreamer GL."""

from pathlib import Path

import numpy as np
import pytest

from screend import unwrap
from screend.geometry import Geometry
from screend.recognise import learn

FRAMES = Path(__file__).parent / "frames"


def frame_path(name: str) -> Path:
    return FRAMES / f"{name}.yuyv"


@pytest.fixture(scope="module")
def geom():
    frames = [np.fromfile(frame_path(f"calib_v1_adapter2_{k}"), np.uint8).reshape(1080, 3840)
              for k in ("fresh", "stale")]
    return learn(frames).geometry


def test_plain_geometry_needs_no_unwrap():
    assert unwrap.uniforms(None)["enabled"] == 0
    assert unwrap.uniforms(Geometry.plain())["enabled"] == 0


def test_mapping_puts_row_0_back_together(geom):
    off = unwrap.offset(geom)
    top_out = geom.row_y0 + off                       # where row 0 starts in the output
    assert top_out == pytest.approx((1080 - 25 * geom.row_h) / 2)
    # row 0's first scanlines come from the strip, its last ones from the top of the frame
    assert unwrap.source_y(geom, top_out + 1) == pytest.approx(geom.wrap.strip_top + 0.8, abs=0.5)
    assert unwrap.source_y(geom, top_out + geom.row_h - 2) == pytest.approx(geom.row_h + geom.row_y0 - 2, abs=0.01)
    # the scanlines only some frames have are not shown
    assert unwrap.source_y(geom, top_out + 18) is None
    # rows 1-24 shift down by the same amount; above and below the screen is black (None)
    assert unwrap.source_y(geom, top_out + 5 * geom.row_h + 3) == pytest.approx(geom.row_y0 + 5 * geom.row_h + 3)
    assert unwrap.source_y(geom, top_out - 5) is None and unwrap.source_y(geom, top_out + 25 * geom.row_h + 1) is None


def test_structure_string(geom):
    s = unwrap.structure_string(unwrap.uniforms(geom))
    assert s.startswith("uniforms, enabled=(float)1.0000, ") and "period=(float)1015." in s


@pytest.mark.gst
def test_shader_output_matches_the_mapping(geom):
    """Run glupload ! glshader ! gldownload on a saved frame; every output row must be the frame row the mapping
    names (GL converts YUV as limited range, so compare by correlation, not by value)."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    Gst.init(None)
    if Gst.ElementFactory.find("glshader") is None:
        pytest.skip("no GStreamer GL")
    path = frame_path("calib_v1_adapter2_stale")
    pipe = Gst.parse_launch(
        f'filesrc location="{path}" blocksize={1920 * 1080 * 2} num-buffers=1 '
        "! rawvideoparse width=1920 height=1080 format=yuy2 framerate=60/1 "
        "! glupload ! glcolorconvert ! glshader name=sh ! gldownload ! videoconvert ! video/x-raw,format=GRAY8 "
        "! appsink name=out sync=false")
    sh = pipe.get_by_name("sh")
    sh.set_property("fragment", unwrap.FRAGMENT)
    sh.set_property("uniforms", Gst.Structure.new_from_string(unwrap.structure_string(unwrap.uniforms(geom))))
    pipe.set_state(Gst.State.PLAYING)
    try:
        sample = pipe.get_by_name("out").emit("try-pull-sample", 10 * Gst.SECOND)
        if sample is None:
            pytest.skip("GL pipeline produced no frame (no GL display?)")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        data = np.frombuffer(info.data, np.uint8).copy()
        buf.unmap(info)
    finally:
        pipe.set_state(Gst.State.NULL)
    out = data.reshape(1080, -1)[:, :1920].astype(float)
    luma = np.fromfile(path, np.uint8).reshape(1080, 3840)[:, 0::2].astype(float)

    def fit(shift: float) -> list[float]:
        """Correlation of each output row with the frame row the mapping names, moved by `shift` px."""
        cs = []
        for yo in range(0, 1080, 3):
            ys = unwrap.source_y(geom, yo + 0.5)
            a = out[yo, 40:1880]
            if ys is None:
                assert a.max() < 60, f"output row {yo} should be black or magenta"
                continue
            f = ys - 0.5 + shift                   # the shader samples between rows, linearly
            i, w = int(np.floor(f)), f - np.floor(f)
            b = luma[i, 40:1880] * (1 - w) + luma[min(i + 1, 1079), 40:1880] * w
            if b.std() >= 5:                       # blank rows have nothing to correlate
                cs.append(np.corrcoef(a, b)[0, 1])
        return cs

    exact = fit(0.0)
    assert len(exact) > 150 and np.mean(exact) > 0.98 and np.mean(np.array(exact) > 0.9) > 0.95
    for shift in (-1.0, -0.5, 0.5, 1.0):           # and no other alignment fits as well
        assert np.mean(fit(shift)) < np.mean(exact) - 0.01


def luma_of(name: str) -> np.ndarray:
    return np.fromfile(frame_path(name), np.uint8).reshape(1080, 3840)[:, 0::2]


def test_calibrated_layout_is_recognised(geom):
    for name in ("calib_v1_adapter2_fresh", "calib_v1_adapter2_stale", "dosmenu_adapter2_cursor_on",
                 "dosmenu_adapter2_cursor_off"):
        assert unwrap.matches(geom, luma_of(name)), name


def test_a_frame_filling_the_capture_is_shown_as_captured(geom):
    """The first adapter's DOS screen fills the frame, as a standard VGA mode does: picture in the blanking."""
    assert not unwrap.matches(geom, luma_of("freedos_boot_lenovo"))
    assert unwrap.matches(Geometry.plain(), luma_of("freedos_boot_lenovo"))   # nothing to compare against


def test_show_missing_uniform(geom):
    assert unwrap.uniforms(geom)["show_missing"] == 1.0
    assert unwrap.uniforms(geom, show_missing=False)["show_missing"] == 0.0
    assert "show_missing=(float)0.0000" in unwrap.structure_string(unwrap.uniforms(geom, show_missing=False))


def test_reader_switches_layout_after_a_few_frames(geom):
    from screend.frames import FrameStore
    from screend.live import LAYOUT_FRAMES, LiveReader
    from screend.recognise import learn

    frames = [np.fromfile(frame_path(f"calib_v1_adapter2_{k}"), np.uint8).reshape(1080, 3840)
              for k in ("fresh", "stale")]
    seen = []
    r = LiveReader(FrameStore(1920, 1080), lambda: "live", learn(frames), on_layout=seen.append)
    other = luma_of("freedos_boot_lenovo")
    for _ in range(LAYOUT_FRAMES - 1):
        r._check_layout(other)
    assert r.layout_ok and seen == []
    r._check_layout(luma_of("calib_v1_adapter2_fresh"))      # a matching frame resets the count
    for _ in range(LAYOUT_FRAMES):
        r._check_layout(other)
    assert not r.layout_ok and seen == [False]
    for _ in range(LAYOUT_FRAMES):
        r._check_layout(luma_of("dosmenu_adapter2_cursor_on"))
    assert r.layout_ok and seen == [False, True]
