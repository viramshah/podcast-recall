"""R1 sources: shorts and music filter, sources picker, 90-day window, podcast detection."""

from __future__ import annotations

import unittest
from dataclasses import replace

from podcast_recall import mediafilter, resolve_store, sources
from podcast_recall.errors import ApiError, ConfigError
from podcast_recall.models import UploadItem
from tests.base import Base
from tests.fake_pi import FakePodcastIndex, make_episode, make_feed
from tests.fakes import make_video, standard_world


class FilterRulesTest(unittest.TestCase):
    def test_shorts(self):
        self.assertEqual(mediafilter.excluded_reason(duration_s=59), "short")
        self.assertEqual(mediafilter.excluded_reason(duration_s=180), "short")
        self.assertIsNone(mediafilter.excluded_reason(duration_s=181))
        self.assertEqual(mediafilter.excluded_reason(title="Wow #Shorts", duration_s=900), "short")

    def test_live_and_unknown_length_are_kept(self):
        self.assertIsNone(mediafilter.excluded_reason(duration_s=0, is_live_or_upcoming=True))
        self.assertIsNone(mediafilter.excluded_reason(duration_s=None))

    def test_music(self):
        self.assertEqual(mediafilter.excluded_reason(duration_s=240, category_id="10"), "music")
        self.assertEqual(mediafilter.excluded_reason(duration_s=240, channel_title="Adele - Topic"), "music")
        self.assertEqual(mediafilter.excluded_reason(duration_s=240, channel_title="AdeleVEVO"), "music")
        self.assertIsNone(mediafilter.excluded_reason(duration_s=3600, category_id="22"))


class SyncFilterTest(Base):
    def test_shorts_and_music_stay_out_of_the_library(self):
        fake = standard_world()
        fake.videos["v1"] = replace(fake.videos["v1"], duration_s=45)
        fake.videos["v2"] = replace(fake.videos["v2"], category_id="10")
        result = self.run_sync(fake)
        self.assertEqual(self.lib("playlist:PL1"), {"v3"})
        self.assertEqual(self.source(result, "playlist:PL1").filtered, 2)

    def test_already_stored_short_is_removed(self):
        fake = standard_world()
        self.run_sync(fake)
        self.assertIn("v1", self.lib("playlist:PL1"))
        fake.videos["v1"] = replace(fake.videos["v1"], title="Clip #shorts")
        self.clock = "2026-12-30T12:00:00Z"  # past the refresh age, so details are fetched again
        self.run_sync(fake)
        self.assertNotIn("v1", self.lib("playlist:PL1"))


class PickerTest(Base):
    def test_switching_off_a_playlist_removes_its_items_at_next_sync(self):
        fake = standard_world()
        self.run_sync(fake)
        self.assertTrue(self.lib("playlist:PL1"))
        sources.set_source_enabled(self.conn, "owner", "playlist:PL1", False, self.now())
        result = self.run_sync(fake)
        self.assertEqual(self.lib("playlist:PL1"), set())
        self.assertEqual(self.source(result, "playlist:PL1").removed, 3)
        self.assertEqual(self.lib("liked"), {"v3", "v4"})
        listed = {s["source"]: s for s in sources.list_sources(self.conn, "owner")}
        self.assertFalse(listed["playlist:PL1"]["enabled"])
        self.assertTrue(listed["liked"]["enabled"])

    def test_switching_off_liked(self):
        fake = standard_world()
        self.run_sync(fake)
        sources.set_source_enabled(self.conn, "owner", "liked", False, self.now())
        self.run_sync(fake)
        self.assertEqual(self.lib("liked"), set())

    def test_detected_channel_is_on_and_can_be_switched_off(self):
        fake = standard_world()
        self.run_sync(fake)
        feed = make_feed(7, "Alpha")
        resolve_store.upsert_feed(self.conn, feed)
        sources._record(self.conn, "UCa", 7, self.now())
        self.run_sync(fake)
        self.assertEqual(self.lib("channel:UCa"), {"v5", "v6", "v7", "v8"})
        listed = {s["source"]: s for s in sources.list_sources(self.conn, "owner")}
        self.assertTrue(listed["channel:UCa"]["enabled"])
        self.assertFalse(listed["channel:UCb"]["podcast"])
        with self.assertRaises(ConfigError):
            sources.set_source_enabled(self.conn, "owner", "channel:UCb", True, self.now())
        sources.set_source_enabled(self.conn, "owner", "channel:UCa", False, self.now())
        self.run_sync(fake)
        self.assertEqual(self.lib("channel:UCa"), set())

    def test_unknown_source_is_refused(self):
        with self.assertRaises(ConfigError):
            sources.set_source_enabled(self.conn, "owner", "playlist:nope", False, self.now())


class WindowTest(Base):
    def test_channel_uploads_are_limited_to_the_window(self):
        fake = standard_world()
        fake.uploads = {"UUa": [
            UploadItem("v5", "Title v5", "2026-11-10T00:00:00Z"),
            UploadItem("v6", "Title v6", "2026-09-01T00:00:00Z"),
            UploadItem("v7", "Title v7", "2026-06-01T00:00:00Z"),
        ]}
        self.run_sync(fake)
        resolve_store.upsert_feed(self.conn, make_feed(7, "Alpha"))
        sources._record(self.conn, "UCa", 7, self.now())
        self.run_sync(fake, channel_days=90)
        self.assertEqual(self.lib("channel:UCa"), {"v5", "v6"})


class DetectTest(Base):
    """Alpha (UCa) is a podcast: its uploads match the episodes of the feed "Alpha Show"."""

    def world(self):
        fake = standard_world()
        fake.uploads = {"UUa": [
            UploadItem("a1", "Building a startup with Jane Doe", "2026-11-10T09:00:00Z"),
            UploadItem("a2", "Pricing lessons from Acme founders", "2026-11-03T09:00:00Z"),
            UploadItem("a3", "Clip: funny moment", "2026-11-04T09:00:00Z"),
        ]}
        alpha = make_feed(7, "Alpha Show")
        other = make_feed(8, "Totally Different")
        pi = FakePodcastIndex(
            feeds=[alpha, other],
            episodes={7: [
                make_episode(70, 7, "Building a startup with Jane Doe", "2026-11-10T05:00:00", 3600),
                make_episode(71, 7, "Pricing lessons from Acme founders", "2026-11-03T05:00:00", 3500),
            ]},
            search=[alpha, other],
        )
        return fake, pi

    def detect(self, fake, pi):
        return sources.detect_podcast_channels(self.conn, pi, fake, "owner", self.now)

    def test_a_channel_whose_videos_match_a_feed_is_a_podcast(self):
        fake, pi = self.world()
        self.run_sync(fake)
        result = self.detect(fake, pi)
        choice = resolve_store.get_channel_feed(self.conn, "UCa")
        self.assertEqual(choice["feed_id"], 7)
        self.assertEqual(choice["decided_by"], "auto")
        self.assertIn(("UCa", "Alpha", 7), result.podcasts)
        # Beta's name matches no feed title: recorded as no feed, no YouTube call needed for it.
        self.assertIsNone(resolve_store.get_channel_feed(self.conn, "UCb")["feed_id"])

    def test_name_match_without_matching_episodes_is_not_a_podcast(self):
        fake, pi = self.world()
        pi.episodes_by_feed[7] = [make_episode(70, 7, "Something else entirely here", "2025-01-01T00:00:00", 3600)]
        self.run_sync(fake)
        self.detect(fake, pi)
        self.assertIsNone(resolve_store.get_channel_feed(self.conn, "UCa")["feed_id"])

    def test_podcast_index_failure_leaves_the_channel_for_next_time(self):
        fake, pi = self.world()
        pi.errors["search/byterm"] = ApiError("down")
        self.run_sync(fake)
        result = self.detect(fake, pi)
        self.assertIsNone(resolve_store.get_channel_feed(self.conn, "UCa"))
        self.assertGreater(result.skipped, 0)

    def test_a_choice_made_by_hand_is_never_changed(self):
        fake, pi = self.world()
        self.run_sync(fake)
        resolve_store.set_channel_feed(self.conn, "UCa", None, self.now())  # PM said "none"
        self.detect(fake, pi)
        choice = resolve_store.get_channel_feed(self.conn, "UCa")
        self.assertIsNone(choice["feed_id"])
        self.assertEqual(choice["decided_by"], "pm")

    def test_automatic_no_feed_is_checked_again_after_30_days(self):
        fake, _pi = self.world()
        self.run_sync(fake)
        sources._record(self.conn, "UCa", None, self.now())
        self.assertNotIn("UCa", sources.channels_to_check(self.conn, "owner", self.now()))
        self.clock = "2026-12-20T12:00:00Z"
        self.assertIn("UCa", sources.channels_to_check(self.conn, "owner", self.now()))

    def test_channels_of_liked_videos_are_checked_with_the_library_videos(self):
        fake, pi = self.world()
        fake.subs = []  # not subscribed: only the liked videos can show it is a podcast
        lenny = make_video("L1", channel_id="UCl", channel_title="Alpha")
        fake.videos["L1"] = replace(lenny, title="Building a startup with Jane Doe",
                                    published_at="2026-11-10T09:00:00Z", duration_s=3590)
        fake.items["LLme"] = ["L1"]
        self.run_sync(fake)
        self.detect(fake, pi)
        self.assertEqual(resolve_store.get_channel_feed(self.conn, "UCl")["feed_id"], 7)

    def test_name_score(self):
        self.assertEqual(sources.name_score("Lenny's Podcast", "Lenny's Podcast: Product | Growth"), 1.0)
        self.assertLess(sources.name_score("Lenny's Podcast", "Huberman Lab"), sources.NAME_MIN)


if __name__ == "__main__":
    unittest.main()
