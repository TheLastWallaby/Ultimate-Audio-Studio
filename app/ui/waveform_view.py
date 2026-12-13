"""Interactive canvas waveform renderer with peak mirroring, marker dragging, and zoom support."""

from __future__ import annotations

import contextlib
import math
import tkinter as tk
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config import format_time
from app.core.waveform import get_waveform_bounds, time_from_waveform_x, time_to_waveform_x
from app.ui.theme import (
    BORDER_MAIN,
    COLOR_ACCENT,
    COLOR_DOWNLOAD,
    COLOR_PLAY,
    FONT_BODY,
    FONT_SMALL_BOLD,
    FONT_WAVE_RULER,
    TEXT_MUTED,
    scaled_px,
)

if TYPE_CHECKING:
    from app.ui.features.base import AppBase


@dataclass(frozen=True, slots=True)
class _Frame:
    width: int
    height: int
    start: float
    end: float
    needle: float

    def color(self, x: float) -> str:
        """Return the bar color at a position in the current clip."""
        if not self.start <= x <= self.end:
            return "#94a3b8"
        return COLOR_PLAY if x <= self.needle else COLOR_ACCENT


class WaveformView:
    """Manages waveform drawing, marker handles, needle updates, and zoom toggling on a Tkinter Canvas."""

    MARKER_HIT_TOLERANCE = 22

    def __init__(self, canvas: tk.Canvas, app: AppBase) -> None:
        self.canvas = canvas
        self.app = app
        self._resize_timer: str | None = None
        self._bar_colors: list[str] = []
        self._last_frame: _Frame | None = None
        self._last_sig: tuple[object, ...] | None = None

        self.canvas.bind("<Configure>", self._on_configure)
        self.canvas.bind("<Motion>", self.on_hover)
        self.canvas.bind("<Button-1>", self.on_click)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)

    def _on_configure(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        if self._resize_timer:
            with contextlib.suppress(tk.TclError):
                self.app.root.after_cancel(self._resize_timer)
        self._resize_timer = self.app.root.after(80, self.render)

    def get_bounds(self) -> tuple[float, float]:
        return get_waveform_bounds(
            getattr(self.app, "track_duration", 0.0),
            getattr(self.app, "clip_start_sec", 0.0),
            getattr(self.app, "clip_end_sec", 0.0),
            zoomed=getattr(self.app, "waveform_zoomed", False),
        )

    def time_to_x(self, t: float, w: float) -> float:
        z_start, z_end = self.get_bounds()
        return time_to_waveform_x(t, w, z_start, z_end)

    def time_from_x(self, px: float, w: float) -> float:
        z_start, z_end = self.get_bounds()
        return min(getattr(self.app, "track_duration", 0.0), time_from_waveform_x(px, w, z_start, z_end))

    def get_marker_x_coords(self) -> tuple[float, float]:
        w = max(1, self.canvas.winfo_width())
        xs = self.time_to_x(self.app.clip_start_sec, w)
        xe = self.time_to_x(self.app.clip_end_sec, w)
        return xs, xe

    def toggle_zoom(self) -> None:
        self.app.waveform_zoomed = not getattr(self.app, "waveform_zoomed", False)
        if hasattr(self.app, "btn_zoom"):
            if self.app.waveform_zoomed:
                self.app.btn_zoom.config(text="🔍 Full Song", fg=COLOR_DOWNLOAD)
                self.app.set_status("Waveform zoomed to active clip region.")
            else:
                self.app.btn_zoom.config(text="🔍 Zoom Clip", fg=COLOR_ACCENT)
                self.app.set_status("Waveform showing full song.")
        self.render(full_redraw=True)

    def on_hover(self, event: tk.Event[tk.Misc]) -> None:
        if not self.app.selected_file_path or self.app.track_duration <= 0 or self.app._progress_dragging:
            return
        xs, xe = self.get_marker_x_coords()
        tol = self.MARKER_HIT_TOLERANCE
        if abs(event.x - xs) <= tol or abs(event.x - xe) <= tol:
            self.canvas.config(cursor="sb_h_double_arrow")
        else:
            self.canvas.config(cursor="")

    def render(self, full_redraw: bool = False) -> None:
        """Rebuild the ruler and bars only when the visible audio or geometry changes."""
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        w, h = w if w > 1 else 400, h if h > 1 else 90
        position = (
            self.app._current_play_seconds()
            if self.app.is_playing_main or self.app.is_playing_playlist
            else float(self.app.scale_progress.get())
        )
        bounds = self.get_bounds()
        frame = _Frame(
            w,
            h,
            time_to_waveform_x(self.app.clip_start_sec, w, *bounds),
            time_to_waveform_x(self.app.clip_end_sec, w, *bounds),
            time_to_waveform_x(position, w, *bounds),
        )
        peaks = self.app._current_peaks
        message = "" if any(p > 0.001 for p in peaks) else self._placeholder()
        signature = (w, h, bounds, self.app.track_duration, self.app.waveform_zoomed, tuple(peaks), message)
        previous = self._last_frame
        if full_redraw or signature != self._last_sig or previous is None or not self.canvas.find_withtag("needle"):
            self._draw(frame, message)
            self._last_sig = signature
        elif frame != previous:
            self._move(frame, previous)
        self._last_frame = frame

    def _placeholder(self) -> str:
        if not self.app.selected_file_path:
            return "Click a song in your Library to play and trim audio"
        if self.app._waveform_loading or not self.app._waveform_queue.empty():
            return "Analyzing audio waveform..."
        return "Waveform preview unavailable for this track"

    def _draw_ruler(self, w: int, h: int) -> None:
        start, end = self.get_bounds()
        span = end - start
        step = next((tick for limit, tick in ((20, 2), (60, 5), (120, 10), (300, 30), (600, 60)) if span <= limit), 120)
        # A long recording must not create thousands of overlapping time labels.
        step *= max(1, math.ceil(span * 55 / (w * step)))
        for tick in range(math.ceil(start / step) * step, math.floor(end) + 1, step):
            x = time_to_waveform_x(tick, w, start, end)
            if 22 <= x <= w - 22:
                self.canvas.create_line(x, h - 6, x, h, fill="#cbd5e1", width=1, tags="ruler")
                self.canvas.create_text(
                    x, h - 7, text=format_time(tick), fill="#475569", font=FONT_WAVE_RULER, anchor="s", tags="ruler"
                )

    def _draw_bars(self, frame: _Frame) -> None:
        start, end = self.get_bounds()
        peaks = self.app._current_peaks
        n = len(peaks)
        mid = frame.height / 2
        width = frame.width / n
        duration = max(0.1, self.app.track_duration)
        for index in range(n):
            time = start + (index / n) * (end - start)
            peak = peaks[min(n - 1, int(time * n / duration))]
            x = index * width
            height = max(2.0, peak * (mid - 6))
            color = frame.color(x)
            self._bar_colors.append(color)
            self.canvas.create_rectangle(
                x,
                mid - height,
                x + max(1, width - 1),
                mid + height,
                fill=color,
                outline="",
                tags=("bars", f"bar_{index}"),
            )

    def _draw(self, frame: _Frame, message: str) -> None:
        c = self.canvas
        w, h = frame.width, frame.height
        mid = h / 2
        c.delete("all")
        self._bar_colors.clear()
        for tag, color in (("bg_left", "#f1f5f9"), ("bg_mid", "#e0f2fe"), ("bg_right", "#f1f5f9")):
            c.create_rectangle(0, 0, 0, 0, fill=color, outline="", tags=tag)
        c.create_line(0, mid, w, mid, fill=BORDER_MAIN, tags="centerline")
        self._draw_ruler(w, h)
        if message:
            c.create_text(w / 2, mid, text=message, fill=TEXT_MUTED, font=FONT_BODY, tags="loading")
        else:
            self._draw_bars(frame)
        if self.app.waveform_zoomed:
            c.create_text(
                w - 6,
                4,
                text="\U0001f50d Zoomed View",
                fill="#0369a1",
                font=FONT_SMALL_BOLD,
                anchor="ne",
                tags="zoom_tag",
            )
        for key, color in (("s", "#2563eb"), ("e", "#dc2626")):
            c.create_line(0, 0, 0, h, fill=color, width=2, tags=f"marker_{key}_line")
            c.create_polygon(0, 0, 0, 0, 0, 0, fill=color, tags=f"marker_{key}_poly")
        c.create_line(0, 0, 0, h, fill="#0f172a", width=2, tags="needle")
        c.create_oval(0, 0, 0, 0, fill="#dc2626", outline="#ffffff", width=1.5, tags="knob")
        self._move(frame, None)

    def _move(self, frame: _Frame, previous: _Frame | None) -> None:
        c = self.canvas
        h = frame.height
        if previous is None or (frame.start, frame.end) != (previous.start, previous.end):
            c.coords("bg_left", 0, 0, frame.start, h)
            c.coords("bg_mid", frame.start, 0, frame.end, h)
            c.coords("bg_right", frame.end, 0, frame.width, h)
            hw, hh = scaled_px(c, 8), scaled_px(c, 12)
            for key, x in (("s", frame.start), ("e", frame.end)):
                c.coords(f"marker_{key}_line", x, 0, x, h)
                c.coords(f"marker_{key}_poly", x, 0, x - hw, hh, x + hw, hh)
        if previous is None or frame.needle != previous.needle:
            xp = frame.needle
            c.coords("needle", xp, 0, xp, h)
            c.coords("knob", xp - 5, h / 2 - 5, xp + 5, h / 2 + 5)
        if previous is not None and self._bar_colors:
            width = frame.width / len(self._bar_colors)
            for index, old in enumerate(self._bar_colors):
                color = frame.color(index * width)
                if old != color:
                    c.itemconfig(f"bar_{index}", fill=color)
                    self._bar_colors[index] = color

    def on_click(self, event: tk.Event[tk.Misc]) -> None:
        if not self.app.selected_file_path or self.app.track_duration <= 0:
            return
        w = max(1, self.canvas.winfo_width())
        xs, xe = self.get_marker_x_coords()

        dist_s = abs(event.x - xs)
        dist_e = abs(event.x - xe)
        tol = self.MARKER_HIT_TOLERANCE
        if dist_s <= tol and (dist_s <= dist_e or dist_e > tol):
            self.app._dragging_marker = "start"
            self.app._progress_dragging = True
            return
        elif dist_e <= tol:
            self.app._dragging_marker = "end"
            self.app._progress_dragging = True
            return

        self.app._dragging_marker = "playhead"
        target_sec = self.time_from_x(event.x, w)
        self.app._updating_ui = True
        self.app.scale_progress.set(target_sec)
        self.app.lbl_prog_time.config(text=self.app._prog_label(target_sec))
        self.app._updating_ui = False
        self.render()
        if (self.app.is_playing_main or self.app.is_playing_playlist) and not self.app.is_paused:
            self.app._seek_playback(target_sec)
        else:
            # The controller records the paused position, so Resume continues from the clicked spot.
            self.app.playback_ctrl.seek(target_sec, self.app.track_duration)

    def on_drag(self, event: tk.Event[tk.Misc]) -> None:
        if not self.app.selected_file_path or self.app.track_duration <= 0:
            return
        self.app._progress_dragging = True
        w = max(1, self.canvas.winfo_width())
        target_sec = self.time_from_x(event.x, w)

        if self.app._dragging_marker == "start":
            self.app.clip_start_sec = max(0.0, min(self.app.clip_end_sec - 0.05, target_sec))
            is_frac = not float(self.app.clip_start_sec).is_integer()
            self.app.lbl_start_time.config(
                text=f"Start: {format_time(self.app.clip_start_sec, include_fractional=is_frac)}"
            )
            self.app._update_clip_length_label()
            self.render()
        elif self.app._dragging_marker == "end":
            self.app.clip_end_sec = max(self.app.clip_start_sec + 0.05, min(self.app.track_duration, target_sec))
            is_frac = not float(self.app.clip_end_sec).is_integer()
            self.app.lbl_end_time.config(text=f"End: {format_time(self.app.clip_end_sec, include_fractional=is_frac)}")
            self.app._update_clip_length_label()
            self.render()
        else:
            self.app._updating_ui = True
            self.app.scale_progress.set(target_sec)
            self.app.lbl_prog_time.config(text=self.app._prog_label(target_sec))
            self.app._updating_ui = False
            self.render()

    def on_release(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        if not self.app._progress_dragging:
            return
        self.app._progress_dragging = False
        marker = getattr(self.app, "_dragging_marker", None)
        self.app._dragging_marker = None
        self.canvas.config(cursor="")

        if marker == "start":
            is_frac = not float(self.app.clip_start_sec).is_integer()
            self.app.set_status(
                f"Clip start set to {format_time(self.app.clip_start_sec, include_fractional=is_frac)}."
            )
            self.render()
            return
        elif marker == "end":
            is_frac = not float(self.app.clip_end_sec).is_integer()
            self.app.set_status(f"Clip end set to {format_time(self.app.clip_end_sec, include_fractional=is_frac)}.")
            self.render()
            return

        target_sec = max(0.0, min(max(0.0, self.app.track_duration - 0.05), float(self.app.scale_progress.get())))
        if (self.app.is_playing_main or self.app.is_playing_playlist) and not self.app.is_paused:
            self.app._seek_playback(target_sec)
        else:
            # The controller records the paused position, so Resume continues from the clicked spot.
            self.app.playback_ctrl.seek(target_sec, self.app.track_duration)
