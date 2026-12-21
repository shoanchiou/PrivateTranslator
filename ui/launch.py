"""Windows double-click entry for the shared local kernel and standalone console window."""
import http.client
import json
import socket
import subprocess
import sys
import time

from core import PROJECT_ROOT, ensure_local_files, load_config
from ui.desktop_app import open_console_app_window


def port_free(host: str, port: int) -> bool:
    # Windows may spend seconds retrying a refused connection on an unused port.
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
        return True


def ready(host: str, port: int) -> bool:
    client = http.client.HTTPConnection(host, port, timeout=3)
    try:
        client.request("GET", "/health")
        response = client.getresponse()
        data = json.loads(response.read(65536))
        app_id = data.get("app_id") if isinstance(data, dict) else None
        if (
            response.status != 200
            or not isinstance(data, dict)
            or data.get("status") != "ok"
            or app_id != "PrivateTranslator"
            or not all(isinstance(data.get(k), dict) for k in ("asr", "translator", "live"))
            or not isinstance(data["live"].get("running"), bool)
        ):
            raise RuntimeError(f"{host}:{port} 已由其他服務使用，未啟動新內核。")
        return True
    except ConnectionRefusedError:
        return False
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise RuntimeError(f"{host}:{port} 已占用，無法確認內核狀態。") from exc
    finally:
        client.close()


def main() -> int:
    ensure_local_files()
    server = load_config()["server"]
    host, port = server["host"], int(server["port"])
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("控制台僅支援本機位址 127.0.0.1 或 localhost。")
    url = f"http://{host}:{port}/control/"

    child = None
    if not ready(host, port):
        if port_free(host, port):
            print("正在啟動 PrivateTranslator（背景常駐於系統匣）…", flush=True)
            creationflags = 0
            if sys.platform == "win32":
                creationflags = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0)
                )
            child = subprocess.Popen(
                [sys.executable, str(PROJECT_ROOT / "main.py"), "--no-overlay"],
                cwd=str(PROJECT_ROOT),
                creationflags=creationflags,
                close_fds=True,
            )
        deadline = time.monotonic() + 45
        while not ready(host, port):
            if child and child.poll() is not None:
                raise RuntimeError(f"內核已退出，代碼 {child.returncode}。")
            if time.monotonic() >= deadline:
                print(f"等待內核逾時。請檢查上方訊息，啟動後可手動開啟 {url}", flush=True)
                return 1
            time.sleep(0.3)

    print(f"控制台 {url}", flush=True)
    if not open_console_app_window(url):
        print("無法自動開啟視窗，請手動開啟上方網址。", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
