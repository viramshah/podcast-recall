"""R1: first-run system check, the AI runtime setup and audio without ffprobe."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from podcast_recall import appconfig, audio, runtime, syscheck
from podcast_recall.errors import ConfigError

GB = 1_000_000_000


class SysCheckTest(unittest.TestCase):
    def run_checks(self, **kw):
        base = {"machine": lambda: "arm64", "mac_ver": lambda: ("15.1", ("", "", ""), "arm64"),
                    "ram_bytes": 16 * appconfig.GIB, "free_bytes": lambda p: 100 * GB, "has_ffmpeg": True}
        base.update(kw)
        return {c["key"]: c for c in syscheck.run_checks(**base)}

    def test_good_mac(self):
        checks = self.run_checks()
        self.assertEqual({c["status"] for c in checks.values()}, {"ok"})
        self.assertEqual(syscheck.summary(list(checks.values())), "ok")

    def test_intel_and_old_macos_fail(self):
        checks = self.run_checks(machine=lambda: "x86_64", mac_ver=lambda: ("12.6", (), ""))
        self.assertEqual(checks["chip"]["status"], "fail")
        self.assertEqual(checks["macos"]["status"], "fail")
        self.assertEqual(syscheck.summary(list(checks.values())), "fail")

    def test_8_gb_warns_about_the_smaller_model(self):
        checks = self.run_checks(ram_bytes=8 * appconfig.GIB)
        self.assertEqual(checks["memory"]["status"], "warn")
        self.assertIn("smaller model", checks["memory"]["detail"])

    def test_low_disk_fails(self):
        checks = self.run_checks(free_bytes=lambda p: 5 * GB)
        self.assertEqual(checks["disk"]["status"], "fail")


def tgz_with(name: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class RuntimeSetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"PODCAST_RECALL_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.alive: set[str] = set()
        self.tags: list[str] = []
        self.pulled: list[str] = []

    def get_json(self, url, timeout=3.0):
        base = url.rsplit("/api/", 1)[0]
        if base not in self.alive:
            return None
        if url.endswith("/api/tags"):
            return {"models": [{"name": n} for n in self.tags]}
        return {"version": "0.9"}

    def pull(self, base, model):
        self.pulled.append(model)
        yield {"status": "pulling manifest"}
        yield {"status": "pulling abc", "digest": "abc", "total": 100, "completed": 50}
        yield {"status": "pulling abc", "digest": "abc", "total": 100, "completed": 100}
        yield {"status": "success"}

    def hooks(self, **kw):
        base = {"get_json": self.get_json, "pull": self.pull, "environ": {},
                    "whisper_fetch": lambda repo: None, "whisper_size": lambda repo: 10,
                    "sleep": lambda s: None}
        base.update(kw)
        return runtime.Hooks(**base)

    def setup_job(self, **kw):
        return runtime.RuntimeSetup(models=["qwen2.5:7b-instruct", "nomic-embed-text"],
                                    whisper_models=["mlx-community/whisper-small-mlx"],
                                    hooks=self.hooks(**kw))

    def test_uses_an_ollama_already_running_and_pulls_missing_models(self):
        self.alive.add(runtime.SYSTEM_OLLAMA)
        self.tags = ["nomic-embed-text:latest"]
        job = self.setup_job()
        job.start(wait=True)
        status = job.status()
        self.assertTrue(status["ready"], status)
        self.assertEqual(self.pulled, ["qwen2.5:7b-instruct"])
        self.assertEqual(job.hooks.environ["PODCAST_RECALL_OLLAMA_URL"], runtime.SYSTEM_OLLAMA)
        items = {i["key"]: i for i in status["items"]}
        self.assertEqual(items["model:qwen2.5:7b-instruct"]["percent"], 100)

    def test_downloads_checks_and_starts_its_own_ollama(self):
        payload = tgz_with("ollama", b"#!/bin/sh\n")
        digest = hashlib.sha256(payload).hexdigest()
        bundle = self.tmp / "bundle"
        bundle.mkdir()
        (bundle / "bundle_config.json").write_text(
            f'{{"ollama_url": "https://example.invalid/o.tgz", "ollama_sha256": "{digest}"}}')

        def download(url, dest, on_bytes):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
            on_bytes(len(payload), len(payload))

        started = {}

        def popen(cmd, env, **kw):
            started["cmd"], started["env"] = cmd, env
            self.alive.add(f"http://127.0.0.1:{env['OLLAMA_HOST'].rsplit(':', 1)[1]}")
            return SimpleNamespace(terminate=lambda: None, wait=lambda timeout=None: 0)

        with mock.patch.object(runtime, "free_port", return_value=11435):
            job = self.setup_job(download=download, popen=popen,
                                 environ={appconfig.BUNDLE_DIR_ENV: str(bundle)})
            job.start(wait=True)
        self.assertTrue(job.status()["ready"], job.status())
        self.assertEqual(started["cmd"][1], "serve")
        self.assertIn("ollama-models", started["env"]["OLLAMA_MODELS"])
        self.assertEqual(job.base_url, "http://127.0.0.1:11435")

    def test_damaged_download_is_refused(self):
        bundle = self.tmp / "bundle"
        bundle.mkdir()
        (bundle / "bundle_config.json").write_text('{"ollama_sha256": "00"}')

        def download(url, dest, on_bytes):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tgz_with("ollama", b"x"))

        job = self.setup_job(download=download, environ={appconfig.BUNDLE_DIR_ENV: str(bundle)})
        job.start(wait=True)
        status = job.status()
        self.assertFalse(status["ready"])
        self.assertIn("damaged", status["error"])

    def test_pull_error_is_shown_and_retry_works(self):
        self.alive.add(runtime.SYSTEM_OLLAMA)

        def bad_pull(base, model):
            yield {"error": "pull model manifest: file does not exist"}

        job = self.setup_job(pull=bad_pull)
        job.start(wait=True)
        self.assertIn("Could not download", job.status()["error"])
        self.assertFalse(job.status()["ready_to_answer"])
        job.hooks.pull = self.pull
        job.start(wait=True)
        self.assertTrue(job.status()["ready"])

    def test_whisper_download_failure_is_reported(self):
        self.alive.add(runtime.SYSTEM_OLLAMA)
        self.tags = ["qwen2.5:7b-instruct", "nomic-embed-text"]

        def fail(repo):
            raise OSError("network down")

        job = self.setup_job(whisper_fetch=fail)
        job.start(wait=True)
        status = job.status()
        self.assertTrue(status["ready_to_answer"])
        self.assertFalse(status["ready"])
        self.assertIn("internet", status["error"])


class FfmpegTest(unittest.TestCase):
    def test_bundled_ffmpeg_is_put_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp)
            (bundle / "bin").mkdir()
            exe = bundle / "bin" / "ffmpeg"
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
            env = {"PATH": "/nonexistent", appconfig.BUNDLE_DIR_ENV: str(bundle)}
            self.assertEqual(runtime.ensure_ffmpeg(env), str(exe))
            self.assertTrue(env["PATH"].startswith(str(bundle / "bin")))

    def test_probe_falls_back_to_ffmpeg_when_ffprobe_is_missing(self):
        def runner(cmd, **kw):
            if cmd[0] == "ffprobe":
                raise FileNotFoundError
            return SimpleNamespace(returncode=1, stdout="", stderr=(
                "Input #0, mp3, from 'x.mp3':\n  Duration: 01:02:03.50, start: 0.0, bitrate: 128 kb/s\n"
                "  Stream #0:0: Audio: mp3, 44100 Hz, stereo, fltp, 128 kb/s\n"))
        self.assertAlmostEqual(audio.probe_audio(Path("x.mp3"), runner).duration_s, 3723.5)

    def test_fallback_refuses_a_file_without_audio(self):
        def runner(cmd, **kw):
            if cmd[0] == "ffprobe":
                raise FileNotFoundError
            return SimpleNamespace(returncode=1, stdout="", stderr="Duration: 00:00:10.00\n")
        with self.assertRaises(audio.AudioError):
            audio.probe_audio(Path("x.bin"), runner)

    def test_no_ffmpeg_at_all_is_a_setup_error(self):
        def runner(cmd, **kw):
            raise FileNotFoundError
        with self.assertRaises(ConfigError):
            audio.probe_audio(Path("x.mp3"), runner)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_real_ffmpeg_fallback_on_a_generated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tone.mp3"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=3", str(path)], check=True)
            info = audio._probe_with_ffmpeg(path, subprocess.run)
            self.assertAlmostEqual(info.duration_s, 3.0, delta=0.2)


if __name__ == "__main__":
    unittest.main()
