"""The preview window: GTK, with glimagesink drawing straight into a native child window.

Layout: a stack (the video, or a NO SIGNAL / DEVICE MISSING page) above a one-line footer with the status. The
video is never composited by GTK: glimagesink owns the child X window, so the display path stays GPU-only.

Keys: g grid on/off, u unwrap on/off, h highlights on/off (the dead area in magenta and the red boxes on
uncertain cells), s footer on/off, f fullscreen. Closing the window quits screend (capture and API stop).
"""

from __future__ import annotations

import logging

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkX11", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GdkX11, GLib, Gtk, Pango  # noqa: E402,F401  (GdkX11 registers get_xid)

log = logging.getLogger(__name__)

CSS = b"""
#screend-video, #screend-message { background-color: #000000; }
#screend-message label { color: #e0e0e0; }
#screend-footer { background-color: #1b1b1b; color: #d0d0d0; padding: 2px 8px; font-family: monospace; }
"""

STATE_COLOURS = {
    "live": "#4caf50",
    "starting": "#bbbbbb",
    "no_signal": "#ff9800",
    "restarting": "#ff9800",
    "device_missing": "#f44336",
}


class PreviewWindow:
    def __init__(self, app: Gtk.Application, x: int, y: int, width: int, height: int, show_footer: bool, on_key):
        """x, y, width, height: physical pixels for the video area. on_key(name) -> None."""
        self.on_key = on_key
        self.xid: int | None = None

        prov = Gtk.CssProvider()
        prov.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.win = Gtk.ApplicationWindow(application=app, title="screend")
        self.win.set_name("screend")
        self.win.set_icon_name("video-display")
        self.win.connect("key-press-event", self._on_key)

        self.video = Gtk.DrawingArea()
        self.video.set_name("screend-video")
        self.video.set_hexpand(True)
        self.video.set_vexpand(True)
        self.video.connect("realize", self._on_video_realize)
        self.video.connect("draw", lambda *_: True)  # glimagesink paints this window; GTK must not

        self.big = Gtk.Label()
        self.big.set_use_markup(True)
        msg = Gtk.EventBox()
        msg.set_name("screend-message")
        msg.add(self.big)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.stack.add_named(self.video, "video")
        self.stack.add_named(msg, "message")

        self.footer = Gtk.Label(xalign=0)
        self.footer.set_use_markup(True)
        self.footer.set_ellipsize(Pango.EllipsizeMode.END)  # never let the footer widen the window
        self.footer_box = Gtk.EventBox()
        self.footer_box.set_name("screend-footer")
        self.footer_box.add(self.footer)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(self.stack, True, True, 0)
        box.pack_start(self.footer_box, False, False, 0)
        self.win.add(box)

        # GTK works in logical pixels; the desktop runs at 2x, so divide by the scale of the monitor at (x, y).
        display = Gdk.Display.get_default()
        mon = display.get_monitor_at_point(x, y) or display.get_primary_monitor() or display.get_monitor(0)
        scale = mon.get_scale_factor() if mon else 1
        self.scale = scale
        self.win.set_default_size(max(1, width // scale), max(1, height // scale))
        self.win.move(x // scale, y // scale)
        self.win.show_all()
        self.footer_box.set_visible(show_footer)
        self.show_state("starting", "")
        # Size the window so the video area itself is width x height physical pixels: the capture shown 1:1.
        self._video_size = (max(1, width // scale), max(1, height // scale))
        self.fit_video()
        self.stack.set_visible_child_name("message")
        log.info("preview window at %d,%d %dx%d (scale %d)", x, y, width, height, scale)

    def fit_video(self) -> None:
        vw, vh = self._video_size
        fh = self.footer_box.get_preferred_height()[1] if self.footer_box.get_visible() else 0
        self.win.resize(vw, vh + fh)

    # ---- glimagesink hookup -------------------------------------------------------------------------------------
    def _on_video_realize(self, widget):
        gdkwin = widget.get_window()
        if not gdkwin.ensure_native():
            log.error("could not give the video area a native window; the preview will open its own window")
            return
        self.xid = gdkwin.get_xid()
        log.debug("video area xid 0x%x", self.xid)

    # ---- events -------------------------------------------------------------------------------------------------
    def present(self) -> None:
        self.win.present()

    def _on_key(self, _w, ev):
        name = Gdk.keyval_name(ev.keyval) or ""
        if name == "f":
            if self.win.get_window().get_state() & Gdk.WindowState.FULLSCREEN:
                self.win.unfullscreen()
            else:
                self.win.fullscreen()
        elif name == "s":
            self.footer_box.set_visible(not self.footer_box.get_visible())
            self.fit_video()
        self.on_key(name)
        return True

    # ---- state --------------------------------------------------------------------------------------------------
    def show_state(self, state: str, footer_text: str) -> None:
        """Call from the GTK main thread only."""
        live = state == "live"
        want = "video" if live else "message"
        if self.stack.get_visible_child_name() != want:
            self.stack.set_visible_child_name(want)
        if not live:
            title = {"starting": "STARTING", "no_signal": "NO SIGNAL", "restarting": "RESTARTING CAPTURE",
                     "device_missing": "CAPTURE DEVICE MISSING"}.get(state, state.upper())
            colour = STATE_COLOURS.get(state, "#ffffff")
            self.big.set_markup(f'<span size="xx-large" weight="bold" foreground="{colour}">{title}</span>')
        colour = STATE_COLOURS.get(state, "#ffffff")
        self.footer.set_markup(f'<span foreground="{colour}">●</span> {GLib.markup_escape_text(footer_text)}')
