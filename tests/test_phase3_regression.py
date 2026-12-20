# -*- coding: utf-8 -*-
"""Portable regression tests for Phase 3 backend, overlay, Win32 rollback, and desktop helpers.

Safe to run anywhere: uses temporary directories, mocked Win32/registry APIs, and offscreen Qt.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
import uvicorn
import api as api_mod
import core.gpu as gpu_mod
from core.jobs import JobManager, MAX_QUEUED_JOBS
from core.live import LivePipeline
from core.providers import ProviderProfile
from core.translator import EndpointMismatchError, Translator
import ui.desktop_app as desktop_app


def _make_profile(kind: str, pid: str, base_url: str, model: str) -> ProviderProfile:
    return ProviderProfile(
        id=pid,
        name=pid,
        kind=kind,
        base_url=base_url,
        model=model,
        prompt_style="sakura",
        timeout_sec=5.0,
        live_timeout_sec=2.5,
        num_ctx=2048,
        fallback_to_local=True,
        builtin=False,
    )


async def test_p3_2_live_start_remote_enforcement() -> None:
    remote_prof = _make_profile("openai_compat", "remote_14b", "https://example.invalid/v1", "sakura-14b")
    local_prof = _make_profile("ollama", "local_15b", "http://127.0.0.1:11434", "sakura-1.5b")

    class _FakeTr:
        def __init__(self, prof):
            self.prof = prof
            self.released = 0
            self.tokens = 0

        def acquire_session(self, mode):
            self.tokens += 1
            return self.tokens

        def release_session(self, tok):
            self.released += 1

        def get_profile_for_mode(self, mode):
            return self.prof

    ft_remote = _FakeTr(remote_prof)
    pipe_remote = LivePipeline.__new__(LivePipeline)
    pipe_remote.translator = ft_remote
    pipe_remote._stop_gen = 0
    pipe_remote._control_lock = asyncio.Lock()
    pipe_remote._running = False
    pipe_remote._stale_capture = None
    try:
        await pipe_remote.start(expected_endpoint_sig=None)
        raise AssertionError("Expected EndpointMismatchError for remote with missing sig")
    except EndpointMismatchError:
        assert ft_remote.released == 1, f"session not released: {ft_remote.released}"

    ft_local = _FakeTr(local_prof)
    pipe_local = LivePipeline.__new__(LivePipeline)
    pipe_local.translator = ft_local
    pipe_local._stop_gen = 0
    pipe_local._control_lock = asyncio.Lock()
    pipe_local._running = False
    pipe_local._stale_capture = None
    pipe_local._reset_telemetry = lambda: None
    try:
        await pipe_local.start(expected_endpoint_sig=None)
    except EndpointMismatchError:
        raise AssertionError("Local profile should still allow empty-body start")
    except Exception:
        pass

    app = api_mod.create_app()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18831, log_level="warning", access_log=False))
    srv.install_signal_handlers = lambda: None
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    try:
        base = "http://127.0.0.1:18831"
        with httpx.Client(timeout=10.0) as client:
            for _ in range(50):
                try:
                    if client.get(base + "/health").status_code == 200:
                        break
                except Exception:
                    time.sleep(0.1)
            big = b'{"expected_endpoint_sig":"' + b"a" * 5000 + b'"}'
            r_big = client.post(base + "/v1/live/start", content=big, headers={"Content-Type": "application/json"})
            assert r_big.status_code == 413, r_big.status_code
    finally:
        srv.should_exit = True
        t.join(timeout=8.0)

    print("PASS [P3-2-BE] remote rejects missing sig + releases session; local compat kept; >4KB -> 413")


async def test_p3_4_capacity_reservation_and_flush_cancel() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out_root = Path(tmp) / "out"

        class _FakeTr:
            def __init__(self):
                self._tok = None

            def acquire_session(self, mode):
                if self._tok is not None:
                    raise RuntimeError("already held")
                self._tok = 1
                return 1

            def release_session(self, tok):
                self._tok = None

            def get_profile_for_mode(self, mode):
                return _make_profile("ollama", "local_galtransl", "http://127.0.0.1:11434", "galtransl")

        jm = JobManager(cfg={"asr": {}}, asr=SimpleNamespace(), translator=_FakeTr(), output_root=out_root)
        jm._active_job_id = "active0"
        jm._session_token = 1
        gate = asyncio.Event()

        async def _slow_stream():
            yield b"1\n00:00:01,000 --> 00:00:02,000\nhello\n\n"
            await gate.wait()

        jm._run_worker = lambda job, p: asyncio.sleep(0)  # type: ignore[method-assign]
        tasks = [
            asyncio.create_task(
                jm.create_and_start_from_stream(
                    filename=f"f{i}.srt",
                    mode="quality",
                    asr_mode="quality",
                    use_glossary=False,
                    encoding="utf-8",
                    stream_iter=_slow_stream(),
                    content_length=32,
                )
            )
            for i in range(MAX_QUEUED_JOBS + 2)
        ]
        await asyncio.sleep(0.15)
        staged_dirs = [p for p in out_root.iterdir() if p.is_dir()]
        assert len(staged_dirs) == MAX_QUEUED_JOBS, f"expected {MAX_QUEUED_JOBS} staged dirs, got {len(staged_dirs)}"
        gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        errs = [r for r in results if isinstance(r, Exception)]
        oks = [r for r in results if not isinstance(r, Exception)]
        assert len(oks) == MAX_QUEUED_JOBS and len(errs) == 2

        jm2 = JobManager(cfg={"asr": {}}, asr=SimpleNamespace(), translator=_FakeTr(), output_root=Path(tmp) / "out2")
        jm2._run_worker = lambda job, p: asyncio.sleep(0)  # type: ignore[method-assign]
        jm2._active_job_id = "busy"
        orig_to_thread = asyncio.to_thread

        async def _cancelling_to_thread(fn, *args, **kwargs):
            if getattr(fn, "__name__", "") == "flush":
                for j in jm2._jobs.values():
                    if j.status == "uploading":
                        jm2.cancel_job(j.id)
            return await orig_to_thread(fn, *args, **kwargs)

        async def _one_chunk():
            yield b"1\n00:00:01,000 --> 00:00:02,000\nhi\n\n"

        with patch("core.jobs.asyncio.to_thread", side_effect=_cancelling_to_thread):
            try:
                await jm2.create_and_start_from_stream(
                    filename="flush_cancel.srt",
                    mode="quality",
                    asr_mode="quality",
                    use_glossary=False,
                    encoding="utf-8",
                    stream_iter=_one_chunk(),
                    content_length=32,
                )
                raise AssertionError("Expected CancelledError during flush")
            except asyncio.CancelledError:
                pass
        assert all(j.status == "cancelled" for j in jm2._jobs.values())
        assert len(jm2._queue) == 0
    print("PASS [P3-4] atomic capacity reservation + flush cancel -> cancelled")


def test_r3_4_win32_partial_failure_rollback() -> None:
    if sys.platform != "win32":
        return
    import ui.overlay as overlay_mod

    state = {"style": 0x80008, "swp_calls": 0}

    def _get_long(_hwnd, _idx):
        return state["style"]

    def _set_long(_hwnd, _idx, new_val):
        prev = state["style"]
        state["style"] = int(new_val)
        return prev

    def _swp(*_args):
        state["swp_calls"] += 1
        # First call fails after SetWindowLongPtrW succeeded; rollback call succeeds.
        return 0 if state["swp_calls"] == 1 else 1

    fake_user32 = SimpleNamespace(
        GetWindowLongPtrW=_get_long,
        SetWindowLongPtrW=_set_long,
        GetWindowLongW=_get_long,
        SetWindowLongW=_set_long,
        SetWindowPos=_swp,
    )

    with patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}), patch.object(
        ctypes, "WinDLL", return_value=fake_user32
    ):
        ok = overlay_mod._apply_win32_click_through(12345, True)
        assert ok is False, "expected failure when SetWindowPos returns 0"
        assert state["style"] == 0x80008, f"native style was not rolled back: {hex(state['style'])}"
        assert overlay_mod._LAST_WIN32_CLICK_THROUGH_ACTUAL is False
    print("PASS [R3-4] Win32 partial failure after SetWindowLongPtrW rolls back native style to 0x80008")


def test_overlay_p3_2_6_7_8_and_warmup_cancel() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtGui import QIcon, QImage
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon
    import main as main_mod
    import ui.overlay as overlay_mod

    app = QApplication.instance() or QApplication(sys.argv[:1])
    ov = overlay_mod.SubtitleOverlay(host="127.0.0.1", port=18831)
    ov._save_geometry_and_prefs = lambda: None  # type: ignore[method-assign]

    # P3-2: /health sync & missing sig guard
    errs = []
    ov.action_error.connect(errs.append)
    ov._live_endpoint_sig = ""
    ov._on_toggle_clicked()
    assert errs and "同步模型端點" in errs[-1]
    ov._on_health(
        {"translator": {"live_endpoint_sig": "openai_compat:abc", "live_provider_kind": "openai_compat", "live_provider_name": "Sakura-14B"}}
    )
    assert not ov._cloud_lbl.isHidden()

    # P2 warmup cancel: start keeps button enabled as "■ 取消" and stop supersedes it
    posted = []
    gate_start = threading.Event()

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, timeout=10.0):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            posted.append((url, json))
            if url.endswith("/start"):
                gate_start.wait(timeout=2.0)
                return _FakeResp(200, {"running": True, "starting": False})
            gate_start.set()
            return _FakeResp(200, {"running": False, "starting": False})

    with patch.object(overlay_mod.httpx, "Client", _FakeClient):
        ov._on_toggle_clicked()  # starts warmup
        assert ov._pending_action == "start"
        assert ov._toggle_btn.isEnabled() is True
        assert ov._toggle_btn.text() == "■ 取消"
        ov._on_status({"running": False, "starting": True})
        assert ov._toggle_btn.isEnabled() is True
        ov._on_toggle_clicked()  # cancels warmup immediately
        assert ov._pending_action == "stop"
        time.sleep(0.15)
        app.processEvents()
        assert any(u.endswith("/v1/live/stop") for u, _ in posted), posted
        assert ov._running is False and ov._pending_action is None

    # P3-6 + P3-8 + P2 sync apply_prefs
    with patch.object(main_mod, "get_autostart_enabled", return_value=False):
        ctrl = main_mod.ApplicationController(app, ov, "http://127.0.0.1:18831", QIcon())
        ctrl._tray.isVisible = lambda: True
        messages = []
        ctrl._tray.showMessage = lambda t, m, icon, ms: messages.append((m, icon))
        ov._toggle_style()
        assert ctrl._prefs_snapshot["style"] == ov._style
        with patch.object(overlay_mod, "_apply_win32_click_through", return_value=False):
            assert ov.set_click_through(True) is False
            assert ov._click_through is False
            assert ctrl._click_through_action.isChecked() is False
            assert not ov._toolbar_wrap.isHidden()
            assert any(icon == QSystemTrayIcon.MessageIcon.Warning for _, icon in messages)
        ctrl._tray.hide()

    # P3-7: 460px compact toolbar & cinema transparent canvas
    ov.show()
    ov.resize(460, 180)
    app.processEvents()
    ov._show_toolbar()
    app.processEvents()
    assert ov._theme_btn.isHidden() and ov._style_btn.isHidden() and ov._level_bar.isHidden()
    assert ov._console_btn.width() >= 48 and ov._close_btn.width() >= 28
    assert ov._lock_btn.width() >= 30 and ov._pin_btn.width() >= 30

    ov.resize(800, 200)
    ov._pinned_toolbar = True
    ov._show_toolbar()
    ov.apply_prefs({"style": "cinema", "opacity": 0.35}, persist=False)
    app.processEvents()
    img = QImage(ov.size(), QImage.Format.Format_ARGB32)
    img.fill(0)
    ov.render(img)
    canvas_y = min(ov.height() - 20, ov._canvas.geometry().center().y())
    assert img.pixelColor(ov.width() // 2, canvas_y).alpha() == 0

    ov.prepare_quit()
    app.processEvents()
    print("PASS [OVERLAY] P3-2/6/7/8 + warmup cancel with action generation")


def test_minor_fixes() -> None:
    tr = Translator.__new__(Translator)
    tr._session_mode = "live"
    tr._vram_status = []
    tr._last_speed = {"chars_per_sec": 42.5, "ttft_ms": 120, "elapsed_ms": 300, "provider_name": "Sakura-1.5B", "updated_at": time.monotonic() - 12.0}
    tel = tr.get_speed_telemetry()
    assert tel["chars_per_sec"] == 0.0 and tel["last_chars_per_sec"] == 42.5

    calls = 0
    lock = threading.Lock()

    def _fake_probe():
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.12)
        return {"available": True, "name": "TestGPU", "gpu_util_pct": 10, "vram_used_mb": 100, "vram_total_mb": 1000, "vram_pct": 10.0, "temp_c": 50}

    with gpu_mod._CACHE_LOCK:
        gpu_mod._CACHE_AT = 0.0
    with patch.object(gpu_mod, "_probe_nvidia_smi", side_effect=_fake_probe):
        threads = [threading.Thread(target=gpu_mod.get_gpu_telemetry) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert calls == 1

    if sys.platform == "win32":
        import winreg
        exe_str = str(desktop_app.get_launcher_exe_path())
        main_str = str(desktop_app.PROJECT_ROOT / "main.py")

        def _check_val(val: str) -> bool:
            class _FakeKey:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            with patch.object(winreg, "OpenKey", return_value=_FakeKey()), patch.object(
                winreg, "QueryValueEx", return_value=(val, 1)
            ):
                return desktop_app.get_autostart_enabled()

        assert _check_val(f'"{exe_str}" --no-overlay') is True
        assert _check_val(f'"{sys.executable}" "{main_str}" --no-overlay') is True
        assert _check_val(f'"C:\\evil\\helper.exe" --ref="{exe_str}"') is False
        assert _check_val(f'"{sys.executable}" "C:\\evil\\other.py" "{main_str}"') is False
    print("PASS [MINOR] HUD idle zeroing, GPU probe dedup, autostart exact cmdline check")


def main() -> int:
    asyncio.run(test_p3_2_live_start_remote_enforcement())
    asyncio.run(test_p3_4_capacity_reservation_and_flush_cancel())
    test_r3_4_win32_partial_failure_rollback()
    test_overlay_p3_2_6_7_8_and_warmup_cancel()
    test_minor_fixes()
    print("ALL PHASE 3 REGRESSION TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
