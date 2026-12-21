"""Offline configuration contracts. All writes stay in a temporary directory."""
import asyncio
import copy
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import core.config as config
from core import DEFAULT_CONFIG, load_config, load_glossary, save_config, save_glossary, update_config
from core.providers import DEFAULT_PROFILES, ProfileRegistry


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config.json"
        self.secrets = self.root / "secrets.local.json"
        self.glossary = self.root / "glossary.json"
        self.enterContext(patch.multiple(config, CONFIG_PATH=self.path, GLOSSARY_PATH=self.glossary))

    def copy_templates(self):
        for name in ("config.example.json", "glossary.example.json"):
            (self.root / name).write_bytes((config.PROJECT_ROOT / name).read_bytes())

    def test_clean_install_templates_match_runtime_defaults(self):
        self.copy_templates()
        with chdir(self.root):
            config.ensure_local_files()
            self.assertEqual(load_config(), DEFAULT_CONFIG)
            self.assertEqual(load_glossary(), {"星宮先輩": "星宮學姊"})
        for path in (self.path, self.glossary):
            self.assertEqual(path.read_bytes(), path.with_suffix(".example.json").read_bytes())

    def test_missing_glossary_and_existing_custom_config(self):
        self.copy_templates()
        original = b'{"server":{"port":18901},"translator":{"live_model":"mine"}}'
        self.path.write_bytes(original)
        config.ensure_local_files()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(load_config()["server"]["port"], 18901)
        self.assertEqual(load_glossary(), {"星宮先輩": "星宮學姊"})

    def test_concurrent_create_does_not_replace_winner(self):
        self.copy_templates()
        publish = "rename" if os.name == "nt" else "link"
        original = getattr(os, publish)

        def race(src, dst):
            Path(dst).write_bytes(b'{"mine":"kept"}')
            original(src, dst)

        with patch.object(os, publish, side_effect=race):
            config.ensure_local_files()
        for path in (self.path, self.glossary):
            self.assertEqual(path.read_bytes(), b'{"mine":"kept"}')
        self.assertFalse(list(self.root.glob("*.tmp")))

    def test_missing_or_corrupt_templates_leave_no_partial_files(self):
        (self.root / "config.example.json").write_bytes(b'{"translator":{"profiles":null}}')
        with self.assertLogs("core.config", "WARNING"):
            config.ensure_local_files()
        self.assertFalse(self.path.exists())
        self.assertFalse(self.glossary.exists())
        self.assertEqual(load_config(), DEFAULT_CONFIG)
        self.assertEqual(load_glossary(), {})

    def test_corrupt_config_blocks_automatic_updates(self):
        self.copy_templates()
        self.glossary.write_bytes(b"{")
        for content in (b"{", b"[]", b"\xff", b'{"asr":null}', b'{"translator":{"profiles":"bad"}}'):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                config.ensure_local_files()
                mutate = Mock()
                with self.assertRaises(ValueError):
                    update_config(mutate)
                mutate.assert_not_called()
                self.assertEqual(self.path.read_bytes(), content)
                self.assertEqual(self.glossary.read_bytes(), b"{")

    def test_legacy_fields_reach_registry_before_defaults(self):
        legacy = {
            "live_model": "old-live", "quality_model": "old-quality",
            "live_num_ctx": 1024, "quality_num_ctx": 8192,
            "timeout_sec": 19, "live_timeout_sec": 3.5, "quality_timeout_sec": 75,
            "ollama_base_url": "http://127.0.0.1:11999/",
        }
        raw = {"translator": legacy}
        save_config(raw)
        before = self.path.read_bytes()
        tr = load_config()["translator"]
        self.assertEqual(self.path.read_bytes(), before)
        registry = ProfileRegistry(profiles=tr["profiles"], secrets_path=self.secrets)
        live = registry.get_profile_for_mode("live")
        quality = registry.get_profile_for_mode("quality")
        self.assertEqual((live.model, live.num_ctx, live.timeout_sec, live.live_timeout_sec),
                         ("old-live", 1024, 19, 3.5))
        self.assertEqual((quality.model, quality.num_ctx, quality.timeout_sec), ("old-quality", 8192, 75))
        self.assertEqual(live.base_url, "http://127.0.0.1:11999")
        self.assertEqual(quality.base_url, live.base_url)
        self.assertEqual(tr["profiles"][2:], DEFAULT_PROFILES[2:])
        self.assertEqual(config.migrate_config({"translator": tr})["translator"], tr)

    def test_explicit_profiles_win_and_invalid_profiles_do_not_trigger_migration(self):
        profiles = [dict(DEFAULT_PROFILES[0], model="explicit", extension=3)]
        raw = {"translator": {"profiles": profiles, "live_model": "legacy"}}
        original = copy.deepcopy(raw)
        migrated = config.migrate_config(raw)
        self.assertEqual(migrated["translator"]["profiles"], profiles)
        migrated["translator"]["profiles"][0]["model"] = "changed"
        self.assertEqual(raw, original)
        for bad in (None, "bad", {}, [None]):
            with self.subTest(bad=bad), self.assertLogs("core.config", "WARNING"):
                raw["translator"]["profiles"] = bad
                self.assertEqual(config.migrate_config(raw)["translator"]["profiles"], DEFAULT_PROFILES)

    def test_portable_paths_survive_overlay_update(self):
        paths = {"model_path": "models/custom", "fallback_model_path": "models/old",
                 "sensevoice_model_path": str(self.root / "net.onnx"), "sensevoice_tokens_path": ""}
        save_config({"asr": paths})
        with chdir(self.root):
            cfg = update_config(lambda c: c["overlay"].update(click_through=True, width=730))
        self.assertEqual(cfg["asr"]["fallback_model_path"], str(config.PROJECT_ROOT / "models" / "old"))
        self.assertEqual(cfg["asr"]["model_path"], str(config.PROJECT_ROOT / "models" / "custom"))
        self.assertEqual(cfg["asr"]["sensevoice_model_path"], paths["sensevoice_model_path"])
        self.assertEqual(cfg["asr"]["sensevoice_tokens_path"], "")
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved["asr"]["model_path"], paths["model_path"])
        self.assertNotIn("click_through", saved["overlay"])
        self.assertEqual(load_config(), cfg)

    def test_desktop_startup_before_mutex_without_gui_or_network(self):
        import main

        self.copy_templates()
        self.glossary.write_bytes(b"{}")
        with patch.object(main, "set_windows_app_id"), patch.object(
            main, "_acquire_single_instance_mutex", return_value=(None, True)
        ) as acquire, patch.object(main, "_release_mutex"), patch.object(main, "_wait_for_health", return_value=True):
            self.assertEqual(main.main(["--no-overlay"]), 0)
        acquire.assert_called_once_with(DEFAULT_CONFIG["server"]["port"])
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.glossary.read_bytes(), b"{}")

    def test_api_startup_without_engines_or_network(self):
        import api

        self.copy_templates()

        async def start():
            app = api.create_app()
            async with app.router.lifespan_context(app):
                self.assertEqual(app.state.config, DEFAULT_CONFIG)
                self.assertTrue(self.path.is_file())
                self.assertTrue(self.glossary.is_file())

        with patch.object(api, "ASREngine") as asr, patch.object(api, "Translator") as tr, \
                patch.object(api, "LivePipeline") as live, patch.object(api, "JobManager") as jobs:
            tr.return_value = AsyncMock()
            live.return_value = AsyncMock()
            jobs.return_value = AsyncMock()
            asyncio.run(start())
        self.assertEqual(asr.call_args.kwargs["model_path"], DEFAULT_CONFIG["asr"]["model_path"])
        self.assertEqual(tr.call_args.kwargs["profiles"], DEFAULT_PROFILES)

    def test_missing_and_invalid_config_return_independent_defaults(self):
        self.assertEqual(load_config(self.path), DEFAULT_CONFIG)
        load_config(self.path)["translator"]["profiles"][0]["model"] = "override"
        self.assertNotEqual(load_config(self.path)["translator"]["profiles"][0]["model"], "override")
        for invalid in (b"{", b"[]", b"\xff"):
            with self.subTest(invalid=invalid):
                self.path.write_bytes(invalid)
                self.assertEqual(load_config(self.path), DEFAULT_CONFIG)
                self.assertEqual(self.path.read_bytes(), invalid)

    def test_partial_overrides_and_unknown_fields_survive_update(self):
        raw = {
            "asr": {"cpu_threads": 3, "fallback_model_path": str(self.root / "custom")},
            "translator": {"profiles": [{"id": "custom", "model": "mine", "extra": 1}]},
            "extension": {"enabled": True},
        }
        save_config(raw, self.path)
        cfg = update_config(lambda c: c["overlay"].update(width=720), self.path)
        self.assertEqual(load_config(self.path), cfg)
        self.assertEqual(cfg["asr"], {**DEFAULT_CONFIG["asr"], **raw["asr"]})
        self.assertEqual(cfg["translator"]["profiles"], raw["translator"]["profiles"])
        self.assertEqual(cfg["extension"], raw["extension"])
        self.assertEqual(cfg["overlay"]["width"], 720)
        self.assertNotIn("click_through", cfg["overlay"])

    def test_explicit_empty_profiles_do_not_enable_legacy_override(self):
        save_config({"translator": {"profiles": [], "live_model": "legacy"}}, self.path)
        tr = load_config(self.path)["translator"]
        self.assertEqual(tr["profiles"], [])
        registry = ProfileRegistry(profiles=tr["profiles"], secrets_path=self.secrets,
                                   fallback_live_model=tr["live_model"])
        self.assertEqual(registry.get_profile_for_mode("live").model, DEFAULT_PROFILES[0]["model"])

    def test_registry_legacy_and_explicit_profiles(self):
        legacy = dict(fallback_live_model="live-v1", fallback_quality_model="quality-v1",
                      fallback_ollama_base_url="http://127.0.0.1:11999/", secrets_path=self.secrets)
        registry = ProfileRegistry(**legacy)
        self.assertEqual(registry.get_profile_for_mode("live").model, "live-v1")
        self.assertEqual(registry.get_profile_for_mode("quality").model, "quality-v1")
        self.assertEqual(registry.get_profile_for_mode("quality").base_url, "http://127.0.0.1:11999")
        explicit = ProfileRegistry(profiles=DEFAULT_PROFILES, **legacy)
        self.assertEqual(explicit.get_profile_for_mode("live").model, DEFAULT_PROFILES[0]["model"])

    def test_failed_config_commit_rolls_back_secrets_and_registry(self):
        registry = ProfileRegistry(secrets_path=self.secrets)
        profiles = [dict(p) for p in DEFAULT_PROFILES]
        profiles[-1]["base_url"] = "https://example.invalid/v1"
        registry.update(profiles=profiles, api_keys={"custom_remote": "old"})
        before = self.secrets.read_bytes()
        with patch("core.providers.update_config", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                registry.update(live_profile="custom_remote", api_keys={"custom_remote": "new"},
                                persist_config=True)
        self.assertEqual(self.secrets.read_bytes(), before)
        self.assertEqual(registry.live_profile_id, "local_sakura")
        self.assertEqual(registry.get_bound_api_key(registry.get_profile("custom_remote")), "old")

    def test_concurrent_updates_are_serialized(self):
        save_config({"counter": 0}, self.path)

        def increment(_):
            update_config(lambda c: c.update(counter=c["counter"] + 1), self.path)

        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(increment, range(12)))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["counter"], 12)

    def test_failed_atomic_replace_keeps_previous_config(self):
        save_config({"before": True}, self.path)
        before = self.path.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("busy")) as replace:
            with self.assertRaises(OSError):
                update_config(lambda c: c.update(after=True), self.path)
        src, dst = replace.call_args.args
        self.assertEqual(src.parent, self.path.parent)
        self.assertEqual(dst, self.path)
        self.assertFalse(src.exists())
        self.assertEqual(self.path.read_bytes(), before)

    def test_glossary_cleanup_and_invalid_input(self):
        path = self.root / "glossary.json"
        self.assertEqual(load_glossary(path), {})
        self.assertEqual(save_glossary({" 星 ": " 星星 ", "": "x", "z": " "}, path), {"星": "星星"})
        self.assertEqual(load_glossary(path), {"星": "星星"})
        path.write_bytes(b"{")
        self.assertEqual(load_glossary(path), {})
        self.assertEqual(path.read_bytes(), b"{")
