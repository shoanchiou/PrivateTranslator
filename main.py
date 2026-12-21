# -*- coding: utf-8 -*-
"""Single launch entry point: single-instance mutex + Qt System Tray + background Uvicorn server thread."""
from __future__ import annotations

import argparse
import ctypes
import logging
import os
import sys
import threading
import time
import uuid

import httpx
import uvicorn
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from api import app as fastapi_app
from core import ensure_local_files, load_config
from ui.desktop_app import (
    get_app_data_dir,
    get_autostart_enabled,
    get_icon_path,
    install_shortcuts,
    open_console_app_window,
    set_autostart_enabled,
    set_windows_app_id,
)
from ui.overlay import SubtitleOverlay

logger = logging.getLogger(__name__)

ERROR_ALREADY_EXISTS = 183
_STDIO_LOG_HANDLE = None


def _ensure_stdio_for_pythonw() -> None:
    """Redirect None stdout/stderr under pythonw.exe so Uvicorn's DefaultFormatter never crashes on isatty()."""
    global _STDIO_LOG_HANDLE
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = get_app_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        handle = open(log_dir / "app.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        handle = open(os.devnull, "a", encoding="utf-8")
    _STDIO_LOG_HANDLE = handle
    if sys.stdout is None:
        sys.stdout = handle
    if sys.stderr is None:
        sys.stderr = handle


def _show_startup_error_box(message: str, quiet: bool = False) -> None:
    """Show a native Win32 error dialog before Qt exists so pythonw.exe never fails silently."""
    if quiet or sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(None, message, "PrivateTranslator", 0x10)
    except Exception as exc:
        logger.debug("MessageBoxW warning: %r", exc)


def _build_tray_icon() -> QIcon:
    ico_path = get_icon_path()
    if ico_path.is_file():
        loaded = QIcon(str(ico_path))
        if not loaded.isNull():
            return loaded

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
    set_click_through_requested = Signal(bool)
    apply_overlay_prefs_requested = Signal(dict)
    apply_overlay_prefs_sync_requested = Signal(object)
    tray_message_requested = Signal(str, str, object)

    def __init__(
        self,
        qt_app: QApplication,
        overlay: SubtitleOverlay,
        base_url: str,
        app_icon: QIcon,
    ) -> None:
        super().__init__(qt_app)
        self._qt_app = qt_app
        self._overlay = overlay
        self._base_url = base_url
        self._overlay_visible = bool(overlay.isVisible())
        self._click_through = False
        self._prefs_snapshot = overlay.get_prefs() if hasattr(overlay, "get_prefs") else {}
        self._quitting = False
        self._hint_shown = False
        self._lock_hint_shown = False
        self._last_open_console_ts = 0.0

        self.show_overlay_requested.connect(self._on_show_overlay)
        self.hide_overlay_requested.connect(self._on_hide_overlay)
        self.quit_requested.connect(self.request_quit)
        self.set_click_through_requested.connect(self._on_set_click_through)
        self.apply_overlay_prefs_requested.connect(self._on_apply_overlay_prefs)
        self.apply_overlay_prefs_sync_requested.connect(self._on_apply_overlay_prefs_sync)
        self.tray_message_requested.connect(self._show_tray_message)

        overlay.visibility_changed.connect(self._on_visibility_changed)
        overlay.hidden_by_user.connect(self._on_hidden_by_user)
        if hasattr(overlay, "click_through_changed"):
            overlay.click_through_changed.connect(self._on_click_through_changed)
        if hasattr(overlay, "click_through_failed"):
            overlay.click_through_failed.connect(self._on_click_through_failed)
        if hasattr(overlay, "prefs_changed"):
            overlay.prefs_changed.connect(self._on_overlay_prefs_changed)

        self._tray = QSystemTrayIcon(app_icon, qt_app)
        self._tray.setToolTip("PrivateTranslator")

        menu = QMenu()
        self._tray_menu = menu  # retain Python reference; setContextMenu does not take ownership
        menu.aboutToShow.connect(self._sync_autostart_check)

        open_action = menu.addAction("開啟 PrivateTranslator 主視窗")
        open_font = open_action.font()
        open_font.setBold(True)
        open_action.setFont(open_font)
        open_action.triggered.connect(self._open_console)

        self._toggle_action = menu.addAction("顯示／隱藏字幕浮窗")
        self._toggle_action.triggered.connect(self._toggle_overlay)

        self._click_through_action = menu.addAction("鎖定字幕（滑鼠穿透）")
        self._click_through_action.setCheckable(True)
        self._click_through_action.setChecked(self._click_through)
        self._click_through_action.triggered.connect(self._on_set_click_through)

        stop_live_action = menu.addAction("停止即時翻譯")
        stop_live_action.triggered.connect(self._stop_live_async)

        menu.addSeparator()

        self._autostart_action = menu.addAction("開機自動啟動")
        self._autostart_action.setCheckable(True)
        self._autostart_action.setChecked(get_autostart_enabled())
        self._autostart_action.triggered.connect(self._on_toggle_autostart)

        shortcut_action = menu.addAction("建立桌面與開始功能表捷徑")
        shortcut_action.triggered.connect(self._on_install_shortcuts)

        menu.addSeparator()
        quit_action = menu.addAction("結束 PrivateTranslator")
        quit_action.triggered.connect(self.request_quit)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

        def _apply_prefs_cb(prefs: dict, timeout_sec: float = 1.5) -> dict:
            from PySide6.QtCore import QThread

            if "click_through" in prefs:
                if QThread.currentThread() == self._qt_app.thread():
                    self._on_apply_overlay_prefs(dict(prefs))
                    return dict(self._prefs_snapshot)
                req = {
                    "prefs": dict(prefs),
                    "lock": threading.Lock(),
                    "cancelled": False,
                    "started": False,
                    "result": None,
                    "error": None,
                    "done": threading.Event(),
                }
                self.apply_overlay_prefs_sync_requested.emit(req)
                if req["done"].wait(timeout=timeout_sec):
                    if req["error"] is not None:
                        raise req["error"]
                    if not isinstance(req["result"], dict):
                        raise RuntimeError("浮窗設定套用未回傳確認結果")
                    return dict(req["result"])
                with req["lock"]:
                    if not req["started"]:
                        req["cancelled"] = True
                        raise TimeoutError("套用浮窗滑鼠穿透逾時，已取消操作")
                raise TimeoutError("套用浮窗滑鼠穿透逾時，結果未確認，請重新同步狀態")
            merged = dict(self._prefs_snapshot)
            merged.update(prefs)
            self._prefs_snapshot = merged
            self.apply_overlay_prefs_requested.emit(dict(prefs))
            return dict(merged)

        fastapi_app.state.overlay_callbacks = {
            "show": self.show_overlay_requested.emit,
            "hide": self.hide_overlay_requested.emit,
            "is_visible": lambda: self._overlay_visible,
            "is_click_through": lambda: self._click_through,
            "set_click_through": self.set_click_through_requested.emit,
            "get_prefs": lambda: dict(self._prefs_snapshot),
            "apply_prefs": _apply_prefs_cb,
        }

    def _show_tray_message(
        self,
        title: str,
        message: str,
        icon_kind: QSystemTrayIcon.MessageIcon = QSystemTrayIcon.MessageIcon.Information,
    ) -> None:
        if self._tray.isVisible():
            icon = (
                icon_kind
                if isinstance(icon_kind, QSystemTrayIcon.MessageIcon)
                else QSystemTrayIcon.MessageIcon.Information
            )
            self._tray.showMessage(title, message, icon, 4000)

    def _sync_autostart_check(self) -> None:
        try:
            enabled = get_autostart_enabled()
        except Exception:
            enabled = False
        blocked = self._autostart_action.blockSignals(True)
        self._autostart_action.setChecked(enabled)
        self._autostart_action.blockSignals(blocked)

    def _on_toggle_autostart(self, checked: bool) -> None:
        try:
            actual = set_autostart_enabled(bool(checked))
            blocked = self._autostart_action.blockSignals(True)
            self._autostart_action.setChecked(actual)
            self._autostart_action.blockSignals(blocked)
            msg = (
                "已開啟開機自動啟動（開機時將常駐於系統匣）。"
                if actual
                else "已關閉開機自動啟動。"
            )
            self._show_tray_message(
                "PrivateTranslator",
                msg,
                QSystemTrayIcon.MessageIcon.Information,
            )
        except Exception as exc:
            logger.warning("Failed to toggle autostart: %r", exc)
            self._sync_autostart_check()
            self._show_tray_message(
                "PrivateTranslator",
                f"無法更新開機自動啟動設定：{exc}",
                QSystemTrayIcon.MessageIcon.Warning,
            )

    def _on_install_shortcuts(self) -> None:
        def _worker() -> None:
            try:
                install_shortcuts(desktop=True, start_menu=True)
                self.tray_message_requested.emit(
                    "PrivateTranslator",
                    "已建立桌面與開始功能表捷徑，右鍵可釘選到工作列。",
                    QSystemTrayIcon.MessageIcon.Information,
                )
            except Exception as exc:
                logger.warning("Shortcut creation failed: %r", exc)
                self.tray_message_requested.emit(
                    "PrivateTranslator",
                    f"建立捷徑失敗：{exc}",
                    QSystemTrayIcon.MessageIcon.Warning,
                )

        threading.Thread(target=_worker, daemon=True, name="tray-shortcuts").start()

    def _open_console(self) -> None:
        now = time.monotonic()
        if now - self._last_open_console_ts < 1.5:
            return
        self._last_open_console_ts = now
        url = f"{self._base_url}/control/"
        threading.Thread(
            target=lambda: open_console_app_window(url),
            daemon=True,
            name="tray-open-console",
        ).start()

    def _on_click_through_changed(self, locked: bool) -> None:
        self._click_through = bool(locked)
        self._prefs_snapshot["click_through"] = self._click_through
        blocked = self._click_through_action.blockSignals(True)
        self._click_through_action.setChecked(self._click_through)
        self._click_through_action.blockSignals(blocked)
        if self._click_through and not self._lock_hint_shown:
            self._lock_hint_shown = True
            self._show_tray_message(
                "PrivateTranslator",
                "已開啟滑鼠穿透鎖定；要解鎖請對右下角系統匣圖示按右鍵取消勾選「鎖定字幕（滑鼠穿透）」。",
                QSystemTrayIcon.MessageIcon.Information,
            )

    def _on_click_through_failed(self, msg: str) -> None:
        blocked = self._click_through_action.blockSignals(True)
        self._click_through_action.setChecked(self._click_through)
        self._click_through_action.blockSignals(blocked)
        self._show_tray_message(
            "PrivateTranslator",
            str(msg),
            QSystemTrayIcon.MessageIcon.Warning,
        )

    def _on_overlay_prefs_changed(self, prefs: dict) -> None:
        if isinstance(prefs, dict):
            self._prefs_snapshot = dict(prefs)

    def _on_set_click_through(self, locked: bool) -> None:
        if hasattr(self._overlay, "set_click_through"):
            self._overlay.set_click_through(bool(locked))
        else:
            self._on_click_through_changed(bool(locked))

    def _on_apply_overlay_prefs(self, prefs: dict) -> None:
        if hasattr(self._overlay, "apply_prefs"):
            self._prefs_snapshot = self._overlay.apply_prefs(prefs, persist=False)

    def _on_apply_overlay_prefs_sync(self, req: object) -> None:
        if not isinstance(req, dict):
            return
        with req["lock"]:
            if req["cancelled"]:
                return
            req["started"] = True
        try:
            self._on_apply_overlay_prefs(req["prefs"])
            req["result"] = dict(self._prefs_snapshot)
        except Exception as exc:
            req["error"] = exc
        finally:
            req["done"].set()

    def _on_visibility_changed(self, visible: bool) -> None:
        self._overlay_visible = bool(visible)

    def _on_hidden_by_user(self) -> None:
        if not self._hint_shown and self._tray.isVisible():
            self._hint_shown = True
            self._tray.showMessage(
                "PrivateTranslator",
                "字幕浮窗已隱藏至系統匣，背景服務與主視窗仍持續運行。",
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
            self._open_console()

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
    _ensure_stdio_for_pythonw()
    set_windows_app_id()
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    quiet_startup = bool(args.no_overlay and not args.open_console)

    ensure_local_files()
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
            msg = (
                f"PrivateTranslator 無法啟動。\n\n"
                f"本機服務埠 {port} 已被其他程序使用，或舊版服務尚未結束。\n"
                f"請先從右下角系統匣結束舊版後再試一次。"
            )
            logger.error("Existing instance mutex held on port %d, but /health is unreachable", port)
            _show_startup_error_box(msg, quiet=quiet_startup)
            return 1
        if not args.no_overlay:
            try:
                with httpx.Client(timeout=4.0) as client:
                    client.post(f"{base_url}/v1/overlay/show")
            except Exception as exc:
                logger.warning("Failed to request overlay show on running instance: %r", exc)
        if args.open_console:
            open_console_app_window(f"{base_url}/control/")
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
            msg = (
                f"PrivateTranslator 無法啟動本機服務。\n\n"
                f"埠 {port} 可能已被舊版或其他程式占用，或啟動逾時。\n"
                f"請從右下角系統匣結束舊版後再試一次（詳細紀錄位於 %LOCALAPPDATA%\\PrivateTranslator\\app.log）。"
            )
            logger.error("Local API server did not become healthy at %s", base_url)
            server.should_exit = True
            server_thread.join(timeout=5.0)
            _show_startup_error_box(msg, quiet=quiet_startup)
            return 1

        qt_app = QApplication(sys.argv)
        qt_app.setApplicationName("PrivateTranslator")
        app_icon = _build_tray_icon()
        qt_app.setWindowIcon(app_icon)
        qt_app.setQuitOnLastWindowClosed(False)

        overlay = SubtitleOverlay(host=host, port=port)
        controller = ApplicationController(
            qt_app=qt_app,
            overlay=overlay,
            base_url=base_url,
            app_icon=app_icon,
        )
        _ = controller  # keep strong reference alive during Qt event loop

        if not args.no_overlay:
            overlay.show_and_raise()
        if args.open_console:
            open_console_app_window(f"{base_url}/control/")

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
