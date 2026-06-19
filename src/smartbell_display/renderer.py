"""Renders a :class:`DisplayState` into a PIL image for the TFT panel.

Layout (320x240 landscape, the 2.8" ILI9341's native usable area)::

  ┌───────────────────────────────────────────────┐
  │ FORM 1A                              09:42      │  ← header (status colour)
  ├───────────────────────────────────────────────┤
  │ NOW                                             │
  │ Mathematics                          [POSTPONED]│  ← big subject + badge
  │ Period 3 · Mr. Mushi                            │
  │                                                 │
  │  Ends in  12 min            ▓▓▓▓▓▓▓▓░░░░░░       │  ← countdown + bar
  │                                                 │
  │ Next:  Break  ·  10:20                          │  ← next event
  ├───────────────────────────────────────────────┤
  │ ● live          Fri 19 Jun        upd 09:42:01  │  ← footer
  └───────────────────────────────────────────────┘

The renderer is pure PIL — no hardware imports — so it runs anywhere and is
used unchanged by both the real panel and the simulator.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from .config import ASSETS_DIR
from .model import DisplayState

# ── Palette (all UI colours defined here) ───────────────────────
BG = (16, 22, 30)                  # #10161E  screen background
FG = (236, 240, 244)               # #ECF0F4  primary text
MUTED = (150, 162, 174)            # #96A2AE  secondary text
CARD = (26, 34, 45)                # #1A222D  bars / dividers

STATUS_COLORS = {
    "normal": (46, 125, 50),       # #2E7D32  green
    "postponed": (239, 108, 0),    # #EF6C00  orange
    "cancelled": (198, 40, 40),    # #C62828  red
    "swapped": (21, 101, 192),     # #1565C0  blue
    "self_study": (106, 27, 154),  # #6A1B9A  purple
    "substitute": (0, 131, 143),   # #00838F  teal
}
IDLE_COLOR = (55, 71, 79)          # #37474F  slate (off-hours / between periods)
LIVE_DOT = (76, 175, 80)           # #4CAF50  connected
DEAD_DOT = (198, 40, 40)           # #C62828  offline
ALARM_RED = (211, 47, 47)          # #D32F2F  emergency banner (bright)
ALARM_RED_DARK = (130, 22, 22)     # #821616  emergency banner (flash dim)
ALARM_YELLOW = (255, 214, 0)       # #FFD600  warning triangle

_FONT_DIR = ASSETS_DIR / "fonts"


def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    path = _FONT_DIR / name
    try:
        return ImageFont.truetype(str(path), size)
    except Exception:
        return ImageFont.load_default()


class Renderer:
    def __init__(self, width: int = 320, height: int = 240):
        self.w = width
        self.h = height
        # Fonts scale roughly with panel height so the layout survives 240/320.
        s = height / 240.0
        self.f_tiny = _font(False, max(10, int(12 * s)))
        self.f_small = _font(False, max(11, int(15 * s)))
        self.f_small_b = _font(True, max(11, int(15 * s)))
        self.f_med_b = _font(True, max(14, int(20 * s)))
        self.f_big_b = _font(True, max(20, int(30 * s)))
        self.f_huge_b = _font(True, max(26, int(40 * s)))

    # ── helpers ─────────────────────────────────────────────────
    @staticmethod
    def _status_color(status: str) -> tuple[int, int, int]:
        return STATUS_COLORS.get((status or "normal").lower(), IDLE_COLOR)

    def _text(self, d, xy, text, font, fill, anchor="la"):
        d.text(xy, text, font=font, fill=fill, anchor=anchor)

    def _fit(self, d, text: str, font, max_w: int) -> str:
        """Truncate ``text`` with an ellipsis so it fits within ``max_w`` px."""
        if d.textlength(text, font=font) <= max_w:
            return text
        ell = "…"
        while text and d.textlength(text + ell, font=font) > max_w:
            text = text[:-1]
        return text + ell

    # ── main ────────────────────────────────────────────────────
    def render(self, state: DisplayState) -> Image.Image:
        img = Image.new("RGB", (self.w, self.h), BG)
        d = ImageDraw.Draw(img)
        W, H = self.w, self.h

        # ── EMERGENCY ALARM overrides everything (with an alarm symbol) ──
        if state.alarm:
            self._render_alarm(d, state)
            self._footer(d, state)
            return img

        accent = (
            self._status_color(state.current_status)
            if state.in_session else IDLE_COLOR
        )
        if state.error:
            accent = DEAD_DOT

        pad = int(W * 0.03)
        header_h = int(H * 0.16)

        # ── Header bar ──────────────────────────────────────────
        d.rectangle([0, 0, W, header_h], fill=accent)
        self._text(d, (pad, header_h / 2),
                   self._fit(d, state.class_name.upper(), self.f_med_b, W * 0.6),
                   self.f_med_b, (255, 255, 255), anchor="lm")
        clock = state.time_now[:5] if state.time_now else "--:--"
        self._text(d, (W - pad, header_h / 2), clock, self.f_med_b,
                   (255, 255, 255), anchor="rm")

        # ── Error / offline state ───────────────────────────────
        if state.error:
            self._text(d, (W / 2, H * 0.45), "Offline", self.f_big_b, FG, anchor="mm")
            self._text(d, (W / 2, H * 0.45 + header_h), state.error, self.f_small,
                       MUTED, anchor="mm")
            self._footer(d, state)
            return img

        body_top = header_h + pad

        if state.in_session:
            self._render_now(d, state, body_top, accent)
        else:
            # Off-hours / between periods
            self._text(d, (pad, body_top), "NOW", self.f_tiny, MUTED)
            self._text(d, (pad, body_top + int(H * 0.07)),
                       self._fit(d, state.headline_title(), self.f_big_b, W - 2 * pad),
                       self.f_big_b, FG)
            if state.next_label:
                self._render_next(d, state, int(H * 0.62))

        self._footer(d, state)
        return img

    def _warning_triangle(self, d, cx: float, cy: float, size: float) -> None:
        """Draw a yellow warning triangle with a black exclamation mark."""
        pts = [(cx, cy - size), (cx - size * 0.92, cy + size * 0.72),
               (cx + size * 0.92, cy + size * 0.72)]
        d.polygon(pts, fill=ALARM_YELLOW, outline=(0, 0, 0))
        ex = _font(True, max(16, int(size * 1.1)))
        d.text((cx, cy + size * 0.08), "!", font=ex, fill=(0, 0, 0), anchor="mm")

    def _render_alarm(self, d, state: DisplayState) -> None:
        """Full-screen emergency alarm: flashing red, big warning symbol, message."""
        W, H, pad = self.w, self.h, int(self.w * 0.03)
        flash_bright = int(time.time()) % 2 == 0          # flashes once per second
        bar = ALARM_RED if flash_bright else ALARM_RED_DARK
        # Whole background tinted red so it's unmistakable from across the room.
        d.rectangle([0, 0, W, H], fill=bar)
        header_h = int(H * 0.16)
        d.rectangle([0, 0, W, header_h], fill=(0, 0, 0))
        self._text(d, (pad, header_h / 2),
                   self._fit(d, state.class_name.upper(), self.f_med_b, W * 0.6),
                   self.f_med_b, ALARM_YELLOW, anchor="lm")
        clock = state.time_now[:5] if state.time_now else "--:--"
        self._text(d, (W - pad, header_h / 2), clock, self.f_med_b, ALARM_YELLOW, anchor="rm")
        # Big warning triangle + EMERGENCY + message
        self._warning_triangle(d, W / 2, H * 0.42, H * 0.16)
        self._text(d, (W / 2, H * 0.66), "EMERGENCY", self.f_big_b, (255, 255, 255), anchor="mm")
        msg = state.alarm_message or "Follow staff instructions"
        self._text(d, (W / 2, H * 0.78),
                   self._fit(d, msg, self.f_small, W - 2 * pad),
                   self.f_small, (255, 255, 255), anchor="mm")

    def _render_now(self, d, state: DisplayState, top: int, accent) -> None:
        W, H, pad = self.w, self.h, int(self.w * 0.03)

        self._text(d, (pad, top), "NOW", self.f_tiny, MUTED)

        # Status badge (only when not a normal lesson)
        title_y = top + int(H * 0.07)
        badge_w = 0
        if state.in_session and state.current_status not in ("normal", ""):
            label = state.current_status.replace("_", " ").upper()
            tw = d.textlength(label, font=self.f_small_b)
            badge_w = int(tw + 16)
            bx2 = W - pad
            bx1 = bx2 - badge_w
            by1 = title_y + 2
            by2 = by1 + int(H * 0.11)
            d.rounded_rectangle([bx1, by1, bx2, by2], radius=6, fill=accent)
            self._text(d, ((bx1 + bx2) / 2, (by1 + by2) / 2), label,
                       self.f_small_b, (255, 255, 255), anchor="mm")

        # Big subject / label
        title = state.headline_title()
        self._text(d, (pad, title_y),
                   self._fit(d, title, self.f_big_b, W - 2 * pad - badge_w - 6),
                   self.f_big_b, FG)

        # Subtitle: "Period 3 · Mr. Mushi"
        sub = state.headline_subtitle()
        if sub:
            self._text(d, (pad, title_y + int(H * 0.13)),
                       self._fit(d, sub, self.f_small, W - 2 * pad),
                       self.f_small, MUTED)

        # Countdown + progress bar
        cd_y = top + int(H * 0.36)
        mins = state.minutes_remaining
        if mins is not None and mins >= 0:
            self._text(d, (pad, cd_y), "Ends in", self.f_tiny, MUTED)
            self._text(d, (pad, cd_y + int(H * 0.05)), f"{mins} min",
                       self.f_huge_b, FG)
            self._progress_bar(d, state, cd_y + int(H * 0.09))

        # Next event
        if state.next_label:
            self._render_next(d, state, top + int(H * 0.56))

    def _progress_bar(self, d, state: DisplayState, y: int) -> None:
        """A bar that empties as the current period elapses (best-effort)."""
        W, pad = self.w, int(self.w * 0.03)
        bar_x1 = int(W * 0.40)
        bar_x2 = W - pad
        bar_h = int(self.h * 0.045)
        by = y
        # Fraction of the period remaining, estimated from minutes_remaining and
        # a nominal 40-min lesson (purely cosmetic; the number above is exact).
        frac = 0.5
        if state.minutes_remaining is not None:
            frac = max(0.02, min(1.0, state.minutes_remaining / 40.0))
        d.rounded_rectangle([bar_x1, by, bar_x2, by + bar_h], radius=bar_h // 2,
                            fill=CARD)
        fill_w = int((bar_x2 - bar_x1) * frac)
        if fill_w > bar_h:
            color = self._status_color(state.current_status) if state.in_session else IDLE_COLOR
            d.rounded_rectangle([bar_x1, by, bar_x1 + fill_w, by + bar_h],
                                radius=bar_h // 2, fill=color)

    def _render_next(self, d, state: DisplayState, y: int) -> None:
        W, pad = self.w, int(self.w * 0.03)
        parts = []
        if state.next_label:
            parts.append(state.next_label)
        if state.next_starts_at:
            parts.append(state.next_starts_at)
        txt = "Next:  " + "  ·  ".join(parts)
        self._text(d, (pad, y), self._fit(d, txt, self.f_small_b, W - 2 * pad),
                   self.f_small_b, FG)

    def _footer(self, d, state: DisplayState) -> None:
        W, H, pad = self.w, self.h, int(self.w * 0.03)
        fy = H - int(H * 0.085)
        d.line([0, fy - 4, W, fy - 4], fill=CARD, width=1)
        # connection dot + label
        dot = LIVE_DOT if state.connected else DEAD_DOT
        r = int(H * 0.018)
        cy = fy + int(H * 0.035)
        d.ellipse([pad, cy - r, pad + 2 * r, cy + r], fill=dot)
        self._text(d, (pad + 2 * r + 6, cy), "live" if state.connected else "no link",
                   self.f_tiny, MUTED, anchor="lm")
        # day / date centre
        mid = " ".join(p for p in [state.day[:3], state.date] if p)
        self._text(d, (W / 2, cy), mid, self.f_tiny, MUTED, anchor="mm")
        # last update right
        if state.last_update:
            self._text(d, (W - pad, cy), f"upd {state.last_update}", self.f_tiny,
                       MUTED, anchor="rm")
