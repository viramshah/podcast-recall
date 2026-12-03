"""R1 Settings: delete my data, send feedback, example questions."""

from __future__ import annotations

import os
import urllib.parse
from types import SimpleNamespace
from typing import ClassVar

from podcast_recall import appdata, paths
from podcast_recall.errors import NotSignedIn
from tests.base import Base


class DeleteTest(Base):
    def fill_home(self):
        home = paths.ensure_data_home()
        (home / "podcast_recall.db").write_text("db")
        (home / "audio").mkdir()
        (home / "audio" / "1.mp3").write_text("a")
        (home / "runtime" / "ollama-models").mkdir(parents=True)
        return home

    def test_deletes_everything_but_the_models_and_revokes(self):
        home = self.fill_home()
        revoked, stopped, whisper = [], [], []
        result = appdata.delete_my_data(
            "owner", revoke=lambda u: revoked.append(u) or SimpleNamespace(warnings=["w"]),
            stop_work=lambda: stopped.append(True), remove_whisper=whisper.append)
        self.assertEqual(revoked, ["owner"])
        self.assertEqual(stopped, [True])
        self.assertEqual(sorted(p.name for p in home.iterdir()), ["runtime"])
        self.assertEqual(result["warnings"], ["w"])
        self.assertEqual(whisper, [])

    def test_can_also_remove_the_models(self):
        home = self.fill_home()
        whisper = []
        appdata.delete_my_data("owner", remove_models=True, revoke=lambda u: None,
                               remove_whisper=whisper.append)
        self.assertEqual(list(home.iterdir()), [])
        self.assertEqual(len(whisper), 1)

    def test_works_when_never_connected(self):
        self.fill_home()

        def revoke(user):
            raise NotSignedIn("nothing")

        result = appdata.delete_my_data("owner", revoke=revoke, remove_whisper=lambda r: None)
        self.assertIn("podcast_recall.db", result["removed"])


class FeedbackTest(Base):
    STATE: ClassVar[dict] = {
        "ram": "16 GB", "model": "qwen2.5:14b-instruct", "google": {"connected": True},
        "library": {"counts": {"library_videos": 40, "searchable": 12},
                    "last_run": {"state": "partial", "stage": "transcribe", "notes": ["n1"]}},
        "setup": {"error": ""},
    }

    def test_report_has_the_message_and_facts_only(self):
        text = appdata.feedback_report("The answer was wrong", self.STATE)
        self.assertTrue(text.startswith("The answer was wrong"))
        self.assertIn("40 videos", text)
        self.assertIn("Note: n1", text)
        self.assertNotIn(os.path.expanduser("~"), text)

    def test_mailto_only_with_a_plain_address(self):
        link = appdata.mailto_link("hello & bye", to="pm@example.com")
        self.assertTrue(link.startswith("mailto:pm@example.com?"))
        self.assertEqual(urllib.parse.parse_qs(link.split("?", 1)[1])["body"], ["hello & bye"])
        self.assertIsNone(appdata.mailto_link("x", to=""))
        self.assertIsNone(appdata.mailto_link("x", to="a@b.com?cc=evil@x.com"))
        self.assertLess(len(appdata.mailto_link("x" * 5000, to="pm@example.com")), 6000)

    def test_saved_privately(self):
        path = appdata.save_feedback("text", "2026-12-02T12:00:00Z")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")


class ExamplesTest(Base):
    def test_generic_examples_for_an_empty_library(self):
        self.assertEqual(appdata.example_questions(self.conn, "owner"), appdata.GENERIC_EXAMPLES)
