"""R1 tester app settings: frozen defaults, model by memory, built-in credentials."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from podcast_recall import appconfig, paths, podcastindex
from podcast_recall.podcastindex import parse_env_file

REPO = Path(__file__).resolve().parent.parent


class ModelByMemoryTest(unittest.TestCase):
    def test_16_gb_or_more_gets_frozen_v2(self):
        self.assertEqual(appconfig.choose_answer_model(16 * appconfig.GIB), "qwen2.5:14b-instruct")
        self.assertEqual(appconfig.choose_answer_model(64 * appconfig.GIB), "qwen2.5:14b-instruct")

    def test_less_than_16_gb_or_unknown_gets_the_smaller_model(self):
        self.assertEqual(appconfig.choose_answer_model(8 * appconfig.GIB), "qwen2.5:7b-instruct")
        self.assertEqual(appconfig.choose_answer_model(None), "qwen2.5:7b-instruct")

    def test_reads_sysctl(self):
        runner = mock.Mock(return_value=SimpleNamespace(stdout="17179869184\n"))
        self.assertEqual(appconfig.total_ram_bytes(runner), 16 * appconfig.GIB)
        runner = mock.Mock(return_value=SimpleNamespace(stdout="garbage"))
        self.assertIsNone(appconfig.total_ram_bytes(runner))
        runner = mock.Mock(side_effect=OSError("no sysctl"))
        self.assertIsNone(appconfig.total_ram_bytes(runner))


class FrozenSettingsTest(unittest.TestCase):
    def test_copy_matches_the_frozen_config_file(self):
        frozen = parse_env_file((REPO / "evals" / "frozen_config.env").read_text(encoding="utf-8"))
        self.assertEqual(frozen.pop("PODCAST_RECALL_ANSWER_MODEL"), appconfig.LARGE_MODEL)
        self.assertEqual(frozen, appconfig.FROZEN_V2)

    def test_applies_defaults_but_keeps_existing_values(self):
        env = {"PODCAST_RECALL_PASSAGES": "8"}
        added = appconfig.apply_app_settings(env, ram_bytes=8 * appconfig.GIB)
        self.assertEqual(env["PODCAST_RECALL_PASSAGES"], "8")
        self.assertNotIn("PODCAST_RECALL_PASSAGES", added)
        self.assertEqual(env["PODCAST_RECALL_ANSWER_MODEL"], "qwen2.5:7b-instruct")
        self.assertEqual(env["PODCAST_RECALL_INTRO_WEIGHT"], "0.5")
        self.assertEqual(appconfig.required_models(env), ["qwen2.5:7b-instruct", "nomic-embed-text"])

    def test_explicit_answer_model_wins(self):
        env = {"PODCAST_RECALL_ANSWER_MODEL": "llama3.1:8b"}
        appconfig.apply_app_settings(env, ram_bytes=32 * appconfig.GIB)
        self.assertEqual(env["PODCAST_RECALL_ANSWER_MODEL"], "llama3.1:8b")


class BundleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.env = {appconfig.BUNDLE_DIR_ENV: str(self.folder)}

    def write_config(self, data):
        (self.folder / appconfig.BUNDLE_CONFIG).write_text(json.dumps(data), encoding="utf-8")

    def test_no_bundle_outside_the_app(self):
        self.assertEqual(appconfig.bundle_config({}), {})
        self.assertEqual(appconfig.app_version({}), "dev")

    def test_podcast_index_key_comes_from_the_bundle_last(self):
        self.write_config({"podcastindex_key": "bk", "podcastindex_secret": "bs"})
        missing = self.folder / "no-such.env"
        creds = podcastindex.load_credentials(env=self.env, env_file=missing)
        self.assertEqual((creds.key, creds.secret), ("bk", "bs"))
        env = dict(self.env, PODCASTINDEX_KEY="ek", PODCASTINDEX_SECRET="es")
        creds = podcastindex.load_credentials(env=env, env_file=missing)
        self.assertEqual((creds.key, creds.secret), ("ek", "es"))

    def test_damaged_config_gives_a_friendly_error(self):
        (self.folder / appconfig.BUNDLE_CONFIG).write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(Exception, "Download the app again"):
            appconfig.bundle_config(self.env)

    def test_client_secret_falls_back_to_the_bundled_one(self):
        (self.folder / appconfig.BUNDLE_CLIENT_SECRET).write_text("{}", encoding="utf-8")
        home = self.folder / "home"
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(paths, "DEFAULT_CLIENT_SECRET", str(home / "client_secret.json")):
            os.environ.pop("CLIENT_SECRET_PATH", None)
            self.assertEqual(paths.client_secret_path(), self.folder / appconfig.BUNDLE_CLIENT_SECRET)
            home.mkdir()
            (home / "client_secret.json").write_text("{}", encoding="utf-8")
            self.assertEqual(paths.client_secret_path(), home / "client_secret.json")


if __name__ == "__main__":
    unittest.main()
