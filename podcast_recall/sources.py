"""R1 sources: find which YouTube channels are podcasts, and the sources picker.

Decision (Viram, 2026-12-02): a channel counts as a podcast when it resolves to a podcast feed.
This replaces marking channels by hand (D9). For each channel the tester subscribes to, or that a
library video comes from, and that has no feed choice yet:

1. search Podcast Index by the channel's name and keep feeds whose title contains most of the
   channel name's words (at most 3),
2. compare the channel's own recent videos (library videos first, then uploads from the last
   90 days) with each feed's episodes using the U2 matcher,
3. the feed with the most matching episodes wins if at least 2 videos match (1 if the channel
   has only one video to compare). Otherwise the channel is recorded as "no feed".

The choice is stored in `channel_feeds` with `decided_by = 'auto'`, so the existing resolver uses
it. A choice made by hand (`decided_by = 'pm'`) is never changed here. An automatic "no feed" is
checked again after `RECHECK_DAYS`. A Podcast Index failure leaves the channel unchecked, so it is
tried again next time.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from podcast_recall import matcher, resolve, resolve_store, store
from podcast_recall.errors import ApiError, QuotaExceeded
from podcast_recall.models import FeedInfo
from podcast_recall.youtube_client import BATCH_SIZE, YouTubeClient

log = logging.getLogger(__name__)

NAME_MIN = 0.6  # share of the channel name's words that must be in the feed title
MAX_CANDIDATES = 3
MAX_SAMPLES = 10
MIN_HITS = 2
RECHECK_DAYS = 30
WINDOW_DAYS = 90


@dataclass
class DetectResult:
    checked: int = 0
    podcasts: list[tuple[str, str, int]] = field(default_factory=list)  # (channel, title, feed)
    not_podcasts: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: int = 0  # left for next time (Podcast Index or YouTube failed, or quota)


def name_score(channel_title: str, feed_title: str) -> float:
    """Share of the channel name's words that appear in the feed title (1.0 for equal names)."""
    if matcher.normalize(channel_title).strip() == matcher.normalize(feed_title).strip():
        return 1.0
    words = matcher.title_words(channel_title)
    if not words:
        return 0.0
    return len(words & matcher.title_words(feed_title)) / len(words)


def candidate_feeds(channel_title: str, found: list[FeedInfo]) -> list[FeedInfo]:
    scored = [(name_score(channel_title, f.title), f) for f in found]
    scored = [(s, f) for s, f in scored if s >= NAME_MIN]
    scored.sort(key=lambda sf: (-sf[0], -(sf[1].episode_count or 0), sf[1].feed_id))
    return [f for _s, f in scored[:MAX_CANDIDATES]]


def _is_hit(decision: matcher.Decision) -> bool:
    if decision.status == "matched":
        return True
    best = decision.best
    return (
        decision.status == "needs_review" and best is not None
        and (best.title_score or 0) >= 0.5 and (best.date_score or 0) >= 0.9
    )


def count_hits(samples: list[matcher.VideoFacts], episodes: list[matcher.PreparedEpisode]) -> int:
    return sum(1 for v in samples if _is_hit(matcher.decide(v, episodes)))


def channels_to_check(
    conn: sqlite3.Connection, user_id: str, now: str, recheck_days: int = RECHECK_DAYS
) -> list[str]:
    """Subscribed channels and channels of library videos with no usable feed choice."""
    recheck_before = store.cutoff(now, recheck_days)
    rows = conn.execute(
        "SELECT channel_id FROM user_channels WHERE user_id = ? AND subscribed = 1 "
        "UNION SELECT DISTINCT v.channel_id FROM library_items li "
        "JOIN videos v ON v.video_id = li.video_id "
        "WHERE li.user_id = ? AND v.status = 'ok' AND v.channel_id IS NOT NULL",
        (user_id, user_id),
    ).fetchall()
    todo = []
    for (channel_id,) in rows:
        choice = resolve_store.get_channel_feed(conn, channel_id)
        if choice is None or (choice["decided_by"] == "auto" and choice["feed_id"] is None
                              and choice["decided_at"] < recheck_before):
            todo.append(channel_id)
    return sorted(todo)


def _library_samples(conn: sqlite3.Connection, user_id: str, channel_id: str) -> list[matcher.VideoFacts]:
    rows = conn.execute(
        "SELECT DISTINCT v.video_id, v.title, v.published_at, v.duration_s FROM library_items li "
        "JOIN videos v ON v.video_id = li.video_id WHERE li.user_id = ? AND v.channel_id = ? "
        "AND v.status = 'ok' ORDER BY v.published_at DESC LIMIT ?",
        (user_id, channel_id, MAX_SAMPLES),
    ).fetchall()
    return [matcher.VideoFacts(r["title"], resolve.to_epoch(r["published_at"]), r["duration_s"])
            for r in rows]


def _is_subscribed(conn: sqlite3.Connection, user_id: str, channel_id: str) -> bool:
    row = store.get_user_channel(conn, user_id, channel_id)
    return bool(row and row["subscribed"])


def detect_podcast_channels(
    conn: sqlite3.Connection,
    pi_client,
    yt_client: YouTubeClient | None,
    user_id: str,
    now: Callable[[], str] = store.utc_now,
    *,
    window_days: int = WINDOW_DAYS,
    recheck_days: int = RECHECK_DAYS,
    on_progress: Callable[[dict], None] | None = None,
) -> DetectResult:
    result = DetectResult()
    todo = channels_to_check(conn, user_id, now(), recheck_days)
    since = store.cutoff(now(), window_days)
    youtube_ok = yt_client is not None

    # Uploads playlist IDs for subscribed channels, in batches of 50 (one quota unit each).
    if youtube_ok:
        missing = [
            c for c in todo
            if _is_subscribed(conn, user_id, c) and not _uploads_id(conn, c)
        ]
        for start in range(0, len(missing), BATCH_SIZE):
            try:
                infos = yt_client.get_channels(missing[start:start + BATCH_SIZE])
            except (ApiError, QuotaExceeded) as exc:
                result.errors.append(f"channel details: {exc}")
                youtube_ok = False
                break
            store.save_channel_infos(conn, infos, now())

    for position, channel_id in enumerate(todo, 1):
        title = resolve_store.channel_title(conn, channel_id) or ""
        if on_progress:
            on_progress({"stage": "detect", "position": position, "total": len(todo),
                         "title": title})
        try:
            found = pi_client.search_feeds(title, max_results=10) if title.strip() else []
        except ApiError as exc:
            result.errors.append(f"Podcast Index search for {title!r}: {exc}")
            result.skipped += 1
            continue
        candidates = candidate_feeds(title, found)
        if not candidates:
            _record(conn, channel_id, None, now())
            result.checked += 1
            result.not_podcasts += 1
            continue

        samples = _library_samples(conn, user_id, channel_id)
        if len(samples) < MIN_HITS + 1 and youtube_ok and _is_subscribed(conn, user_id, channel_id):
            uploads = _uploads_id(conn, channel_id)
            if uploads:
                try:
                    recent = yt_client.list_recent_uploads(uploads, since, max_items=MAX_SAMPLES)
                except QuotaExceeded as exc:
                    result.errors.append(f"recent uploads: {exc}")
                    youtube_ok = False
                    recent = []
                except ApiError as exc:
                    result.errors.append(f"recent uploads of {title!r}: {exc}")
                    recent = []
                samples += [
                    matcher.VideoFacts(u.title, resolve.to_epoch(u.published_at), None)
                    for u in recent if u.title
                ]
        if not samples:
            # Nothing to compare: nothing from this channel would be synced either.
            _record(conn, channel_id, None, now())
            result.checked += 1
            result.not_podcasts += 1
            continue

        best: tuple[int, FeedInfo] | None = None
        failed = False
        for feed in candidates:
            try:
                resolve_store.upsert_feed(conn, feed)
                resolve.refresh_feed(conn, pi_client, feed.feed_id, now())
            except ApiError as exc:
                result.errors.append(f"Podcast Index episodes for {feed.title!r}: {exc}")
                failed = True
                continue
            hits = count_hits(samples, resolve_store.load_episodes(conn, feed.feed_id))
            if best is None or hits > best[0]:
                best = (hits, feed)
        needed = min(MIN_HITS, len(samples))
        if best is not None and best[0] >= needed:
            _record(conn, channel_id, best[1].feed_id, now())
            result.podcasts.append((channel_id, title, best[1].feed_id))
            result.checked += 1
        elif failed:
            result.skipped += 1  # try again next time rather than record a wrong "no feed"
        else:
            _record(conn, channel_id, None, now())
            result.checked += 1
            result.not_podcasts += 1
    return result


def _uploads_id(conn: sqlite3.Connection, channel_id: str) -> str | None:
    row = conn.execute(
        "SELECT uploads_playlist_id FROM channels WHERE channel_id = ?", (channel_id,)
    ).fetchone()
    return row[0] if row else None


def _record(conn: sqlite3.Connection, channel_id: str, feed_id: int | None, now: str) -> None:
    resolve_store.set_channel_feed(conn, channel_id, feed_id, now)
    with conn:
        conn.execute(
            "UPDATE channel_feeds SET decided_by = 'auto' WHERE channel_id = ?", (channel_id,)
        )


# ---------------------------------------------------------------------------- sources picker


def list_sources(conn: sqlite3.Connection, user_id: str) -> list[dict]:
    """Every source the tester can switch on or off, for the sources picker.

    kind: liked, playlist, channel. `enabled` is the effective state. Subscribed channels that
    are not podcasts are listed with `podcast: False` and cannot be switched on (nothing could be
    transcribed from them)."""
    prefs = store.source_enabled_map(conn, user_id)
    counts = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT source, COUNT(*) FROM library_items WHERE user_id = ? GROUP BY source",
            (user_id,),
        )
    }
    items: list[dict] = [{
        "source": "liked", "kind": "liked", "label": "Liked videos",
        "enabled": prefs.get("liked", True), "podcast": None, "videos": counts.get("liked", 0),
    }]
    for p in store.list_playlists(conn, user_id):
        source = f"playlist:{p.playlist_id}"
        items.append({
            "source": source, "kind": "playlist", "label": p.title or p.playlist_id,
            "enabled": prefs.get(source, True), "podcast": None, "videos": counts.get(source, 0),
        })
    rows = conn.execute(
        "SELECT uc.channel_id, c.title, uc.is_podcast, cf.feed_id, cf.channel_id AS decided, "
        "f.title AS feed_title FROM user_channels uc "
        "JOIN channels c ON c.channel_id = uc.channel_id "
        "LEFT JOIN channel_feeds cf ON cf.channel_id = uc.channel_id "
        "LEFT JOIN feeds f ON f.feed_id = cf.feed_id "
        "WHERE uc.user_id = ? AND uc.subscribed = 1",
        (user_id,),
    ).fetchall()
    channels = []
    for r in rows:
        source = f"channel:{r['channel_id']}"
        podcast = bool(r["is_podcast"] or r["feed_id"] is not None)
        channels.append({
            "source": source, "kind": "channel", "label": r["title"] or r["channel_id"],
            "enabled": podcast and prefs.get(source, True), "podcast": podcast,
            "checked": r["decided"] is not None, "feed_title": r["feed_title"] or "",
            "videos": counts.get(source, 0),
        })
    channels.sort(key=lambda c: (not c["podcast"], c["label"].casefold()))
    return items + channels


def set_source_enabled(conn: sqlite3.Connection, user_id: str, source: str, enabled: bool,
                       now: str) -> None:
    """Switch a source on or off. Takes effect at the next sync."""
    from podcast_recall.errors import ConfigError

    known = {s["source"]: s for s in list_sources(conn, user_id)}
    if source not in known:
        raise ConfigError("That source is not in your library.")
    if enabled and known[source]["kind"] == "channel" and not known[source]["podcast"]:
        raise ConfigError("This channel has no podcast feed, so it cannot be added.")
    store.set_source_enabled(conn, user_id, source, enabled, now)
