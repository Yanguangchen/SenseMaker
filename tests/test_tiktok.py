"""TikTok links, page data, records and how they move through the shared data pipeline."""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from modules import collection_jobs as jobs
from modules import tiktok
from modules.analysis_library import SOURCE_LABELS, matches_sources, record_source, source_key
from modules.client_report import content_type, platform_label
from modules.database import upsert_post
from modules.engagement import snapshot
from modules.record_management_ui import source_label
from modules.signals import content_sources, is_analyzable

VIDEO = {
    "id": "7312345678901234567", "desc": "  Thai products   boycott? #cambodia ", "createTime": "1765000000",
    "textLanguage": "en", "author": {"uniqueId": "News.Desk", "nickname": "Private Name"},
    "stats": {"playCount": 10, "diggCount": 2, "commentCount": 3, "shareCount": 1},
    "statsV2": {"playCount": "2500000000", "diggCount": "120", "commentCount": "33", "shareCount": "4"},
}


class LinkTests(unittest.TestCase):
    def test_supported_links_become_one_standard_form(self):
        cases = {
            "tiktok.com/@News.Desk/video/7312345678901234567?is_from_webapp=1&sender_device=pc":
                "https://www.tiktok.com/@news.desk/video/7312345678901234567",
            "https://m.tiktok.com/@a_b/photo/7312345678901234567/": "https://www.tiktok.com/@a_b/photo/7312345678901234567",
            "https://www.tiktok.com/@oyoshi": "https://www.tiktok.com/@oyoshi",
            "https://www.tiktok.com/tag/%23boycott": "https://www.tiktok.com/tag/boycott",
            "https://www.tiktok.com/tag/ไทย": "https://www.tiktok.com/tag/%E0%B9%84%E0%B8%97%E0%B8%A2",
            "https://www.tiktok.com/search?q=thai+border&t=1": "https://www.tiktok.com/search/video?q=thai%20border",
            "https://vm.tiktok.com/ZMabc123/": "https://vm.tiktok.com/ZMabc123/",
            "https://www.tiktok.com/t/ZTabc123": "https://www.tiktok.com/t/ZTabc123/",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(tiktok.normalize_tiktok_link(value), expected)
        self.assertEqual([tiktok.source_kind(url) for url in cases.values()],
                         ["video", "video", "account", "tag", "tag", "search", "short", "short"])

    def test_other_sites_pages_and_unsafe_links_are_rejected(self):
        for value in ("https://www.facebook.com/@a/video/7312345678901234567", "https://tiktok.com.evil.example/@a",
                      "https://www.tiktok.com/@a/live", "https://www.tiktok.com/music/sound-123",
                      "https://user:pw@www.tiktok.com/@a", "https://www.tiktok.com:8443/@a",
                      "javascript:alert(1)", "https://www.tiktok.com/search?q=", "https://www.tiktok.com/@a/video/12x",
                      "https://www.tiktok.com/@a b", "https://vm.tiktok.com/../../x"):
            with self.subTest(value=value), self.assertRaises(tiktok.TikTokError):
                tiktok.normalize_tiktok_link(value)

    def test_links_and_search_terms_are_combined_deduplicated_and_checked(self):
        sources, invalid = tiktok.parse_tiktok_sources(
            "https://www.tiktok.com/@a\n\nhttps://example.com/x\nhttps://www.tiktok.com/@A/",
            "oyoshi\n  Thai   boycott \noyoshi\n" + "x" * 101)
        self.assertEqual(sources, ["https://www.tiktok.com/@a", tiktok.search_url("oyoshi"),
                                   tiktok.search_url("Thai boycott")])
        self.assertEqual(invalid, ["https://example.com/x", "x" * 60 + "…"])
        self.assertEqual(tiktok.source_label(tiktok.search_url("Thai boycott")), "Search: Thai boycott")
        self.assertEqual(tiktok.source_label("https://www.tiktok.com/tag/%E0%B9%84"), "Hashtag: #ไ")

    def test_estimate_counts_single_videos_once(self):
        sources = [tiktok.search_url("a"), "https://www.tiktok.com/@a/video/7312345678901234567"]
        self.assertEqual(tiktok.estimate(sources, 10, 20), {"videos": 11, "comments": 220, "pages": 12})
        self.assertEqual(tiktok.estimate(sources, 10, 0)["pages"], 2)


class PageDataTests(unittest.TestCase):
    def test_videos_are_found_in_tiktok_page_and_api_shapes_but_not_users_or_music(self):
        universal = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": VIDEO}},
                                           "webapp.user-detail": {"userInfo": {"user": {"id": "6800000000000000000",
                                                                                         "signature": "bio"}}}}}
        legacy = {"ItemModule": {"7300000000000000001": {"id": "7300000000000000001", "desc": "Old layout",
                                                          "author": "someone", "stats": {"playCount": 5}}}}
        search = {"data": [{"type": 1, "item": {**VIDEO, "id": "7300000000000000002"}}, {"type": 4, "user_list": []}],
                  "music": {"id": "7000000000000000000", "title": "Original sound"}}
        app = {"aweme_list": [{"aweme_id": "7300000000000000003", "desc": "App shape",
                               "statistics": {"play_count": 9, "digg_count": 1}}]}
        found = [tiktok._video_id(item) for payload in (universal, legacy, search, app)
                 for item in tiktok.videos_in(payload)]
        self.assertEqual(found, ["7312345678901234567", "7300000000000000001", "7300000000000000002",
                                 "7300000000000000003"])

    def test_comments_keep_text_and_video_but_skip_replies_blank_and_unowned(self):
        payload = {"comments": [
            {"cid": "1", "text": " First ", "aweme_id": "7312345678901234567", "user": {"nickname": "Someone"},
             "reply_comment": [{"cid": "9", "text": "a reply", "aweme_id": "7312345678901234567"}]},
            {"cid": "2", "text": "", "aweme_id": "7312345678901234567"},
            {"cid": "3", "text": "Second"},
        ]}
        self.assertEqual(tiktok.comments_in(payload), [("7312345678901234567", "1", "First")])
        self.assertEqual(tiktok.comments_in(payload, "7300000000000000009")[-1], ("7300000000000000009", "3", "Second"))
        data = tiktok.PageData()
        data.add(payload, "https://www.tiktok.com/api/comment/list/?aweme_id=7300000000000000009&cursor=0")
        data.add(payload)  # The same page seen twice is stored once.
        self.assertEqual(data.comment_texts("7312345678901234567"), ["First"])
        self.assertEqual(data.comment_texts("7300000000000000009"), ["Second"])


class RecordTests(unittest.TestCase):
    def test_record_keeps_caption_comments_and_exact_counts_but_no_names(self):
        record = tiktok.video_record(VIDEO, target_url="https://www.tiktok.com/search/video?q=boycott",
                                     comments=["a", "", "b", "c"], comment_limit=2)
        self.assertEqual(record["url"], "https://www.tiktok.com/@news.desk/video/7312345678901234567")
        self.assertEqual(record["raw_text"], "Thai products boycott? #cambodia")
        self.assertEqual((record["comments"], record["comment_count"], record["comment_sample_limit"]), (["a", "b"], 2, 2))
        self.assertEqual((record["reported_view_count"], record["reported_reaction_count"],
                          record["reported_comment_count"], record["reported_share_count"]), (2500000000, 120, 33, 4))
        self.assertEqual(record["created_at"], "2025-12-06T05:46:40+00:00")
        self.assertNotIn("Private Name", json.dumps(record))
        self.assertTrue(is_analyzable(record))
        self.assertEqual(content_sources(record), {"raw_text": record["raw_text"], "comment_1": "a", "comment_2": "b"})

    def test_uncaptioned_videos_are_analyzed_through_their_comments_and_empty_ones_are_skipped(self):
        silent = {**VIDEO, "desc": ""}
        record = tiktok.video_record(silent, target_url="t", comments=["Great"], comment_limit=5)
        self.assertEqual(record["raw_text"], tiktok.NO_CAPTION)
        self.assertIsNone(tiktok.video_record(silent, target_url="t", comments=[], comment_limit=5))
        nameless = {**VIDEO, "author": {}}
        self.assertIsNone(tiktok.video_record(nameless, target_url="t", comments=[], comment_limit=0))
        self.assertEqual(tiktok.video_record(nameless, target_url="t", comments=[], comment_limit=0,
                                             fallback_handle="@desk")["url"],
                         "https://www.tiktok.com/@desk/video/7312345678901234567")

    def test_counts_ignore_invalid_values(self):
        item = {**VIDEO, "statsV2": {"playCount": "n/a", "commentCount": True}, "stats": {"playCount": -1}}
        record = tiktok.video_record(item, target_url="t", comments=[], comment_limit=0)
        self.assertNotIn("reported_view_count", record)
        self.assertNotIn("reported_comment_count", record)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.record = tiktok.video_record(VIDEO, target_url=tiktok.search_url("boycott"),
                                          comments=["one", "two"], comment_limit=20)

    def test_tiktok_is_its_own_source_in_analysis_records_and_reports(self):
        self.assertEqual(SOURCE_LABELS["source:tiktok"], "TikTok")
        self.assertEqual(record_source(self.record), "source:tiktok")
        self.assertEqual(record_source({"url": "https://m.tiktok.com/@a/video/7312345678901234567"}), "source:tiktok")
        self.assertTrue(matches_sources(self.record, {"source:tiktok"}))
        self.assertFalse(matches_sources(self.record, {"source:x"}))
        self.assertEqual(source_key("https://vm.tiktok.com/ZMabc123/"), "tiktok.com/ZMabc123")
        self.assertEqual(source_label(self.record), "TikTok")
        self.assertEqual((platform_label(self.record), content_type(self.record)), ("TikTok", "Video"))

    def test_collection_check_records_views_likes_shares_and_comments(self):
        self.assertEqual(snapshot(self.record, "2026-12-11T00:00:00"), {
            "at": "2026-12-11T00:00:00", "collected_comments": 2, "comments": 33, "views": 2500000000,
            "shares": 4, "reactions": 120})

    @staticmethod
    def database(previous=None):
        db = MagicMock()
        ref = db.collection.return_value.document.return_value
        ref.get.return_value.exists = previous is not None
        ref.get.return_value.to_dict.return_value = previous or {}
        return db, ref

    def test_saving_keeps_tiktok_fields_and_engagement_history(self):
        db, ref = self.database()
        upsert_post(db, {**self.record, "custom_title": "TikTok · today"})
        payload = ref.set.call_args.args[0]
        for key in ("platform", "tiktok_id", "created_at", "lang", "comment_sample_limit", "reported_view_count",
                    "reported_share_count", "reported_reaction_count", "reported_comment_count", "comments"):
            self.assertEqual(payload[key], self.record[key], key)
        self.assertEqual(payload["checks"][0]["views"], 2500000000)
        self.assertEqual(payload["status"], "pending")

    def test_recollecting_keeps_analysis_unless_caption_or_comments_changed(self):
        previous = {**self.record, "status": "processed", "analysis": {"signal": "none"}}
        db, ref = self.database(previous)
        upsert_post(db, {**self.record, "reported_view_count": 2600000000})
        payload = ref.set.call_args.args[0]
        self.assertEqual(payload["status"], "processed")
        self.assertNotIn("analysis", payload)
        self.assertEqual([check["views"] for check in payload["checks"]], [2600000000])
        db, ref = self.database(previous)
        upsert_post(db, {**self.record, "comments": ["one", "two", "new boycott call"]})
        payload = ref.set.call_args.args[0]
        self.assertEqual(payload["status"], "pending")
        self.assertIn("analysis", payload)  # Cleared with DELETE_FIELD.


class SavedZoomTests(unittest.IsolatedAsyncioTestCase):
    def page(self, width):
        page = MagicMock(evaluate=AsyncMock(return_value=width))
        page.cdp = MagicMock(send=AsyncMock())
        page.context.new_cdp_session = AsyncMock(return_value=page.cdp)
        return page

    async def test_zoomed_page_is_laid_out_at_the_full_window_size(self):
        page = self.page(320)
        self.assertTrue(await tiktok.undo_saved_zoom(page))
        page.cdp.send.assert_awaited_once_with(
            "Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800, "deviceScaleFactor": 0, "mobile": True})

    async def test_full_width_or_unreadable_pages_are_left_alone(self):
        for width in (1280, 1200, 0):
            page = self.page(width)
            self.assertFalse(await tiktok.undo_saved_zoom(page))
            page.context.new_cdp_session.assert_not_awaited()
        page = self.page(320)
        page.evaluate.side_effect = RuntimeError("Navigation in progress")
        self.assertFalse(await tiktok.undo_saved_zoom(page))
        page = self.page(320)
        page.cdp.send.side_effect = RuntimeError("Not supported")
        self.assertFalse(await tiktok.undo_saved_zoom(page))


class JobKindTests(unittest.TestCase):
    def setUp(self):
        self.scope = patch.dict(jobs._jobs, {}, clear=True)
        self.scope.start()
        self.addCleanup(self.scope.stop)

    def test_facebook_and_tiktok_jobs_run_side_by_side_without_being_confused(self):
        with patch("modules.collection_jobs.threading.Thread") as thread:
            facebook = jobs.start_collection("editor@example.com", ["fb"], AsyncMock())
            tiktok_job = jobs.start_collection("editor@example.com", ["tt"], AsyncMock(), kind="tiktok")
            again = jobs.start_collection("editor@example.com", ["other"], AsyncMock(), kind="tiktok")
        self.assertNotEqual(facebook, tiktok_job)
        self.assertEqual(again, tiktok_job)
        self.assertEqual(thread.call_count, 2)
        self.assertEqual(jobs.active_collection("editor@example.com").id, facebook)
        self.assertEqual(jobs.active_collection("editor@example.com", kind="tiktok").id, tiktok_job)
        self.assertEqual(thread.call_args.kwargs["name"], "tiktok-collection")


if __name__ == "__main__":
    unittest.main()
