"""The preview's unwrap: a GLSL fragment shader for glshader that shows the text screen the right way up.

With the current adapter the capture holds row 0 in two pieces (its bottom at the top of the frame, its top in a
strip below the picture), and blanking in between. The shader shows the 25 rows as one picture, centred in the
frame: output y = unwrapped y + offset. Each output pixel reads the frame where the geometry says that point of the
screen is. Where the capture doesn't hold that point, the pixel is dark magenta, as in snapshots: column 79, and
the few scanlines of row 0 that are only in some frames. A shader is stateless and can't tell which frames those are.
With `show_missing` off (the preview's h key) those pixels are black instead.

The unwrap only fits the signal it was calibrated on. When the PC shows anything else (a standard VGA mode the
capture scales to fill the frame, another adapter), matches() says so and the preview shows the frame as captured.

Only the preview is unwrapped. The recogniser reads the raw frame through the geometry itself, so it can use those
scanlines when a frame has them (docs/PLAN.md).
"""

from __future__ import annotations

FRAGMENT = """#version 100
#ifdef GL_ES
precision highp float;
#endif
varying vec2 v_texcoord;
uniform sampler2D tex;
uniform float enabled;    /* 0: the frame as captured */
uniform float fw;         /* frame size, px */
uniform float fh;
uniform float offset;     /* output y = unwrapped y + offset */
uniform float top;        /* unwrapped y of the screen's top and bottom */
uniform float bottom;
uniform float main_end;   /* the picture's end in the frame (then blanking) */
uniform float period;     /* a line above the frame is at y + period; 0: no wrap */
uniform float strip_top;  /* the strip's part that is valid in every frame */
uniform float strip_end;
uniform float right;      /* the picture's right edge */
uniform float show_missing; /* 1: dark magenta where the capture doesn't hold the screen; 0: black */

void main () {
  if (enabled < 0.5) {
    gl_FragColor = texture2D(tex, v_texcoord);
    return;
  }
  vec4 missing = vec4(48.0 / 255.0 * show_missing, 0.0, 48.0 / 255.0 * show_missing, 1.0);
  float yu = v_texcoord.y * fh - offset;
  if (yu < top || yu >= bottom) {
    gl_FragColor = vec4(0.0, 0.0, 0.0, 1.0);
    return;
  }
  float ys = yu;
  if (yu < 0.0) {
    ys = yu + period;
    if (period == 0.0 || ys < strip_top || ys >= strip_end) {
      gl_FragColor = missing;
      return;
    }
  } else if (yu >= main_end) {
    gl_FragColor = missing;
    return;
  }
  if (v_texcoord.x * fw >= right) {
    gl_FragColor = missing;
    return;
  }
  gl_FragColor = texture2D(tex, vec2(v_texcoord.x, ys / fh));
}
"""

OFF = {"enabled": 0.0, "fw": 1920.0, "fh": 1080.0, "offset": 0.0, "top": 0.0, "bottom": 0.0, "main_end": 0.0,
       "period": 0.0, "strip_top": 0.0, "strip_end": 0.0, "right": 0.0, "show_missing": 1.0}

BLANK_AFTER = 40.0     # px after the text's end before the blanking (the picture's border lies between)
BLANK_BEFORE = 8.0     # px kept clear of the strip
BLANK_LUMA = 24        # brighter than DOS black (0-9) plus the capture's noise
BLANK_MAX_LIT = 8      # sampled pixels allowed above BLANK_LUMA before the blanking counts as picture


def offset(g) -> float:
    """Output y minus unwrapped y: the screen centred vertically in the frame."""
    return (g.height - g.rows * g.row_h) / 2 - g.row_y0


def uniforms(g, show_missing: bool = True) -> dict[str, float]:
    """Shader uniforms for a geometry, or the pass-through ones for None. A geometry that doesn't wrap and fills
    the frame needs no unwrapping either."""
    if g is None or (g.wrap is None and abs(g.row_y0) < 1 and abs(g.rows * g.row_h - g.height) < 2):
        return dict(OFF)
    w = g.wrap
    return {
        "enabled": 1.0, "fw": float(g.width), "fh": float(g.height), "offset": offset(g),
        "top": g.row_y0, "bottom": g.row_y0 + g.rows * g.row_h, "main_end": g.active_bottom,
        "period": w.period if w else 0.0, "strip_top": w.strip_top if w else 0.0,
        "strip_end": w.stale_end if w else 0.0, "right": g.active_right,
        "show_missing": 1.0 if show_missing else 0.0,
    }


def blanking_band(g) -> tuple[int, int] | None:
    """The frame rows that are vertical blanking in the calibrated layout (always black there), or None if the
    geometry has no such band to look at."""
    if g is None or g.wrap is None:
        return None
    y0 = int(g.active_bottom + BLANK_AFTER)
    y1 = int(g.wrap.strip_top - BLANK_BEFORE)
    return (y0, y1) if y1 - y0 >= 8 else None


def matches(g, luma) -> bool:
    """Whether a frame (luma, height x width) can be the signal the geometry was calibrated on: its blanking band
    and the strip right of the picture are black. A frame with picture there (a standard VGA mode filling the
    frame) is not. A dark screen can't be told apart, so it counts as matching."""
    band = blanking_band(g)
    if band is None:
        return True
    y0, y1 = band
    lit = int((luma[y0:y1:2, ::4] > BLANK_LUMA).sum())
    x0 = int(g.active_right + BLANK_BEFORE)            # right of the picture (column 79 with adapter 2)
    if g.width - x0 >= 8:
        lit += int((luma[:int(g.active_bottom):4, x0::2] > BLANK_LUMA).sum())
    return lit < BLANK_MAX_LIT


def structure_string(u: dict[str, float]) -> str:
    """The uniforms as the GstStructure string glshader's `uniforms` property takes."""
    return "uniforms, " + ", ".join(f"{k}=(float){v:.4f}" for k, v in u.items())


def source_y(g, y_out: float) -> float | None:
    """The frame y the shader reads for output y (continuous coordinates), or None if it draws black or magenta.
    The same arithmetic as the shader, for tests and for the overlay."""
    u = uniforms(g)
    if not u["enabled"]:
        return y_out
    yu = y_out - u["offset"]
    if yu < u["top"] or yu >= u["bottom"]:
        return None
    if yu < 0:
        ys = yu + u["period"]
        return ys if u["period"] and u["strip_top"] <= ys < u["strip_end"] else None
    return yu if yu < u["main_end"] else None
