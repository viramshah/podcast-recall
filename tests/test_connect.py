"""R1: Continue with Google from the web page, and the friendly sign-in errors."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from podcast_recall import auth, connect, core
from podcast_recall import store as store_mod
from podcast_recall.auth import FlowResult, InMemoryTokenStore
from podcast_recall.errors import ApiError, ConfigError, DifferentAccount
from podcast_recall.models import MyChannel
from podcast_recall.youtube_client import EXPIRED_MESSAGE, SCOPE
from tests.base import Base


class AccessDeniedError(Exception):
    """Same name as oauthlib's error for a redirect with error=access_denied."""


class FlowErrorTest(unittest.TestCase):
    def test_access_denied_explains_the_tester_list(self):
        message = auth.describe_flow_error(AccessDeniedError("(access_denied) "))
        self.assertIn("tester list", message)

    def test_timeout_explains_the_tester_list_too(self):
        message = auth.describe_flow_error(AttributeError("'NoneType' object has no attribute 'replace'"))
        self.assertIn("not finished", message)
        self.assertIn("tester list", message)

    def test_error_text_is_never_shown(self):
        message = auth.describe_flow_error(ValueError("code=4/0Abc secret"))
        self.assertNotIn("4/0Abc", message)

    def test_expired_token_message_mentions_the_7_days(self):
        self.assertIn("7 days", EXPIRED_MESSAGE)
        self.assertIn("Reconnect", EXPIRED_MESSAGE)


class AppMessagesTest(unittest.TestCase):
    def test_not_signed_in_points_to_the_button_in_the_app(self):
        with mock.patch.dict(os.environ, {"PODCAST_RECALL_APP": "1"}):
            self.assertIn("Continue with Google", str(core._no_sign_in("owner")))
        with mock.patch.dict(os.environ, {"PODCAST_RECALL_APP": ""}):
            self.assertIn("podcast-recall auth", str(core._no_sign_in("owner")))

    def test_friendly_messages(self):
        self.assertIn("Delete my data", connect.friendly(DifferentAccount("x")))
        self.assertIn("no YouTube channel", connect.friendly(
            ApiError("No YouTube channel was found for this Google account.")))
        self.assertEqual(connect.friendly(ConfigError("plain")), "plain")


class FakeClient:
    def __init__(self, me):
        self._me = me

    def my_channel(self):
        return self._me


class ConnectFlowTest(Base):
    def sign_in_with(self, channel_id="UCme", scopes=frozenset({SCOPE}), store=None):
        tokens = store or InMemoryTokenStore()

        db_file = os.path.join(self.home, "connect.db")
        os.makedirs(self.home, exist_ok=True)
        setup = store_mod.connect(db_file)
        store_mod.upsert_user(setup, "owner", "UCme", "Me", "2026-12-02T00:00:00Z")
        setup.close()

        def run():  # runs in the flow's thread, so it opens its own connection
            conn = store_mod.connect(db_file)
            try:
                return core.sign_in(
                    "owner", conn=conn, token_store=tokens,
                    run_flow=lambda: FlowResult('{"refresh_token": "r"}', set(scopes), True),
                    client_factory=lambda creds: FakeClient(MyChannel(channel_id, "Me", "LL")),
                )
            finally:
                conn.close()
        return run, tokens

    def test_connect_saves_the_token_and_reports_the_channel(self):
        run, tokens = self.sign_in_with()
        started = []
        flow = connect.ConnectFlow(sign_in=run, on_connected=lambda: started.append(True))
        self.assertEqual(flow.start()["state"], "waiting")
        flow.wait(5)
        self.assertEqual(flow.state(), {"state": "connected", "message": "", "channel": "Me"})
        self.assertIsNotNone(tokens.get("owner"))
        self.assertEqual(started, [True])

    def test_extra_scope_is_refused_and_nothing_saved(self):
        run, tokens = self.sign_in_with(scopes={SCOPE, "https://www.googleapis.com/auth/youtube"})
        flow = connect.ConnectFlow(sign_in=run)
        flow.start()
        flow.wait(5)
        self.assertEqual(flow.state()["state"], "error")
        self.assertIn("refused", flow.state()["message"])
        self.assertIsNone(tokens.get("owner"))

    def test_different_account_gets_the_app_message(self):
        run, _tokens = self.sign_in_with(channel_id="UCother")
        flow = connect.ConnectFlow(sign_in=run)
        flow.start()
        flow.wait(5)
        self.assertEqual(flow.state()["message"], connect.DIFFERENT_ACCOUNT_MESSAGE)

    def test_unexpected_error_is_friendly(self):
        def boom():
            raise AccessDeniedError("access_denied")

        flow = connect.ConnectFlow(sign_in=boom)
        flow.start()
        flow.wait(5)
        self.assertIn("tester list", flow.state()["message"])

    def test_second_start_while_waiting_does_not_open_another_flow(self):
        import threading

        gate = threading.Event()
        calls = []

        def slow():
            calls.append(1)
            gate.wait(5)
            return SimpleNamespace(channel_title="Me")

        flow = connect.ConnectFlow(sign_in=slow)
        flow.start()
        flow.start()
        gate.set()
        flow.wait(5)
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
