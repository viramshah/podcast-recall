"""R1 fabricated-citation gate: every citation in an answers file must point into the library.

For each citation of each answered question in an `eval answer` answers file
(`evals/scorecards/*.answers.jsonl`) this checks, against the database:

1. in_library: the cited episode is one the user's library can answer from
   (`retrieval.library_episode_ids`; with `video_ids`, the eval's own library),
2. video_matches: the cited YouTube video is matched to that same episode,
3. quote_in_transcript: the quoted words appear in that episode's transcript (ignoring case,
   punctuation and spacing).

The gate passes only with 0 failures of any kind. Grounded accuracy is a separate, reported
number (see the accuracy report); this gate is about fabrication only.

Usage:
    python -m podcast_recall.citation_gate FILE.answers.jsonl [...] [--library CSV] [--user owner]

`--library` is the evaluation library the answers were produced against (`eval answer`'s
`--library`, default `data/golden/eval_library.csv`). Without it, the user's synced library is used,
as in the app.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from podcast_recall import ids, retrieval, transcripts
from podcast_recall.errors import ConfigError

_WORDS = re.compile(r"[^\w]+", re.UNICODE)


def normalize(text: str) -> str:
    return " ".join(_WORDS.sub(" ", text.casefold()).split())


@dataclass
class GateResult:
    name: str
    questions: int = 0
    answered: int = 0
    citations: int = 0
    failures: list[dict] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures

    def as_dict(self) -> dict:
        kinds: dict[str, int] = {}
        for f in self.failures:
            kinds[f["check"]] = kinds.get(f["check"], 0) + 1
        return {"file": self.name, "questions": self.questions, "answered": self.answered,
                "citations": self.citations, "failures": len(self.failures),
                "failures_by_check": kinds, "passed": self.passed}


def read_answers(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def library_video_ids(path: Path) -> list[str]:
    """The videos of an evaluation library CSV, read the same way `eval answer --library` does."""
    found, _bad = ids.load_ids([str(path)])
    return found


class TranscriptText:
    """Normalized transcript text per episode, loaded once."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._cache: dict[int, str | None] = {}

    def get(self, episode_id: int) -> str | None:
        if episode_id not in self._cache:
            try:
                t = transcripts.load_transcript(self.conn, episode_id)
            except (ConfigError, OSError, ValueError):  # a missing or unreadable transcript file
                t = None
            self._cache[episode_id] = (
                None if t is None else normalize(" ".join(s.text for s in t.segments)))
        return self._cache[episode_id]


def check_rows(
    conn: sqlite3.Connection,
    rows: Iterable[dict],
    *,
    name: str,
    user_id: str = "owner",
    video_ids: Sequence[str] | None = None,
) -> GateResult:
    allowed = set(retrieval.library_episode_ids(conn, user_id, video_ids))
    matched = {
        (r[0], r[1]) for r in conn.execute(
            "SELECT video_id, episode_id FROM episode_matches WHERE status = 'matched'")
    }
    text = TranscriptText(conn)
    result = GateResult(name)
    for row in rows:
        result.questions += 1
        claims = row.get("claims") or []
        if row.get("status") == "not_found" or not claims:
            continue
        result.answered += 1
        for n, claim in enumerate(claims, start=1):
            for cite in claim.get("citations") or []:
                result.citations += 1
                where = {"id": row.get("id"), "claim": n, "video_id": cite.get("video_id"),
                         "episode_id": cite.get("episode_id")}
                episode = cite.get("episode_id")
                if episode not in allowed:
                    result.failures.append({**where, "check": "in_library"})
                    continue
                if (cite.get("video_id"), episode) not in matched:
                    result.failures.append({**where, "check": "video_matches"})
                body = text.get(episode)
                quote = normalize(cite.get("quote") or "")
                if not quote or body is None or quote not in body:
                    result.failures.append({**where, "check": "quote_in_transcript"})
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--user", default="owner")
    parser.add_argument("--library", type=Path, default=None,
                        help="the evaluation library CSV the answers were produced against "
                             "(eval answer's --library); default: the user's synced library")
    parser.add_argument("--db", type=Path, default=None, help="database file (default: the app's)")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)

    from podcast_recall import paths

    db = args.db or paths.db_path()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    video_ids = library_video_ids(args.library) if args.library else None
    results = []
    try:
        for path in args.files:
            results.append(check_rows(conn, read_answers(path), name=path.name, user_id=args.user,
                                      video_ids=video_ids))
    finally:
        conn.close()
    total_fail = sum(len(r.failures) for r in results)
    if args.json:
        print(json.dumps({"results": [r.as_dict() for r in results],
                          "failures": [f for r in results for f in r.failures],
                          "passed": total_fail == 0}, indent=2))
    else:
        for r in results:
            d = r.as_dict()
            print(f"{d['file']}: {d['answered']}/{d['questions']} answered, {d['citations']} citations, "
                  f"{d['failures']} failures {d['failures_by_check'] or ''}")
        print("GATE PASSED: 0 citations outside the library" if total_fail == 0
              else f"GATE FAILED: {total_fail} bad citations")
    return 0 if total_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
