"""TikTok's private Browserbase profiles: session settings, locking, sign-in and removal."""

import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from browserbase import APIStatusError, NotFoundError

from modules import tiktok_remote as remote
from modules.tiktok import SAVED_ZOOMS_PAGE, TikTokError


def settings(values):
    return patch("modules.tiktok_remote.get_setting", side_effect=lambda key: values.get(key, ""))


def provider_error(status):
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.browserbase.com/v1/sessions"))
    return (NotFoundError if status == 404 else APIStatusError)("Provider error", response=response, body={})


class SessionSettingsTests(unittest.TestCase):
    def test_default_uses_residential_proxy_solves_captchas_and_records_nothing(self):
        with settings({"BROWSERBASE_API_KEY": "key"}):
            self.assertTrue(remote.remote_tiktok_configured())
            options = remote.session_options("profile-1", 300)
        self.assertEqual(options["proxies"], True)
        self.assertEqual(options["api_timeout"], 315)
        browser = options["browser_settings"]
        self.assertEqual(browser["context"], {"id": "profile-1", "persist": True})
        self.assertEqual((browser["solve_captchas"], browser["record_session"], browser["log_session"]),
                         (True, False, False))
        self.assertNotIn("verified", browser)
        # A short window squeezes TikTok's sign-in fields out of sight.
        self.assertEqual(browser["viewport"], {"width": 1280, "height": 800})

    def test_proxy_can_be_turned_off_or_placed_in_a_country(self):
        for value, expected in (("off", None), ("FALSE", None), ("th", [{"type": "browserbase",
                                                                          "geolocation": {"country": "TH"}}]),
                                ("KH", [{"type": "browserbase", "geolocation": {"country": "KH"}}]),
                                ("on", True), ("", True), ("Thailand", True)):
            with self.subTest(value=value), settings({"TIKTOK_PROXY": value}):
                self.assertEqual(remote.tiktok_proxies(), expected)
                self.assertEqual("proxies" in remote.session_options("p", 60), expected is not None)

    def test_verified_browser_is_opt_in(self):
        with settings({"TIKTOK_VERIFIED_BROWSER": "true"}):
            self.assertTrue(remote.session_options("p", 60)["browser_settings"]["verified"])

    def test_missing_key_disables_remote_collection(self):
        with settings({}):
            self.assertFalse(remote.remote_tiktok_configured())
            self.assertEqual(remote.tiktok_sign_in_status("editor@example.com"), {"signed_in": False, "busy": False})

    def test_errors_never_leak_provider_details_and_name_the_likely_fix(self):
        with settings({}):
            self.assertIn("usage or concurrency limit", remote.safe_error(provider_error(429)))
            self.assertIn("TIKTOK_PROXY=off", remote.safe_error(provider_error(403)))
            message = remote.safe_error(RuntimeError("wss://connect.browserbase.com?apiKey=secret"))
        self.assertNotIn("secret", message)
        self.assertEqual(remote.safe_error(TikTokError("Shown as is")), "Shown as is")


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.record = {}
        self.ref = MagicMock()
        self.ref.get.return_value.to_dict.side_effect = lambda: dict(self.record)
        patch("modules.tiktok_remote._profile_ref", return_value=self.ref).start()
        self.transaction = patch("modules.tiktok_remote.init_db").start().return_value.transaction.return_value
        patch("modules.tiktok_remote.firestore.transactional", side_effect=lambda function: function).start()
        patch("modules.tiktok_remote.get_setting", return_value="server-key").start()
        self.bb = MagicMock()
        self.bb.contexts.create.return_value = SimpleNamespace(id="new-profile")
        patch("modules.tiktok_remote.Browserbase").start().return_value.__enter__.return_value = self.bb

    def test_first_use_creates_a_signed_out_profile(self):
        self.assertEqual(remote._ensure_profile("editor@example.com"), "new-profile")
        self.assertEqual(self.transaction.set.call_args.args[1],
                         {"context_id": "new-profile", "signed_in": False, "signed_in_at": 0})

    def test_saved_profile_is_reused_and_a_deleted_one_is_replaced(self):
        self.record = {"context_id": "old-profile", "signed_in": True}
        self.assertEqual(remote._ensure_profile("editor@example.com"), "old-profile")
        self.bb.contexts.create.assert_not_called()
        self.bb.contexts.retrieve.side_effect = provider_error(404)
        self.assertEqual(remote._ensure_profile("editor@example.com"), "new-profile")

    def test_provider_outage_keeps_the_saved_sign_in(self):
        self.record = {"context_id": "old-profile", "signed_in": True}
        self.bb.contexts.retrieve.side_effect = provider_error(500)
        with self.assertRaises(APIStatusError):
            remote._ensure_profile("editor@example.com")
        self.bb.contexts.create.assert_not_called()

    def test_busy_profile_cannot_be_used_or_removed(self):
        self.record = {"context_id": "old-profile", "busy_until": time.time() + 60}
        with self.assertRaisesRegex(TikTokError, "already open"):
            remote._acquire("editor@example.com", 60)
        with self.assertRaisesRegex(TikTokError, "already open"):
            remote.forget_tiktok_profile("editor@example.com")
        self.bb.contexts.delete.assert_not_called()

    def test_release_records_sign_in_only_for_the_current_lease(self):
        self.record = {"context_id": "p", "lease": "mine", "signed_in": False}
        self.transaction.update.reset_mock()
        remote._release("editor@example.com", "stale", {"signed_in": True})
        self.transaction.update.assert_not_called()
        remote._release("editor@example.com", "mine", {"signed_in": True})
        updates = self.transaction.update.call_args.args[1]
        self.assertEqual((updates["lease"], updates["busy_until"], updates["signed_in"]), ("", 0, True))
        self.assertIn("signed_in_at", updates)
        remote._release("editor@example.com", "mine", {})
        self.assertNotIn("signed_in", self.transaction.update.call_args.args[1])

    def test_removing_sign_in_deletes_the_browser_profile_and_its_record(self):
        self.record = {"context_id": "old-profile", "signed_in": True}
        remote.forget_tiktok_profile("editor@example.com")
        self.bb.contexts.delete.assert_called_once_with("old-profile")
        self.ref.delete.assert_called_once()
        self.bb.contexts.delete.side_effect = provider_error(404)
        remote.forget_tiktok_profile("editor@example.com")  # Already gone at Browserbase.
        self.assertEqual(self.ref.delete.call_count, 2)

    def test_status_reads_the_saved_profile(self):
        self.record = {"context_id": "p", "signed_in": True, "busy_until": 0}
        self.assertEqual(remote.tiktok_sign_in_status("editor@example.com"), {"signed_in": True, "busy": False})


class RemoteBrowserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("modules.tiktok_remote.get_setting", side_effect=lambda key: {
            "BROWSERBASE_API_KEY": "server-secret"}.get(key, "")).start()
        patch("modules.tiktok_remote._acquire", return_value=("private-profile", "lease")).start()
        self.release = patch("modules.tiktok_remote._release").start()
        real_sleep = asyncio.sleep

        async def no_wait(*args):
            await real_sleep(0)  # Still yields, so waiting loops can observe the job.

        patch("modules.tiktok_remote.asyncio.sleep", no_wait).start()
        self.bb = MagicMock()
        self.bb.sessions.create = AsyncMock(return_value=SimpleNamespace(id="remote-session",
                                                                         connect_url="wss://private-key"))
        self.bb.sessions.debug = AsyncMock(return_value=SimpleNamespace(
            debugger_fullscreen_url="https://www.browserbase.com/devtools?session=private"))
        self.bb.sessions.update = AsyncMock()
        sdk = MagicMock(__aenter__=AsyncMock(return_value=self.bb), __aexit__=AsyncMock(return_value=False))
        patch("modules.tiktok_remote.AsyncBrowserbase", return_value=sdk).start()
        self.context = MagicMock(new_page=AsyncMock(), cookies=AsyncMock(return_value=[]), add_init_script=AsyncMock())
        self.browser = MagicMock(contexts=[self.context], close=AsyncMock())
        self.browser.is_connected.return_value = True
        self.context.browser = self.browser
        self.playwright = MagicMock()
        self.playwright.chromium.connect_over_cdp = AsyncMock(return_value=self.browser)

    async def test_session_uses_profile_settings_and_always_releases(self):
        outcome = {}
        async with remote.remote_tiktok_context(self.playwright, "editor@example.com", timeout_seconds=300,
                                                outcome=outcome) as context:
            self.assertIs(context, self.context)
            outcome["signed_in"] = False
        kwargs = self.bb.sessions.create.call_args.kwargs
        self.assertEqual(kwargs["browser_settings"]["context"], {"id": "private-profile", "persist": True})
        self.assertTrue(kwargs["proxies"])
        self.bb.sessions.update.assert_awaited_once_with("remote-session", status="REQUEST_RELEASE")
        self.release.assert_called_once_with("editor@example.com", "lease", {"signed_in": False})

    async def test_failures_and_cancellation_still_end_the_session_and_unlock_the_profile(self):
        self.playwright.chromium.connect_over_cdp.side_effect = RuntimeError("wss://private-key")
        with self.assertRaises(TikTokError) as caught:
            async with remote.remote_tiktok_context(self.playwright, "editor@example.com", timeout_seconds=60):
                self.fail("A failed connection must not yield a browser")
        self.assertNotIn("private-key", str(caught.exception))
        self.bb.sessions.update.assert_awaited_once()
        self.playwright.chromium.connect_over_cdp.side_effect = None
        with self.assertRaises(asyncio.CancelledError):
            async with remote.remote_tiktok_context(self.playwright, "editor@example.com", timeout_seconds=60):
                raise asyncio.CancelledError()
        self.assertEqual(self.bb.sessions.update.await_count, 2)
        self.assertEqual(self.release.call_count, 2)

    async def test_live_window_link_must_be_a_browserbase_page(self):
        self.bb.sessions.debug.return_value = SimpleNamespace(debugger_fullscreen_url="https://evil.example/")
        with self.assertRaisesRegex(TikTokError, "could not be opened"):
            async with remote.remote_tiktok_context(self.playwright, "editor@example.com", timeout_seconds=60,
                                                    on_ready=lambda url: None):
                pass

    @staticmethod
    def fake_page(width=1280):
        """A TikTok page whose layout is `width` CSS pixels wide (narrower when a saved zoom shrank it)."""
        page = MagicMock(url="about:blank", wait_for_selector=AsyncMock(), is_closed=MagicMock(return_value=False))
        page.layout_width = width

        async def goto(url, **options):
            page.url = url

        page.goto = AsyncMock(side_effect=goto)
        page.evaluate = AsyncMock(side_effect=lambda script, *args: page.layout_width if "innerWidth" in script
                                  else None)

        async def send(method, params=None):
            if method == "Emulation.setDeviceMetricsOverride":
                page.layout_width = params["width"]  # Chrome then lays the page out at the full window size.

        page.cdp = MagicMock(send=AsyncMock(side_effect=send))
        page.context.new_cdp_session = AsyncMock(return_value=page.cdp)
        return page

    @staticmethod
    def settings_page(removes=True):
        """Chrome's settings page in the remote browser, where the window removes a saved zoom."""
        async def forget(page):
            await page.goto(SAVED_ZOOMS_PAGE)
            if removes:
                page.layout_width = 1280  # Chrome lays open pages out at the full window size again.
            return int(removes)

        return patch("modules.tiktok.forget_saved_zooms", AsyncMock(side_effect=forget)).start()

    @staticmethod
    def scrolls(page):
        return sum("scrollIntoView" in call.args[0] for call in page.evaluate.await_args_list)

    @staticmethod
    def sent(page, method):
        return [call.args[1] for call in page.cdp.send.await_args_list if call.args[0] == method]

    @staticmethod
    def opened(page):
        return [call.args[0] for call in page.goto.await_args_list]

    def start_sign_in(self, page_cookies):
        self.page = self.fake_page()
        self.context.pages = [self.page]
        self.context.cookies.side_effect = page_cookies
        sdk = MagicMock(__aenter__=AsyncMock(return_value=self.playwright), __aexit__=AsyncMock(return_value=False))
        patch("playwright.async_api.async_playwright", return_value=sdk).start()
        return remote.SignInJob()

    def signed_in_when(self, flag):
        """TikTok's cookies: a session cookie only while flag (a one-item list) is true."""
        return lambda urls: [{"name": "sessionid", "value": "abc"}] if flag[0] else []

    async def wait_for_window(self, job):
        while job.status != "waiting":
            await asyncio.sleep(0)

    async def test_new_sign_in_saves_and_closes_the_window_by_itself(self):
        patch.object(remote, "CHECK_SECONDS", 0).start()
        signed_in = [False]
        job = self.start_sign_in(self.signed_in_when(signed_in))
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        self.assertTrue(job.live_url.startswith("https://www.browserbase.com/"))
        self.assertGreater(job.closes_at, time.time() + remote.SIGN_IN_SECONDS - 60)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertFalse(task.done())  # Still signed out: the window stays open.
        signed_in[0] = True
        await asyncio.wait_for(task, 2)
        self.assertTrue(job.signed_in)
        self.assertFalse(job.timed_out)
        self.assertEqual(self.release.call_args.args[2], {"signed_in": True})

    async def test_save_button_says_when_tiktok_has_not_confirmed_sign_in(self):
        patch.object(remote, "CHECK_SECONDS", 10_000).start()
        signed_in = [False]
        job = self.start_sign_in(self.signed_in_when(signed_in))
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        job.finish.set()
        while job.finish.is_set() or job.status == "checking":
            await asyncio.sleep(0)
        self.assertIn("has not confirmed sign-in", job.notice)
        signed_in[0] = True
        job.finish.set()
        await asyncio.wait_for(task, 2)
        self.assertTrue(job.signed_in)
        self.assertEqual(self.release.call_args.args[2], {"signed_in": True})

    async def test_signed_in_profile_stays_open_to_finish_a_puzzle(self):
        patch.object(remote, "CHECK_SECONDS", 0).start()
        job = self.start_sign_in(self.signed_in_when([True]))
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertFalse(task.done())
        job.cancel.set()
        await asyncio.wait_for(task, 2)
        self.assertTrue(job.signed_in)
        self.assertEqual(self.release.call_args.args[2], {"signed_in": True})

    async def test_window_opens_the_sign_in_form_and_switches_pages_on_request(self):
        job = self.start_sign_in(lambda urls: [])
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        # tiktok.com/login only lists sign-in methods; the email page has the fields, scrolled into view.
        email, qrcode = "https://www.tiktok.com/login/phone-or-email/email", "https://www.tiktok.com/login/qrcode"
        self.assertEqual(self.opened(self.page), ["about:blank", email])
        self.assertEqual(self.scrolls(self.page), 1)
        self.assertEqual(self.sent(self.page, "Emulation.setDeviceMetricsOverride"), [])  # Full width: left alone.
        # Every TikTok page in the window stops app links, and passkey requests open no Chrome window.
        self.context.add_init_script.assert_awaited_once_with(remote._APP_LINK_GUARD)
        self.assertEqual(self.sent(self.page, "WebAuthn.enable"), [{"enableUI": False}])
        job.show = "qrcode"
        while job.show:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        # Each page opens through a blank page, which closes any window Chrome left over the page.
        self.assertEqual(self.opened(self.page), ["about:blank", email, "about:blank", qrcode])
        self.assertEqual(self.scrolls(self.page), 1)  # The QR code page has no fields.
        job.show = "https://evil.example/"  # Only the listed TikTok pages can be opened.
        while job.show:
            await asyncio.sleep(0)
        self.assertEqual(self.page.goto.await_count, 4)
        self.page.is_closed.return_value = True  # The person closed the tab: open the page in a new one.
        replacement = self.fake_page()
        self.context.new_page = AsyncMock(return_value=replacement)
        job.show = "email"
        while len(self.opened(replacement)) < 2:
            await asyncio.sleep(0)
        self.assertEqual(self.opened(replacement), ["about:blank", email])
        self.assertEqual(self.sent(replacement, "WebAuthn.enable"), [{"enableUI": False}])
        self.assertEqual(len(self.sent(self.page, "WebAuthn.enable")), 1)
        job.cancel.set()
        await asyncio.wait_for(task, 2)

    async def test_zoomed_tiktok_page_gets_the_whole_window_back(self):
        patch.object(remote, "CHECK_SECONDS", 0).start()
        self.settings_page()
        job = self.start_sign_in(lambda urls: [])
        self.page.layout_width = 320  # TikTok zoomed to 400% in the saved profile.
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        # The saved zoom is removed on Chrome's settings page and the form opens again at full size,
        # without the phone-style override, which made the live window's clicks miss.
        email = remote.SIGN_IN_PAGES["email"]
        self.assertEqual(self.opened(self.page), ["about:blank", email, SAVED_ZOOMS_PAGE, email])
        self.assertEqual(self.sent(self.page, "Emulation.setDeviceMetricsOverride"), [])
        self.assertEqual(self.scrolls(self.page), 1)
        job.cancel.set()
        await asyncio.wait_for(task, 2)

    async def test_zoom_the_settings_page_cannot_remove_is_left_as_it_is(self):
        patch.object(remote, "CHECK_SECONDS", 0).start()
        self.settings_page(removes=False)
        job = self.start_sign_in(lambda urls: [])
        self.page.layout_width = 320
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        email = remote.SIGN_IN_PAGES["email"]
        self.assertEqual(self.opened(self.page), ["about:blank", email, SAVED_ZOOMS_PAGE, email])
        # A phone-style override would make every click from the live window land in the wrong place.
        self.assertEqual(self.sent(self.page, "Emulation.setDeviceMetricsOverride"), [])
        job.cancel.set()
        await asyncio.wait_for(task, 2)

    async def test_zoom_changed_while_the_window_is_open_is_left_alone(self):
        patch.object(remote, "CHECK_SECONDS", 0).start()
        forget = self.settings_page()
        job = self.start_sign_in(lambda urls: [])
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        self.page.layout_width = 426  # Zoomed to 300% while the window was open.
        for _ in range(20):
            await asyncio.sleep(0)
        # Opening the page again would lose what the person typed; the next sign-in page removes it.
        self.assertEqual(self.opened(self.page), ["about:blank", remote.SIGN_IN_PAGES["email"]])
        self.assertEqual(self.sent(self.page, "Emulation.setDeviceMetricsOverride"), [])
        forget.assert_not_awaited()
        job.cancel.set()
        await asyncio.wait_for(task, 2)

    async def test_closing_the_window_keeps_the_profile_without_an_error(self):
        job = self.start_sign_in(lambda urls: [])
        task = asyncio.create_task(remote._sign_in("editor@example.com", job))
        await self.wait_for_window(job)
        job.cancel.set()
        await asyncio.wait_for(task, 2)
        self.assertFalse(job.signed_in)
        self.assertFalse(job.timed_out)
        self.assertEqual(self.release.call_args.args[2], {"signed_in": False})

    async def test_running_out_of_time_keeps_the_profile_and_any_sign_in(self):
        patch.object(remote, "SIGN_IN_SECONDS", 0).start()
        for signed_in in (False, True):
            with self.subTest(signed_in=signed_in):
                job = self.start_sign_in(self.signed_in_when([signed_in]))
                await asyncio.wait_for(remote._sign_in("editor@example.com", job), 2)  # No error.
                self.assertTrue(job.timed_out)
                self.assertEqual(job.signed_in, signed_in)
                self.assertEqual(job.status, "saving")
                self.assertEqual(self.release.call_args.args[2], {"signed_in": signed_in})


class SignInJobTests(unittest.TestCase):
    def test_one_window_per_account_and_failures_become_safe_messages(self):
        started = threading.Event()

        async def fail(email, job):
            started.set()
            raise RuntimeError("wss://private")

        with patch.dict(remote._jobs, {}, clear=True), patch("modules.tiktok_remote._sign_in", fail):
            first = remote.start_sign_in("editor@example.com")
            self.assertTrue(started.wait(2))
            job = remote.sign_in_job("editor@example.com", first)
            deadline = time.monotonic() + 2
            while job.status != "error" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(job.status, "error")
            self.assertNotIn("private", job.error)
            self.assertIsNone(remote.sign_in_job("other@example.com", first))
            remote.forget_sign_in_job("editor@example.com", first)
            self.assertIsNone(remote.sign_in_job("editor@example.com", first))


if __name__ == "__main__":
    unittest.main()
