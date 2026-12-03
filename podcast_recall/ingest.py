"""R1: one background job builds the tester's library.

Before R1 this was four terminal commands (sync, resolve, transcribe, index build). The tester app
runs them as one job in a background thread of the local server:

    sync -> find podcasts -> sync podcast channels -> match episodes -> (transcribe a few -> index)*

Transcription and indexing alternate in small batches, so the first episodes become searchable
within minutes (publisher transcripts are done first, then Whisper, shortest first) and the
tester can ask questions while the rest is still being built.

Every step is idempotent, so resuming after the app was quit or crashed is "run the job again".
The job's state is kept in `ingest_runs`; a run left in `running` is resumed at the next start.

A Google sign-in problem does not stop the job: matching, transcription and indexing need no
Google access, so they continue with the library already stored, and the UI asks the tester to
reconnect.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from podcast_recall import store
from podcast_recall.errors import (
    ConfigError,
    NotSignedIn,
    PodcastRecallError,
    QuotaExceeded,
    SyncAlreadyRunning,
)

log = logging.getLogger(__name__)

STAGES = ("sync", "detect", "resolve", "transcribe", "index")
STAGE_LABELS = {
    "sync": "Reading your YouTube library",
    "detect": "Finding which channels are podcasts",
    "resolve": "Matching videos to podcast episodes",
    "transcribe": "Getting transcripts",
    "index": "Making episodes searchable",
    "": "",
}
BATCH = 4  # episodes transcribed between two index builds
CHANNEL_DAYS = 90


class Stopped(BaseException):
    """The job was asked to stop (the app is quitting, or the data is being deleted).

    A BaseException, so the transcription queue's `except Exception` does not count it as a failed
    attempt; a job interrupted this way is put back in the queue by `jobs.recover` next time."""


@dataclass
class Steps:
    """The work of each stage, so tests can replace it. The defaults call `core` with the real
    YouTube, Podcast Index, Whisper and Ollama services."""

    sync: Callable[[str], object] | None = None
    detect: Callable[[str, Callable[[dict], None]], object] | None = None
    resolve: Callable[[str], object] | None = None
    transcribe: Callable[[str, int, Callable[[dict], None]], object] | None = None
    index: Callable[[str], object] | None = None

    def __post_init__(self) -> None:
        self.sync = self.sync or _real_sync
        self.detect = self.detect or _real_detect
        self.resolve = self.resolve or _real_resolve
        self.transcribe = self.transcribe or _real_transcribe
        self.index = self.index or _real_index


# ---------------------------------------------------------------------------- real steps


def _real_sync(user_id: str):
    from podcast_recall import core

    return core.sync_library(user_id, channel_days=CHANNEL_DAYS)


def _real_detect(user_id: str, on_progress):
    from podcast_recall import core, podcastindex, sources

    conn = core.open_db()
    try:
        pi = podcastindex.PodcastIndexClient(podcastindex.load_credentials())
        try:
            yt = core._client_for(user_id, None)
        except (NotSignedIn, ConfigError):
            yt = None  # library videos can still be compared; subscriptions wait
        return sources.detect_podcast_channels(conn, pi, yt, user_id, on_progress=on_progress)
    finally:
        conn.close()


def _real_resolve(user_id: str):
    from podcast_recall import core

    ids = core.resolvable_library_videos(user_id)
    return core.resolve_videos(ids) if ids else None


def _real_transcribe(user_id: str, limit: int, on_progress):
    from podcast_recall import core

    ids = core.resolvable_library_videos(user_id)
    return core.run_transcribe(ids, limit=limit, on_progress=on_progress)


def _real_index(user_id: str):
    from podcast_recall import core

    return core.build_index(core.resolvable_library_videos(user_id))


# ---------------------------------------------------------------------------- stored runs


def last_run(conn, user_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM ingest_runs WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["notes"] = json.loads(data.pop("notes_json") or "[]")
    return data


def _start_run(conn, user_id: str, reason: str, now: str) -> int:
    with conn:
        # Anything still marked running belongs to a process that is gone.
        conn.execute(
            "UPDATE ingest_runs SET state = 'stopped', finished_at = ? "
            "WHERE user_id = ? AND state = 'running'", (now, user_id))
        cur = conn.execute(
            "INSERT INTO ingest_runs (user_id, reason, state, stage, started_at, updated_at) "
            "VALUES (?, ?, 'running', '', ?, ?)", (user_id, reason, now, now))
    return cur.lastrowid


def _update_run(conn, run_id: int, now: str, **fields) -> None:
    if "notes" in fields:
        fields["notes_json"] = json.dumps(fields.pop("notes"))
    fields["updated_at"] = now
    names = ", ".join(f"{k} = ?" for k in fields)
    with conn:
        conn.execute(f"UPDATE ingest_runs SET {names} WHERE id = ?", (*fields.values(), run_id))


def library_progress(conn, user_id: str) -> dict:
    """Counts for the progress view, all from this user's library."""
    videos = conn.execute(
        "SELECT COUNT(DISTINCT li.video_id) FROM library_items li JOIN videos v "
        "ON v.video_id = li.video_id WHERE li.user_id = ? AND v.status = 'ok'", (user_id,)
    ).fetchone()[0]
    episodes = [r[0] for r in conn.execute(
        "SELECT DISTINCT m.episode_id FROM episode_matches m "
        "JOIN library_items li ON li.video_id = m.video_id "
        "WHERE li.user_id = ? AND m.status = 'matched' AND m.episode_id IS NOT NULL", (user_id,))]
    matched_videos = conn.execute(
        "SELECT COUNT(DISTINCT li.video_id) FROM library_items li JOIN episode_matches m "
        "ON m.video_id = li.video_id WHERE li.user_id = ? AND m.status = 'matched'", (user_id,)
    ).fetchone()[0]
    marks = ",".join("?" * len(episodes)) or "NULL"
    transcribed = conn.execute(
        f"SELECT COUNT(*) FROM transcripts WHERE status = 'ok' AND episode_id IN ({marks})", episodes
    ).fetchone()[0]
    searchable = conn.execute(
        f"SELECT COUNT(*) FROM index_state WHERE episode_id IN ({marks})", episodes
    ).fetchone()[0]
    failed = conn.execute(
        f"SELECT COUNT(*) FROM jobs WHERE state = 'failed' AND episode_id IN ({marks})", episodes
    ).fetchone()[0]
    return {
        "library_videos": videos,
        "podcast_videos": matched_videos,
        "episodes": len(episodes),
        "transcribed": transcribed,
        "searchable": searchable,
        "failed": failed,
        "not_podcast_videos": max(0, videos - matched_videos),
    }


# ---------------------------------------------------------------------------- the job


@dataclass
class _Live:
    running: bool = False
    stage: str = ""
    detail: str = ""
    position: int = 0
    total: int = 0
    notes: list[str] = field(default_factory=list)
    needs_reconnect: bool = False


class IngestJob:
    """One library build at a time, in a background thread. Thread-safe status for the UI."""

    def __init__(
        self,
        user_id: str,
        *,
        open_db: Callable[[], object],
        steps: Steps | None = None,
        now: Callable[[], str] = store.utc_now,
        batch: int = BATCH,
        runtime_ready: Callable[[], bool] | None = None,
        poll_s: float = 2.0,
    ) -> None:
        """`runtime_ready` (the app): transcription and indexing wait until it returns True,
        because they need the AI models that may still be downloading."""
        self.user_id = user_id
        self._open_db = open_db
        self.steps = steps or Steps()
        self._now = now
        self._batch = batch
        self._lock = threading.Lock()
        self._live = _Live()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._runtime_ready = runtime_ready
        self._poll_s = poll_s

    # -- control ----------------------------------------------------------------------------

    def start(self, reason: str = "manual", *, wait: bool = False) -> bool:
        """Start a run unless one is already going. Returns True if a run was started."""
        with self._lock:
            if self._live.running:
                return False
            self._live = _Live(running=True)
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, args=(reason,), daemon=True,
                                            name="podcast-recall-ingest")
            self._thread.start()
        if wait:
            self._thread.join()
        return True

    def resume_if_unfinished(self) -> bool:
        """At app start: continue a run that was interrupted, or build a library never built."""
        conn = self._open_db()
        try:
            if store.get_user(conn, self.user_id) is None:
                return False
            run = last_run(conn, self.user_id)
        finally:
            conn.close()
        if run is None:
            return self.start("first build")
        if run["state"] == "running":
            return self.start("resumed after restart")
        return False

    def stop(self, timeout: float = 30.0) -> None:
        """Ask the job to stop at the next safe point and wait for it."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._live.running

    def status(self) -> dict:
        conn = self._open_db()
        try:
            counts = library_progress(conn, self.user_id) if store.get_user(conn, self.user_id) else {}
            run = last_run(conn, self.user_id) if counts else None
        finally:
            conn.close()
        with self._lock:
            live = self._live
            stage = live.stage if live.running else (run or {}).get("stage", "")
            return {
                "running": live.running,
                "stage": stage,
                "stage_label": STAGE_LABELS.get(stage, stage),
                "stage_number": STAGES.index(stage) + 1 if stage in STAGES else 0,
                "stage_count": len(STAGES),
                "detail": live.detail if live.running else "",
                "position": live.position,
                "total": live.total,
                "counts": counts,
                "ready_to_ask": bool(counts.get("searchable")),
                "needs_reconnect": live.needs_reconnect,
                "last_run": run,
            }

    # -- the run ----------------------------------------------------------------------------

    def _set(self, **fields) -> None:
        with self._lock:
            for k, v in fields.items():
                setattr(self._live, k, v)

    def _note(self, text: str) -> None:
        with self._lock:
            if text not in self._live.notes:
                self._live.notes.append(text)

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise Stopped()

    def _stage(self, conn, run_id: int, name: str) -> None:
        self._check_stop()
        self._set(stage=name, detail="", position=0, total=0)
        _update_run(conn, run_id, self._now(), stage=name)

    def _run(self, reason: str) -> None:
        conn = self._open_db()
        run_id = _start_run(conn, self.user_id, reason, self._now())
        state, error = "done", None
        try:
            self._pipeline(conn, run_id)
            if self._live.notes:
                state = "partial"
        except Stopped:
            state = "stopped"
        except SyncAlreadyRunning as exc:
            state, error = "failed", str(exc)
        except PodcastRecallError as exc:
            state, error = "failed", str(exc)
        except Exception as exc:  # noqa: BLE001 - never let the thread die silently
            log.error("library build failed: %s", type(exc).__name__)
            state, error = "failed", f"Unexpected problem ({type(exc).__name__})."
        finally:
            # A stopped run stays 'running' in the database, so the next app start resumes it.
            final = "running" if state == "stopped" else state
            try:
                _update_run(conn, run_id, self._now(), state=final, notes=self._live.notes,
                            error=error, finished_at=None if final == "running" else self._now())
            except Exception as exc:  # noqa: BLE001 - the data folder may have been deleted
                log.info("could not record the end of the library build: %s", type(exc).__name__)
            conn.close()
            self._set(running=False)

    def _pipeline(self, conn, run_id: int) -> None:
        user = self.user_id

        # 1. YouTube library.
        self._stage(conn, run_id, "sync")
        synced = self._google_step(lambda: self.steps.sync(user))

        # 2. Which channels are podcasts; then their uploads, if any were found.
        self._stage(conn, run_id, "detect")

        def detect_progress(event: dict) -> None:
            self._set(detail=event.get("title", ""), position=event.get("position", 0),
                      total=event.get("total", 0))
            self._check_stop()

        found = self._soft(lambda: self.steps.detect(user, detect_progress), "finding podcasts")
        if synced and found is not None and getattr(found, "podcasts", None):
            self._set(detail="Adding episodes from podcast channels")
            self._google_step(lambda: self.steps.sync(user))

        # 3. Match videos to feed episodes.
        self._stage(conn, run_id, "resolve")
        self._soft(lambda: self.steps.resolve(user), "matching episodes")

        # 4 and 5. Transcribe a few, make them searchable, repeat.
        self._stage(conn, run_id, "index")
        self._wait_for_runtime()
        self._soft(lambda: self.steps.index(user), "search index")
        while True:
            self._stage(conn, run_id, "transcribe")

            def transcribe_progress(event: dict) -> None:
                if event.get("stage") == "start":
                    self._set(detail=event.get("title", ""))
                self._check_stop()

            result = self.steps.transcribe(user, self._batch, transcribe_progress)
            done = len(getattr(result, "outcomes", []) or []) + len(getattr(result, "failures", []) or [])
            if getattr(result, "failures", None):
                self._note(f"{len(result.failures)} episode(s) could not be transcribed yet.")
            self._stage(conn, run_id, "index")
            self.steps.index(user)
            if done == 0:
                if getattr(result, "waiting", 0):
                    self._note(f"{result.waiting} episode(s) will be retried later.")
                break

    def _wait_for_runtime(self) -> None:
        if self._runtime_ready is None:
            return
        while not self._runtime_ready():
            self._set(detail="Waiting for the AI models to finish downloading")
            self._stop.wait(self._poll_s)
            self._check_stop()
        self._set(detail="")

    def _google_step(self, fn) -> bool:
        """A step that needs Google. Sign-in and quota problems are noted, not fatal."""
        try:
            fn()
            return True
        except NotSignedIn:
            self._set(needs_reconnect=True)
            self._note("Your Google connection needs to be renewed. Click Reconnect.")
        except QuotaExceeded:
            self._note("YouTube's daily limit was reached; the rest is added tomorrow.")
        except SyncAlreadyRunning:
            raise
        except PodcastRecallError as exc:
            self._note(f"YouTube: {exc}")
        return False

    def _soft(self, fn, what: str):
        try:
            return fn()
        except Stopped:
            raise
        except SyncAlreadyRunning:
            raise
        except PodcastRecallError as exc:
            self._note(f"Problem while {what}: {exc}")
            return None
