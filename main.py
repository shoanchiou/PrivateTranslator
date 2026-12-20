# -*- coding: utf-8 -*-
"""Single launch entry point: single-instance mutex + Qt System Tray + background Uvicorn server thread."""
from __future__ import annotations

import argparse
import ctypes
import logging
import sys
import threading
import time
import uuid
import webbrowser

import httpx
import uvicorn
from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from api import app as fastapi_app
from core import load_config
from ui.overlay import SubtitleOverlay

logger = logging.getLogger(__name__)

ERROR_ALREADY_EXISTS = 183


def _build_tray_icon() -> QIcon:
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    badge = QPainterPath()
    badge.addRoundedRect(1, 1, 30, 30, 8, 8)
    painter.fillPath(badge, QColor("#db482e"))

    bubble = QPainterPath()
    bubble.addRoundedRect(6, 6, 20, 16, 4, 4)
    bubble.moveTo(11, 22)
    bubble.lineTo(9, 27)
    bubble.lineTo(16, 22)
    painter.fillPath(bubble, QColor("#FFFFFF"))

    font = QFont("Microsoft JhengHei UI", 10)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#db482e"))
    painter.drawText(6, 6, 20, 16, Qt.AlignmentFlag.AlignCenter, "譯")
    painter.end()
    return QIcon(pixmap)


def _acquire_single_instance_mutex(port: int) -> tuple[int | None, bool]:
    """Acquire Windows named mutex Local\\PrivateTranslator-{port}. Returns (handle, already_exists)."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, f"Local\\PrivateTranslator-{port}")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    already_exists = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    return int(handle), already_exists


def _release_mutex(handle: int | None) -> None:
    if not handle:
        return
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_bool
        kernel.CloseHandle(ctypes.c_void_p(handle))
    except Exception as exc:
        logger.debug("Mutex release warning: %r", exc)


def _probe_private_translator(
    base_url: str,
    timeout_sec: float = 1.5,
    expected_instance_id: str | None = None,
) -> bool:
    try:
        with httpx.Client(timeout=timeout_sec) as client:
            resp = client.get(f"{base_url}/health")
            if resp.status_code != 200:
                return False
            data = resp.json()
            if not isinstance(data, dict) or data.get("status") != "ok":
                return False
            if data.get("app_id") != "PrivateTranslator":
                return False
            if expected_instance_id is not None and data.get("instance_id") != expected_instance_id:
                return False
            return True
    except Exception:
        return False


def _wait_for_health(
    base_url: str,
    timeout_sec: float = 15.0,
    expected_instance_id: str | None = None,
    server_thread: threading.Thread | None = None,
) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if server_thread is not None and not server_thread.is_alive():
            return False
        if _probe_private_translator(
            base_url,
            timeout_sec=1.5,
            expected_instance_id=expected_instance_id,
        ):
            return True
        time.sleep(0.15)
    return False


class ApplicationController(QObject):
    """Coordinates desktop overlay visibility, System Tray actions, and unified safe shutdown."""

    show_overlay_requested = Signal()
    hide_overlay_requested = Signal()
    quit_requested = Signal()

    def __init__(
        self,
        qt_app: QApplication,
        overlay: SubtitleOverlay,
        base_url: str,
    ) -> None:
        super().__init__(qt_app)
        self._qt_app = qt_app
        self._overlay = overlay
        self._base_url = base_url
        self._overlay_visible = bool(overlay.isVisible())
        self._quitting = False
        self._hint_shown = False

        self.show_overlay_requested.connect(self._on_show_overlay)
        self.hide_overlay_requested.connect(self._on_hide_overlay)
        self.quit_requested.connect(self.request_quit)

        overlay.visibility_changed.connect(self._on_visibility_changed)
        overlay.hidden_by_user.connect(self._on_hidden_by_user)

        self._tray = QSystemTrayIcon(_build_tray_icon(), qt_app)
        self._tray.setToolTip("PrivateTranslator 本機翻譯內核")

        menu = QMenu()
        self._toggle_action = menu.addAction("顯示／隱藏字幕浮窗")
        self._toggle_action.triggered.connect(self._toggle_overlay)

        console_action = menu.addAction("開啟網頁控制台")
        console_action.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl(f"{self._base_url}/control/"))
        )

        stop_live_action = menu.addAction("停止即時翻譯")
        stop_live_action.triggered.connect(self._stop_live_async)

        menu.addSeparator()
        quit_action = menu.addAction("結束 PrivateTranslator")
        quit_action.triggered.connect(self.request_quit)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray.show()

        fastapi_app.state.overlay_callbacks = {
            "show": self.show_overlay_requested.emit,
            "hide": self.hide_overlay_requested.emit,
            "is_visible": lambda: self._overlay_visible,
        }

    def _on_visibility_changed(self, visible: bool) -> None:
        self._overlay_visible = bool(visible)

    def _on_hidden_by_user(self) -> None:
        if not self._hint_shown and self._tray.isVisible():
            self._hint_shown = True
            self._tray.showMessage(
                "PrivateTranslator",
                "字幕浮窗已隱藏至系統匣，背景服務與網頁控制台仍持續運行。",
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def _on_show_overlay(self) -> None:
        if not self._quitting:
            self._overlay.show_and_raise()
            self._overlay_visible = True

    def _on_hide_overlay(self) -> None:
        if not self._quitting:
            self._overlay.hide()
            self._overlay_visible = False

    def _toggle_overlay(self) -> None:
        if self._overlay.isVisible():
            self._on_hide_overlay()
        else:
            self._on_show_overlay()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self._toggle_overlay()

    def _stop_live_async(self) -> None:
        def _worker() -> None:
            try:
                with httpx.Client(timeout=5.0) as client:
                    client.post(f"{self._base_url}/v1/live/stop")
            except Exception as exc:
                logger.warning("Tray stop-live failed: %r", exc)

        threading.Thread(target=_worker, daemon=True, name="tray-stop-live").start()

    def request_quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        fastapi_app.state.shutting_down = True
        try:
            self._overlay.prepare_quit()
        except Exception as exc:
            logger.debug("Overlay prepare_quit warning: %r", exc)
        try:
            self._tray.hide()
        except Exception:
            pass
        self._qt_app.quit()


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PrivateTranslator desktop kernel & overlay")
    parser.add_argument("--show-overlay", action="store_true", help="Show the desktop subtitle overlay")
    parser.add_argument("--no-overlay", action="store_true", help="Start hidden in the System Tray")
    parser.add_argument("--open-console", action="store_true", help="Open the local web console in browser")
    args, _unknown = parser.parse_known_args(argv)
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    cfg = load_config()
    srv_cfg = cfg.get("server", {})
    host = str(srv_cfg.get("host", "127.0.0.1")).strip()
    if host.lower() not in ("127.0.0.1", "localhost", "::1"):
        logger.warning("Refusing non-loopback host %r; forcing 127.0.0.1", host)
        host = "127.0.0.1"
    port = int(srv_cfg.get("port", 18765))
    base_url = f"http://{host}:{port}"

    mutex_handle, already_exists = _acquire_single_instance_mutex(port)
    if already_exists:
        _release_mutex(mutex_handle)
        if not _wait_for_health(base_url, timeout_sec=8.0):
            logger.error("Existing instance mutex held on port %d, but /health is unreachable", port)
            return 1
        if not args.no_overlay:
            try:
                with httpx.Client(timeout=4.0) as client:
                    client.post(f"{base_url}/v1/overlay/show")
            except Exception as exc:
                logger.warning("Failed to request overlay show on running instance: %r", exc)
        if args.open_console:
            webbrowser.open(f"{base_url}/control/")
        return 0

    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None
    expected_instance_id = uuid.uuid4().hex[:12]
    rc = 0
    try:
        fastapi_app.state.shutting_down = False
        fastapi_app.state.expected_instance_id = expected_instance_id
        uvi_config = uvicorn.Config(
            fastapi_app,
            host=host,
            port=port,
            log_level="info",
            access_log=False,
        )
        server = uvicorn.Server(uvi_config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        server_thread = threading.Thread(
            target=server.run,
            name="uvicorn-server",
            daemon=True,
        )
        server_thread.start()

        if not _wait_for_health(
            base_url,
            timeout_sec=15.0,
            expected_instance_id=expected_instance_id,
            server_thread=server_thread,
        ):
            logger.error("Local API server did not become healthy at %s", base_url)
            server.should_exit = True
            server_thread.join(timeout=5.0)
            return 1

        qt_app = QApplication(sys.argv)
        qt_app.setQuitOnLastWindowClosed(False)

        overlay = SubtitleOverlay(host=host, port=port)
        controller = ApplicationController(qt_app=qt_app, overlay=overlay, base_url=base_url)
        _ = controller  # keep strong reference alive during Qt event loop

        if not args.no_overlay:
            overlay.show_and_raise()
        if args.open_console:
            webbrowser.open(f"{base_url}/control/")

        rc = qt_app.exec()
    finally:
        fastapi_app.state.shutting_down = True
        if server is not None:
            server.should_exit = True
        server_stopped = True
        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=30.0)
            if server_thread.is_alive():
                server_stopped = False
                logger.error(
                    "Uvicorn thread still alive after 30s; retaining single-instance mutex until process exit"
                )
                rc = rc or 1
        if server_stopped:
            _release_mutex(mutex_handle)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
