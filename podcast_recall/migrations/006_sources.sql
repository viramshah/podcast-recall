-- R1 sources: auto-detected podcast channels, the sources picker, and the shorts/music filter.

-- YouTube's category (10 is Music), used by the shorts and music filter.
ALTER TABLE videos ADD COLUMN category_id TEXT NOT NULL DEFAULT '';

-- Who chose a channel's feed: 'pm' (by hand, `resolve feeds`) or 'auto' (the tester app's
-- podcast detection). Automatic "no feed" choices are checked again after a while; a choice made
-- by hand is never changed automatically.
ALTER TABLE channel_feeds ADD COLUMN decided_by TEXT NOT NULL DEFAULT 'pm';

-- Sources the user switched off in the sources picker (or back on). A source without a row uses
-- its default: Liked videos and playlists on; a subscribed channel on when it is a podcast.
CREATE TABLE source_prefs (
    user_id    TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    source     TEXT NOT NULL,
    enabled    INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, source)
);
