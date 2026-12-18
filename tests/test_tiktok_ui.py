"""The TikTok card opens guided steps, starts one background collection and saves its videos."""

import asyncio
import math
import time
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock, patch

from streamlit.testing.v1 import AppTest

from modules import tiktok
from modules.collection_jobs import CollectionJob
from modules.tiktok_remote import SIGN_IN_MINUTES, SignInJob

SCRIPT = ("from dashboard import _render_scrape_workspace\n"
          "from modules.facebook_session import FacebookSession\n"
          "_render_scrape_workspace('owner@example.com', FacebookSession())")
VIDEO = {"url": "https://www.tiktok.com/@desk/video/7312345678901234567", "raw_text": "Boycott talk",
         "comments": ["one"], "comment_count": 1, "source_type": "tiktok_video", "platform": "tiktok",
         "target_url": tiktok.search_url("boycott"), "reported_view_count": 900, "scraped_at": "2026-12-11T00:00:00"}


class TikTokWorkspaceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        stack.enter_context(patch("dashboard.IS_CLOUD", False))
        stack.enter_context(patch("dashboard.init_db"))
        stack.enter_context(patch("modules.database.init_db"))
        stack.enter_context(patch("modules.facebook_links_ui.init_db"))
        stack.enter_context(patch("modules.auth.verify_access", return_value="owner@example.com"))
        stack.enter_context(patch("modules.auth.allowed_emails", return_value={"owner@example.com"}))
        self.configured = stack.enter_context(patch("dashboard.remote_tiktok_configured", return_value=False))
        self.write = stack.enter_context(patch("dashboard._write_results_to_firestore",
                                               return_value={"inserted": 1, "skipped": 0}))
        self.collect = stack.enter_context(patch("dashboard.collect_tiktok", new_callable=AsyncMock, return_value=[]))
        self.job = CollectionJob("tiktok-job", (tiktok.search_url("boycott"),), kind="tiktok")
        self.started = False
        self.run_collection = None

        def start(email, urls, run, kind="facebook"):
            self.assertEqual((email, kind), ("owner@example.com", "tiktok"))
            self.started, self.run_collection = True, run
            return self.job.id

        self.start = stack.enter_context(patch("dashboard.start_collection", side_effect=start))
        stack.enter_context(patch("dashboard.active_collection", side_effect=lambda email, kind="facebook":
                                  self.job if self.started and kind == "tiktok"
                                  and self.job.status in {"running", "cancelling"} else None))
        stack.enter_context(patch("dashboard.collection_job", side_effect=lambda email, job_id: self.job))

    def open_tiktok(self):
        app = AppTest.from_string(SCRIPT).run()
        app.button(key="scrape_open_tiktok").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["focus_workspace_modal"], "tiktok")
        return app

    def choose(self, app, searches="boycott", links=""):
        app.text_area(key="tiktok_searches").set_value(searches).run()
        if links:
            app.text_area(key="tiktok_links").set_value(links).run()
        return app

    def test_card_opens_steps_and_search_terms_and_links_become_sources(self):
        app = self.choose(self.open_tiktok(), "boycott\noyoshi",
                          "https://www.tiktok.com/@desk/video/7312345678901234567")
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["tiktok_wizard_sources"], [
            "https://www.tiktok.com/@desk/video/7312345678901234567", tiktok.search_url("boycott"),
            tiktok.search_url("oyoshi")])
        sources = app.session_state["tiktok_wizard_sources"]
        minutes = math.ceil(tiktok.estimate(sources, tiktok.DEFAULT_VIDEOS, tiktok.DEFAULT_COMMENTS)["seconds"] / 60)
        self.assertLess(minutes, 60)
        self.assertTrue(any(f"up to 21 videos and {21 * tiktok.DEFAULT_COMMENTS:,} comments" in caption.value
                            and f"can take up to {minutes} minutes." in caption.value for caption in app.caption))
        self.assertFalse(app.warning)
        self.assertIn("the ones with the most comments", app.number_input(key="tiktok_video_limit").help)
        self.assertIn("Accounts take their latest videos", app.number_input(key="tiktok_video_limit").help)
        self.assertIn("reads up to 100 comments", app.number_input(key="tiktok_comment_limit").help)
        self.assertFalse(app.button(key="tiktok_wizard_step_next").disabled)
        self.collect.assert_not_called()

    def test_a_collection_that_could_pass_the_run_limit_is_warned_about(self):
        app = self.choose(self.open_tiktok(), "\n".join(f"topic {n}" for n in range(tiktok.MAX_SOURCES)))
        app.number_input(key="tiktok_video_limit").set_value(tiktok.MAX_VIDEOS).run()
        app.number_input(key="tiktok_comment_limit").set_value(tiktok.MAX_COMMENTS).run()
        self.assertFalse(app.exception)
        self.assertTrue(any("can take up to 3 h." in caption.value for caption in app.caption))
        self.assertIn("A collection stops after 3 hours", app.warning[0].value)
        self.assertFalse(app.button(key="tiktok_wizard_step_next").disabled)  # Still allowed.

    def test_durations_read_as_minutes_then_hours(self):
        from dashboard import _duration
        self.assertEqual([_duration(seconds) for seconds in (0, 59, 61, 3599, 3600, 3700, 10800)],
                         ["1 minute", "1 minute", "2 minutes", "1 h", "1 h", "1 h 2 min", "3 h"])

    def test_invalid_links_block_the_next_step(self):
        app = self.choose(self.open_tiktok(), "", "https://www.facebook.com/groups/1")
        self.assertTrue(app.error)
        self.assertEqual(app.session_state["tiktok_wizard_sources"], [])
        self.assertTrue(app.button(key="tiktok_wizard_step_next").disabled)

    def test_drafts_survive_closing_and_reopening_the_card(self):
        app = self.choose(self.open_tiktok(), "my draft search")
        app.number_input(key="tiktok_comment_limit").set_value(0).run()
        app.button(key="scrape_all_sources").click().run()
        app.run()
        app.button(key="scrape_open_tiktok").click().run()
        self.assertEqual(app.text_area(key="tiktok_searches").value, "my draft search")
        self.assertEqual(app.number_input(key="tiktok_comment_limit").value, 0)

    def collect_step(self):
        app = self.choose(self.open_tiktok())
        app.button(key="tiktok_wizard_step_next").click().run()
        self.assertFalse(app.exception)
        return app

    def test_collect_starts_one_background_tiktok_job_with_the_chosen_limits(self):
        app = self.collect_step()
        app.button(key="collect_tiktok_videos").click().run()
        self.assertFalse(app.exception)
        self.start.assert_called_once()
        self.assertEqual(self.start.call_args.args[1], [tiktok.search_url("boycott")])
        self.assertFalse(app.button(key="cancel_tiktok_collection").disabled)
        self.assertTrue(app.button(key="collect_tiktok_videos").disabled)
        self.assertEqual(app.button(key="collect_tiktok_videos").label, "Collecting videos…")
        activity = Mock()
        asyncio.run(self.run_collection(Mock(), Mock(), activity))
        kwargs = self.collect.call_args.kwargs
        self.assertEqual((kwargs["max_videos"], kwargs["max_comments"], kwargs["owner"], kwargs["headless"]),
                         (tiktok.DEFAULT_VIDEOS, tiktok.DEFAULT_COMMENTS, None, True))
        self.assertIs(kwargs["on_activity"], activity)

    def test_finished_job_saves_videos_and_shows_counts_and_warnings(self):
        app = self.collect_step()
        app.button(key="collect_tiktok_videos").click().run()
        self.job.results = [VIDEO, tiktok.warning(tiktok.search_url("walled"), "TikTok asked to sign in.")]
        self.job.status, self.job.finished_at = "complete", time.time()
        app.run()
        self.assertFalse(app.exception)
        saved = self.write.call_args.args[0]
        self.assertEqual([row["url"] for row in saved], [VIDEO["url"]])
        self.assertTrue(self.write.call_args.kwargs["custom_title"].startswith("TikTok · "))
        self.assertEqual(app.session_state["last_collected_dataset"]["source"], "TikTok")
        self.assertIn("Search: walled: TikTok asked to sign in.", [warning.value for warning in app.warning])
        self.assertTrue(any("Videos collected:** 1" in text.value for text in app.markdown))
        self.assertTrue(any("Saved 1 record(s)" in message.value for message in app.success))

    def test_hosted_app_without_browserbase_explains_and_cannot_collect(self):
        with patch("dashboard.IS_CLOUD", True):
            app = self.collect_step()
            self.assertTrue(any("needs Browserbase" in info.value for info in app.info))
            self.assertTrue(app.button(key="collect_tiktok_videos").disabled)

    def test_browserbase_collection_runs_in_the_owners_private_profile(self):
        self.configured.return_value = True
        with patch("dashboard.tiktok_sign_in_status", return_value={"signed_in": False, "busy": False}):
            app = self.collect_step()
            app.button(key="collect_tiktok_videos").click().run()
        asyncio.run(self.run_collection(Mock(), Mock(), Mock()))
        self.assertEqual(self.collect.call_args.kwargs["owner"], "owner@example.com")


class TikTokSignInPanelTests(unittest.TestCase):
    script = ("from dashboard import _render_tiktok_sign_in\n"
              "_render_tiktok_sign_in('owner@example.com', busy=False)")

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("modules.auth.verify_access", return_value="owner@example.com"))
        stack.enter_context(patch("modules.auth.allowed_emails", return_value={"owner@example.com"}))
        stack.enter_context(patch("dashboard.remote_tiktok_configured", return_value=True))
        self.status = stack.enter_context(patch("dashboard.tiktok_sign_in_status",
                                                return_value={"signed_in": False, "busy": False}))
        self.start = stack.enter_context(patch("dashboard.start_sign_in", return_value="sign-in-job"))
        self.progress = stack.enter_context(patch("dashboard._render_tiktok_sign_in_progress"))
        self.forget = stack.enter_context(patch("dashboard.forget_tiktok_profile"))

    def test_signed_out_account_can_open_the_sign_in_window(self):
        app = AppTest.from_string(self.script).run()
        app.button(key="tiktok_sign_in_btn").click().run()
        self.assertFalse(app.exception)
        self.start.assert_called_once_with("owner@example.com")
        self.progress.assert_called_with("owner@example.com", "sign-in-job")

    def test_signed_in_account_can_remove_its_profile(self):
        self.status.return_value = {"signed_in": True, "busy": False}
        app = AppTest.from_string(self.script).run()
        self.assertTrue(any("Signed in to TikTok" in text.value for text in app.markdown))
        app.button(key="tiktok_forget_btn").click().run()
        self.forget.assert_called_once_with("owner@example.com")
        self.assertTrue(any("were removed" in message.value for message in app.success))

    def test_busy_profile_disables_sign_in(self):
        self.status.return_value = {"signed_in": False, "busy": True}
        app = AppTest.from_string(self.script).run()
        self.assertTrue(app.button(key="tiktok_sign_in_btn").disabled)

    def test_revoked_access_cannot_open_a_window(self):
        with patch("modules.auth.verify_access", return_value="someone@example.com"):
            app = AppTest.from_string(self.script).run()
            app.button(key="tiktok_sign_in_btn").click().run()
        self.start.assert_not_called()


class TikTokSignInWindowTests(unittest.TestCase):
    script = ("import streamlit as st\n"
              "from dashboard import _render_tiktok_sign_in\n"
              "if 'opened' not in st.session_state:\n"
              "    st.session_state.opened = True\n"
              "    st.session_state.tiktok_sign_in_job = 'sign-in-job'\n"
              "_render_tiktok_sign_in('owner@example.com', busy=False)")

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("modules.auth.verify_access", return_value="owner@example.com"))
        stack.enter_context(patch("modules.auth.allowed_emails", return_value={"owner@example.com"}))
        stack.enter_context(patch("dashboard.remote_tiktok_configured", return_value=True))
        stack.enter_context(patch("dashboard.tiktok_sign_in_status", return_value={"signed_in": False, "busy": False}))
        stack.enter_context(patch("dashboard.forget_sign_in_job"))
        self.job = SignInJob()
        stack.enter_context(patch("dashboard.sign_in_job", return_value=self.job))

    def test_open_window_says_sign_in_saves_itself_and_shows_time_left(self):
        self.job.status, self.job.live_url = "waiting", "https://www.browserbase.com/devtools?session=private"
        self.job.closes_at = time.time() + 125
        app = AppTest.from_string(self.script).run()
        self.assertFalse(app.exception)
        self.assertTrue(any("saves by itself" in message.value for message in app.info))
        self.assertTrue(any("closes by itself in 2:0" in caption.value for caption in app.caption))

    def test_buttons_switch_the_window_between_sign_in_pages(self):
        self.job.status, self.job.live_url = "waiting", "https://www.browserbase.com/devtools?session=private"
        app = AppTest.from_string(self.script).run()
        app.button(key="tiktok_qr_page").click().run()
        self.assertEqual(self.job.show, "qrcode")
        app.button(key="tiktok_email_page").click().run()
        self.assertEqual(self.job.show, "email")
        self.job.status = "checking"
        app.run()
        self.assertTrue(app.button(key="tiktok_email_page").disabled)

    def test_window_that_ran_out_of_time_warns_instead_of_failing(self):
        self.job.status, self.job.timed_out = "complete", True
        app = AppTest.from_string(self.script).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        self.assertTrue(any(f"after {SIGN_IN_MINUTES} minutes" in message.value for message in app.warning))
        self.assertTrue(app.button(key="tiktok_sign_in_btn"))

    def test_window_closed_on_a_zoom_it_could_not_undo_offers_a_new_profile(self):
        self.job.status, self.job.fresh_profile, self.job.timed_out = "complete", True, True
        app = AppTest.from_string(self.script).run()
        self.assertFalse(app.exception)
        self.assertTrue(any("new TikTok browser profile" in message.value for message in app.success))
        self.assertFalse(app.warning)

    def test_sign_in_found_when_time_ran_out_is_saved(self):
        self.job.status, self.job.timed_out, self.job.signed_in = "complete", True, True
        app = AppTest.from_string(self.script).run()
        self.assertTrue(any("sign-in saved" in message.value for message in app.success))
        self.assertFalse(app.warning)


if __name__ == "__main__":
    unittest.main()
