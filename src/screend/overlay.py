"""Overlays drawn on the preview video by the GL sink, from GstVideoOverlayComposition meta.

The video frame itself is never converted or copied for this: overlaycomposition attaches the rectangles and
glimagesink blends them on the GPU. The status text is not drawn here: it lives in the preview window's footer,
so it never hides DOS text.
"""

from __future__ import annotations

import dataclasses
import sys

import cairo
import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo  # noqa: E402

from . import unwrap  # noqa: E402

if sys.byteorder != "little":  # cairo ARGB32 is native-endian; BGRA in memory only on little-endian
    raise RuntimeError("overlay rendering assumes a little-endian host")


def _rect_from_surface(surface: cairo.ImageSurface, x: int, y: int) -> GstVideo.VideoOverlayRectangle:
    surface.flush()
    w, h = surface.get_width(), surface.get_height()
    if surface.get_stride() != w * 4:
        raise ValueError("unexpected cairo stride")
    buf = Gst.Buffer.new_wrapped(bytes(surface.get_data()))
    GstVideo.buffer_add_video_meta(buf, GstVideo.VideoFrameFlags.NONE, GstVideo.VideoFormat.BGRA, w, h)
    return GstVideo.VideoOverlayRectangle.new_raw(buf, x, y, w, h, GstVideo.VideoOverlayFormatFlags.PREMULTIPLIED_ALPHA)


def grid_surface(width: int, height: int, cols: int, rows: int, geometry=None) -> cairo.ImageSurface:
    """Cell lines over the whole frame: evenly spaced, or where a calibrated geometry puts them. With a wrapped
    geometry, the strip below the picture gets row 0's and row 1's lines too."""
    s = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(s)
    cr.set_antialias(cairo.ANTIALIAS_NONE)
    cr.set_line_width(1)
    cr.set_source_rgba(0.0, 0.8, 1.0, 0.30)
    if geometry is None:
        xs = [min(width - 1, round(i * width / cols)) for i in range(cols + 1)]
        bands = [(0, height, [min(height - 1, round(j * height / rows)) for j in range(rows + 1)])]
    else:
        g = geometry
        xs = [round(g.col_x0 + i * g.col_w) for i in range(g.cols + 1)]
        ys = [round(g.row_y0 + j * g.row_h) for j in range(g.rows + 1)]
        bands = [(0, round(g.active_bottom), ys)]
        if g.wrap is not None:
            p = g.wrap.period
            bands.append((round(g.wrap.strip_top), height,
                          [round(g.row_y0 + j * g.row_h + p) for j in range(3)]))
    for y0, y1, ys in bands:
        for x in xs:
            if 0 <= x < width:
                cr.move_to(x + 0.5, y0)
                cr.line_to(x + 0.5, y1)
        for y in ys:
            if y0 <= y < y1:
                cr.move_to(0, y + 0.5)
                cr.line_to(width, y + 0.5)
    cr.stroke()
    return s


def box_surface(w: int, h: int, rgba) -> cairo.ImageSurface:
    s = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    cr = cairo.Context(s)
    cr.set_line_width(2)
    cr.set_source_rgba(*rgba)
    cr.rectangle(1, 1, w - 2, h - 2)
    cr.stroke()
    return s


class Overlay:
    """Holds the current composition. The streaming thread reads `current` from the draw signal; the main thread
    replaces it. A single attribute assignment is atomic in CPython, so no lock is needed."""

    def __init__(self, width: int, height: int, cols: int, rows: int, show_grid: bool):
        self.width, self.height = width, height
        self.cols, self.rows = cols, rows
        self.geometry = None
        self.unwrapped = False
        self.show_grid = show_grid
        self.show_marks = True
        self.marks: list[tuple[int, int]] = []
        self._grid: GstVideo.VideoOverlayRectangle | None = None
        self.current: GstVideo.VideoOverlayComposition | None = None
        self.rebuild()

    def set_geometry(self, geometry, unwrapped: bool = False) -> None:
        """Draw the grid where a calibration profile puts the cells (None: evenly over the frame). unwrapped: the
        preview shows the picture through the unwrap shader, so the cells are where it puts them."""
        self.geometry = geometry
        self.unwrapped = unwrapped and geometry is not None and unwrap.uniforms(geometry)["enabled"] > 0
        if geometry is not None:
            self.cols, self.rows = geometry.cols, geometry.rows
        self._grid = None
        self.rebuild()

    def _shown(self):
        """The geometry as drawn on the preview: the unwrap shader moves every row by the same offset."""
        g = self.geometry
        if g is None or not self.unwrapped:
            return g
        return dataclasses.replace(g, row_y0=g.row_y0 + unwrap.offset(g), wrap=None,
                                   active_bottom=g.row_y0 + unwrap.offset(g) + g.rows * g.row_h)

    def set_marks(self, cells: list[tuple[int, int]]) -> None:
        """Cells to box: the low-confidence ones in the current screen version."""
        if cells != self.marks:
            self.marks = list(cells)
            self.rebuild()

    def set_show_marks(self, on: bool) -> None:
        """Box the low-confidence cells (True), or not."""
        if on != self.show_marks:
            self.show_marks = on
            self.rebuild()

    def toggle_grid(self) -> bool:
        self.show_grid = not self.show_grid
        self.rebuild()
        return self.show_grid

    def rebuild(self) -> None:
        rects = []
        if self.show_grid:
            if self._grid is None:
                self._grid = _rect_from_surface(
                    grid_surface(self.width, self.height, self.cols, self.rows, self._shown()), 0, 0)
            rects.append(self._grid)
        g = self._shown()
        if g is not None and self.show_marks:
            for r, c in self.marks[:200]:
                y0, x0, y1, x1 = g.cell_rect(r, c)
                if y0 < 0 and g.wrap is not None:
                    y0 = 0
                x0, y0 = max(0, int(x0)), max(0, int(y0))
                w, h = min(self.width - x0, int(round(x1 - x0))), min(self.height - y0, int(round(y1 - y0)))
                if w > 4 and h > 4:
                    rects.append(_rect_from_surface(box_surface(w, h, (1.0, 0.25, 0.1, 0.9)), x0, y0))
        if not rects:
            self.current = None
            return
        comp = GstVideo.VideoOverlayComposition.new(rects[0])
        for r in rects[1:]:
            comp.add_rectangle(r)
        self.current = comp

    def on_draw(self, _element, _sample):
        return self.current
