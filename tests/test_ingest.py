"""R1: the one background library build."""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace

from podcast_recall import ingest, store
from podcast_recall.errors import ConfigError, NotSignedIn

T0 = "2026-12-02T12:00:00Z"


def batch(n: int, failures: int = 0, waiting: int = 0):
    return SimpleNamespace(outcomes=[object()] * n, failures=[(1, "t", "e")] * failures, waiting=waiting)


class IngestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "test.db")
        conn = store.connect(self.db)
        store.upsert_user(conn, "owner", "UCme", "Me", T0)
        conn.close()
        self.calls: list[str] = []
        self.batches = [batch(4), batch(1)]

    def open_db(self):
        return store.connect(self.db)

    def steps(self, **override):
        def sync(user):
            self.calls.append("sync")

        def detect(user, progress):
            self.calls.append("detect")
            progress({"position": 1, "total": 1, "title": "Alpha"})
            return SimpleNamespace(podcasts=[("UCa", "Alpha", 7)])

        def resolve(user):
            self.calls.append("resolve")

        def transcribe(user, limit, progress):
            self.calls.append(f"transcribe:{limit}")
            progress({"stage": "start", "title": "Episode"})
            return self.batches.pop(0) if self.batches else batch(0)

        def index(user):
            self.calls.append("index")

        base = {"sync": sync, "detect": detect, "resolve": resolve, "transcribe": transcribe, "index": index}
        base.update(override)
        return ingest.Steps(**base)

    def job(self, **override):
        return ingest.IngestJob("owner", open_db=self.open_db, steps=self.steps(**override),
                                now=lambda: T0, batch=4)

    def last(self):
        conn = self.open_db()
        try:
            return ingest.last_run(conn, "owner")
        finally:
            conn.close()

    def test_runs_every_stage_and_alternates_transcribe_and_index(self):
        job = self.job()
        self.assertTrue(job.start("first build", wait=True))
        self.assertEqual(self.calls, [
            "sync", "detect", "sync", "resolve", "index",
            "transcribe:4", "index", "transcribe:4", "index", "transcribe:4", "index",
        ])
        self.assertEqual(self.last()["state"], "done")
        status = job.status()
        self.assertFalse(status["running"])
        self.assertEqual(status["counts"]["library_videos"], 0)
        self.assertFalse(status["ready_to_ask"])

    def test_no_second_sync_when_no_podcast_channel_was_found(self):
        job = self.job(detect=lambda user, progress: SimpleNamespace(podcasts=[]))
        job.start(wait=True)
        self.assertEqual(self.calls.count("sync"), 1)

    def test_expired_sign_in_does_not_stop_the_local_work(self):
        def sync(user):
            raise NotSignedIn("expired")

        job = self.job(sync=sync)
        job.start(wait=True)
        self.assertIn("resolve", self.calls)
        self.assertIn("transcribe:4", self.calls)
        self.assertTrue(job.status()["needs_reconnect"])
        run = self.last()
        self.assertEqual(run["state"], "partial")
        self.assertTrue(any("Reconnect" in n for n in run["notes"]))

    def test_setup_problem_fails_the_run_with_its_message(self):
        def transcribe(user, limit, progress):
            raise ConfigError("Not enough free disk space")

        self.job(transcribe=transcribe).start(wait=True)
        run = self.last()
        self.assertEqual(run["state"], "failed")
        self.assertIn("disk space", run["error"])

    def test_unexpected_error_is_reported_without_its_text(self):
        def resolve(user):
            raise RuntimeError("secret detail")

        self.job(resolve=resolve).start(wait=True)
        run = self.last()
        self.assertEqual(run["state"], "failed")
        self.assertNotIn("secret", run["error"])

    def test_stopped_run_is_resumed_at_next_start(self):
        holder = {}

        def detect(user, progress):
            holder["job"]._stop.set()
            progress({"position": 1, "total": 3, "title": "Alpha"})

        job = self.job(detect=detect)
        holder["job"] = job
        job.start(wait=True)
        self.assertEqual(self.last()["state"], "running")  # left resumable
        self.calls.clear()
        again = self.job()
        self.assertTrue(again.resume_if_unfinished())
        again._thread.join()
        self.assertEqual(self.last()["state"], "done")
        self.assertEqual(self.last()["reason"], "resumed after restart")

    def test_first_start_builds_and_a_finished_library_is_not_rebuilt(self):
        job = self.job()
        self.assertTrue(job.resume_if_unfinished())
        job._thread.join()
        self.assertEqual(self.last()["reason"], "first build")
        self.assertFalse(self.job().resume_if_unfinished())

    def test_waiting_jobs_are_noted(self):
        self.batches = [batch(0, waiting=2)]
        self.job().start(wait=True)
        run = self.last()
        self.assertEqual(run["state"], "partial")
        self.assertTrue(any("retried later" in n for n in run["notes"]))

    def test_only_one_run_at_a_time(self):
        import threading

        gate = threading.Event()

        def sync(user):
            gate.wait(5)

        job = self.job(sync=sync)
        self.assertTrue(job.start())
        self.assertFalse(job.start())
        gate.set()
        job._thread.join(5)
        self.assertFalse(job.running)

    def test_transcription_waits_for_the_models(self):
        answers = iter([False, False, True])
        job = ingest.IngestJob("owner", open_db=self.open_db, steps=self.steps(), now=lambda: T0,
                               runtime_ready=lambda: next(answers), poll_s=0.01)
        job.start(wait=True)
        self.assertEqual(self.last()["state"], "done")
        self.assertIn("transcribe:4", self.calls)

    def test_no_user_means_no_build(self):
        conn = self.open_db()
        store.delete_user(conn, "owner")
        conn.close()
        self.assertFalse(self.job().resume_if_unfinished())
        self.assertEqual(self.job().status()["counts"], {})


if __name__ == "__main__":
    unittest.main()
