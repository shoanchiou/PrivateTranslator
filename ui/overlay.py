# -*- coding: utf-8 -*-
"""PySide6 frameless always-on-top translucent subtitle overlay (client-only; talks to 127.0.0.1 API).

Visual design:
- Left-aligned 4px rounded colored accent bars for JA / ZH lines
- Dual color themes: yellow_white (#FDE047 JA + #FFFFFF ZH) and cyan_yellow (#55FFFF JA + #FFDD00 ZH)
- Dynamic multi-line stack (up to 8 recent entries) with hairline dividers and zero clipping
- Auto-hiding hover toolbar with pin toggle ('釘') and hide-to-tray close button ('×')
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
import threading

import httpx
import websockets
from PySide6.QtCore import QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizeGrip,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core import load_config, update_config
from ui.desktop_app import get_icon_path, open_console_app_window

THEMES: dict[str, dict[str, str]] = {
    "yellow_white": {
        "label": "黃/白",
        "ja_color": "#FDE047",
        "ja_bar": "#FACC15",
        "zh_color": "#FFFFFF",
        "zh_bar": "#38BDF8",
    },
    "cyan_yellow": {
        "label": "青/黃",
        "ja_color": "#55FFFF",
        "ja_bar": "#22D3EE",
        "zh_color": "#FFDD00",
        "zh_bar": "#FACC15",
    },
}
THEME_ORDER = ("yellow_white", "cyan_yellow")
VALID_STYLES = ("card", "cinema")
MAX_LINE_CHOICES = (1, 2, 3, 4, 5, 6, 7, 8)
FONT_CHOICES: list[tuple[str, str]] = [
    ("微軟正黑體", "Microsoft JhengHei UI"),
    ("思源黑體 / Noto Sans TC", "Noto Sans TC"),
    ("標楷體", "DFKai-SB"),
    ("Segoe UI", "Segoe UI"),
]
VALID_FONT_FAMILIES = frozenset(fam for _label, fam in FONT_CHOICES)


_LAST_WIN32_CLICK_THROUGH_ACTUAL: bool | None = None


def _read_win32_ex_style(get_long, hwnd_ptr, gwl_exstyle: int) -> tuple[bool, int]:
    ctypes.set_last_error(0)
    val = int(get_long(hwnd_ptr, gwl_exstyle))
    if val == 0 and ctypes.get_last_error() != 0:
        return False, 0
    return True, val


def _apply_win32_click_through(hwnd: int, enabled: bool) -> bool:
    """Toggle Win32 WS_EX_TRANSPARENT, verify readback, and rollback native style on partial failure."""
    global _LAST_WIN32_CLICK_THROUGH_ACTUAL
    _LAST_WIN32_CLICK_THROUGH_ACTUAL = None
    if sys.platform != "win32" or not hwnd:
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        _LAST_WIN32_CLICK_THROUGH_ACTUAL = bool(enabled)
        return True
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        SWP_FLAGS = 0x0027  # SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED

        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        set_long.restype = ctypes.c_ssize_t
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_int

        hwnd_ptr = ctypes.c_void_p(hwnd)
        ok_orig, orig_style = _read_win32_ex_style(get_long, hwnd_ptr, GWL_EXSTYLE)
        if not ok_orig:
            return False

        if enabled:
            new_style = orig_style | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            new_style = (orig_style | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT

        ctypes.set_last_error(0)
        prev = int(set_long(hwnd_ptr, GWL_EXSTYLE, new_style))
        if prev == 0 and ctypes.get_last_error() != 0:
            _LAST_WIN32_CLICK_THROUGH_ACTUAL = bool(orig_style & WS_EX_TRANSPARENT)
            return False

        swp_ok = bool(user32.SetWindowPos(hwnd_ptr, None, 0, 0, 0, 0, SWP_FLAGS))
        ok_after, actual_style = _read_win32_ex_style(get_long, hwnd_ptr, GWL_EXSTYLE)
        if swp_ok and ok_after and bool(actual_style & WS_EX_TRANSPARENT) == bool(enabled):
            _LAST_WIN32_CLICK_THROUGH_ACTUAL = bool(enabled)
            return True

        # Partial failure after style mutation: attempt full native rollback and re-read actual flag.
        ctypes.set_last_error(0)
        set_long(hwnd_ptr, GWL_EXSTYLE, orig_style)
        user32.SetWindowPos(hwnd_ptr, None, 0, 0, 0, 0, SWP_FLAGS)
        ok_rb, rb_style = _read_win32_ex_style(get_long, hwnd_ptr, GWL_EXSTYLE)
        _LAST_WIN32_CLICK_THROUGH_ACTUAL = bool(rb_style & WS_EX_TRANSPARENT) if ok_rb else None
        return False
    except Exception:
        return False


class _LevelBar(QProgressBar):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setRange(0, 100)
        self.setValue(0)
        self.setTextVisible(False)
        self.setFixedSize(64, 8)
        self._level_high: bool | None = None
        self.set_level(0.0)

    def set_level(self, level: float) -> None:
        val = max(0, min(100, int(round(level * 100))))
        self.setValue(val)
        is_high = val >= 85
        if is_high != self._level_high:
            self._level_high = is_high
            color = "#F59E0B" if is_high else "#22C55E"
            self.setStyleSheet(
                f"QProgressBar {{ background: rgba(255,255,255,0.16); border: none; border-radius: 4px; }}"
                f"QProgressBar::chunk {{ background: {color}; border-radius: 4px; }}"
            )


def _build_pin_icon(color: str = "#E2E8F0") -> QIcon:
    """Crisp angled pushpin vector icon (pinhead + waist + collar + needle)."""
    pm = QPixmap(32, 32)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(16.0, 16.0)
    p.rotate(40.0)
    col = QColor(color)
    # Pinhead + collar body
    body = QPainterPath()
    body.addRoundedRect(QRectF(-5.5, -11.5, 11.0, 3.6), 1.6, 1.6)
    body.addRect(QRectF(-3.2, -8.2, 6.4, 7.6))
    body.addRoundedRect(QRectF(-7.2, -1.0, 14.4, 3.4), 1.5, 1.5)
    p.fillPath(body, col)
    # Needle tip
    p.setPen(QPen(col, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(0, 2, 0, 11)
    p.end()
    return QIcon(pm)


def _build_lock_icon(locked: bool, color: str = "#E2E8F0") -> QIcon:
    """Crisp padlock vector icon (closed when click-through locked, open when unlocked)."""
    pm = QPixmap(32, 32)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    col = QColor(color)
    # Shackle
    p.setPen(QPen(col, 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(Qt.BrushStyle.NoBrush)
    if locked:
        p.drawArc(QRectF(10.0, 4.5, 12.0, 13.0), 0, 180 * 16)
        p.drawLine(10, 11, 10, 14)
        p.drawLine(22, 11, 22, 14)
    else:
        p.drawArc(QRectF(12.0, 3.5, 12.0, 12.0), 0, 180 * 16)
        p.drawLine(24, 9.5, 24, 14)
    # Padlock body
    body = QPainterPath()
    body.addRoundedRect(QRectF(6.5, 13.5, 19.0, 14.0), 3.0, 3.0)
    p.fillPath(body, col)
    # Keyhole
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#1E293B"))
    p.drawEllipse(QRectF(14.0, 17.5, 4.0, 4.0))
    p.drawRect(QRectF(15.2, 20.5, 1.6, 3.6))
    p.end()
    return QIcon(pm)


def _make_tool_btn(text: str, tip: str, width: int | None = None) -> QPushButton:
    btn = QPushButton(text)
    btn.setToolTip(tip)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if width is not None:
        btn.setFixedWidth(width)
    btn.setFixedHeight(26)
    btn.setStyleSheet(
        "QPushButton {"
        "  color: #E2E8F0;"
        "  background: rgba(255, 255, 255, 0.10);"
        "  border: 1px solid rgba(255, 255, 255, 0.14);"
        "  border-radius: 6px;"
        "  padding: 0 7px;"
        "  font-size: 12px;"
        "}"
        "QPushButton:hover { background: rgba(255, 255, 255, 0.22); }"
        "QPushButton:pressed { background: rgba(255, 255, 255, 0.30); }"
        "QPushButton:checked { background: rgba(59, 130, 246, 0.55); border-color: rgba(96, 165, 250, 0.7); }"
        "QPushButton:disabled { color: rgba(226, 232, 240, 0.45); }"
    )
    return btn


class _CaptionCanvas(QWidget):
    """QPainter canvas rendering left-aligned 4px accent-bar bilingual captions with dynamic multi-line packing."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._entries: list[dict] = []
        self._font_size = 24
        self._show_original = True
        self._theme_key = "yellow_white"
        self._style = "card"
        self._original_first = True
        self._max_lines = 8
        self._font_family = "Microsoft JhengHei UI"
        self._placeholder = "點擊「開始」聆聽系統聲音並顯示台灣繁中即時字幕"

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    def sizeHint(self) -> QSize:
        return QSize(0, 120)

    def set_config(
        self,
        font_size: int,
        show_original: bool,
        theme_key: str,
        style: str | None = None,
        original_first: bool | None = None,
        max_lines: int | None = None,
        font_family: str | None = None,
    ) -> None:
        self._font_size = font_size
        self._show_original = bool(show_original)
        self._theme_key = theme_key if theme_key in THEMES else "yellow_white"
        if style in VALID_STYLES:
            self._style = style
        if original_first is not None:
            self._original_first = bool(original_first)
        if max_lines is not None:
            self._max_lines = max(1, min(8, int(max_lines)))
        if font_family and isinstance(font_family, str):
            self._font_family = font_family
        self.update()

    def set_placeholder(self, text: str) -> None:
        self._placeholder = text
        self.update()

    def set_entries(self, entries: list[dict]) -> None:
        self._entries = list(entries)
        self.update()

    def _fonts(self, base_size: int) -> tuple[QFont, QFont]:
        ja_size = max(10, int(round(base_size * 0.62)))
        ja_family = "Yu Gothic UI" if self._font_family == "Microsoft JhengHei UI" else self._font_family
        ja_font = QFont(ja_family, ja_size)
        ja_font.setWeight(QFont.Weight.DemiBold)
        zh_font = QFont(self._font_family, base_size)
        zh_font.setBold(True)
        return ja_font, zh_font

    @staticmethod
    def _text_rect(font: QFont, text: str, width: int) -> int:
        if not text:
            return 0
        fm = QFontMetrics(font)
        rect = fm.boundingRect(
            0,
            0,
            max(100, width),
            10000,
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
            text,
        )
        return rect.height() + 4

    def _draw_shadowed_text(
        self,
        painter: QPainter,
        rect: QRectF,
        text: str,
        font: QFont,
        color: QColor,
        align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft,
    ) -> None:
        painter.setFont(font)
        flags = int(Qt.TextFlag.TextWordWrap | align | Qt.AlignmentFlag.AlignTop)
        alpha_factor = color.alphaF()
        shadow_color = QColor(0, 0, 0, int(round(210 * alpha_factor)))
        painter.setPen(shadow_color)
        painter.drawText(rect.translated(1.0, 1.5), flags, text)
        painter.drawText(rect.translated(0.0, 1.0), flags, text)
        painter.setPen(color)
        painter.drawText(rect, flags, text)

    def _draw_outlined_text(
        self,
        painter: QPainter,
        rect: QRectF,
        text: str,
        font: QFont,
        color: QColor,
        align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignHCenter,
    ) -> None:
        painter.setFont(font)
        flags = int(Qt.TextFlag.TextWordWrap | align | Qt.AlignmentFlag.AlignTop)
        alpha_factor = color.alphaF()
        outline_color = QColor(0, 0, 0, int(round(240 * alpha_factor)))
        painter.setPen(outline_color)
        for dx, dy in (
            (-1.8, 0.0), (1.8, 0.0), (0.0, -1.8), (0.0, 1.8),
            (-1.3, -1.3), (1.3, -1.3), (-1.3, 1.3), (1.3, 1.3),
        ):
            painter.drawText(rect.translated(dx, dy), flags, text)
        painter.setPen(QColor(0, 0, 0, int(round(190 * alpha_factor))))
        painter.drawText(rect.translated(0.0, 2.4), flags, text)
        painter.setPen(color)
        painter.drawText(rect, flags, text)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        w = self.width()
        h = self.height()
        if w <= 20 or h <= 16:
            return

        theme = THEMES.get(self._theme_key, THEMES["yellow_white"])
        is_cinema = self._style == "cinema"
        pad_x = 8 if is_cinema else 4
        bar_w = 0 if is_cinema else 4
        bar_gap = 0 if is_cinema else 10
        text_w = max(100, w - pad_x * 2 - bar_w - bar_gap)
        avail_h = max(20, h - 8)

        visible_entries = self._entries[-self._max_lines :] if self._entries else []
        if not visible_entries:
            _ja_f, zh_f = self._fonts(max(13, min(self._font_size - 2, 22)))
            zh_col = QColor(theme["zh_color"])
            zh_col.setAlphaF(0.88 if is_cinema else 0.86)
            box_h = self._text_rect(zh_f, self._placeholder, max(120, w - 16))
            y = max(4.0, (h - box_h) / 2.0)
            draw_fn = self._draw_outlined_text if is_cinema else self._draw_shadowed_text
            draw_fn(
                painter,
                QRectF(8.0, y, w - 16.0, box_h + 4.0),
                self._placeholder,
                zh_f,
                zh_col,
                align=Qt.AlignmentFlag.AlignHCenter,
            )
            return

        entry_gap = 8 if is_cinema else 9
        line_gap = 3

        def _measure_entry(entry: dict, ja_f: QFont, zh_f: QFont) -> tuple[str, str, int, int, int]:
            ja_txt = str(entry.get("ja") or "") if self._show_original else ""
            raw_zh = str(entry.get("zh_tw") or "")
            state = entry.get("state", "final")
            if state == "draft" and not raw_zh.strip():
                zh_txt = "翻譯中…"
            else:
                zh_txt = raw_zh
            if ja_txt and ja_txt.strip() == zh_txt.strip():
                ja_txt = ""
            ja_h = self._text_rect(ja_f, ja_txt, text_w) if ja_txt else 0
            zh_h = self._text_rect(zh_f, zh_txt, text_w) if zh_txt else 0
            total = ja_h + zh_h + (line_gap if (ja_h and zh_h) else 0)
            return ja_txt, zh_txt, ja_h, zh_h, total

        ja_font, zh_font = self._fonts(self._font_size)
        measured_newest = _measure_entry(visible_entries[-1], ja_font, zh_font)

        # If the newest entry alone exceeds available height, gracefully shrink down to 12pt so nothing clips.
        if measured_newest[4] > avail_h:
            for sz in range(self._font_size - 1, 11, -1):
                jf, zf = self._fonts(sz)
                m = _measure_entry(visible_entries[-1], jf, zf)
                ja_font, zh_font, measured_newest = jf, zf, m
                if m[4] <= avail_h:
                    break

        # Pack newest -> oldest upward while entries fit inside canvas height.
        packed: list[tuple[dict, tuple[str, str, int, int, int]]] = [(visible_entries[-1], measured_newest)]
        used_h = measured_newest[4]
        for entry in reversed(visible_entries[:-1]):
            m = _measure_entry(entry, ja_font, zh_font)
            needed = m[4] + entry_gap
            if used_h + needed <= avail_h:
                packed.append((entry, m))
                used_h += needed
            else:
                break
        packed.reverse()

        y = max(4.0, (h - used_h - 6.0) if is_cinema else (h - used_h) / 2.0)
        count = len(packed)
        for idx, (entry, (ja_txt, zh_txt, ja_h, zh_h, _entry_h)) in enumerate(packed):
            is_newest = idx == count - 1
            is_draft = entry.get("state") == "draft" and not str(entry.get("zh_tw") or "").strip()
            opacity = 1.0 if is_newest else max(0.46, 0.72 - (count - 2 - idx) * 0.12)

            if idx > 0 and not is_cinema:
                sep_y = y - entry_gap / 2.0
                painter.setPen(QPen(QColor(255, 255, 255, 30), 1))
                painter.drawLine(int(pad_x), int(sep_y), int(w - pad_x), int(sep_y))

            text_x = float(pad_x + bar_w + bar_gap)
            segments: list[tuple[str, str, int, QFont, str, str, float, float]] = []
            if ja_txt and ja_h > 0:
                segments.append(("ja", ja_txt, ja_h, ja_font, theme["ja_color"], theme["ja_bar"], opacity, opacity))
            if zh_txt and zh_h > 0:
                zh_bar_op = opacity * (0.55 if is_draft else 1.0)
                zh_txt_op = opacity * (0.60 if is_draft else 1.0)
                segments.append(("zh", zh_txt, zh_h, zh_font, theme["zh_color"], theme["zh_bar"], zh_txt_op, zh_bar_op))
            if not self._original_first:
                segments.reverse()

            for s_idx, (_kind, txt, seg_h, seg_font, txt_hex, bar_hex, txt_op, bar_op) in enumerate(segments):
                if not is_cinema:
                    bar_col = QColor(bar_hex)
                    bar_col.setAlphaF(bar_op)
                    bar_path = QPainterPath()
                    bar_pad = 2.0 if _kind == "ja" else 3.0
                    bar_path.addRoundedRect(
                        QRectF(pad_x, y + bar_pad, bar_w, max(6.0, seg_h - bar_pad * 2)),
                        2.0,
                        2.0,
                    )
                    painter.fillPath(bar_path, bar_col)

                col = QColor(txt_hex)
                col.setAlphaF(txt_op)
                if is_cinema:
                    self._draw_outlined_text(
                        painter,
                        QRectF(text_x, y, float(text_w), float(seg_h + 2)),
                        txt,
                        seg_font,
                        col,
                        align=Qt.AlignmentFlag.AlignHCenter,
                    )
                else:
                    self._draw_shadowed_text(
                        painter,
                        QRectF(text_x, y, float(text_w), float(seg_h + 2)),
                        txt,
                        seg_font,
                        col,
                    )
                y += seg_h + (line_gap if s_idx == 0 and len(segments) > 1 else 0)

            y += entry_gap


class SubtitleOverlay(QWidget):
    """Translucent always-on-top subtitle window with System Tray hide-on-close semantics."""

    caption_received = Signal(dict)
    status_received = Signal(dict)
    ws_state_changed = Signal(bool)
    action_error = Signal(str)
    action_finished = Signal(int)
    visibility_changed = Signal(bool)
    hidden_by_user = Signal()
    click_through_changed = Signal(bool)
    click_through_failed = Signal(str)
    health_received = Signal(dict)
    prefs_changed = Signal(dict)

    def __init__(self, host: str = "127.0.0.1", port: int = 18765) -> None:
        super().__init__()
        self._host = host
        self._port = int(port)
        self._base_url = f"http://{self._host}:{self._port}"
        self._ws_url = f"ws://{self._host}:{self._port}/v1/captions"

        cfg = load_config()
        ov = cfg.get("overlay", {})
        self._font_size = max(14, min(44, int(ov.get("font_size", 24))))
        self._opacity = max(0.0, min(0.98, float(ov.get("opacity", 0.86))))
        self._show_original = bool(ov.get("show_original", True))
        self._original_first = bool(ov.get("original_first", True))
        raw_style = str(ov.get("style", "card"))
        self._style = raw_style if raw_style in VALID_STYLES else "card"
        try:
            raw_max = int(ov.get("max_lines", 8))
        except (TypeError, ValueError):
            raw_max = 8
        self._max_lines = max(1, min(8, raw_max))
        raw_font = str(ov.get("font_family", "Microsoft JhengHei UI"))
        self._font_family = raw_font if raw_font in VALID_FONT_FAMILIES else "Microsoft JhengHei UI"
        raw_theme = str(ov.get("theme", "yellow_white"))
        self._theme = raw_theme if raw_theme in THEMES else "yellow_white"
        self._auto_hide_toolbar = bool(ov.get("auto_hide_toolbar", True))
        self._pinned_toolbar = bool(ov.get("pinned_toolbar", False))
        self._click_through = False
        self._gear_menu: QMenu | None = None

        self._entries: list[dict] = []
        self._max_entries = 8
        self._active_session_id: int | None = None
        self._running = False
        self._starting = False
        self._busy = False
        self._pending_action: str | None = None
        self._action_gen = 0
        self._ws_connected = False
        self._last_error: str | None = None
        self._drag_pos: QPoint | None = None
        self._closing = False
        self._allow_close = False
        self._stop_evt = threading.Event()
        self._health_refresh_evt = threading.Event()
        self._live_endpoint_sig = ""
        self._live_provider_kind = ""
        self._live_provider_name = ""
        self._live_language_args: dict[str, str] = {}
        self._stop_gen: int | None = None
        self._server_instance_id = ""
        self._last_status_style: tuple[str, str] | None = None

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(1200)
        self._hide_timer.timeout.connect(self._maybe_auto_hide_toolbar)

        self._build_window(ov)
        self._build_ui()
        self._apply_styles()

        self.caption_received.connect(self._on_caption)
        self.status_received.connect(self._on_status)
        self.health_received.connect(self._on_health)
        self.ws_state_changed.connect(self._on_ws_state)
        self.action_error.connect(self._on_action_error)
        self.action_finished.connect(self._on_action_finished)

        self._status_thread = threading.Thread(target=self._poll_status_loop, daemon=True, name="ui-status")
        self._ws_thread = threading.Thread(target=self._ws_loop, daemon=True, name="ui-ws")
        self._status_thread.start()
        self._ws_thread.start()

    def _build_window(self, ov: dict) -> None:
        self.setWindowTitle("PrivateTranslator")
        ico_path = get_icon_path()
        if ico_path.is_file():
            self.setWindowIcon(QIcon(str(ico_path)))
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Window
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(460, 120)

        w = max(460, int(ov.get("width", 920)))
        h = max(120, int(ov.get("height", 220)))
        self.resize(w, h)
        x, y = ov.get("x"), ov.get("y")
        if isinstance(x, int) and isinstance(y, int):
            self.move(x, y)
        else:
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                self.move(geo.x() + (geo.width() - w) // 2, geo.y() + geo.height() - h - 48)
        self._clamp_to_screen()

    def _clamp_to_screen(self) -> None:
        """Keep the overlay (including right-side lock/pin/close buttons) strictly inside the screen."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        max_w = max(460, geo.width() - 24)
        max_h = max(120, geo.height() - 48)
        w = min(max(460, self.width()), max_w)
        h = min(max(120, self.height()), max_h)
        if w != self.width() or h != self.height():
            self.resize(w, h)
        x = max(geo.x(), min(self.x(), geo.x() + geo.width() - w))
        y = max(geo.y(), min(self.y(), geo.y() + geo.height() - h))
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(14, 8, 14, 8)
        root.setSpacing(4)

        self._toolbar_wrap = QWidget(self)
        tb_layout = QVBoxLayout(self._toolbar_wrap)
        tb_layout.setContentsMargins(0, 0, 0, 0)
        tb_layout.setSpacing(4)

        bar = QHBoxLayout()
        bar.setSpacing(5)

        self._toggle_btn = _make_tool_btn("▶ 開始", "開始 / 停止系統收音即時字幕")
        self._toggle_btn.setFixedWidth(74)
        self._toggle_btn.clicked.connect(self._on_toggle_clicked)
        bar.addWidget(self._toggle_btn)

        self._level_bar = _LevelBar()
        self._level_bar.setToolTip("系統收音音量")
        bar.addWidget(self._level_bar)

        self._status_lbl = QLabel("待機")
        self._status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._status_lbl.setMinimumWidth(42)
        self._status_lbl.setMaximumWidth(150)
        self._status_lbl.setStyleSheet(
            "color: #CBD5E1; font-size: 12px; padding: 2px 8px;"
            "background: rgba(255,255,255,0.08); border-radius: 6px;"
        )
        bar.addWidget(self._status_lbl)

        self._cloud_lbl = QLabel("雲端")
        self._cloud_lbl.setToolTip("目前即時字幕使用遠端端點")
        self._cloud_lbl.setStyleSheet(
            "color: #FDBA74; font-size: 11px; font-weight: 600; padding: 1px 6px;"
            "background: rgba(249,115,22,0.20); border: 1px solid rgba(251,146,60,0.45); border-radius: 6px;"
        )
        self._cloud_lbl.hide()
        bar.addWidget(self._cloud_lbl)

        bar.addStretch(1)

        self._console_btn = _make_tool_btn("控制台", "開啟 PrivateTranslator 主視窗")
        self._console_btn.clicked.connect(
            lambda: threading.Thread(
                target=lambda: open_console_app_window(self._base_url + "/control/"),
                daemon=True,
                name="overlay-open-console",
            ).start()
        )
        bar.addWidget(self._console_btn)

        self._theme_btn = _make_tool_btn(THEMES[self._theme]["label"], "切換字幕雙配色（黃/白 ↔ 青/黃）")
        self._theme_btn.clicked.connect(self._cycle_theme)
        bar.addWidget(self._theme_btn)

        self._style_btn = _make_tool_btn(
            "電影" if self._style == "cinema" else "卡片",
            "切換字幕樣式（卡片色條 ↔ 電影無底框）",
        )
        self._style_btn.clicked.connect(self._toggle_style)
        bar.addWidget(self._style_btn)

        self._orig_btn = _make_tool_btn("原文", "顯示 / 隱藏日文原文")
        self._orig_btn.setCheckable(True)
        self._orig_btn.setChecked(self._show_original)
        self._orig_btn.toggled.connect(self._on_toggle_original)
        bar.addWidget(self._orig_btn)

        self._font_down_btn = _make_tool_btn("A-", "縮小字幕", 30)
        self._font_down_btn.clicked.connect(lambda: self._adjust_font(-2))
        bar.addWidget(self._font_down_btn)

        self._font_up_btn = _make_tool_btn("A+", "放大字幕", 30)
        self._font_up_btn.clicked.connect(lambda: self._adjust_font(+2))
        bar.addWidget(self._font_up_btn)

        self._gear_btn = _make_tool_btn("⚙", "字幕外觀細調（字體、順序、句數、透明度）", 28)
        self._gear_btn.setAccessibleName("字幕外觀設定選單")
        self._gear_btn.clicked.connect(self._open_gear_menu)
        bar.addWidget(self._gear_btn)

        self._lock_btn = _make_tool_btn("", "鎖定字幕（開啟滑鼠穿透，滑鼠可穿透浮窗點選底層視窗；從右下角系統匣右鍵解鎖）", 30)
        self._lock_btn.setAccessibleName("鎖定字幕（滑鼠穿透）")
        self._lock_btn.setIcon(_build_lock_icon(self._click_through))
        self._lock_btn.setIconSize(QSize(15, 15))
        self._lock_btn.setCheckable(True)
        self._lock_btn.setChecked(self._click_through)
        self._lock_btn.toggled.connect(lambda checked: self.set_click_through(checked))
        bar.addWidget(self._lock_btn)

        self._pin_btn = _make_tool_btn("", "固定工具列（停用滑鼠離開自動隱藏）", 30)
        self._pin_btn.setAccessibleName("固定工具列")
        self._pin_btn.setIcon(_build_pin_icon())
        self._pin_btn.setIconSize(QSize(15, 15))
        self._pin_btn.setCheckable(True)
        self._pin_btn.setChecked(self._pinned_toolbar)
        self._pin_btn.toggled.connect(self._on_toggle_pin)
        bar.addWidget(self._pin_btn)

        self._close_btn = _make_tool_btn("×", "隱藏至系統匣（背景服務仍繼續運作）", 28)
        self._close_btn.setAccessibleName("隱藏字幕浮窗至系統匣")
        self._close_btn.clicked.connect(self.close)
        bar.addWidget(self._close_btn)

        tb_layout.addLayout(bar)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: rgba(255,255,255,0.10);")
        sep.setFixedHeight(1)
        tb_layout.addWidget(sep)

        root.addWidget(self._toolbar_wrap)

        self._canvas = _CaptionCanvas(self)
        self._canvas.setMouseTracking(True)
        root.addWidget(self._canvas, 1)

        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(14, 14)
        self._grip.setStyleSheet("background: transparent;")
        self._position_grip()
        self._update_toolbar_compact()

    def _update_toolbar_compact(self) -> None:
        compact = self.width() < 660
        very_narrow = self.width() < 520
        for attr in ("_theme_btn", "_style_btn", "_orig_btn", "_font_down_btn", "_font_up_btn"):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.setVisible(not compact)
        if hasattr(self, "_level_bar"):
            self._level_bar.setVisible(not very_narrow)

    def _position_grip(self) -> None:
        if hasattr(self, "_grip"):
            self._grip.move(self.width() - self._grip.width() - 2, self.height() - self._grip.height() - 2)
            self._grip.raise_()

    def _show_toolbar(self) -> None:
        if self._click_through:
            return
        self._hide_timer.stop()
        if hasattr(self, "_toolbar_wrap") and not self._toolbar_wrap.isVisible():
            self._toolbar_wrap.show()
            self.update()

    def _maybe_auto_hide_toolbar(self) -> None:
        if self._click_through:
            if hasattr(self, "_toolbar_wrap"):
                self._toolbar_wrap.hide()
            return
        if not self._auto_hide_toolbar or self._pinned_toolbar:
            return
        if self._starting or self._busy or self._last_error or not self._entries:
            return
        if not self.underMouse() and hasattr(self, "_toolbar_wrap"):
            self._toolbar_wrap.hide()
            self.update()

    def enterEvent(self, event) -> None:
        if not self._click_through:
            self._show_toolbar()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if self._auto_hide_toolbar and not self._pinned_toolbar:
            self._hide_timer.start()
        self.update()
        super().leaveEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_grip()
        self._update_toolbar_compact()
        if hasattr(self, "_canvas"):
            self._canvas.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._position_grip()
        self._update_toolbar_compact()
        if self._click_through:
            try:
                ok = _apply_win32_click_through(int(self.winId()), True)
            except Exception:
                ok = False
            if not ok:
                self._rollback_click_through("重新套用滑鼠穿透失敗，已自動恢復操作列")
        self.visibility_changed.emit(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.visibility_changed.emit(False)

    def show_and_raise(self) -> None:
        self._clamp_to_screen()
        self._show_toolbar()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def prepare_quit(self) -> None:
        self._allow_close = True
        self.close()

    def paintEvent(self, event) -> None:
        toolbar_visible = hasattr(self, "_toolbar_wrap") and self._toolbar_wrap.isVisible()
        if self._click_through:
            if self._style == "cinema" or self._opacity <= 0.01:
                return
        elif self._style == "cinema":
            if not self.underMouse():
                if not toolbar_visible:
                    return
                painter = QPainter(self)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                tb_rect = self._toolbar_wrap.geometry().adjusted(-6, -4, 6, 4)
                tb_rect = tb_rect.intersected(self.rect().adjusted(1, 1, -1, -1))
                path = QPainterPath()
                path.addRoundedRect(tb_rect, 10, 10)
                tb_alpha = max(120, int(round(self._opacity * 255)))
                painter.fillPath(path, QColor(15, 17, 23, tb_alpha))
                painter.setPen(QPen(QColor(255, 255, 255, 36), 1))
                painter.drawPath(path)
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            path = QPainterPath()
            rect = self.rect().adjusted(1, 1, -1, -1)
            path.addRoundedRect(rect, 12, 12)
            painter.fillPath(path, QColor(15, 17, 23, 86))
            painter.setPen(QPen(QColor(255, 255, 255, 44), 1))
            painter.drawPath(path)
            return
        elif self._opacity <= 0.01:
            if not (self.underMouse() or toolbar_visible):
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            path = QPainterPath()
            rect = self.rect().adjusted(1, 1, -1, -1)
            path.addRoundedRect(rect, 12, 12)
            painter.fillPath(path, QColor(15, 17, 23, 86))
            painter.setPen(QPen(QColor(255, 255, 255, 44), 1))
            painter.drawPath(path)
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        alpha = int(round(self._opacity * 255))
        path = QPainterPath()
        rect = self.rect().adjusted(1, 1, -1, -1)
        path.addRoundedRect(rect, 12, 12)
        painter.fillPath(path, QColor(15, 17, 23, alpha))
        painter.setPen(QPen(QColor(255, 255, 255, 36), 1))
        painter.drawPath(path)

    def _apply_styles(self) -> None:
        if hasattr(self, "_theme_btn"):
            self._theme_btn.setText(THEMES[self._theme]["label"])
        if hasattr(self, "_style_btn"):
            self._style_btn.setText("電影" if self._style == "cinema" else "卡片")
        if hasattr(self, "_orig_btn"):
            blocked = self._orig_btn.blockSignals(True)
            self._orig_btn.setChecked(self._show_original)
            self._orig_btn.blockSignals(blocked)
        if hasattr(self, "_canvas"):
            self._canvas.set_config(
                self._font_size,
                self._show_original,
                self._theme,
                style=self._style,
                original_first=self._original_first,
                max_lines=self._max_lines,
                font_family=self._font_family,
            )
        self.update()

    def _sync_lock_btn(self) -> None:
        if not hasattr(self, "_lock_btn"):
            return
        blocked = self._lock_btn.blockSignals(True)
        self._lock_btn.setChecked(self._click_through)
        self._lock_btn.setIcon(_build_lock_icon(self._click_through))
        self._lock_btn.setAccessibleName("解除滑鼠穿透鎖定" if self._click_through else "鎖定字幕（滑鼠穿透）")
        self._lock_btn.blockSignals(blocked)

    def _sync_click_through_ui(self) -> None:
        self._sync_lock_btn()
        if self._click_through:
            self._hide_timer.stop()
            if hasattr(self, "_toolbar_wrap"):
                self._toolbar_wrap.hide()
            if hasattr(self, "_grip"):
                self._grip.hide()
        else:
            if hasattr(self, "_grip"):
                self._grip.show()
            self._show_toolbar()
        self.update()

    def _rollback_click_through(self, reason: str) -> None:
        global _LAST_WIN32_CLICK_THROUGH_ACTUAL
        was_locked = self._click_through
        _LAST_WIN32_CLICK_THROUGH_ACTUAL = None
        try:
            cleared = _apply_win32_click_through(int(self.winId()), False)
        except Exception:
            cleared = False
        actual = _LAST_WIN32_CLICK_THROUGH_ACTUAL
        if cleared:
            self._click_through = False
            msg = reason
        elif actual is not None:
            self._click_through = bool(actual)
            msg = reason if not self._click_through else "無法確認解除 Windows 滑鼠穿透；請從右下角系統匣取消勾選「鎖定字幕（滑鼠穿透）」"
        else:
            msg = "無法確認 Windows 滑鼠穿透狀態；若滑鼠仍穿透，請從右下角系統匣取消勾選「鎖定字幕（滑鼠穿透）」"
        self._sync_click_through_ui()
        if self._click_through != was_locked:
            self.click_through_changed.emit(self._click_through)
            self.prefs_changed.emit(self.get_prefs())
        self.click_through_failed.emit(msg)

    def set_click_through(self, enabled: bool) -> bool:
        global _LAST_WIN32_CLICK_THROUGH_ACTUAL
        target = bool(enabled)
        prev_locked = self._click_through
        _LAST_WIN32_CLICK_THROUGH_ACTUAL = None
        try:
            ok = _apply_win32_click_through(int(self.winId()), target)
        except Exception:
            ok = False
        if not ok:
            actual = _LAST_WIN32_CLICK_THROUGH_ACTUAL
            if actual is not None:
                self._click_through = bool(actual)
                err_msg = "無法切換滑鼠穿透鎖定（Windows 視窗旗標套用失敗）"
            else:
                err_msg = "無法確認 Windows 滑鼠穿透狀態；若滑鼠仍穿透，請從右下角系統匣切換解鎖"
            self._sync_click_through_ui()
            if self._click_through != prev_locked:
                self.click_through_changed.emit(self._click_through)
                self.prefs_changed.emit(self.get_prefs())
            self.click_through_failed.emit(err_msg)
            return self._click_through

        self._click_through = target
        self._sync_click_through_ui()
        if self._click_through:
            QTimer.singleShot(0, self._reapply_click_through_if_locked)
        if self._click_through != prev_locked:
            self.click_through_changed.emit(self._click_through)
            self.prefs_changed.emit(self.get_prefs())
        return self._click_through

    def _reapply_click_through_if_locked(self) -> None:
        if self._click_through and not self._closing:
            try:
                ok = _apply_win32_click_through(int(self.winId()), True)
            except Exception:
                ok = False
            if not ok:
                self._rollback_click_through("重新套用滑鼠穿透失敗，已自動恢復操作列")

    def get_prefs(self) -> dict:
        return {
            "style": self._style,
            "theme": self._theme,
            "font_size": int(self._font_size),
            "opacity": round(float(self._opacity), 2),
            "show_original": bool(self._show_original),
            "original_first": bool(self._original_first),
            "max_lines": int(self._max_lines),
            "font_family": self._font_family,
            "click_through": bool(self._click_through),
        }

    def apply_prefs(self, prefs: dict, persist: bool = True) -> dict:
        if "style" in prefs and prefs["style"] in VALID_STYLES:
            self._style = str(prefs["style"])
        if "theme" in prefs and prefs["theme"] in THEMES:
            self._theme = str(prefs["theme"])
        if "font_size" in prefs:
            try:
                self._font_size = max(14, min(44, int(prefs["font_size"])))
            except (TypeError, ValueError):
                pass
        if "opacity" in prefs:
            try:
                self._opacity = max(0.0, min(0.98, round(float(prefs["opacity"]), 2)))
            except (TypeError, ValueError):
                pass
        if "show_original" in prefs and isinstance(prefs["show_original"], bool):
            self._show_original = prefs["show_original"]
        if "original_first" in prefs and isinstance(prefs["original_first"], bool):
            self._original_first = prefs["original_first"]
        if "max_lines" in prefs:
            try:
                self._max_lines = max(1, min(8, int(prefs["max_lines"])))
            except (TypeError, ValueError):
                pass
        if "font_family" in prefs and isinstance(prefs["font_family"], str):
            fam = prefs["font_family"].strip()
            if fam in VALID_FONT_FAMILIES:
                self._font_family = fam
        self._apply_styles()
        if "click_through" in prefs and isinstance(prefs["click_through"], bool):
            self.set_click_through(prefs["click_through"])
        if persist:
            self._save_geometry_and_prefs()
        snapshot = self.get_prefs()
        self.prefs_changed.emit(snapshot)
        return snapshot

    def _toggle_style(self) -> None:
        self._style = "cinema" if self._style == "card" else "card"
        self._apply_styles()
        self._save_geometry_and_prefs()
        self.prefs_changed.emit(self.get_prefs())

    def _open_gear_menu(self) -> None:
        menu = QMenu(self)
        self._gear_menu = menu  # retain Python reference

        style_menu = menu.addMenu("字幕樣式")
        style_grp = QActionGroup(style_menu)
        for key, label in (("card", "卡片色條"), ("cinema", "電影無底框（黑邊）")):
            act = QAction(label, style_menu, checkable=True)
            act.setChecked(self._style == key)
            act.triggered.connect(lambda _c, k=key: self.apply_prefs({"style": k}))
            style_grp.addAction(act)
            style_menu.addAction(act)

        theme_menu = menu.addMenu("字幕配色")
        theme_grp = QActionGroup(theme_menu)
        for key in THEME_ORDER:
            act = QAction(THEMES[key]["label"], theme_menu, checkable=True)
            act.setChecked(self._theme == key)
            act.triggered.connect(lambda _c, k=key: self.apply_prefs({"theme": k}))
            theme_grp.addAction(act)
            theme_menu.addAction(act)

        orig_act = QAction("顯示日文原文", menu, checkable=True)
        orig_act.setChecked(self._show_original)
        orig_act.triggered.connect(lambda checked: self.apply_prefs({"show_original": bool(checked)}))
        menu.addAction(orig_act)

        size_menu = menu.addMenu("字幕大小")
        act_down = QAction("縮小（A-）", size_menu)
        act_down.triggered.connect(lambda: self._adjust_font(-2))
        act_up = QAction("放大（A+）", size_menu)
        act_up.triggered.connect(lambda: self._adjust_font(+2))
        size_menu.addAction(act_down)
        size_menu.addAction(act_up)

        order_menu = menu.addMenu("雙語排列順序")
        order_grp = QActionGroup(order_menu)
        for orig_first, label in ((True, "原文在上／譯文在下"), (False, "譯文在上／原文在下")):
            act = QAction(label, order_menu, checkable=True)
            act.setChecked(self._original_first == orig_first)
            act.triggered.connect(lambda _c, v=orig_first: self.apply_prefs({"original_first": v}))
            order_grp.addAction(act)
            order_menu.addAction(act)

        lines_menu = menu.addMenu("最大顯示句數")
        lines_grp = QActionGroup(lines_menu)
        for n in MAX_LINE_CHOICES:
            act = QAction(f"{n} 句", lines_menu, checkable=True)
            act.setChecked(self._max_lines == n)
            act.triggered.connect(lambda _c, v=n: self.apply_prefs({"max_lines": v}))
            lines_grp.addAction(act)
            lines_menu.addAction(act)

        font_menu = menu.addMenu("字幕字體")
        font_grp = QActionGroup(font_menu)
        for label, fam in FONT_CHOICES:
            act = QAction(label, font_menu, checkable=True)
            act.setChecked(self._font_family == fam)
            act.triggered.connect(lambda _c, f=fam: self.apply_prefs({"font_family": f}))
            font_grp.addAction(act)
            font_menu.addAction(act)

        op_menu = menu.addMenu("背景透明度")
        for label, val in (("完全透明（0%）", 0.0), ("輕透（45%）", 0.45), ("適中（70%）", 0.70), ("預設（86%）", 0.86)):
            act = QAction(label, op_menu, checkable=True)
            act.setChecked(abs(self._opacity - val) < 0.05)
            act.triggered.connect(lambda _c, v=val: self.apply_prefs({"opacity": v}))
            op_menu.addAction(act)

        menu.addSeparator()
        lock_act = QAction("鎖定字幕（滑鼠穿透）", menu, checkable=True)
        lock_act.setChecked(self._click_through)
        lock_act.triggered.connect(lambda checked: self.set_click_through(checked))
        menu.addAction(lock_act)

        btn_pos = self._gear_btn.mapToGlobal(QPoint(0, self._gear_btn.height()))
        menu.popup(btn_pos)

    def _upsert_entry(self, data: dict) -> None:
        state = data.get("state")
        if state not in ("draft", "streaming", "final"):
            return
        sess = int(data.get("session_id") or 0)
        cid = int(data.get("id") or 0)
        rev = int(data.get("revision") or 0)

        if self._active_session_id is not None and sess < self._active_session_id:
            return
        if self._active_session_id is not None and sess > self._active_session_id:
            self._entries.clear()
        self._active_session_id = sess

        for idx, existing in enumerate(self._entries):
            if int(existing.get("session_id") or 0) == sess and int(existing.get("id") or 0) == cid:
                ex_state = existing.get("state")
                ex_rev = int(existing.get("revision") or 0)
                if state == "final" and data.get("discarded") is True:
                    if ex_state != "final" and rev >= ex_rev:
                        self._entries.pop(idx)
                    return
                if ex_state == "final" and state != "final":
                    return
                if rev and ex_rev and rev < ex_rev and state != "final":
                    return
                merged = dict(existing)
                merged.update(data)
                if not str(data.get("zh_tw") or "").strip() and str(existing.get("zh_tw") or "").strip() and state != "final":
                    merged["zh_tw"] = existing["zh_tw"]
                self._entries[idx] = merged
                return

        if data.get("discarded") is True:
            return

        if len(self._entries) >= self._max_entries and cid < int(self._entries[0].get("id") or 0):
            # Already outside visible window; do not resurface an old final as the newest caption.
            return

        inserted = False
        new_entry = dict(data)
        for idx, existing in enumerate(self._entries):
            if int(existing.get("id") or 0) > cid:
                self._entries.insert(idx, new_entry)
                inserted = True
                break
        if not inserted:
            self._entries.append(new_entry)
        if len(self._entries) > self._max_entries:
            self._entries = self._entries[-self._max_entries :]

    def _on_caption(self, data: dict) -> None:
        self._upsert_entry(data)
        self._canvas.set_entries(self._entries)
        if self._auto_hide_toolbar and not self._pinned_toolbar and not self.underMouse() and not self._hide_timer.isActive():
            self._hide_timer.start()

    def _on_ws_state(self, connected: bool) -> None:
        self._ws_connected = bool(connected)

    def _on_status(self, st: dict) -> None:
        was_running = self._running
        running = bool(st.get("running"))
        starting = bool(st.get("starting"))
        self._running = running
        self._starting = starting
        if isinstance(st.get("stop_generation"), int) and not isinstance(st.get("stop_generation"), bool):
            self._stop_gen = int(st["stop_generation"])
        self._level_bar.set_level(float(st.get("level", 0.0)))

        if running and not was_running:
            self._active_session_id = None
            if self._entries:
                self._entries.clear()
                self._canvas.set_placeholder("聆聽中…")
                self._canvas.set_entries(self._entries)

        if self._pending_action == "stop":
            self._toggle_btn.setText("停止中…")
            self._toggle_btn.setEnabled(False)
        elif starting or self._pending_action == "start":
            self._toggle_btn.setText("■ 取消")
            self._toggle_btn.setEnabled(True)
        elif running:
            self._toggle_btn.setText("■ 停止")
            self._toggle_btn.setEnabled(True)
        else:
            self._toggle_btn.setText("▶ 開始")
            self._toggle_btn.setEnabled(True)

        parts: list[str] = []
        color = "#CBD5E1"
        bg = "rgba(255,255,255,0.08)"

        if starting:
            parts.append("預熱中…")
            color = "#FDE68A"
        elif running:
            parts.append("收音中")
            color = "#86EFAC"
            bg = "rgba(34,197,94,0.18)"
        else:
            parts.append("待機")

        if running and not self._ws_connected:
            parts.append("⚠ 字幕重連中")
            color = "#FCD34D"
            bg = "rgba(245,158,11,0.22)"

        dropped = int(st.get("dropped_segments") or 0)
        if st.get("backlog_warning") or dropped > 0:
            parts.append(f"⚠ 積壓({dropped})" if dropped > 0 else "⚠ 佇列偏高")
            color = "#FCD34D"
            bg = "rgba(245,158,11,0.22)"
        if st.get("degraded_cpu"):
            parts.append("⚠ CPU 降級")
            color = "#FCA5A5"
            bg = "rgba(239,68,68,0.22)"

        err = st.get("error")
        self._last_error = str(err) if err else None
        if err:
            parts.append(f"⚠ {str(err)[:36]}")
            color = "#FCA5A5"
            bg = "rgba(239,68,68,0.22)"
            self._show_toolbar()
        elif st.get("last_translate_fallback") and running:
            parts.append("⚠ 回退原文")
            color = "#FCD34D"

        if starting:
            self._show_toolbar()

        if self.width() >= 680 and running:
            asr_ms = float(st.get("last_asr_ms") or 0.0)
            tr_ms = float(st.get("last_translate_ms") or 0.0)
            if asr_ms > 0 or tr_ms > 0:
                parts.append(f"ASR {int(asr_ms)}ms / 譯 {int(tr_ms)}ms")

        self._status_lbl.setText(" · ".join(parts))
        style_key = (color, bg)
        if style_key != self._last_status_style:
            self._last_status_style = style_key
            self._status_lbl.setStyleSheet(
                f"color: {color}; font-size: 12px; padding: 2px 8px; background: {bg}; border-radius: 6px;"
            )

    def _on_action_error(self, message: str) -> None:
        self._last_error = message
        self._show_toolbar()
        self._status_lbl.setText(f"錯誤: {message[:44]}")
        style_key = ("#FCA5A5", "rgba(239,68,68,0.22)")
        if style_key != self._last_status_style:
            self._last_status_style = style_key
            self._status_lbl.setStyleSheet(
                "color: #FCA5A5; font-size: 12px; padding: 2px 8px;"
                "background: rgba(239,68,68,0.22); border-radius: 6px;"
            )

    def _on_action_finished(self, gen: int) -> None:
        if gen != self._action_gen:
            return
        self._busy = False
        self._pending_action = None
        self._toggle_btn.setEnabled(True)
        if self._starting:
            self._toggle_btn.setText("■ 取消")
        elif self._running:
            self._toggle_btn.setText("■ 停止")
        else:
            self._toggle_btn.setText("▶ 開始")

    def _on_health(self, data: dict) -> None:
        live_snap = None
        if isinstance(data, dict):
            if data.get("instance_id"):
                self._server_instance_id = str(data["instance_id"])
            live_snap = data.get("live")
            if isinstance(live_snap, dict) and isinstance(live_snap.get("stop_generation"), int) and not isinstance(live_snap.get("stop_generation"), bool):
                self._stop_gen = int(live_snap["stop_generation"])
        tr = data.get("translator") if isinstance(data, dict) else None
        if not isinstance(tr, dict):
            return
        self._live_endpoint_sig = str(tr.get("live_endpoint_sig") or "")
        self._live_provider_kind = str(tr.get("live_provider_kind") or "")
        self._live_provider_name = str(tr.get("live_provider_name") or tr.get("live_model") or "")
        is_remote = self._live_provider_kind == "openai_compat"
        catalog = data.get("languages")
        self._live_language_args = {}
        if isinstance(catalog, dict) and isinstance(live_snap, dict):
            style = tr.get("live_prompt_style")
            source = live_snap.get("source_lang") if live_snap.get("language_selection") else "auto"
            target_lang = live_snap.get("target_lang") or "zh-TW"
            available = catalog.get("live", {}).get(live_snap.get("asr_engine"), ())
            if source not in available:
                source = "auto"
            if is_remote and style in ("sakura", "galtransl"):
                source, target_lang = "ja", "zh-TW"
            if style == "streamrevise" and target_lang not in ("zh", "zh-TW", "ja", "en"):
                target_lang = "zh-TW"
            self._live_language_args = {"source_lang": source, "target_lang": target_lang}
        if hasattr(self, "_cloud_lbl"):
            self._cloud_lbl.setVisible(is_remote)
            if is_remote:
                label = self._live_provider_name or "遠端模型"
                self._cloud_lbl.setToolTip(f"目前即時字幕使用遠端端點：{label}")

    def _on_toggle_clicked(self) -> None:
        if self._pending_action == "stop":
            return
        is_stopping = bool(self._running or self._starting or self._pending_action == "start")
        sig = self._live_endpoint_sig
        stop_gen = self._stop_gen
        inst_id = self._server_instance_id
        if not is_stopping and (not sig or stop_gen is None):
            self._health_refresh_evt.set()
            self.action_error.emit("正在同步模型端點狀態，請稍候再按開始")
            return
        self._action_gen += 1
        gen = self._action_gen
        self._pending_action = "stop" if is_stopping else "start"
        self._busy = True
        if is_stopping:
            self._toggle_btn.setText("停止中…")
            self._toggle_btn.setEnabled(False)
        else:
            self._toggle_btn.setText("■ 取消")
            self._toggle_btn.setEnabled(True)
            self._status_lbl.setText("預熱中…")
        target = "/v1/live/stop" if is_stopping else "/v1/live/start"
        start_payload = {"expected_endpoint_sig": sig, "expected_stop_gen": stop_gen,
                         **getattr(self, "_live_language_args", {})}
        if inst_id:
            start_payload["expected_instance_id"] = inst_id

        def _worker() -> None:
            try:
                timeout = 60.0 if not is_stopping else 10.0
                with httpx.Client(timeout=timeout) as client:
                    if is_stopping:
                        resp = client.post(self._base_url + target)
                    else:
                        resp = client.post(self._base_url + target, json=start_payload)
                    if gen != self._action_gen:
                        return
                    if resp.status_code >= 400:
                        if resp.status_code == 409:
                            self._health_refresh_evt.set()
                        detail = resp.text
                        try:
                            detail = resp.json().get("detail", detail)
                        except Exception:
                            pass
                        self.action_error.emit(str(detail))
                    else:
                        self.status_received.emit(resp.json())
            except Exception as exc:
                if gen == self._action_gen:
                    self.action_error.emit(str(exc))
            finally:
                self.action_finished.emit(gen)

        threading.Thread(target=_worker, daemon=True, name="ui-action").start()

    def _on_toggle_original(self, checked: bool) -> None:
        self._show_original = bool(checked)
        self._apply_styles()
        self.prefs_changed.emit(self.get_prefs())

    def _on_toggle_pin(self, checked: bool) -> None:
        self._pinned_toolbar = bool(checked)
        if self._pinned_toolbar:
            self._show_toolbar()
        self.update()

    def _cycle_theme(self) -> None:
        idx = THEME_ORDER.index(self._theme) if self._theme in THEME_ORDER else 0
        self._theme = THEME_ORDER[(idx + 1) % len(THEME_ORDER)]
        self._apply_styles()
        self.prefs_changed.emit(self.get_prefs())

    def _adjust_font(self, delta: int) -> None:
        self._font_size = max(14, min(44, self._font_size + delta))
        self._apply_styles()
        self.prefs_changed.emit(self.get_prefs())

    def _adjust_opacity(self, delta: float) -> None:
        self._opacity = max(0.0, min(0.98, round(self._opacity + delta, 2)))
        self.update()
        self.prefs_changed.emit(self.get_prefs())

    def _poll_status_loop(self) -> None:
        tick = 0
        with httpx.Client(timeout=2.0) as client:
            while not self._stop_evt.is_set():
                try:
                    resp = client.get(f"{self._base_url}/v1/live/status")
                    if resp.status_code == 200:
                        self.status_received.emit(resp.json())
                except Exception:
                    pass
                if tick % 10 == 0 or self._health_refresh_evt.is_set():
                    self._health_refresh_evt.clear()
                    try:
                        hresp = client.get(f"{self._base_url}/health")
                        if hresp.status_code == 200:
                            self.health_received.emit(hresp.json())
                    except Exception:
                        pass
                tick += 1
                self._stop_evt.wait(0.15)

    def _ws_loop(self) -> None:
        asyncio.run(self._ws_async())

    async def _ws_async(self) -> None:
        while not self._stop_evt.is_set():
            try:
                async with websockets.connect(self._ws_url, ping_interval=20, ping_timeout=20) as ws:
                    if self._stop_evt.is_set():
                        return
                    self.ws_state_changed.emit(True)
                    while not self._stop_evt.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw, str):
                            try:
                                data = json.loads(raw)
                                if isinstance(data, dict) and not self._stop_evt.is_set():
                                    self.caption_received.emit(data)
                            except json.JSONDecodeError:
                                pass
            except RuntimeError:
                return
            except Exception:
                if not self._stop_evt.is_set():
                    try:
                        self.ws_state_changed.emit(False)
                    except RuntimeError:
                        return
                await asyncio.sleep(0.5)
            else:
                if not self._stop_evt.is_set():
                    try:
                        self.ws_state_changed.emit(False)
                    except RuntimeError:
                        return

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if event.position().y() <= 40:
            self._show_toolbar()
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        self._drag_pos = None
        self._clamp_to_screen()
        event.accept()

    def _save_geometry_and_prefs(self) -> None:
        try:
            pos = self.pos()
            snap = {
                "x": int(pos.x()),
                "y": int(pos.y()),
                "width": int(self.width()),
                "height": int(self.height()),
                "font_size": int(self._font_size),
                "opacity": round(float(self._opacity), 2),
                "show_original": bool(self._show_original),
                "original_first": bool(self._original_first),
                "style": self._style,
                "max_lines": int(self._max_lines),
                "font_family": self._font_family,
                "theme": self._theme,
                "auto_hide_toolbar": bool(self._auto_hide_toolbar),
                "pinned_toolbar": bool(self._pinned_toolbar),
            }

            def _apply_overlay(cfg: dict) -> None:
                ov = cfg.setdefault("overlay", {})
                ov.update(snap)

            update_config(_apply_overlay)
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        if not self._allow_close:
            self._save_geometry_and_prefs()
            self.hide()
            self.hidden_by_user.emit()
            event.ignore()
            return
        if not self._closing:
            self._closing = True
            self._stop_evt.set()
            self._save_geometry_and_prefs()
        event.accept()
