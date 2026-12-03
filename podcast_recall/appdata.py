"""R1 Settings actions that are not web code: delete my data, send feedback, example questions."""

from __future__ import annotations

import logging
import platform
import shutil
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from podcast_recall import appconfig, paths, runtime
from podcast_recall.errors import ConfigError, NotSignedIn

log = logging.getLogger(__name__)

MAX_FEEDBACK = 2000
MAILTO_LIMIT = 1800  # mail apps cut long mailto links; the full text is also saved to a file


# ---------------------------------------------------------------------------- delete my data


def delete_my_data(
    user_id: str,
    *,
    remove_models: bool = False,
    revoke: Callable[[str], object] | None = None,
    stop_work: Callable[[], None] = lambda: None,
    remove_whisper: Callable[[list[str]], None] | None = None,
) -> dict:
    """Disconnect Google (revoke at Google, delete the Keychain entry) and delete everything the
    app stored on this Mac: library, transcripts, audio, answers, findings, logs. The AI models are
    kept unless `remove_models` (they are large and contain nothing personal). Exported files in
    Documents are the tester's own and are not touched."""
    stop_work()
    warnings: list[str] = []
    if revoke is None:
        from podcast_recall import core

        revoke = core.revoke
    try:
        result = revoke(user_id)
        warnings += list(getattr(result, "warnings", []) or [])
    except NotSignedIn:
        pass  # nothing was connected
    except ConfigError as exc:
        warnings.append(str(exc))

    home = paths.data_home()
    removed: list[str] = []
    if home.exists():
        for entry in sorted(home.iterdir()):
            if entry.name == "runtime" and not remove_models:
                continue
            _remove(entry)
            removed.append(entry.name)
    if remove_models:
        (remove_whisper or _remove_whisper_models)(
            [m for m in (paths.whisper_model(), paths.whisper_fallback_model()) if m])
    return {"removed": removed, "warnings": warnings, "models_removed": remove_models}


def _remove(entry: Path) -> None:
    if entry.is_dir() and not entry.is_symlink():
        shutil.rmtree(entry, ignore_errors=True)
    else:
        entry.unlink(missing_ok=True)


def _remove_whisper_models(repos: list[str]) -> None:
    for repo in repos:
        folder = runtime._hf_folder(repo)
        if folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)


# ---------------------------------------------------------------------------- feedback


def feedback_report(message: str, state: dict) -> str:
    """The text of a feedback message: the tester's words plus facts that help diagnose a
    problem. No questions, answers, transcript text, tokens or file paths."""
    message = (message or "").strip()[:MAX_FEEDBACK]
    library = (state.get("library") or {})
    counts = library.get("counts") or {}
    last = library.get("last_run") or {}
    setup = state.get("setup") or {}
    lines = [
        message or "(no message)",
        "",
        "---",
        f"App version: {appconfig.app_version()}",
        f"macOS: {platform.mac_ver()[0] or 'unknown'} ({platform.machine()})",
        f"Memory: {state.get('ram', 'unknown')}, answer model: {state.get('model', '')}",
        f"Google connected: {'yes' if (state.get('google') or {}).get('connected') else 'no'}",
        "Library: {v} videos, {p} matched to podcast episodes, {t} transcribed, {s} searchable, "
        "{f} failed".format(v=counts.get("library_videos", 0), p=counts.get("podcast_videos", 0),
                            t=counts.get("transcribed", 0), s=counts.get("searchable", 0),
                            f=counts.get("failed", 0)),
        f"Last library build: {last.get('state', 'never')} at stage {last.get('stage', '') or '-'}"
        + (f" ({last.get('error')})" if last.get("error") else ""),
    ]
    for note in (last.get("notes") or [])[:5]:
        lines.append(f"Note: {note}")
    if setup.get("error"):
        lines.append(f"Setup problem: {setup['error']}")
    return "\n".join(lines)


def save_feedback(text: str, now: str) -> Path:
    folder = paths.data_home() / "feedback"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / f"feedback-{now.replace(':', '')}.txt"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def mailto_link(text: str, to: str | None = None) -> str | None:
    """A mailto: link to the feedback address built into the app, or None without one."""
    address = to if to is not None else str(appconfig.bundle_config().get("feedback_email") or "")
    if not address or "@" not in address or any(c in address for c in "?&\n\r "):
        return None
    body = text if len(text) <= MAILTO_LIMIT else text[:MAILTO_LIMIT] + "\n[cut short]"
    query = urllib.parse.urlencode({"subject": "Podcast Recall feedback", "body": body},
                                   quote_via=urllib.parse.quote)
    return f"mailto:{address}?{query}"


# ---------------------------------------------------------------------------- example questions


GENERIC_EXAMPLES = [
    "What advice did guests give about hiring?",
    "Which books were recommended?",
    "What was said about pricing a new product?",
]


def example_questions(conn, user_id: str, limit: int = 4) -> list[str]:
    """A few questions to try, using the names of shows that are searchable in this library."""
    shows = [r[0] for r in conn.execute(
        "SELECT f.title, COUNT(*) AS n FROM index_state i JOIN episodes e ON e.episode_id = i.episode_id "
        "JOIN feeds f ON f.feed_id = e.feed_id JOIN episode_matches m ON m.episode_id = e.episode_id "
        "JOIN library_items li ON li.video_id = m.video_id AND li.user_id = ? "
        "WHERE m.status = 'matched' GROUP BY f.feed_id ORDER BY n DESC LIMIT 2", (user_id,))]
    examples = [f"What has {show} said about building habits?" for show in shows[:1]]
    examples += GENERIC_EXAMPLES
    return examples[:limit]
