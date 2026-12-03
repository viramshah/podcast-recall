"""R1: the fabricated-citation gate over answers files."""

from __future__ import annotations

import json

from podcast_recall import citation_gate
from tests.base import Base
from tests.test_index import KUBE, World, filler


def cite(episode_id, quote, video=None):
    return {"video_id": video or f"vid{episode_id:08d}", "episode_id": episode_id, "quote": quote}


class GateTest(Base):
    def setUp(self):
        super().setUp()
        self.world = World(self.conn)
        self.world.add_episode(601, 1, "Kube", "2026-10-01T10:00:00", KUBE + filler(5))
        self.world.add_episode(602, 2, "Not mine", "2026-10-02T10:00:00", ["Zeppelins are back."], users=())

    def check(self, rows, **kw):
        return citation_gate.check_rows(self.conn, rows, name="t", **kw)

    def test_good_citations_pass(self):
        rows = [{"id": "q1", "status": "answered", "claims": [{"citations": [
            cite(601, "a GOOD pipeline has staging,  review and a rollback plan")]}]},
            {"id": "q2", "status": "not_found", "claims": []}]
        result = self.check(rows)
        self.assertTrue(result.passed)
        self.assertEqual((result.questions, result.answered, result.citations), (2, 1, 1))

    def test_an_episode_outside_the_library_fails(self):
        result = self.check([{"id": "q", "status": "answered", "claims": [{"citations": [
            cite(602, "Zeppelins are back.")]}]}])
        self.assertFalse(result.passed)
        self.assertEqual([f["check"] for f in result.failures], ["in_library"])

    def test_the_eval_scope_can_be_a_video_list(self):
        rows = [{"id": "q", "status": "answered", "claims": [{"citations": [cite(602, "Zeppelins are back.")]}]}]
        self.assertTrue(self.check(rows, video_ids=["vid00000602"]).passed)
        self.assertFalse(self.check(rows, video_ids=["vid00000601"]).passed)

    def test_an_invented_quote_fails(self):
        result = self.check([{"id": "q", "status": "answered", "claims": [{"citations": [
            cite(601, "Kubernetes is always the wrong choice.")]}]}])
        self.assertEqual([f["check"] for f in result.failures], ["quote_in_transcript"])

    def test_a_wrong_video_for_the_episode_fails(self):
        result = self.check([{"id": "q", "status": "answered", "claims": [{"citations": [
            cite(601, "A good pipeline has staging, review and a rollback plan.", video="vid00000602")]}]}])
        self.assertEqual([f["check"] for f in result.failures], ["video_matches"])

    def test_reads_answers_files(self):
        path = self.home_file("a.answers.jsonl")
        path.write_text(json.dumps({"id": "q", "status": "not_found"}) + "\n\n")
        self.assertEqual(citation_gate.read_answers(path), [{"id": "q", "status": "not_found"}])

    def home_file(self, name):
        from pathlib import Path

        folder = Path(self.home)
        folder.mkdir(parents=True, exist_ok=True)
        return folder / name
