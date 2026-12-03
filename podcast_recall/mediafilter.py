"""Which YouTube videos are not podcast episodes and stay out of the library: Shorts and music.

Pure functions, no network. The rules are deliberately simple and err on the side of keeping a
video, because an episode wrongly dropped is invisible to the tester while a kept non-episode
only fails to match a feed later.
"""

from __future__ import annotations

SHORTS_MAX_S = 180  # YouTube Shorts can be up to 3 minutes long (since October 2024)
MUSIC_CATEGORY = "10"  # YouTube's "Music" category


def excluded_reason(
    *,
    title: str = "",
    description: str = "",
    duration_s: int | None = None,
    category_id: str = "",
    channel_title: str = "",
    is_live_or_upcoming: bool = False,
) -> str | None:
    """'short' or 'music' if the video should stay out of the library, otherwise None."""
    text = f"{title} {description}".lower()
    if not is_live_or_upcoming and duration_s and 0 < duration_s <= SHORTS_MAX_S:
        return "short"
    if "#shorts" in text:
        return "short"
    if (category_id or "") == MUSIC_CATEGORY:
        return "music"
    channel = (channel_title or "").strip()
    if channel.endswith(" - Topic") or channel.upper().endswith("VEVO"):
        return "music"  # YouTube's auto-generated artist channels and VEVO music channels
    return None
