"""Offline configuration contracts. All writes stay in a temporary directory."""
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core import DEFAULT_CONFIG, load_config, load_glossary, save_config, save_glossary, update_config
from core.providers import DEFAULT_PROFILES, ProfileRegistry


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config.json"
        self.secrets = self.root / "secrets.local.json"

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
