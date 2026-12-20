# -*- coding: utf-8 -*-
"""Generate multi-size PrivateTranslator icons, manifest, compile native Win32 launcher EXE, and install shortcuts."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ui.desktop_app import get_icon_path, get_launcher_exe_path, install_shortcuts

ICO_SIZES = [16, 32, 48, 64, 128, 256]


def _render_badge_png(size: int) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath

    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

    s = float(size)
    scale = s / 32.0

    # Rounded crimson badge (#db482e)
    badge = QPainterPath()
    badge.addRoundedRect(QRectF(1 * scale, 1 * scale, 30 * scale, 30 * scale), 8 * scale, 8 * scale)
    painter.fillPath(badge, QColor("#db482e"))

    # White speech bubble
    bubble = QPainterPath()
    bubble.addRoundedRect(QRectF(6 * scale, 6 * scale, 20 * scale, 16 * scale), 4 * scale, 4 * scale)
    tail = QPainterPath()
    tail.moveTo(11 * scale, 21.5 * scale)
    tail.lineTo(9 * scale, 27 * scale)
    tail.lineTo(16.5 * scale, 21.5 * scale)
    tail.closeSubpath()
    painter.fillPath(bubble, QColor("#FFFFFF"))
    painter.fillPath(tail, QColor("#FFFFFF"))

    # Bold "譯" glyph
    font = QFont("Microsoft JhengHei UI")
    font.setPixelSize(max(8, int(round(11.5 * scale))))
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#db482e"))
    painter.drawText(
        QRectF(6 * scale, 5.5 * scale, 20 * scale, 16.5 * scale),
        Qt.AlignmentFlag.AlignCenter,
        "譯",
    )
    painter.end()

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buf, "PNG")
    data = bytes(buf.data())
    buf.close()
    return data


def _pack_ico(frames: list[tuple[int, bytes]]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(frames))
    entries = bytearray()
    offset = 6 + 16 * len(frames)
    for size, png_bytes in frames:
        dim = 0 if size >= 256 else size
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        offset += len(png_bytes)
    return header + bytes(entries) + b"".join(png_bytes for _, png_bytes in frames)


def generate_icons_and_manifest() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])

    frames = [(sz, _render_badge_png(sz)) for sz in ICO_SIZES]
    ico_bytes = _pack_ico(frames)
    png_192 = _render_badge_png(192)

    ico_path = get_icon_path()
    ico_path.parent.mkdir(parents=True, exist_ok=True)
    ico_path.write_bytes(ico_bytes)

    web_dir = PROJECT_ROOT / "ui" / "web"
    web_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ico_path, web_dir / "favicon.ico")
    (web_dir / "icon-192.png").write_bytes(png_192)

    manifest = {
        "name": "PrivateTranslator",
        "short_name": "PrivateTranslator",
        "start_url": "/control/",
        "display": "standalone",
        "background_color": "#f6f7f8",
        "theme_color": "#db482e",
        "icons": [
            {"src": "./icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "./favicon.ico", "sizes": "16x16 32x32 48x48 64x64 128x128 256x256", "type": "image/x-icon"},
        ],
    }
    (web_dir / "manifest.webmanifest").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Generated icon: {ico_path} ({len(ico_bytes)} bytes)")
    print(f"Generated web favicon, icon-192.png, and manifest.webmanifest in {web_dir}")


def _find_csc() -> Path:
    candidates = [
        Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
        Path(r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"),
    ]
    for path in candidates:
        if path.is_file():
            return path
    found = shutil.which("csc.exe") or shutil.which("csc")
    if found:
        return Path(found)
    raise FileNotFoundError("找不到 .NET Framework csc.exe 編譯器。")


def compile_launcher() -> Path:
    csc = _find_csc()
    cs_src = PROJECT_ROOT / "launcher" / "PrivateTranslatorLauncher.cs"
    ico_path = get_icon_path()
    out_exe = get_launcher_exe_path()
    cmd = [
        str(csc),
        "/target:winexe",
        "/optimize+",
        "/nologo",
        "/utf8output",
        "/r:System.Windows.Forms.dll",
        f"/win32icon:{ico_path}",
        f"/out:{out_exe}",
        str(cs_src),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"編譯 PrivateTranslator.exe 失敗：\n{proc.stdout}\n{proc.stderr}")
    print(f"Compiled launcher: {out_exe} ({out_exe.stat().st_size} bytes)")
    return out_exe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build PrivateTranslator desktop launcher & assets")
    parser.add_argument("--no-shortcuts", action="store_true", help="Skip creating Desktop/Start Menu shortcuts")
    args = parser.parse_args(argv)

    generate_icons_and_manifest()
    compile_launcher()
    if not args.no_shortcuts:
        created = install_shortcuts(desktop=True, start_menu=True)
        for label, path in created.items():
            print(f"Installed shortcut ({label}): {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
