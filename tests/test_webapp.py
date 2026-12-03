"""R1: the tester-app endpoints of the web app (/api/app/...)."""

from __future__ import annotations

import json
from unittest import mock

from podcast_recall import paths, store, web
from tests.base import Base
from tests.test_answers import PORT, TOKEN, call

T0 = "2026-11-01T00:00:00Z"


class FakeRuntime:
    def __init__(self):
        self.started = 0
        self.stopped = 0

    def status(self):
        return {"running": False, "items": [], "ready": True, "ready_to_answer": True, "error": ""}

    def start(self):
        self.started += 1
        return True

    def stop(self):
        self.stopped += 1


class FakeConnect:
    def __init__(self):
        self.started = 0
        self.resets = 0

    def start(self):
        self.started += 1
        return {"state": "waiting", "message": "", "channel": ""}

    def state(self):
        return {"state": "idle", "message": "", "channel": ""}

    def reset(self):
        self.resets += 1


class FakeIngest:
    def __init__(self):
        self.reasons = []
        self.stopped = 0

    def start(self, reason="manual"):
        self.reasons.append(reason)
        return True

    def stop(self):
        self.stopped += 1

    def status(self):
        return {"running": False, "counts": {}, "ready_to_ask": False}


class AppEndpoints(Base):
    def setUp(self):
        super().setUp()
        paths.ensure_data_home()
        self.runtime, self.connect, self.ingest = FakeRuntime(), FakeConnect(), FakeIngest()
        self.quits = []
        self.context = web.AppContext(runtime=self.runtime, connect=self.connect, ingest=self.ingest,
                                      ram_bytes=16 * 1024**3, on_quit=lambda: self.quits.append(1))
        self.app = web.create_app(port=PORT, token=TOKEN, context=self.context)

    def sign_in_owner(self):
        conn = store.connect(paths.db_path(), paths.backup_dir())
        try:
            store.upsert_user(conn, "owner", "UCme", "Me", T0)
            conn.commit()
        finally:
            conn.close()

    def api(self, method, path, body=None, token=TOKEN):
        status, _h, text = call(self.app, method, path, headers={"X-Recall-Token": token}, body=body)
        return status, json.loads(text) if text.startswith("{") else text

    def test_every_app_endpoint_needs_the_token(self):
        for method, path, body in (
            ("GET", "/api/app/state", None), ("POST", "/api/app/setup", None),
            ("POST", "/api/app/connect", None), ("GET", "/api/app/sources", None),
            ("PUT", "/api/app/sources", {"source": "liked", "enabled": False}),
            ("POST", "/api/app/library/sync", None), ("GET", "/api/app/examples", None),
            ("POST", "/api/app/delete", {"confirm": True}), ("POST", "/api/app/feedback", {}),
            ("POST", "/api/app/quit", None),
        ):
            status, _ = self.api(method, path, body, token="wrong")
            self.assertEqual(status, 403, path)
        self.assertEqual((self.runtime.started, self.connect.started, self.ingest.reasons,
                          self.quits), (0, 0, [], []))

    def test_state_before_connecting(self):
        status, data = self.api("GET", "/api/app/state")
        self.assertEqual(status, 200)
        self.assertFalse(data["google"]["connected"])
        self.assertEqual(data["ram"], "16 GB")
        self.assertTrue(data["can_quit"])
        self.assertIn(data["check_summary"], ("ok", "warn", "fail"))
        self.assertEqual({c["key"] for c in data["checks"]} >= {"chip", "macos", "memory", "disk"}, True)

    def test_state_shows_the_connected_channel(self):
        self.sign_in_owner()
        _, data = self.api("GET", "/api/app/state")
        self.assertEqual((data["google"]["connected"], data["google"]["channel"]), (True, "Me"))

    def test_setup_connect_and_sync_start_their_jobs(self):
        self.assertEqual(self.api("POST", "/api/app/setup")[0], 200)
        self.assertEqual(self.api("POST", "/api/app/connect")[1]["state"], "waiting")
        status, data = self.api("POST", "/api/app/library/sync")
        self.assertEqual((status, data["started"]), (200, True))
        self.assertEqual((self.runtime.started, self.connect.started, self.ingest.reasons),
                         (1, 1, ["re-sync"]))

    def test_sources_need_a_sign_in(self):
        status, data = self.api("GET", "/api/app/sources")
        self.assertGreaterEqual(status, 400)
        self.assertIn("detail", data)

    def test_sources_list_and_toggle(self):
        self.sign_in_owner()
        status, data = self.api("GET", "/api/app/sources")
        self.assertEqual(status, 200)
        liked = next(s for s in data["sources"] if s["source"] == "liked")
        self.assertTrue(liked["enabled"])
        status, data = self.api("PUT", "/api/app/sources", {"source": "liked", "enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(next(s for s in data["sources"] if s["source"] == "liked")["enabled"])

    def test_an_unknown_source_is_refused(self):
        self.sign_in_owner()
        status, data = self.api("PUT", "/api/app/sources", {"source": "channel:UCnope", "enabled": True})
        self.assertEqual(status, 400)
        self.assertIn("not in your library", data["detail"])

    def test_delete_needs_confirmation(self):
        status, _data = self.api("POST", "/api/app/delete", {"confirm": False})
        self.assertEqual(status, 400)
        self.assertEqual(self.ingest.stopped, 0)

    def test_delete_stops_the_build_and_forgets_the_sign_in(self):
        self.sign_in_owner()
        revoked = []
        with mock.patch("podcast_recall.core.revoke", side_effect=lambda u: revoked.append(u)):
            status, data = self.api("POST", "/api/app/delete", {"confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(revoked, ["owner"])  # Keychain and Google are never touched in tests
        self.assertEqual((self.ingest.stopped, self.runtime.stopped, self.connect.resets), (1, 0, 1))
        self.assertFalse(paths.db_path().exists())
        self.assertFalse(data["models_removed"])

    def test_feedback_is_saved_without_tokens(self):
        status, data = self.api("POST", "/api/app/feedback", {"message": "The answer was great"})
        self.assertEqual(status, 200)
        self.assertIn("The answer was great", data["text"])
        self.assertNotIn(TOKEN, data["text"])

    def test_examples(self):
        self.sign_in_owner()
        status, data = self.api("GET", "/api/app/examples")
        self.assertEqual(status, 200)
        self.assertIsInstance(data["examples"], list)

    def test_quit(self):
        status, data = self.api("POST", "/api/app/quit")
        self.assertEqual((status, data["ok"]), (200, True))

    def test_quit_outside_the_app(self):
        self.context.on_quit = None
        self.assertEqual(self.api("POST", "/api/app/quit")[0], 400)

    def test_errors_no_longer_point_to_the_terminal(self):
        self.assertNotIn("terminal", web.GENERIC_ERROR)


class TesterPage(Base):
    def test_the_page_has_the_tester_screens_and_no_terminal_hints(self):
        html = web.page_html("t")
        for text in ("Welcome to Podcast Recall", "Connect your YouTube account", "Choose what to search",
                     "Building your library", "Try asking", "That isn't in your library.",
                     "Your findings", "Delete my data", "Send feedback", "Time to reconnect Google"):
            self.assertIn(text, html)
        lowered = html.lower()
        self.assertNotIn("terminal", lowered)
        self.assertNotIn("podcast-recall findings export", lowered)
        self.assertNotIn("innerhtml", lowered)

    def test_the_page_calls_only_endpoints_that_exist(self):
        import re

        html = web.page_html("t")
        app = web.create_app(port=PORT, token=TOKEN, context=web.AppContext(
            runtime=FakeRuntime(), connect=FakeConnect(), ingest=FakeIngest()))
        routes = {r.path for r in app.app.routes}
        used = set(re.findall(r'"(/api/[a-z/]+)', html))
        for path in used:
            self.assertTrue(any(r == path or r.startswith(path) for r in routes), path)
