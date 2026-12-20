# -*- coding: utf-8 -*-
"""Windows desktop app helpers: standalone app window, AppUserModelID, autostart toggle, and shortcuts."""
from __future__ import annotations

import ctypes
import logging
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from core import PROJECT_ROOT

logger = logging.getLogger(__name__)

APP_USER_MODEL_ID = "PrivateTranslator.DesktopApp"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "PrivateTranslator"


def get_icon_path() -> Path:
    return PROJECT_ROOT / "ui" / "assets" / "privatetranslator.ico"


def get_launcher_exe_path() -> Path:
    return PROJECT_ROOT / "PrivateTranslator.exe"


def get_app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else (Path.home() / "AppData" / "Local")
    return root / "PrivateTranslator"


def set_windows_app_id(app_id: str = APP_USER_MODEL_ID) -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception as exc:
        logger.debug("SetCurrentProcessExplicitAppUserModelID warning: %r", exc)


def _lookup_app_path_reg(exe_name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    import winreg

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "")
                if isinstance(value, str) and value.strip():
                    candidate = Path(value.strip().strip('"'))
                    if candidate.is_file():
                        return candidate
        except OSError:
            continue
    return None


def find_app_browser() -> Path | None:
    """Locate Chrome (preferred) or Edge executable for --app= standalone window mode."""
    env_roots: list[Path] = []
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        val = os.environ.get(var)
        if val:
            env_roots.append(Path(val))

    candidates: list[tuple[str, str]] = [
        (r"Google\Chrome\Application\chrome.exe", "chrome.exe"),
        (r"Microsoft\Edge\Application\msedge.exe", "msedge.exe"),
    ]
    for rel_path, exe_name in candidates:
        for root in env_roots:
            p = root / rel_path
            if p.is_file():
                return p
        found = shutil.which(exe_name) or shutil.which(exe_name.replace(".exe", ""))
        if found:
            fp = Path(found)
            if fp.is_file():
                return fp
        reg_path = _lookup_app_path_reg(exe_name)
        if reg_path is not None:
            return reg_path
    return None


def focus_existing_app_window(title: str = "PrivateTranslator") -> bool:
    """Focus an existing standalone Chromium --app window matching exact title."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        matched_hwnd = 0

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd, _lparam):
            nonlocal matched_hwnd
            if not user32.IsWindowVisible(hwnd):
                return True
            class_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, class_buf, 64)
            if class_buf.value != "Chrome_WidgetWin_1":
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            text_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, text_buf, length + 1)
            if text_buf.value == title:
                matched_hwnd = hwnd
                return False
            return True

        cb = WNDENUMPROC(_enum_cb)
        user32.EnumWindows(cb, 0)
        if matched_hwnd:
            if user32.IsIconic(matched_hwnd):
                user32.ShowWindow(matched_hwnd, 9)  # SW_RESTORE
            focused = bool(user32.SetForegroundWindow(matched_hwnd))
            if not focused:
                try:
                    class _FLASHWINFO(ctypes.Structure):
                        _fields_ = [
                            ("cbSize", ctypes.c_uint),
                            ("hwnd", ctypes.c_void_p),
                            ("dwFlags", ctypes.c_uint),
                            ("uCount", ctypes.c_uint),
                            ("dwTimeout", ctypes.c_uint),
                        ]

                    fwi = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), matched_hwnd, 0x00000003 | 0x0000000C, 3, 0)
                    user32.FlashWindowEx(ctypes.byref(fwi))
                except Exception:
                    pass
            return True
    except Exception as exc:
        logger.debug("focus_existing_app_window warning: %r", exc)
    return False


def _validate_loopback_url(url: str) -> str:
    clean = str(url).strip()
    if not clean or clean.startswith("-"):
        raise ValueError(f"Invalid console URL: {url!r}")
    parsed = urlparse(clean)
    if parsed.scheme != "http":
        raise ValueError(f"Console URL must use http://, got {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Console URL must target loopback host, got {host!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in console URL: {url!r}") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError(f"Console URL requires valid explicit port: {url!r}")
    return clean


def open_console_app_window(url: str) -> bool:
    """Open or focus the Discord-style standalone app window for the local console."""
    clean_url = _validate_loopback_url(url)
    if focus_existing_app_window("PrivateTranslator"):
        return True

    browser = find_app_browser()
    if browser is not None:
        try:
            profile_dir = get_app_data_dir() / "WebAppProfile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            creationflags = 0
            if sys.platform == "win32":
                creationflags = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0)
                )
            subprocess.Popen(
                [
                    str(browser),
                    f"--app={clean_url}",
                    f"--user-data-dir={profile_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--window-size=1260,840",
                ],
                creationflags=creationflags,
                close_fds=True,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to launch standalone app window via %s: %r", browser, exc)

    return bool(webbrowser.open(clean_url))


def resolve_autostart_command() -> str:
    exe_path = get_launcher_exe_path()
    if exe_path.is_file():
        return f'"{exe_path}" --no-overlay'
    pyw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    py = pyw if pyw.is_file() else Path(sys.executable)
    return f'"{py}" "{PROJECT_ROOT / "main.py"}" --no-overlay'


def _parse_windows_cmdline(cmd: str) -> list[str]:
    if sys.platform == "win32":
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        shell32.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
        shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        argc = ctypes.c_int(0)
        argv = shell32.CommandLineToArgvW(cmd, ctypes.byref(argc))
        if argv:
            try:
                return [argv[i] for i in range(argc.value)]
            finally:
                kernel32.LocalFree(argv)
    import shlex
    return shlex.split(cmd, posix=False)


def _norm_win_path(raw: str) -> str:
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    return os.path.normcase(os.path.abspath(cleaned))


def get_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, RUN_REG_VALUE)
            if not isinstance(value, str) or not value.strip():
                return False
            args = _parse_windows_cmdline(value)
            if not args:
                return False
            exe_target = _norm_win_path(str(get_launcher_exe_path()))
            main_target = _norm_win_path(str(PROJECT_ROOT / "main.py"))
            arg0 = _norm_win_path(args[0])
            if arg0 == exe_target:
                return True
            arg0_name = os.path.basename(arg0).lower()
            if arg0_name in ("python.exe", "pythonw.exe", "python", "pythonw") and len(args) >= 2:
                return _norm_win_path(args[1]) == main_target
            return False
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug("get_autostart_enabled warning: %r", exc)
        return False


def set_autostart_enabled(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_REG_VALUE, 0, winreg.REG_SZ, resolve_autostart_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_REG_VALUE)
            except FileNotFoundError:
                pass
    return get_autostart_enabled()


def install_shortcuts(desktop: bool = True, start_menu: bool = True) -> dict[str, str]:
    """Create Desktop and Start Menu .lnk shortcuts pointing to PrivateTranslator.exe."""
    if sys.platform != "win32":
        return {}
    if not desktop and not start_menu:
        return {}

    exe_path = get_launcher_exe_path()
    if exe_path.is_file():
        target = str(exe_path)
        arguments = ""
    else:
        pyw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
        py = pyw if pyw.is_file() else Path(sys.executable)
        target = str(py)
        arguments = f'"{PROJECT_ROOT / "main.py"}" --no-overlay --open-console'

    icon_path = get_icon_path()
    icon_loc = f"{icon_path},0" if icon_path.is_file() else f"{target},0"

    env = os.environ.copy()
    env["PT_SC_TARGET"] = target
    env["PT_SC_ARGS"] = arguments
    env["PT_SC_WORKDIR"] = str(PROJECT_ROOT)
    env["PT_SC_ICON"] = icon_loc
    env["PT_SC_DESC"] = "PrivateTranslator 桌面即時與離線翻譯工具"
    env["PT_SC_DESKTOP"] = "1" if desktop else "0"
    env["PT_SC_STARTMENU"] = "1" if start_menu else "0"

    ps_script = r"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$out = @{}
function New-PTShortcut($path) {
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $sc = $shell.CreateShortcut($path)
    $sc.TargetPath = $env:PT_SC_TARGET
    $sc.Arguments = $env:PT_SC_ARGS
    $sc.WorkingDirectory = $env:PT_SC_WORKDIR
    $sc.IconLocation = $env:PT_SC_ICON
    $sc.Description = $env:PT_SC_DESC
    $sc.Save()
}
if ($env:PT_SC_STARTMENU -eq '1') {
    $smPath = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\PrivateTranslator.lnk'
    New-PTShortcut $smPath
    $out['start_menu'] = $smPath
}
if ($env:PT_SC_DESKTOP -eq '1') {
    $deskDir = [Environment]::GetFolderPath('Desktop')
    $dPath = Join-Path $deskDir 'PrivateTranslator.lnk'
    New-PTShortcut $dPath
    $out['desktop'] = $dPath
}
$out | ConvertTo-Json -Compress
"""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"建立捷徑失敗：{proc.stderr.strip() or proc.stdout.strip()}")

    import json

    text = proc.stdout.strip()
    if not text:
        return {}
    parsed = json.loads(text)
    return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
