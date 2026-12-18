"""The TikTok collector reads TikTok's page data in a real browser, using fake TikTok pages.

Every request is answered by a local route, so nothing reaches TikTok. The pages
mimic TikTok's embedded JSON, its paged search and comment requests, a short-link
redirect, a verification puzzle and a sign-in wall.
"""

import asyncio
import json
import math
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from modules import tiktok, tiktok_remote
from modules.signals import NON_CONTENT_TYPES

VIDEO_FILE = "https://v16-webapp-prime.tiktok.com/video/tos/alisg/clip.mp4"


def item(ident, handle, desc, comments=7):
    return {
        "id": ident, "desc": desc, "createTime": 1765000000, "textLanguage": "th",
        "author": {"uniqueId": handle, "nickname": "Creator Private Name", "avatarThumb": "https://p16.example/a.jpg"},
        "stats": {"playCount": 1000, "diggCount": 12, "commentCount": comments, "shareCount": 3},
        "statsV2": {"playCount": "1234567", "diggCount": "890", "commentCount": str(comments), "shareCount": "45"},
        "music": {"id": "7000000000000000000", "title": "Original sound"},
    }


VIDEOS = {
    "7300000000000000001": item("7300000000000000001", "thai.news", "Border update #cambodia"),
    **{f"73000000000000001{n}": item(f"73000000000000001{n}", "oyoshi.fan", f"Oyoshi review {n}") for n in range(6)},
    "7300000000000000002": item("7300000000000000002", "quiet", "", comments=0),
}
COMMENTS = {ident: [f"{ident[-2:]} comment {n}" for n in range(7)] for ident in VIDEOS}


def video_page(ident):
    state = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": VIDEOS[ident]}}}}
    return f"""<html><body>
<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{json.dumps(state)}</script>
<video src="{VIDEO_FILE}" autoplay muted></video>
<div id="comments" style="height:240px;overflow:auto"></div>
<script>
const box = document.getElementById("comments");
let cursor = 0, loading = false, more = true;
async function load() {{
  if (loading || !more) return;
  loading = true;
  const reply = await fetch(`/api/comment/list/?aweme_id={ident}&cursor=${{cursor}}&count=3`);
  const data = await reply.json();
  for (const comment of data.comments) {{
    const line = document.createElement("p");
    line.dataset.e2e = "comment-level-1";
    line.style.height = "90px";
    line.textContent = comment.text;
    box.appendChild(line);
  }}
  cursor = data.cursor; more = data.has_more === 1; loading = false;
}}
box.addEventListener("scroll", () => {{ if (box.scrollTop + box.clientHeight >= box.scrollHeight - 5) load(); }});
if ({VIDEOS[ident]["stats"]["commentCount"]} > 0) load();
</script></body></html>"""


SEARCH_PAGE = """<html><body style="margin:0"><div id="grid"></div><script>
let offset = 0, more = true, loading = false;
async function load() {
  if (loading || !more) return;
  loading = true;
  const reply = await fetch(`/api/search/item/full/?keyword=oyoshi&offset=${offset}`);
  const data = await reply.json();
  for (const entry of data.item_list) {
    const link = document.createElement("a");
    link.href = `/@${entry.author.uniqueId}/video/${entry.id}`;
    link.textContent = entry.desc;
    link.style.cssText = "display:block;height:700px";
    document.getElementById("grid").appendChild(link);
  }
  offset += data.item_list.length; more = data.has_more; loading = false;
}
window.addEventListener("scroll", () => { if (innerHeight + scrollY >= document.body.scrollHeight - 50) load(); });
load();
</script></body></html>"""


class TikTokSite:
    """Answers every browser request like a small TikTok, recording what was asked for."""

    def __init__(self):
        self.requests = []
        self.search_items = [VIDEOS[f"73000000000000001{n}"] for n in range(6)]

    async def handle(self, route):
        url = route.request.url
        self.requests.append(url)
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        segments = [segment for segment in parts.path.split("/") if segment]
        if parts.hostname == "vm.tiktok.com":
            # Playwright does not route the target of an HTTP redirect, so redirect in the page.
            return await route.fulfill(content_type="text/html", body=(
                "<script>location.replace('https://www.tiktok.com/@thai.news/video/7300000000000000001?_r=1')"
                "</script>"))
        if parts.path == "/api/comment/list/":
            ident, cursor = query["aweme_id"][0], int(query["cursor"][0])
            page = COMMENTS[ident][cursor:cursor + 3]
            body = {"status_code": 0, "cursor": cursor + 3, "has_more": int(cursor + 3 < len(COMMENTS[ident])),
                    "comments": [{"cid": f"{ident}-{cursor + n}", "text": text, "aweme_id": ident, "digg_count": 2,
                                  "user": {"unique_id": "commenter_handle", "nickname": "Commenter Private Name"}}
                                 for n, text in enumerate(page)]}
            return await route.fulfill(json=body)
        if parts.path == "/api/search/item/full/":
            offset = int(query["offset"][0])
            return await route.fulfill(json={"status_code": 0, "has_more": offset + 3 < len(self.search_items),
                                             "item_list": self.search_items[offset:offset + 3]})
        if (parts.path == "/search/video" and query.get("q") == ["oyoshi"]) or parts.path == "/tag/oyoshi":
            return await route.fulfill(content_type="text/html", body=SEARCH_PAGE)
        if parts.path == "/search/video":
            return await route.fulfill(content_type="text/html",
                                       body="<script>location.replace('/login?redirect_url=search')</script>")
        if parts.path == "/login":
            return await route.fulfill(content_type="text/html", body="<h1>Log in to TikTok</h1>")
        if len(segments) == 3 and segments[0] == "@blocked":
            return await route.fulfill(content_type="text/html", body=(
                '<div id="captcha-verify-container" style="width:340px;height:300px">Drag the slider</div>'))
        if len(segments) == 3 and segments[1] == "video" and segments[2] in VIDEOS:
            return await route.fulfill(content_type="text/html", body=video_page(segments[2]))
        await route.fulfill(status=404, body="")

    def factory(self):
        @asynccontextmanager
        async def open_context(playwright):
            browser = await playwright.chromium.launch(headless=True)
            try:
                context = await browser.new_context()
                await context.route("**/*", self.handle)
                yield context
            finally:
                await browser.close()
        return open_context


class TikTokBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.site = TikTokSite()
        # Short pauses keep the browser tests fast; the reading steps are unchanged.
        self.waits = patch("modules.tiktok.PAUSE_SCALE", 0.05)
        self.waits.start()
        self.addCleanup(self.waits.stop)

    async def collect(self, sources, **options):
        progress, partial, activity = [], [], []
        rows = await tiktok.collect_tiktok(
            sources, context_factory=self.site.factory(), on_progress=lambda *args: progress.append(args),
            on_results=lambda rows: partial.append(rows), on_activity=lambda *args: activity.append(args), **options)
        return rows, progress, partial, activity

    async def test_video_link_keeps_caption_counts_and_paged_comments_without_people_or_video_downloads(self):
        source = "https://www.tiktok.com/@thai.news/video/7300000000000000001"
        rows, progress, partial, activity = await self.collect([source], max_comments=5)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["url"], source)
        self.assertEqual(row["raw_text"], "Border update #cambodia")
        self.assertEqual(row["comments"], [f"01 comment {n}" for n in range(5)])
        self.assertEqual((row["comment_count"], row["comment_sample_limit"]), (5, 5))
        self.assertEqual((row["reported_view_count"], row["reported_reaction_count"], row["reported_comment_count"],
                          row["reported_share_count"]), (1234567, 890, 7, 45))
        self.assertEqual((row["source_type"], row["platform"], row["target_url"]), ("tiktok_video", "tiktok", source))
        self.assertEqual(row["created_at"], "2025-12-06T05:46:40+00:00")
        stored = json.dumps(rows)
        for private in ("Creator Private Name", "Commenter Private Name", "commenter_handle", "avatarThumb"):
            self.assertNotIn(private, stored)
        self.assertNotIn(VIDEO_FILE, self.site.requests)
        self.assertEqual(progress, [(1, 1, source)])
        self.assertEqual(partial[-1], rows)
        self.assertIn((source, "Source finished", 1), activity)

    async def test_search_scrolls_until_enough_videos_and_opens_each_for_comments(self):
        source = tiktok.search_url("oyoshi")
        rows, *_ = await self.collect([source], max_videos=4, max_comments=2)
        self.assertEqual([row["url"] for row in rows],
                         [f"https://www.tiktok.com/@oyoshi.fan/video/73000000000000001{n}" for n in range(4)])
        self.assertTrue(all(len(row["comments"]) == 2 and row["target_url"] == source for row in rows))
        self.assertEqual(sum("offset=3" in url for url in self.site.requests), 1)  # The second results page loaded.

    async def test_searches_and_hashtags_keep_their_most_commented_videos(self):
        counts = [2, 40, 0, 15, 7, 30]
        self.site.search_items = [item(f"73000000000000001{n}", "oyoshi.fan", f"Oyoshi review {n}", comments=count)
                                  for n, count in enumerate(counts)]
        search, tag = tiktok.search_url("oyoshi"), "https://www.tiktok.com/tag/oyoshi"
        rows, *_ = await self.collect([search, tag], max_videos=2, max_comments=0)
        link = "https://www.tiktok.com/@oyoshi.fan/video/73000000000000001{}".format
        # Each looks through its first 6 results; the hashtag leaves out the search's videos.
        self.assertEqual([(row["url"], row["target_url"]) for row in rows],
                         [(link(1), search), (link(5), search), (link(3), tag), (link(4), tag)])
        self.assertEqual([row["reported_comment_count"] for row in rows], [40, 30, 15, 7])

    async def test_the_chosen_videos_are_opened_for_their_comments(self):
        self.site.search_items = [item(f"73000000000000001{n}", "oyoshi.fan", f"Oyoshi review {n}", comments=count)
                                  for n, count in enumerate([1, 9, 5])]
        rows, *_ = await self.collect([tiktok.search_url("oyoshi")], max_videos=1, max_comments=4)
        chosen = "https://www.tiktok.com/@oyoshi.fan/video/730000000000000011"
        self.assertEqual([(row["url"], row["comments"]) for row in rows], [(chosen, [f"11 comment {n}" for n in range(4)])])
        self.assertEqual([url for url in self.site.requests if "/video/73" in url], [chosen])

    async def test_search_without_comments_uses_results_without_opening_videos(self):
        rows, *_ = await self.collect([tiktok.search_url("oyoshi")], max_videos=3, max_comments=0)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["comments"] == [] and row["reported_view_count"] == 1234567 for row in rows))
        self.assertFalse([url for url in self.site.requests if "/video/73" in url])

    async def test_short_link_and_duplicate_sources_keep_one_canonical_record(self):
        canonical = "https://www.tiktok.com/@thai.news/video/7300000000000000001"
        rows, *_ = await self.collect(["https://vm.tiktok.com/ZMabc123/", canonical], max_comments=0)
        self.assertEqual([row["url"] for row in rows], [canonical])

    async def test_puzzle_and_sign_in_wall_are_reported_and_later_sources_still_run(self):
        puzzle = "https://www.tiktok.com/@blocked/video/7300000000000000099"
        walled = tiktok.search_url("private topic")
        good = "https://www.tiktok.com/@thai.news/video/7300000000000000001"
        with patch("modules.tiktok.VERIFICATION_SECONDS", 1):
            rows, progress, *_ = await self.collect([puzzle, walled, good], max_comments=0)
        warnings = [row for row in rows if row["source_type"] in NON_CONTENT_TYPES]
        self.assertEqual([row["target_url"] for row in warnings], [puzzle, walled])
        self.assertIn("verification puzzle", warnings[0]["raw_text"])
        self.assertIn("sign in", warnings[1]["raw_text"])
        self.assertEqual([row["url"] for row in rows if row not in warnings], [good])
        self.assertEqual([step[0] for step in progress], [1, 2, 3])

    async def test_video_without_caption_or_comments_is_reported_not_stored(self):
        source = "https://www.tiktok.com/@quiet/video/7300000000000000002"
        rows, *_ = await self.collect([source], max_comments=5)
        self.assertEqual([row["source_type"] for row in rows], ["batch_warning"])
        self.assertIn("no caption or comments", rows[0]["raw_text"])


# TikTok's sign-in page: a header, a scrolling middle with the form, and a sign-up bar and footer.
# When the window is short the middle shrinks to nothing, hiding the fields.
SIGN_IN_PAGE = """<!doctype html><body style="margin:0;height:100vh;display:flex;flex-direction:column">
<header style="height:80px">TikTok</header>
<main style="flex:1;min-height:0;overflow:auto"><h1>Log in</h1><div style="height:60px">Email or username</div>
<form><input name="username" placeholder="Email or username"><input type="password"><button>Log in</button></form>
</main><div style="height:70px">Don't have an account? Sign up</div><footer style="height:100px"></footer></body>"""
FIELD_SHOWN = """() => {
  const field = document.querySelector('input[name=username]').getBoundingClientRect();
  const box = document.querySelector('main').getBoundingClientRect();
  return field.height > 0 && field.top >= box.top && field.bottom <= box.bottom;
}"""


def zoomed_profile(test, host):
    """A browser profile with a 400% zoom saved for `host`, or for every site when host is None, as a
    Browserbase profile can have."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    os.makedirs(os.path.join(folder.name, "Default"))
    level = math.log(4) / math.log(1.2)
    if host:
        zoom = {"per_host_zoom_levels": {"x": {host: {"last_modified": "13380000000000000", "zoom_level": level}}}}
    else:
        zoom = {"default_zoom_level": {"x": level}}
    with open(os.path.join(folder.name, "Default", "Preferences"), "w") as preferences:
        json.dump({"partition": zoom}, preferences)
    return folder.name


def saved_zooms(profile):
    """The zoom levels other than 100% saved in a browser profile, by site, or as "default" for every site."""
    with open(os.path.join(profile, "Default", "Preferences")) as preferences:
        partition = json.load(preferences).get("partition", {})
    levels = {host: saved["zoom_level"] for host, saved in partition.get("per_host_zoom_levels", {}).get("x", {}).items()}
    levels["default"] = partition.get("default_zoom_level", {}).get("x", 0)
    return {where: level for where, level in levels.items() if abs(level) > 0.01}


LOOKS_LIKE_A_PHONE = "() => 'orientation' in window"  # What Chrome's phone-style override adds to pages.


class SavedZoomBrowserTests(unittest.IsolatedAsyncioTestCase):
    """A zoom level saved for tiktok.com in the browser profile, as in a Browserbase profile."""

    zoomed_host = "www.tiktok.com"

    async def asyncSetUp(self):
        from playwright.async_api import Error, async_playwright

        self.waits = patch("modules.tiktok.PAUSE_SCALE", 0.05)
        self.waits.start()
        self.addCleanup(self.waits.stop)
        self.profile = zoomed_profile(self, self.zoomed_host)
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        try:
            # Full Chromium, like Browserbase: the headless shell has no saved zoom levels or settings
            # pages. It also connects ahead to sites it is about to open, so a dead proxy keeps it off
            # the network.
            self.context = await self.playwright.chromium.launch_persistent_context(
                self.profile, channel="chromium", headless=True, no_viewport=True, args=["--window-size=1280,800"],
                proxy={"server": "http://127.0.0.1:9"})
        except Error:
            self.skipTest("Full Chromium is not installed for Playwright")
        self.addAsyncCleanup(self.context.close)
        await self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=SIGN_IN_PAGE))
        self.page = self.context.pages[0]

    async def test_sign_in_fields_hidden_by_a_saved_zoom_are_shown_again(self):
        await self.page.goto("https://www.tiktok.com/login/phone-or-email/email")
        self.assertLess(await self.page.evaluate("innerWidth"), 400)  # Zoomed: a sliver of the window.
        self.assertFalse(await self.page.evaluate(FIELD_SHOWN))
        self.assertTrue(await tiktok.undo_saved_zoom(self.page))
        self.assertEqual(self.page.url, "https://www.tiktok.com/login/phone-or-email/email")
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)
        self.assertTrue(await self.page.evaluate(FIELD_SHOWN))
        await self.page.goto("https://www.tiktok.com/login/qrcode")
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)  # It lasts across pages.
        self.assertFalse(await self.page.evaluate(LOOKS_LIKE_A_PHONE))  # Removed, not overridden.
        self.assertFalse(await tiktok.undo_saved_zoom(self.page))
        await self.context.close()  # Chrome writes the profile as it closes, and Browserbase then keeps it.
        self.assertEqual(saved_zooms(self.profile), {})

    async def test_collection_pages_get_the_whole_window_too(self):
        await tiktok._goto(self.page, tiktok.search_url("boycott"), tiktok.PageData())
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)
        # A phone-style override would show on the pages opened after it.
        await tiktok._goto(self.page, tiktok.search_url("protest"), tiktok.PageData())
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)
        self.assertFalse(await self.page.evaluate(LOOKS_LIKE_A_PHONE))

    async def test_clicks_from_the_live_window_reach_the_fields(self):
        # The live window sends clicks through remote control, in the page's own pixels.
        await self.page.goto("https://www.tiktok.com/login/phone-or-email/email")
        self.assertTrue(await tiktok.undo_saved_zoom(self.page))
        x, y = await self.page.evaluate("""() => {
          const box = document.querySelector('input[name=username]').getBoundingClientRect();
          return [box.x + box.width / 2, box.y + box.height / 2];
        }""")
        remote_control = await self.context.new_cdp_session(self.page)
        for kind in ("mousePressed", "mouseReleased"):
            await remote_control.send("Input.dispatchMouseEvent",
                                      {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1})
        self.assertEqual(await self.page.evaluate("document.activeElement.name"), "username")

    async def test_a_zoom_the_settings_page_cannot_remove_is_left_as_it_is(self):
        # As if the remote browser would not open Chrome's settings pages.
        with patch.object(tiktok, "SAVED_ZOOMS_PAGE", "chrome://no-such-page/"), \
                patch.object(tiktok, "DEFAULT_ZOOM_PAGE", "chrome://no-such-page/"):
            await self.page.goto("https://www.tiktok.com/login/qrcode")
            self.assertFalse(await tiktok.undo_saved_zoom(self.page))
        self.assertEqual(self.page.url, "https://www.tiktok.com/login/qrcode")
        self.assertLess(await self.page.evaluate("innerWidth"), 400)  # Still zoomed, but clicks still land.
        await self.page.goto("https://www.tiktok.com/login/phone-or-email/email")
        self.assertFalse(await self.page.evaluate(LOOKS_LIKE_A_PHONE))


class DefaultZoomBrowserTests(SavedZoomBrowserTests):
    """A default zoom for every site, which Chrome's list of zoom levels saved for sites does not show."""

    zoomed_host = None


# TikTok's "Verify it's really you" step, with each way a page can freeze the live window:
# app links (in the page, in a frame, or behind a redirect) and a passkey request. Email counts clicks.
VERIFY_PAGE = """<!doctype html><title>0</title><body><form><input name="username"></form>
<button id="app" onclick="location.href = 'snssdk1233://verify'">Open TikTok app</button>
<button id="frame" onclick="const f = document.createElement('iframe'); f.src = 'snssdk1233://verify';
  document.body.append(f)">Verify in the app</button>
<button id="passkey" onclick="navigator.credentials.get({publicKey: {challenge: new Uint8Array(32),
  timeout: 60000}}).catch(() => {})">Passkey</button>
<a id="redirect" href="/app-redirect">Continue in the app</a>
<button id="email" onclick="document.title = String(Number(document.title) + 1)">Email</button></body>"""


class SignInWindowBrowserCase(unittest.IsolatedAsyncioTestCase):
    """The sign-in window's own code in full Chromium, which shows Chrome's windows like Browserbase does.

    The pages come from a local server: Chrome only runs passkey requests on pages it fully trusts,
    such as localhost, and refuses them at once on pages a test answers for TikTok. The profile starts
    with the pages zoomed to 400%, which the window removes before anything else.
    """

    extension = False  # Whether the browser loads the zoom extension, as a Browserbase session that takes it.
    settings_open = True  # Whether Chrome's settings pages open, which Browserbase may not allow.

    async def asyncSetUp(self):
        from playwright.async_api import Error, async_playwright

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/app-redirect":
                    self.send_response(302)
                    self.send_header("Location", "snssdk1233://verify")
                    self.end_headers()
                    return
                body = VERIFY_PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        site = f"http://localhost:{server.server_address[1]}"
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.profile = zoomed_profile(self, "localhost")
        options = ["--window-size=1280,800"]
        if self.extension:
            folder = str(tiktok_remote.ZOOM_EXTENSION)
            options += [f"--disable-extensions-except={folder}", f"--load-extension={folder}"]
        try:
            # A dead proxy for everything but the local pages, so nothing can reach the internet.
            self.context = await self.playwright.chromium.launch_persistent_context(
                self.profile, channel="chromium", headless=True, no_viewport=True, args=options,
                proxy={"server": "http://127.0.0.1:9", "bypass": "localhost"})
        except Error:
            self.skipTest("Full Chromium is not installed for Playwright")
        self.addAsyncCleanup(self.context.close)
        self.outcome = {}

        @asynccontextmanager
        async def browserbase(playwright, email, *, timeout_seconds, outcome, on_ready, zoom_extension):
            self.outcome = outcome
            if zoom_extension:
                outcome["zoom_extension"] = "in the session" if self.extension else "refused (status 400)"
            on_ready("https://www.browserbase.com/devtools/private")
            yield self.context

        stand_in = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
        pages = {"email": f"{site}/login/phone-or-email/email", "qrcode": f"{site}/login/qrcode"}
        self.forget = AsyncMock(wraps=tiktok.forget_saved_zooms)
        patches = [("modules.tiktok_remote.remote_tiktok_context", browserbase),
                   ("modules.tiktok_remote.SIGN_IN_PAGES", pages),
                   ("modules.tiktok.forget_saved_zooms", self.forget),
                   ("playwright.async_api.async_playwright", MagicMock(return_value=stand_in))]
        if not self.settings_open:
            patches += [("modules.tiktok.SAVED_ZOOMS_PAGE", "chrome://no-such-page/"),
                        ("modules.tiktok.DEFAULT_ZOOM_PAGE", "chrome://no-such-page/")]
        for target, value in patches:
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.job = tiktok_remote.SignInJob()
        self.window = asyncio.create_task(tiktok_remote._sign_in("editor@example.com", self.job))
        self.addAsyncCleanup(self.close_window)
        while self.job.status != "waiting":
            await asyncio.sleep(0.05)
        self.page = self.context.pages[0]

    async def close_window(self):
        self.job.cancel.set()
        await asyncio.wait_for(self.window, 10)

    async def email_takes_clicks(self):
        before = int(await self.page.title())
        try:
            await self.page.click("#email", timeout=3000)
        except Exception:
            pass
        await asyncio.sleep(0.3)
        return int(await self.page.title()) == before + 1

    async def reopen(self):
        """Click the window's "Email or username sign-in" button and wait for the page."""
        self.job.show = "email"
        while self.job.show:
            await asyncio.sleep(0.05)
        await self.page.wait_for_selector("#email")


class SignInWindowBrowserTests(SignInWindowBrowserCase):
    async def test_window_removes_a_saved_zoom_so_clicks_land_where_aimed(self):
        # Removed on Chrome's settings page, with the app-link guard running there too, and then the
        # form opened again at the full window size.
        self.assertTrue(self.page.url.endswith("/login/phone-or-email/email"))
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)
        await self.reopen()  # A phone-style override would show on the pages opened after it.
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)
        self.assertFalse(await self.page.evaluate(LOOKS_LIKE_A_PHONE))
        self.assertTrue(await self.email_takes_clicks())

    async def test_app_links_and_passkeys_leave_the_page_usable(self):
        self.assertTrue(await self.email_takes_clicks())
        for button in ("app", "frame", "passkey"):
            with self.subTest(button):
                await self.reopen()  # Each check starts from a fresh page.
                await self.page.click(f"#{button}")
                await asyncio.sleep(1)
                self.assertTrue(await self.email_takes_clicks())

    async def test_page_buttons_unfreeze_a_window_stuck_behind_a_chrome_prompt(self):
        await self.page.click("#redirect")  # A redirect to the app: Chrome asks before the page can stop it.
        await asyncio.sleep(1)
        self.assertFalse(await self.email_takes_clicks())
        await self.reopen()
        self.assertTrue(await self.email_takes_clicks())


class ZoomExtensionSignInWindowBrowserTests(SignInWindowBrowserTests):
    """The same window with the zoom extension, where Chrome's settings pages do not open."""

    extension = True
    settings_open = False

    async def test_extension_resets_the_zoom_as_the_page_loads(self):
        self.assertEqual(await self.page.evaluate("innerWidth"), 1280)
        self.forget.assert_not_awaited()  # No trip to Chrome's settings pages.
        self.assertEqual(self.job.notice, "")
        await self.close_window()
        self.assertFalse(self.job.fresh_profile)
        await self.context.close()
        self.assertEqual(saved_zooms(self.profile), {})  # The profile keeps 100%.


class UnresettableZoomSignInWindowBrowserTests(SignInWindowBrowserCase):
    """No zoom extension, and Chrome's settings pages do not open."""

    settings_open = False

    async def test_window_says_what_it_found_and_replaces_the_profile_once_closed(self):
        self.assertLess(await self.page.evaluate("innerWidth"), 400)
        self.assertTrue(self.page.url.endswith("/login/phone-or-email/email"))
        notice = self.job.notice
        self.assertIn("could not undo it", notice)
        self.assertIn("new TikTok browser profile", notice)
        for found in ("page 320×", "in a 1280×800 window, pixel ratio 4", "zoom extension: refused (status 400)",
                      "site zooms not removed (", "default zoom not reset ("):
            self.assertIn(found, notice)
        self.assertTrue(await self.email_takes_clicks())  # Still zoomed, but clicks land where aimed.
        await self.close_window()
        self.assertTrue(self.job.fresh_profile)
        self.assertEqual((self.outcome["replace_profile"], self.outcome["signed_in"]), (True, False))


if __name__ == "__main__":
    unittest.main()
