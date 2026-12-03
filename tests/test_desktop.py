"""R1: the double-click launcher (no server is started, nothing is opened)."""

from __future__ import annotations

import os
import stat

from podcast_recall import appconfig, desktop, paths
from tests.base import Base


class FakeProcess:
    def __init__(self, exits: bool = False):
        self.exits = exits

    def poll(self):
        return 1 if self.exits else None


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class LauncherTest(Base):
    def setUp(self):
        super().setUp()
        self.opened, self.spawned, self.alerts = [], [], []
        self.clock = Clock()

    def run_launch(self, check, spawn=None):
        def default_spawn(command):
            self.spawned.append(command)
            return FakeProcess()

        return desktop.launch(open_url=self.opened.append, spawn=spawn or default_spawn,
                              check=check, show_alert=self.alerts.append, timeout_s=5,
                              sleep=self.clock.sleep, clock=self.clock)

    def test_a_running_app_is_reused(self):
        desktop.write_instance(8770, 123)
        code = self.run_launch(check=lambda port: port == 8770)
        self.assertEqual((code, self.opened, self.spawned), (0, ["http://127.0.0.1:8770/"], []))

    def test_a_stale_instance_file_starts_a_new_server(self):
        desktop.write_instance(8770, 123)
        started = {"yes": False}

        def spawn(command):
            self.spawned.append(command)
            desktop.write_instance(8771, 456)
            started["yes"] = True
            return FakeProcess()

        code = self.run_launch(check=lambda port: started["yes"] and port == 8771, spawn=spawn)
        self.assertEqual(code, 0)
        self.assertEqual(self.opened, ["http://127.0.0.1:8771/"])
        self.assertEqual(self.spawned[0][-3:], ["-m", "podcast_recall.desktop", "--serve"])
        self.assertIn("-I", self.spawned[0])  # isolated mode: no PYTHONPATH, no current folder
        self.assertIn("-B", self.spawned[0])  # no .pyc files written into the signed app

    def test_a_server_that_never_answers_shows_an_alert(self):
        code = self.run_launch(check=lambda port: False)
        self.assertEqual((code, self.opened), (1, []))
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("podcast-recall.log", self.alerts[0])
        self.assertNotIn("terminal", self.alerts[0])

    def test_a_server_that_exits_early_stops_the_wait(self):
        code = self.run_launch(check=lambda port: False, spawn=lambda c: FakeProcess(exits=True))
        self.assertEqual(code, 1)
        self.assertLess(self.clock.t, 1.0)

    def test_the_instance_file_is_private_and_cleared_only_by_its_owner(self):
        desktop.write_instance(8765, 42)
        mode = stat.S_IMODE(os.stat(desktop.instance_path()).st_mode)
        self.assertEqual(mode, 0o600)
        desktop.clear_instance(99)
        self.assertEqual(desktop.read_instance(), {"port": 8765, "pid": 42})
        desktop.clear_instance(42)
        self.assertIsNone(desktop.read_instance())

    def test_a_damaged_instance_file_is_ignored(self):
        paths.ensure_data_home()
        desktop.instance_path().write_text("{not json")
        self.assertIsNone(desktop.read_instance())
        self.assertIsNone(desktop.running_port(check=lambda port: True))

    def test_alert_uses_osascript_with_quoted_text(self):
        calls = []
        desktop.alert('Say "hi"', runner=lambda cmd, **kw: calls.append(cmd))
        self.assertEqual(calls[0][:2], ["/usr/bin/osascript", "-e"])
        self.assertIn('\\"hi\\"', calls[0][2])


class EnvironmentTest(Base):
    def test_app_mode_and_settings_are_applied(self):
        env = {"PATH": "/usr/bin:/bin"}
        desktop.prepare_environment(env, ram_bytes=8 * appconfig.GIB)
        self.assertEqual(env[appconfig.APP_MODE_ENV], "1")
        self.assertEqual(env["PODCAST_RECALL_ANSWER_MODEL"], appconfig.SMALL_MODEL)
        self.assertEqual(env["PODCAST_RECALL_PASSAGES"], "4")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_a_certificate_file_already_set_is_kept(self):
        env = {"PATH": "/usr/bin:/bin", "SSL_CERT_FILE": "/my/certs.pem"}
        desktop.prepare_environment(env, ram_bytes=None)
        self.assertEqual(env["SSL_CERT_FILE"], "/my/certs.pem")

    def test_large_memory_gets_the_frozen_model(self):
        env = {"PATH": "/usr/bin:/bin"}
        desktop.prepare_environment(env, ram_bytes=16 * appconfig.GIB)
        self.assertEqual(env["PODCAST_RECALL_ANSWER_MODEL"], appconfig.LARGE_MODEL)


class SelfCheckTest(Base):
    def test_meaning_search_is_reported_from_the_real_loader(self):
        from unittest import mock

        with mock.patch("podcast_recall.vectors.load", return_value=False):
            self.assertFalse(desktop.vector_search_available())
        with mock.patch("podcast_recall.vectors.load", return_value=True):
            self.assertTrue(desktop.vector_search_available())
