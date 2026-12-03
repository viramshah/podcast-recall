"""R1 packaging: the build-time secrets helper, the app wrapper, and that no secret is committed."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "packaging"


def load_helper():
    spec = importlib.util.spec_from_file_location("bundle_secrets", PACK / "bundle_secrets.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DESKTOP_CLIENT = {"installed": {"client_id": "123.apps.googleusercontent.com",
                                "client_secret": "not-a-real-secret",
                                "redirect_uris": ["http://localhost"]}}


class BundleSecretsTest(unittest.TestCase):
    def setUp(self):
        self.h = load_helper()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.local = self.tmp / "build_config.local.json"
        self.client = self.tmp / "client.json"
        self.client.write_text(json.dumps(DESKTOP_CLIENT))

    def collect(self, env=None):
        return self.h.collect(env or {}, local_config=self.local, data_home=self.home)

    def test_environment_wins_over_the_local_file(self):
        self.local.write_text(json.dumps({"podcastindex_key": "file-key", "podcastindex_secret": "s"}))
        got = self.collect({"PODCASTINDEX_KEY": "env-key"})
        self.assertEqual((got["podcastindex_key"], got["podcastindex_secret"]), ("env-key", "s"))

    def test_falls_back_to_the_command_line_files(self):
        (self.home / "client_secret.json").write_text(json.dumps(DESKTOP_CLIENT))
        (self.home / "podcastindex.env").write_text("export PODCASTINDEX_KEY='k'\nPODCASTINDEX_SECRET=s\n")
        got = self.collect()
        self.assertEqual(got["google_client_secret_file"], str(self.home / "client_secret.json"))
        self.assertEqual((got["podcastindex_key"], got["podcastindex_secret"]), ("k", "s"))

    def test_writes_the_bundle_files(self):
        res = self.tmp / "Resources"
        settings = self.collect({"PR_GOOGLE_CLIENT_SECRET_FILE": str(self.client),
                                 "PODCASTINDEX_KEY": "k", "PODCASTINDEX_SECRET": "s",
                                 "PR_FEEDBACK_EMAIL": "viram@example.com"})
        self.assertEqual(self.h.write_bundle(res, "0.1.0+abc", settings), [])
        config = json.loads((res / "bundle_config.json").read_text())
        self.assertEqual((config["app_version"], config["podcastindex_key"], config["feedback_email"]),
                         ("0.1.0+abc", "k", "viram@example.com"))
        self.assertEqual(json.loads((res / "client_secret.json").read_text()), DESKTOP_CLIENT)

    def test_missing_secrets_stop_the_build(self):
        with self.assertRaises(self.h.BuildError) as caught:
            self.h.write_bundle(self.tmp / "R", "v", self.collect())
        self.assertIn("Google", str(caught.exception))
        self.assertIn("Podcast Index", str(caught.exception))

    def test_ci_can_build_without_secrets(self):
        warnings = self.h.write_bundle(self.tmp / "R", "v", self.collect(), allow_missing=True)
        self.assertEqual(len(warnings), 2)
        self.assertFalse((self.tmp / "R" / "client_secret.json").exists())

    def test_a_web_client_is_refused(self):
        self.client.write_text(json.dumps({"web": {"client_id": "x"}}))
        settings = self.collect({"PR_GOOGLE_CLIENT_SECRET_FILE": str(self.client),
                                 "PODCASTINDEX_KEY": "k", "PODCASTINDEX_SECRET": "s"})
        with self.assertRaises(self.h.BuildError) as caught:
            self.h.write_bundle(self.tmp / "R", "v", settings)
        self.assertIn("Desktop app", str(caught.exception))

    def test_the_built_app_reads_what_the_helper_writes(self):
        from podcast_recall import appconfig

        res = self.tmp / "Resources"
        settings = self.collect({"PR_GOOGLE_CLIENT_SECRET_FILE": str(self.client),
                                 "PODCASTINDEX_KEY": "k", "PODCASTINDEX_SECRET": "s"})
        self.h.write_bundle(res, "0.1.0+abc", settings)
        env = {appconfig.BUNDLE_DIR_ENV: str(res)}
        self.assertEqual(appconfig.app_version(env), "0.1.0+abc")
        self.assertEqual(appconfig.bundled_client_secret(env), res / "client_secret.json")
        self.assertEqual(appconfig.bundle_config(env)["podcastindex_secret"], "s")


class WrapperTest(unittest.TestCase):
    def test_launcher_runs_isolated_without_bytecode(self):
        text = (PACK / "launcher.sh").read_text()
        self.assertIn("-I -B -m podcast_recall.desktop", text)
        self.assertIn("PODCAST_RECALL_BUNDLE_DIR", text)

    def test_info_plist_names_the_launcher(self):
        text = (PACK / "Info.plist").read_text()
        self.assertIn("<string>PodcastRecall</string>", text)
        self.assertIn("__VERSION__", text)

    def test_build_script_parses(self):
        result = subprocess.run(["bash", "-n", str(PACK / "build_app.sh")], capture_output=True,
                                text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


class NoSecretsCommitted(unittest.TestCase):
    PATTERNS = (
        re.compile(r"GOCSPX-[A-Za-z0-9_-]{10,}"),  # Google OAuth client secret
        re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}"),  # Google access token
        re.compile(r"\b1//0[A-Za-z0-9._-]{20,}"),  # Google refresh token
    )

    def tracked_files(self):
        try:
            out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True,
                                 check=True).stdout
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("not a git checkout")
        return [ROOT / p for p in out.decode().split("\0") if p]

    def test_no_secret_in_tracked_files(self):
        for path in self.tracked_files():
            if not path.is_file() or path.suffix in {".docx", ".db", ".sqlite"}:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for pattern in self.PATTERNS:
                real = [m.group(0) for m in pattern.finditer(text) if "xxxx" not in m.group(0).lower()]
                self.assertEqual(real, [], f"{path.relative_to(ROOT)} looks like it has a secret")

    def test_secret_files_are_ignored(self):
        ignore = (ROOT / ".gitignore").read_text()
        for entry in ("client_secret*.json", "packaging/build_config.local.json", "dist/", "build/"):
            self.assertIn(entry, ignore)
