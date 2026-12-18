"""TikTok links, page data, records and how they move through the shared data pipeline."""

import asyncio
import json
import unittest
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from modules import collection_jobs as jobs
from modules import tiktok
from modules.analysis_library import SOURCE_LABELS, matches_sources, record_source, source_key
from modules.client_report import content_type, platform_label
from modules.database import upsert_post
from modules.engagement import snapshot
from modules.record_management_ui import source_label
from modules.signals import content_sources, is_analyzable, normalize_analysis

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
        seconds = sum(tiktok.source_seconds(url, 10, 20) for url in sources)
        self.assertEqual(tiktok.estimate(sources, 10, 20),
                         {"videos": 11, "comments": 220, "pages": 12, "seconds": seconds})
        self.assertEqual(tiktok.estimate(sources, 10, 0)["pages"], 2)


class ChoosingVideosTests(unittest.TestCase):
    @staticmethod
    def video(ident, comments):
        return {"id": ident, "desc": "", "author": {"uniqueId": "desk"}, "statsV2": {"commentCount": comments}}

    def test_searches_and_hashtags_look_three_times_further_but_accounts_do_not(self):
        search, tag = tiktok.search_url("oyoshi"), "https://www.tiktok.com/tag/boycott"
        account, video = "https://www.tiktok.com/@desk", "https://www.tiktok.com/@desk/video/7312345678901234567"
        self.assertEqual([tiktok.candidates(url, 10) for url in (search, tag, account, video)], [30, 30, 10, 10])
        self.assertEqual(tiktok.candidates(search, 1), 3)
        self.assertEqual(tiktok.candidates(search, tiktok.MAX_VIDEOS), tiktok.MAX_CANDIDATES)

    def test_the_videos_with_the_most_comments_come_first_and_ties_keep_the_page_order(self):
        counts = {"7300000000000000001": "4", "7300000000000000002": None, "7300000000000000003": "90",
                  "7300000000000000004": "4", "7300000000000000005": "0", "7300000000000000006": "12"}
        videos = {ident: self.video(ident, count) for ident, count in counts.items()}
        videos["7300000000000000002"] = {"id": "7300000000000000002", "desc": ""}  # TikTok gave no count.
        links = [f"https://www.tiktok.com/@desk/video/{ident}" for ident in [*counts, "7300000000000000007"]]
        chosen = tiktok.most_commented(links, videos, 5)
        self.assertEqual([link[-1] for link in chosen], ["3", "6", "1", "4", "5"])
        self.assertEqual([link[-1] for link in tiktok.most_commented(links, videos, 10)],
                         ["3", "6", "1", "4", "5", "2", "7"])
        self.assertEqual(tiktok.most_commented(links, videos, 0), [])

    def test_reported_comments_read_web_and_app_counts_and_ignore_invalid_ones(self):
        self.assertEqual(tiktok.reported_comments({"statsV2": {"commentCount": "1200"}, "stats": {"commentCount": 3}}),
                         1200)
        self.assertEqual(tiktok.reported_comments({"stats": {"commentCount": 3}}), 3)
        self.assertEqual(tiktok.reported_comments({"statistics": {"comment_count": 8}}), 8)
        for item in (None, {}, {"stats": {"commentCount": "n/a"}}, {"stats": {"commentCount": -2}}):
            with self.subTest(item=item):
                self.assertIsNone(tiktok.reported_comments(item))

    def test_each_source_gets_time_for_its_videos_and_comments(self):
        search, video = tiktok.search_url("oyoshi"), "https://www.tiktok.com/@desk/video/7312345678901234567"
        self.assertGreaterEqual(tiktok.source_seconds(search, 10, 20), 240)  # The earlier fixed limit.
        page = tiktok.COMMENT_PAGE_SECONDS
        self.assertEqual(tiktok.source_seconds(search, 10, 100) - tiktok.source_seconds(search, 10, 80), 10 * page)
        self.assertEqual(tiktok.source_seconds(search, 10, 81) - tiktok.source_seconds(search, 10, 80), 10 * page)
        self.assertEqual(tiktok.source_seconds(video, 10, 100) - tiktok.source_seconds(video, 10, 80), page)
        self.assertEqual(tiktok.source_seconds(video, 30, 0), tiktok.source_seconds(video, 1, 0))
        self.assertLess(tiktok.source_seconds(video, 10, 100), tiktok.source_seconds(search, 1, 100))
        self.assertGreater(tiktok.source_seconds(search, 10, 0), 0)


class RunLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_source_cut_short_by_the_run_limit_keeps_its_videos_and_later_ones_are_named(self):
        sources = [tiktok.search_url(term) for term in ("first", "second", "third")]
        video = {"url": "https://www.tiktok.com/@desk/video/7312345678901234567", "source_type": "tiktok_video",
                 "target_url": sources[1]}

        async def collect_source(context, url, *, on_record, **options):
            if url == sources[1]:
                on_record(video)
                await asyncio.sleep(30)

        @asynccontextmanager
        async def browser(playwright):
            yield MagicMock()

        progress = []
        with patch("modules.tiktok.collect_source", side_effect=collect_source), \
             patch("modules.tiktok.source_seconds", return_value=60), \
             patch.multiple("modules.tiktok", RUN_SECONDS=1.5, RUN_MARGIN_SECONDS=0, MIN_SOURCE_SECONDS=0.5):
            rows = await tiktok.collect_tiktok(sources, context_factory=browser,
                                               on_progress=lambda *step: progress.append(step))
        notices = {row["target_url"]: row["raw_text"] for row in rows if row["source_type"] == "batch_warning"}
        self.assertIn(video, rows)
        self.assertEqual(list(notices), sources[1:])
        self.assertIn("limit while reading this source. Finished videos were kept.", notices[sources[1]])
        self.assertIn("Not collected", notices[sources[2]])
        self.assertEqual([step[0] for step in progress], [1, 2, 3])

    async def test_a_slow_source_within_the_run_is_reported_as_too_long(self):
        source = tiktok.search_url("slow")

        async def collect_source(context, url, **options):
            await asyncio.sleep(30)

        @asynccontextmanager
        async def browser(playwright):
            yield MagicMock()

        with patch("modules.tiktok.collect_source", side_effect=collect_source), \
             patch("modules.tiktok.source_seconds", return_value=0.3):
            rows = await tiktok.collect_tiktok([source], context_factory=browser)
        self.assertEqual([row["raw_text"] for row in rows],
                         ["This TikTok source took too long. Finished videos were kept. Try fewer videos or comments."])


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

    def test_videos_are_analyzed_with_up_to_a_hundred_comments(self):
        comments = [f"Comment {n}" for n in range(1, 102)]
        record = tiktok.video_record(VIDEO, target_url="t", comments=comments, comment_limit=101)
        sources = content_sources(record)
        self.assertEqual(len(sources), 101)  # The caption and 100 comments.
        self.assertEqual(sources["comment_100"], "Comment 100")
        item = {"_id": "post_1", "translation": "", "sentiment": "Neutral", "risk_score": 1, "topics": [],
                "monitor": {"thailand_relevance": "not_related", "signal_type": "none", "target_kind": "unclear",
                            "target_names": [], "confidence": "high", "summary": "", "evidence": []}}
        whole = normalize_analysis(item, {**record, "comments": comments[:100]}, [], "model")["monitor"]
        self.assertEqual((whole["input_truncated"], whole["confidence"]), (False, "high"))
        cut = normalize_analysis(item, record, [], "model")["monitor"]
        self.assertEqual((cut["input_truncated"], cut["confidence"]), (True, "low"))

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
    def setUp(self):
        sleep = patch("modules.tiktok.asyncio.sleep", AsyncMock())  # The wait for the zoom extension.
        sleep.start()
        self.addCleanup(sleep.stop)

    def page(self, width, url="https://www.tiktok.com/login/qrcode"):
        """A page laid out `width` CSS pixels wide in the 1280 px window (narrower when a saved zoom shrank it)."""
        page = MagicMock(url=url)
        page.width = width

        async def goto(address, **options):
            page.url = address

        def evaluate(script):
            if script == tiktok._MEASURE:
                return [page.width, page.width * 5 // 8, 1280, 800, 1280 / page.width]
            return page.width

        page.goto = AsyncMock(side_effect=goto)
        page.evaluate = AsyncMock(side_effect=evaluate)
        page.context.new_cdp_session = AsyncMock()  # A phone-style override would need one; none is made.
        return page

    @staticmethod
    def settings_pages(site=0, default="100%"):
        """Chrome's settings pages: removing `site` saved zooms, or a `default` zoom other than 100%, gives
        the page its full width again. An exception stands for a page that cannot open."""
        async def forget(page):
            await page.goto(tiktok.SAVED_ZOOMS_PAGE)
            if isinstance(site, Exception):
                raise site
            if site:
                page.width = 1280
            return site

        async def reset(page):
            await page.goto(tiktok.DEFAULT_ZOOM_PAGE)
            if isinstance(default, Exception):
                raise default
            if default != "100%":
                page.width = 1280
            return default

        stack = ExitStack()
        stack.enter_context(patch.object(tiktok, "forget_saved_zooms", AsyncMock(side_effect=forget)))
        stack.enter_context(patch.object(tiktok, "reset_default_zoom", AsyncMock(side_effect=reset)))
        return stack

    @staticmethod
    def opened(page):
        return [call.args[0] for call in page.goto.await_args_list]

    async def test_zoomed_page_resets_the_zoom_on_chromes_settings_pages_and_opens_again(self):
        page = self.page(320)
        with self.settings_pages(site=1):
            check = await tiktok.check_zoom(page)
        self.assertTrue(check.shrunk and check.fixed)
        self.assertEqual(check.steps, ["site zooms removed: 1", "default zoom was 100%"])
        self.assertEqual(self.opened(page), [tiktok.SAVED_ZOOMS_PAGE, tiktok.DEFAULT_ZOOM_PAGE,
                                             "https://www.tiktok.com/login/qrcode"])
        page.context.new_cdp_session.assert_not_awaited()
        with self.settings_pages(site=1):
            self.assertTrue(await tiktok.undo_saved_zoom(self.page(320)))

    async def test_a_default_zoom_for_every_site_is_reset_too(self):
        # Chrome's list of zoom levels saved for sites does not show the default zoom.
        page = self.page(426)
        with self.settings_pages(site=0, default="300%"):
            check = await tiktok.check_zoom(page)
        self.assertTrue(check.fixed)
        self.assertEqual(check.steps, ["site zooms removed: 0", "default zoom was 300%, set to 100%"])
        self.assertEqual(page.url, "https://www.tiktok.com/login/qrcode")

    async def test_a_zoom_that_cannot_be_reset_is_left_as_it_is_and_described(self):
        # Overriding it would make every click from the live window land in the wrong place.
        page = self.page(320)
        blocked = RuntimeError("Page.goto: net::ERR_BLOCKED_BY_ADMINISTRATOR at chrome://settings\nCall log: ...")
        with self.settings_pages(site=blocked, default=blocked), self.assertLogs("modules.tiktok", "WARNING") as logs:
            check = await tiktok.check_zoom(page)
        self.assertTrue(check.shrunk)
        self.assertFalse(check.fixed)
        self.assertEqual(page.url, "https://www.tiktok.com/login/qrcode")  # Back from the settings pages.
        self.assertEqual(check.details(), "page 320×200 in a 1280×800 window, pixel ratio 4; "
                                          "site zooms not removed (Page.goto: net::ERR_BLOCKED_BY_ADMINISTRATOR "
                                          "at chrome://settings); default zoom not reset (Page.goto: "
                                          "net::ERR_BLOCKED_BY_ADMINISTRATOR at chrome://settings)")
        self.assertIn(check.details(), logs.output[0])
        page.context.new_cdp_session.assert_not_awaited()
        for site, default in ((0, "100%"), (blocked, "100%")):
            with self.subTest(site=site), self.settings_pages(site=site, default=default):
                self.assertFalse(await tiktok.undo_saved_zoom(self.page(320)))

    async def test_page_that_does_not_come_back_from_chrome_is_left_alone(self):
        page = self.page(320)
        opens = page.goto.side_effect

        async def goto(address, **options):
            if address.startswith("https:"):
                page.url = "chrome-error://chromewebdata/"
                raise RuntimeError("net::ERR_FAILED")
            await opens(address)

        page.goto.side_effect = goto
        with self.settings_pages(site=1):
            check = await tiktok.check_zoom(page)
        self.assertFalse(check.fixed)
        self.assertEqual(check.steps[-1], "stopped: net::ERR_FAILED")
        self.assertEqual(page.goto.await_count, 3)  # Nothing more is done to Chrome's error page.

    async def test_a_zoom_reset_as_the_page_loads_needs_no_settings_page(self):
        # The sign-in window's zoom extension resets the zoom a moment after the page opens.
        page = self.page(320)
        page.evaluate.side_effect = [320, 1280]
        with self.settings_pages(site=1):
            check = await tiktok.check_zoom(page)
            tiktok.forget_saved_zooms.assert_not_awaited()
        self.assertFalse(check.shrunk)
        self.assertEqual(check.steps, [])

    async def test_full_width_unreadable_or_non_web_pages_are_left_alone(self):
        with self.settings_pages(site=1):
            for width in (1280, 1200, 0):
                self.assertFalse(await tiktok.undo_saved_zoom(self.page(width)))
            page = self.page(320)
            page.evaluate.side_effect = RuntimeError("Navigation in progress")
            check = await tiktok.check_zoom(page)
            self.assertFalse(check.shrunk)
            self.assertEqual(check.steps, ["stopped: Navigation in progress"])
            self.assertFalse(await tiktok.undo_saved_zoom(self.page(320, url="chrome-error://chromewebdata/")))
            tiktok.forget_saved_zooms.assert_not_awaited()


def chrome_page():
    """A fake page that tells listeners when a frame opens, like Playwright's."""
    page = MagicMock(goto=AsyncMock())
    page.listeners = []
    page.on = MagicMock(side_effect=lambda event, listener: page.listeners.append(listener))
    page.remove_listener = MagicMock(side_effect=lambda event, listener: page.listeners.remove(listener))
    return page


async def settings_page_that_fails(test, page, step):
    """Chrome's settings page cannot open: Chrome puts its error page there after the failure, even when an
    error page is already open, and `step` waits for it before going on."""
    page.main_frame.url = "chrome-error://chromewebdata/"  # From an earlier settings page that failed.
    loop = asyncio.get_running_loop()

    async def fail(address, **options):
        loop.call_later(0.2, lambda: [listener(page.main_frame) for listener in page.listeners])
        raise RuntimeError("net::ERR_BLOCKED_BY_ADMINISTRATOR")

    page.goto.side_effect = fail
    started = loop.time()
    with test.assertRaises(RuntimeError):
        await step(page)
    test.assertGreaterEqual(loop.time() - started, 0.15)  # Waited for the new error page,
    test.assertLess(loop.time() - started, 2)  # and went on once it opened.
    test.assertEqual(page.listeners, [])


class ForgetSavedZoomsTests(unittest.IsolatedAsyncioTestCase):
    """Chrome's settings page, where each saved zoom level has a button that removes it."""

    def settings(self, rows, removes=True):
        page = chrome_page()
        page.rows = rows
        remove = MagicMock(count=AsyncMock(side_effect=lambda: page.rows))

        async def click(**options):
            if removes:
                page.rows -= 1

        remove.first.click = AsyncMock(side_effect=click)
        remove.first.wait_for = AsyncMock(side_effect=None if rows else TimeoutError("No saved zoom levels"))
        page.locator = MagicMock(return_value=remove)
        page.remove = remove
        patch("modules.tiktok.asyncio.sleep", AsyncMock()).start()
        self.addCleanup(patch.stopall)
        return page

    async def test_every_saved_zoom_is_removed(self):
        page = self.settings(rows=3)
        self.assertEqual(await tiktok.forget_saved_zooms(page), 3)
        page.goto.assert_awaited_once_with(tiktok.SAVED_ZOOMS_PAGE, timeout=10_000)
        self.assertEqual(page.remove.first.click.await_count, 3)

    async def test_an_empty_list_removes_nothing(self):
        page = self.settings(rows=0)
        self.assertEqual(await tiktok.forget_saved_zooms(page), 0)
        page.remove.first.click.assert_not_awaited()

    async def test_a_zoom_chrome_keeps_is_clicked_only_once(self):
        page = self.settings(rows=2, removes=False)
        self.assertEqual(await tiktok.forget_saved_zooms(page), 0)
        page.remove.first.click.assert_awaited_once()

    async def test_a_settings_page_that_cannot_open_waits_for_chromes_error_page(self):
        page = self.settings(rows=1)
        await settings_page_that_fails(self, page, tiktok.forget_saved_zooms)
        page.remove.first.click.assert_not_awaited()


class ResetDefaultZoomTests(unittest.IsolatedAsyncioTestCase):
    """Chrome's appearance settings, where a menu sets the default zoom for every site."""

    def settings(self, value, label):
        page = chrome_page()
        choice = MagicMock(wait_for=AsyncMock(), evaluate=AsyncMock(return_value=f" {label} "),
                           input_value=AsyncMock(return_value=value), select_option=AsyncMock())
        page.locator = MagicMock(return_value=choice)
        page.choice = choice
        return page

    async def test_a_default_zoom_is_set_back_to_100_percent(self):
        page = self.settings("3", "300%")
        self.assertEqual(await tiktok.reset_default_zoom(page), "300%")
        page.goto.assert_awaited_once_with(tiktok.DEFAULT_ZOOM_PAGE, timeout=10_000)
        page.locator.assert_called_once_with("settings-appearance-page #zoomLevel")
        page.choice.select_option.assert_awaited_once_with("1")

    async def test_a_default_zoom_of_100_percent_is_left_alone(self):
        page = self.settings("1", "100%")
        self.assertEqual(await tiktok.reset_default_zoom(page), "100%")
        page.choice.select_option.assert_not_awaited()

    async def test_a_settings_page_that_cannot_open_waits_for_chromes_error_page(self):
        page = self.settings("3", "300%")
        await settings_page_that_fails(self, page, tiktok.reset_default_zoom)
        page.choice.select_option.assert_not_awaited()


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
