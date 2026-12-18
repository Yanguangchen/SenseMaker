"""Public TikTok videos and their comments, read through a real browser.

TikTok offers no open API for this, so collection opens TikTok pages in Chrome:
a private Browserbase profile when Browserbase is configured, otherwise the
server's own Chromium. It reads the data TikTok's own page loads, never the
rendered layout where it can avoid it: the JSON embedded in each page and the
JSON responses of TikTok's feed and comment requests. Rendered comment text is
only a fallback. Searches and hashtags keep their top videos: those with the most
comments among their first results.

Captions, public counts and comment text are kept. Creator and commenter names,
profiles and pictures are not stored; a video's link still names its account,
because TikTok has no link without it. Video downloads are blocked to save
proxy traffic. Reading stops at a verification puzzle TikTok does not let the
browser pass, and the collection reports it instead of retrying.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import parse_qs, quote, unquote, urlsplit

from modules.signals import NON_CONTENT_TYPES

MAX_SOURCES = 20
MAX_SEARCH_TERM = 100
MAX_VIDEOS = 30
DEFAULT_VIDEOS = 10
MAX_COMMENTS = 200
DEFAULT_COMMENTS = 100
# Searches and hashtags look through this many times the videos asked for, up to MAX_CANDIDATES, and
# keep the ones with the most comments on TikTok.
CANDIDATES_PER_VIDEO = 3
MAX_CANDIDATES = 60
RANKED_KINDS = {"search", "tag"}
# Time allowed for each part of a source, generous enough for a slow page. TikTok's comment panel loads
# about COMMENT_PAGE comments at a time.
PAGE_LOAD_SECONDS = 45
FEED_SECONDS = 120
VIDEO_SECONDS = 25
COMMENT_PAGE = 20
COMMENT_PAGE_SECONDS = 6
RUN_SECONDS = 3 * 60 * 60  # The longest one collection runs.
RUN_MARGIN_SECONDS = 60  # Kept back at the end of a run, so its last source can finish cleanly.
MIN_SOURCE_SECONDS = 30  # A source is not started with less of the run left.
VERIFICATION_SECONDS = 45
PAUSE_SCALE = 1.0  # Tests shorten the human-like pauses between page actions.
NO_CAPTION = "(This TikTok video has no caption. Its comments are collected below.)"
SHORT_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}
SIGNED_IN_COOKIES = {"sessionid", "sessionid_ss", "sid_tt"}
# Chrome blocks these in the browser itself, so no request waits on this server.
BLOCKED_MEDIA = ["*/video/tos/*", "*mime_type=video*", "*.mp4*", "*.m4s*", "*.m3u8*"]
# The remote browser's window: desktop-sized, so TikTok's pages have room for their sign-in fields.
VIEWPORT = {"width": 1280, "height": 800}
# Chrome's own settings pages: the zoom levels saved for single sites, each with a button that
# removes it, and the default zoom for every site.
SAVED_ZOOMS_PAGE = "chrome://settings/content/zoomLevels"
DEFAULT_ZOOM_PAGE = "chrome://settings/appearance"
_REMOVE_SAVED_ZOOM = "zoom-levels cr-icon-button.icon-clear"
_DEFAULT_ZOOM = "settings-appearance-page #zoomLevel"
_HANDLE = re.compile(r"[A-Za-z0-9._]{1,24}")
_CODE = re.compile(r"[A-Za-z0-9]{5,20}")
_ID = re.compile(r"\d{6,25}")
_VERIFICATION = """() => Array.from(document.querySelectorAll(
    '[id^="captcha-verify"], [class*="captcha_verify"], [class*="captcha-verify"], #tiktok-verify-ele, [id*="secsdk-captcha"]'
)).some(node => {
    const box = node.getBoundingClientRect(), style = getComputedStyle(node);
    return box.width > 40 && box.height > 40 && style.display !== "none" && style.visibility !== "hidden";
})"""
_COMMENT_TEXT = '[data-e2e="comment-level-1"]'
_COMMENT_BUTTONS = ('[data-e2e="comment-icon"]', '[data-e2e="browse-comment-icon"]')
_EMBEDDED_JSON = """() => ["__UNIVERSAL_DATA_FOR_REHYDRATION__", "SIGI_STATE", "__NEXT_DATA__"]
    .map(id => document.getElementById(id)?.textContent || "").filter(Boolean)"""
_VIDEO_LINKS = """() => Array.from(document.querySelectorAll('a[href*="/video/"], a[href*="/photo/"]'), a => a.href)"""
_RENDERED_COMMENTS = """(selector) => Array.from(document.querySelectorAll(selector), node => node.innerText || "")"""
_SCROLL_COMMENTS = """(selector) => {
    const items = document.querySelectorAll(selector);
    const last = items[items.length - 1];
    if (!last) { window.scrollBy(0, 900); return 0; }
    last.scrollIntoView({block: "end"});
    // TikTok loads the next page of comments at the end of the panel, or of the page in other layouts.
    for (let node = last.parentElement; node && node !== document.body; node = node.parentElement) {
        if (node.scrollHeight > node.clientHeight + 4 && /(auto|scroll)/.test(getComputedStyle(node).overflowY)) {
            node.scrollTop = node.scrollHeight;
            return items.length;
        }
    }
    window.scrollTo(0, document.documentElement.scrollHeight);
    return items.length;
}"""

Progress = Callable[[int, int, str], None]
Partial = Callable[[list[dict[str, Any]]], None]
Activity = Callable[[str, str, int], None]
log = logging.getLogger(__name__)


class TikTokError(ValueError):
    """A message that is safe to show to the person collecting."""


class TikTokBlocked(TikTokError):
    """TikTok refused this page: a sign-in wall or a verification puzzle."""


# --- Links ------------------------------------------------------------------------------------

def search_url(term: str) -> str:
    return "https://www.tiktok.com/search/video?q=" + quote(term.strip(), safe="")


def normalize_tiktok_link(value: str) -> str:
    """Return the standard form of a TikTok video, account, hashtag, search or short link."""
    raw = str(value or "").strip()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").rstrip(".").lower()
        port = parts.port
    except ValueError:
        raise TikTokError("Enter a valid TikTok link.") from None
    if (parts.scheme not in {"http", "https"} or not (host == "tiktok.com" or host.endswith(".tiktok.com"))
            or parts.username is not None or parts.password is not None or port not in {None, 80, 443}
            or any(ord(c) <= 32 or ord(c) == 127 for c in raw) or "\\" in raw):
        raise TikTokError("Use a TikTok link, such as https://www.tiktok.com/@account/video/1234567890.")
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    if host in SHORT_HOSTS:
        if len(segments) == 1 and _CODE.fullmatch(segments[0]):
            return f"https://{host}/{segments[0]}/"
    elif segments and segments[0].startswith("@") and _HANDLE.fullmatch(segments[0][1:]):
        handle = segments[0].lower()
        if len(segments) == 1:
            return f"https://www.tiktok.com/{handle}"
        if len(segments) == 3 and segments[1] in {"video", "photo"} and _ID.fullmatch(segments[2]):
            return f"https://www.tiktok.com/{handle}/{segments[1]}/{segments[2]}"
    elif len(segments) == 2 and segments[0] == "t" and _CODE.fullmatch(segments[1]):
        return f"https://www.tiktok.com/t/{segments[1]}/"
    elif len(segments) == 2 and segments[0] == "tag" and 0 < len(segments[1]) <= MAX_SEARCH_TERM:
        tag = segments[1].strip().lstrip("#")
        if tag and not any(c.isspace() or c in "/?#" for c in tag):
            return "https://www.tiktok.com/tag/" + quote(tag, safe="")
    elif segments and segments[0] == "search":
        term = (parse_qs(parts.query).get("q") or [""])[0].strip()
        if 0 < len(term) <= MAX_SEARCH_TERM:
            return search_url(term)
    raise TikTokError("Use a TikTok video, account (@name), hashtag (/tag/…) or search link. "
                      "Live, music and other TikTok pages are not supported.")


def source_kind(url: str) -> str:
    parts = urlsplit(url)
    segments = [segment for segment in parts.path.split("/") if segment]
    if parts.hostname in SHORT_HOSTS or (segments and segments[0] == "t"):
        return "short"
    if len(segments) == 3 and segments[1] in {"video", "photo"}:
        return "video"
    if segments and segments[0] == "search":
        return "search"
    if segments and segments[0] == "tag":
        return "tag"
    return "account"


def parse_tiktok_sources(links: str, searches: str = "") -> tuple[list[str], list[str]]:
    """Each valid link or search term once, in order, and the lines that could not be used."""
    sources: list[str] = []
    invalid: list[str] = []
    for line in str(links or "").splitlines():
        if line.strip():
            try:
                sources.append(normalize_tiktok_link(line))
            except TikTokError:
                invalid.append(line.strip())
    for line in str(searches or "").splitlines():
        term = " ".join(line.split())
        if not term:
            continue
        if len(term) > MAX_SEARCH_TERM:
            invalid.append(term[:60] + "…")
        else:
            sources.append(search_url(term))
    return list(dict.fromkeys(sources)), invalid


def source_label(url: str) -> str:
    kind = source_kind(url)
    if kind == "search":
        return "Search: " + (parse_qs(urlsplit(url).query).get("q") or [""])[0]
    if kind == "tag":
        return "Hashtag: #" + unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    if kind == "account":
        return "Account: " + urlsplit(url).path.strip("/")
    return "Video: " + url


# --- TikTok's page data -----------------------------------------------------------------------

def _walk(payload: Any, limit: int = 200_000) -> Iterator[dict]:
    """Every object in a JSON document, without recursion limits on deep pages."""
    stack, seen = [payload], 0
    while stack and seen < limit:
        node = stack.pop()
        seen += 1
        if isinstance(node, dict):
            yield node
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))


def _video_id(item: dict) -> str:
    ident = str(item.get("id") or item.get("aweme_id") or "")
    return ident if _ID.fullmatch(ident) else ""


def is_video_item(item: Any) -> bool:
    """TikTok's web (itemStruct) and app (aweme) video shapes; not users, music or comments."""
    if not isinstance(item, dict) or not _video_id(item) or not isinstance(item.get("desc"), str):
        return False
    return (any(isinstance(item.get(key), dict) for key in ("stats", "statsV2", "statistics"))
            or isinstance(item.get("author"), (dict, str)))


def videos_in(payload: Any) -> list[dict]:
    found: dict[str, dict] = {}
    for node in _walk(payload):
        if is_video_item(node):
            found.setdefault(_video_id(node), node)
    return list(found.values())


def comments_in(payload: Any, video_id: str = "") -> list[tuple[str, str, str]]:
    """(video id, comment id, text) for top-level comments in a comment-list response."""
    found = []
    for node in _walk(payload):
        comments = node.get("comments")
        if not isinstance(comments, list):
            continue
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            ident, text = str(comment.get("cid") or ""), comment.get("text")
            owner = str(comment.get("aweme_id") or video_id or "")
            if ident and owner and isinstance(text, str) and text.strip():
                found.append((owner, ident, text.strip()))
    return found


def _count(*sources: Any, names: Iterable[str]) -> int | None:
    for stats in sources:
        if not isinstance(stats, dict):
            continue
        for name in names:
            value = stats.get(name)
            if isinstance(value, bool) or value is None:
                continue
            try:
                number = int(str(value).strip())
            except ValueError:
                continue
            if number >= 0:
                return number
    return None


def _handle(item: dict) -> str:
    author = item.get("author")
    if isinstance(author, dict):
        author = author.get("uniqueId") or author.get("unique_id")
    handle = str(author or "").strip().lstrip("@")
    return handle.lower() if _HANDLE.fullmatch(handle) else ""


def video_url(item: dict, fallback_handle: str = "") -> str:
    handle = _handle(item) or fallback_handle.lstrip("@").lower()
    if not handle or not _video_id(item):
        return ""
    kind = "photo" if isinstance(item.get("imagePost"), dict) or isinstance(item.get("image_post_info"), dict) else "video"
    return f"https://www.tiktok.com/@{handle}/{kind}/{_video_id(item)}"


def _published(item: dict) -> str:
    value = item.get("createTime", item.get("create_time"))
    try:
        seconds = int(str(value))
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat() if seconds > 0 else ""
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def video_record(item: dict, *, target_url: str, comments: list[str], comment_limit: int,
                 fallback_handle: str = "") -> dict[str, Any] | None:
    """One analyzable record per video: its caption, a comment sample and its public counts."""
    url = video_url(item, fallback_handle)
    caption = " ".join(str(item.get("desc") or "").split())
    comments = [text for text in comments if text][:comment_limit]
    if not url or not (caption or comments):
        return None
    stats = (item.get("statsV2"), item.get("stats"), item.get("statistics"))
    record: dict[str, Any] = {
        "url": url,
        "raw_text": caption or NO_CAPTION,
        "comments": comments,
        "comment_count": len(comments),
        "comment_sample_limit": comment_limit,
        "source_type": "tiktok_video",
        "platform": "tiktok",
        "tiktok_id": _video_id(item),
        "created_at": _published(item),
        "lang": str(item.get("textLanguage") or item.get("desc_language") or ""),
        "target_url": target_url,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }
    for key, names in (("reported_comment_count", ("commentCount", "comment_count")),
                       ("reported_view_count", ("playCount", "play_count")),
                       ("reported_share_count", ("shareCount", "share_count")),
                       ("reported_reaction_count", ("diggCount", "digg_count"))):
        value = _count(*stats, names=names)
        if value is not None:
            record[key] = value
    return record


def warning(target_url: str, message: str) -> dict[str, Any]:
    return {"url": target_url, "target_url": target_url, "source_type": "batch_warning", "raw_text": message,
            "comments": [], "comment_count": 0, "platform": "tiktok"}


def _video_parts(url: str) -> tuple[str, str]:
    """(account handle, video id) from a video page link, or empty strings."""
    try:
        segments = [segment for segment in urlsplit(url).path.split("/") if segment]
    except ValueError:
        return "", ""
    if len(segments) >= 3 and segments[0].startswith("@") and segments[1] in {"video", "photo"} \
            and _ID.fullmatch(segments[2]):
        return segments[0][1:].lower(), segments[2]
    return "", ""


def reported_comments(item: dict | None) -> int | None:
    """The number of comments TikTok reports for a video, if it gave one."""
    if not isinstance(item, dict):
        return None
    return _count(item.get("statsV2"), item.get("stats"), item.get("statistics"),
                  names=("commentCount", "comment_count"))


def most_commented(links: list[str], videos: dict[str, dict], limit: int) -> list[str]:
    """The `limit` video links with the most comments on TikTok, most first. Videos TikTok gave no count
    for come last, and videos with the same count keep the page's order."""
    def comments(link: str) -> int:
        count = reported_comments(videos.get(_video_parts(link)[1]))
        return -1 if count is None else count
    return sorted(links, key=comments, reverse=True)[:max(0, limit)]


def candidates(url: str, max_videos: int) -> int:
    """How many of a source's videos are found before choosing: searches and hashtags look further, then
    keep the videos with the most comments."""
    if source_kind(url) in RANKED_KINDS:
        return max(max_videos, min(max_videos * CANDIDATES_PER_VIDEO, MAX_CANDIDATES))
    return max_videos


def source_seconds(url: str, max_videos: int, max_comments: int) -> int:
    """The time one source may take: its first page, which can be slow or show a verification puzzle,
    then for searches, hashtags and accounts the scrolling, and each video's page and comments."""
    video = VIDEO_SECONDS + COMMENT_PAGE_SECONDS * -(-max(0, max_comments) // COMMENT_PAGE)
    first_page = PAGE_LOAD_SECONDS + VERIFICATION_SECONDS
    if source_kind(url) in {"video", "short"}:
        return first_page + video
    return first_page + FEED_SECONDS + max(0, max_videos) * video


# --- Reading pages ----------------------------------------------------------------------------

class PageData:
    """Videos and comments seen in a page's embedded JSON and in TikTok's own API responses."""

    def __init__(self) -> None:
        self.videos: dict[str, dict] = {}
        self.comments: dict[str, dict[str, str]] = {}
        self._pending: set[asyncio.Task] = set()
        self._inflight: set[Any] = set()

    def add(self, payload: Any, request_url: str = "") -> None:
        for item in videos_in(payload):
            self.videos.setdefault(_video_id(item), item)
        try:
            requested = (parse_qs(urlsplit(request_url).query).get("aweme_id") or [""])[0]
        except ValueError:
            requested = ""
        for owner, ident, text in comments_in(payload, requested):
            self.comments.setdefault(owner, {}).setdefault(ident, text)

    def watch(self, page: Any) -> None:
        page.on("request", self._on_request)
        page.on("requestfinished", self._on_request_done)
        page.on("requestfailed", self._on_request_done)
        page.on("response", self._on_response)

    @staticmethod
    def _is_api(url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        host = (parts.hostname or "").lower()
        return (host == "tiktok.com" or host.endswith(".tiktok.com")) and "/api/" in parts.path

    def _on_request(self, request: Any) -> None:
        if self._is_api(request.url):
            self._inflight.add(request)

    def _on_request_done(self, request: Any) -> None:
        self._inflight.discard(request)

    def _on_response(self, response: Any) -> None:
        if not self._is_api(response.url):
            return
        task = asyncio.ensure_future(self._read(response))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _read(self, response: Any) -> None:
        try:
            if response.status != 200:
                return
            payload = json.loads(await response.text())
        except Exception:
            return  # Redirects, aborted requests and non-JSON responses carry no data.
        self.add(payload, response.url)

    async def settle(self, seconds: float = 8) -> None:
        """Wait for TikTok's data requests in progress to finish and be read."""
        deadline = time.monotonic() + seconds
        while self._inflight and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        if self._pending:
            await asyncio.wait(list(self._pending), timeout=max(0.5, deadline - time.monotonic()))

    def comment_texts(self, video_id: str) -> list[str]:
        return list(self.comments.get(video_id, {}).values())


async def _pause(page: Any, low_ms: int, high_ms: int) -> None:
    await page.wait_for_timeout(random.randint(low_ms, high_ms) * PAUSE_SCALE)


async def _open_page(context: Any) -> tuple[Any, PageData]:
    page = await context.new_page()
    data = PageData()
    data.watch(page)
    try:
        cdp = await context.new_cdp_session(page)
        await cdp.send("Network.enable")
        await cdp.send("Network.setBlockedURLs", {"urls": BLOCKED_MEDIA})
    except Exception:
        log.info("TikTok video downloads could not be blocked in this browser")
    return page, data


async def _read_embedded(page: Any, data: PageData) -> None:
    try:
        documents = await page.evaluate(_EMBEDDED_JSON)
    except Exception:
        return
    for document in documents or []:
        try:
            data.add(json.loads(document[:8_000_000]))
        except ValueError:
            continue


async def _pass_checks(page: Any, *, seconds: float | None = None) -> None:
    """Wait while Browserbase solves a puzzle; report a sign-in wall or a puzzle that stays."""
    seconds = VERIFICATION_SECONDS if seconds is None else seconds
    if "/login" in urlsplit(page.url).path:
        raise TikTokBlocked("TikTok asked to sign in before showing this page. Sign in to TikTok in step 1, "
                            "then collect again.")
    deadline = time.monotonic() + seconds
    while True:
        try:
            visible = await page.evaluate(_VERIFICATION)
        except Exception:
            visible = False
        if not visible:
            return
        if time.monotonic() >= deadline:
            raise TikTokBlocked("TikTok showed a verification puzzle that was not solved automatically. Finish it by "
                                "hand in the TikTok window from step 1 (or tick Show the browser window when "
                                "running without Browserbase), then collect again.")
        await _pause(page, 1300, 1700)


async def _shrunk(page: Any) -> bool:
    """Whether a zoom level shrank the page's layout to under 90% of the window."""
    width = await page.evaluate("() => window.innerWidth")
    return 0 < width < VIEWPORT["width"] * 0.9


async def _stays_shrunk(page: Any) -> bool:
    """Whether the page is still shrunk a second later: the sign-in window's zoom extension resets
    a zoom as the page loads."""
    for _ in range(5):
        if not await _shrunk(page):
            return False
        await asyncio.sleep(0.2)
    return True


async def _open_settings(page: Any, url: str) -> None:
    """Open one of Chrome's own settings pages in `page`."""
    failed = asyncio.Event()

    def opened(frame: Any) -> None:
        if frame == page.main_frame and frame.url.startswith("chrome-error:"):
            failed.set()

    page.on("framenavigated", opened)
    try:
        await page.goto(url, timeout=10_000)
    except Exception:
        # Chrome puts an error page there a moment later, even over an earlier one. Let it open now,
        # or it would cut off the page's way back.
        try:
            await asyncio.wait_for(failed.wait(), 3)
        except Exception:
            pass
        raise
    finally:
        page.remove_listener("framenavigated", opened)


async def forget_saved_zooms(page: Any) -> int:
    """Remove every zoom level saved for a single site, on Chrome's own settings page.

    The profile is only used for TikTok, so a zoom saved in it is a mistake. This leaves `page` on the
    settings page and returns how many zoom levels it removed.
    """
    await _open_settings(page, SAVED_ZOOMS_PAGE)
    remove = page.locator(_REMOVE_SAVED_ZOOM)
    try:
        await remove.first.wait_for(timeout=5_000)  # The list fills in after the page opens.
    except Exception:
        return 0
    removed = 0
    for _ in range(20):
        count = await remove.count()
        if not count:
            break
        await remove.first.click(timeout=5_000)
        for _ in range(30):  # Up to 3 seconds for the list to drop it.
            if await remove.count() < count:
                break
            await asyncio.sleep(0.1)
        else:
            return removed  # Chrome kept it: stop rather than click the same button again.
        removed += 1
    return removed


async def reset_default_zoom(page: Any) -> str:
    """Set Chrome's default zoom for every site back to 100%, on Chrome's own settings page.

    A default zoom is not listed with the zoom levels saved for single sites. This leaves `page` on
    the settings page and returns the default zoom it found, as Chrome shows it (such as "300%").
    """
    await _open_settings(page, DEFAULT_ZOOM_PAGE)
    choice = page.locator(_DEFAULT_ZOOM)
    await choice.wait_for(timeout=5_000)
    found = await choice.evaluate("select => (select.selectedOptions[0] || {}).textContent || select.value")
    if await choice.input_value() != "1":  # The option for 100%.
        await choice.select_option("1")
    return found.strip()


@dataclass
class ZoomCheck:
    """What the zoom check found in a page and what it changed."""

    shrunk: bool = False  # A zoom shrank the page's layout.
    fixed: bool = False  # The page has the whole window again.
    seen: str = ""  # The page's and the window's sizes, for anyone working out why.
    steps: list[str] = field(default_factory=list)

    def details(self) -> str:
        return "; ".join(part for part in (self.seen, *self.steps) if part)


def _first_line(error: Exception) -> str:
    return (str(error).strip().splitlines() or [type(error).__name__])[0][:160]


_MEASURE = "() => [innerWidth, innerHeight, outerWidth, outerHeight, devicePixelRatio]"


async def _describe(page: Any) -> str:
    try:
        width, height, window_width, window_height, ratio = await page.evaluate(_MEASURE)
        return f"page {width}×{height} in a {window_width}×{window_height} window, pixel ratio {ratio:g}"
    except Exception:
        return ""


async def _reset_zooms(page: Any, steps: list[str]) -> None:
    try:
        steps.append(f"site zooms removed: {await forget_saved_zooms(page)}")
    except Exception as error:
        steps.append(f"site zooms not removed ({_first_line(error)})")
    try:
        found = await reset_default_zoom(page)
        steps.append(f"default zoom was {found}" + ("" if found == "100%" else ", set to 100%"))
    except Exception as error:
        steps.append(f"default zoom not reset ({_first_line(error)})")


async def check_zoom(page: Any) -> ZoomCheck:
    """Give the page the whole window again if a zoom saved in the browser profile shrank it.

    Chrome remembers a zoom level for each site, and a default zoom for every site, and Browserbase
    profiles keep both between sessions. Zoomed in far enough, TikTok lays its pages out in a sliver
    of the window and its sign-in fields disappear. Chrome's remote control has no command that resets
    a zoom, and key presses sent through it do not either. The sign-in window loads an extension that
    resets it as the page loads. Without it, the page visits Chrome's settings pages, resets the zoom
    there and opens again. The profile keeps the change.

    Chrome can instead be told to ignore the zoom with a phone-style window override, but it still
    scales clicks sent through remote control, as the live window sends them, by the zoom, so they
    land far from where they were aimed. The override also makes pages look partly like a phone's.
    A zoom that cannot be reset is therefore left as it is, and the check says what it found.
    """
    check = ZoomCheck()
    try:
        if urlsplit(page.url).scheme not in {"http", "https"} or not await _stays_shrunk(page):
            return check
        check.shrunk = True
        check.seen = await _describe(page)
        url = page.url
        await _reset_zooms(page, check.steps)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            if urlsplit(page.url).scheme not in {"http", "https"}:
                raise  # Still on Chrome's own page: nothing more is done to it.
        check.fixed = not await _shrunk(page)
    except Exception as error:
        check.steps.append(f"stopped: {_first_line(error)}")
    if check.fixed:
        log.info("Reset a zoom saved in the TikTok profile that shrank its pages")
    elif check.shrunk:
        log.warning("A zoom saved in the TikTok profile shrinks its pages and could not be reset: %s",
                    check.details())
    return check


async def undo_saved_zoom(page: Any) -> bool:
    """check_zoom, for callers that only need to know whether the page has the whole window now."""
    return (await check_zoom(page)).fixed


async def _goto(page: Any, url: str, data: PageData) -> None:
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_LOAD_SECONDS * 1000)
    except Exception:
        # A slow page can still hold its data; a page that never opened cannot.
        if not urlsplit(page.url).hostname:
            raise
    await undo_saved_zoom(page)
    await _pause(page, 1800, 2800)
    await _pass_checks(page)
    await _read_embedded(page, data)


async def _load_comments(page: Any, data: PageData, video_id: str, limit: int) -> list[str]:
    """Let TikTok's comment panel load pages of comments until the sample is full or stops growing."""
    if limit <= 0:
        return []
    await data.settle()
    if reported_comments(data.videos.get(video_id)) == 0:
        return []  # Nothing to load, or comments are turned off.
    if not data.comment_texts(video_id):
        for selector in _COMMENT_BUTTONS:
            button = page.locator(selector).first
            try:
                if await button.is_visible(timeout=800):
                    await button.click(timeout=2000)
                    await _pause(page, 1300, 1700)
                    break
            except Exception:
                continue
    stalled, previous = 0, -1
    while stalled < 3:
        await data.settle()
        count = len(data.comment_texts(video_id))
        if count >= limit:
            break
        stalled = stalled + 1 if count == previous else 0
        previous = count
        try:
            await page.evaluate(_SCROLL_COMMENTS, _COMMENT_TEXT)
        except Exception:
            break
        await _pause(page, 1200, 2000)
    texts = data.comment_texts(video_id)
    if not texts:
        try:
            rendered = await page.evaluate(_RENDERED_COMMENTS, _COMMENT_TEXT)
        except Exception:
            rendered = []
        texts = list(dict.fromkeys(" ".join(str(text).split()) for text in rendered if str(text).strip()))
    return texts[:limit]


async def _read_video(page: Any, data: PageData, url: str, *, target_url: str,
                      comment_limit: int) -> dict[str, Any] | None:
    await _goto(page, url, data)
    handle, video_id = _video_parts(page.url)
    if not video_id:
        handle, video_id = _video_parts(url)
    if not video_id:
        raise TikTokError("This TikTok link did not open a video.")
    await data.settle()
    item = data.videos.get(video_id)
    comments = await _load_comments(page, data, video_id, comment_limit)
    if item is None:
        await _read_embedded(page, data)
        item = data.videos.get(video_id)
    if item is None:
        raise TikTokError("TikTok did not return this video's details. It may be private, removed or "
                          "limited in this region.")
    record = video_record(item, target_url=target_url, comments=comments, comment_limit=comment_limit,
                          fallback_handle=handle)
    if record is None:
        raise TikTokError("This TikTok video has no caption or comments to collect.")
    return record


async def _feed_videos(page: Any, data: PageData, url: str, limit: int, activity: Callable[[str], None]) -> list[str]:
    """Video links from a search, hashtag or account page, scrolling until enough have loaded."""
    await _goto(page, url, data)
    found: dict[str, None] = {}
    stalled = 0
    for scroll in range(1, 40):
        await data.settle()
        before = len(found)
        for item in data.videos.values():
            if link := video_url(item):
                found.setdefault(link, None)
        try:
            links = await page.evaluate(_VIDEO_LINKS)
        except Exception:
            links = []
        for link in links or []:
            try:
                found.setdefault(normalize_tiktok_link(link), None)
            except TikTokError:
                continue
        found = {link: None for link in found if source_kind(link) == "video"}
        if len(found) >= limit:
            break
        stalled = stalled + 1 if len(found) == before else 0
        if stalled >= 3:
            break
        activity(f"Loading videos · scroll {scroll}")
        await page.mouse.wheel(0, random.randint(1400, 2400))
        await _pause(page, 1500, 2500)
        await _pass_checks(page, seconds=min(20, VERIFICATION_SECONDS))
    return list(found)[:limit]


async def collect_source(context: Any, url: str, *, max_videos: int, max_comments: int,
                         seen: set[str] | None = None,
                         on_record: Callable[[dict[str, Any]], None] | None = None,
                         on_activity: Callable[[str, int], None] | None = None) -> list[dict[str, Any]]:
    """Read one TikTok source. Records reach on_record as each video finishes."""
    seen = set() if seen is None else seen
    records: list[dict[str, Any]] = []

    def keep(record: dict[str, Any] | None) -> None:
        if record and record["url"] not in seen:
            seen.add(record["url"])
            records.append(record)
            if on_record:
                on_record(record)

    def activity(message: str) -> None:
        if on_activity:
            on_activity(message, len(records))

    page, data = await _open_page(context)
    try:
        if source_kind(url) in {"video", "short"}:
            activity("Opening video")
            keep(await _read_video(page, data, url, target_url=url, comment_limit=max_comments))
            return records
        activity("Opening TikTok")
        links = await _feed_videos(page, data, url, candidates(url, max_videos), activity)
        if not links:
            if "/login" in urlsplit(page.url).path:
                raise TikTokBlocked("TikTok asked to sign in before showing these videos. Sign in to TikTok in "
                                    "step 1, then collect again.")
            raise TikTokError("No TikTok videos were found on this page. Check the link or search terms.")
        if source_kind(url) in RANKED_KINDS:
            # The top videos for the search or hashtag: those with the most comments among its first
            # results, leaving out any an earlier source already collected.
            links = most_commented([link for link in links if link not in seen], data.videos, max_videos)
        for index, link in enumerate(links, 1):
            if link in seen:
                continue
            _, video_id = _video_parts(link)
            item = data.videos.get(video_id)
            if item is not None and max_comments <= 0:
                keep(video_record(item, target_url=url, comments=[], comment_limit=0))
                continue
            activity(f"Reading video {index} of {len(links)}")
            try:
                keep(await _read_video(page, data, link, target_url=url, comment_limit=max_comments))
            except TikTokBlocked:
                raise
            except TikTokError:
                continue  # Private, removed or empty videos are skipped.
            except Exception as exc:
                # One unavailable video must not end the rest of the search.
                log.info("TikTok video skipped (%s)", type(exc).__name__)
        return records
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def _local_context(stack: AsyncExitStack, playwright: Any, headless: bool) -> Any:
    try:
        browser = await playwright.chromium.launch(headless=headless)
    except Exception as exc:
        if "Executable doesn't exist" not in str(exc):
            raise
        browser = await playwright.chromium.launch(channel="chrome", headless=headless)
    stack.push_async_callback(browser.close)
    # Headless Chrome names itself in its user agent; present the same browser version as Chrome.
    major = str(browser.version).split(".")[0] or "131"
    agent = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
             f"Chrome/{major}.0.0.0 Safari/537.36")
    return await browser.new_context(user_agent=agent, locale="en-US", viewport={"width": 1280, "height": 900})


async def collect_tiktok(sources: list[str], *, max_videos: int = DEFAULT_VIDEOS,
                         max_comments: int = DEFAULT_COMMENTS, owner: str | None = None, headless: bool = True,
                         on_progress: Progress | None = None, on_results: Partial | None = None,
                         on_activity: Activity | None = None,
                         context_factory: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """Collect each source in turn, keeping finished videos if a later source fails or the run is cancelled.

    With an owner and Browserbase configured, pages open in that account's private
    Browserbase profile, which keeps any TikTok sign-in. Otherwise a local browser is used.
    """
    from playwright.async_api import async_playwright

    sources = list(dict.fromkeys(sources))[:MAX_SOURCES]
    max_videos = max(1, min(int(max_videos), MAX_VIDEOS))
    max_comments = max(0, min(int(max_comments), MAX_COMMENTS))
    budgets = [source_seconds(url, max_videos, max_comments) for url in sources]
    needed = sum(budgets) + RUN_MARGIN_SECONDS
    run_seconds = min(needed, RUN_SECONDS)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def publish() -> None:
        if on_results:
            on_results(list(rows))

    def record(row: dict[str, Any]) -> None:
        rows.append(row)
        publish()

    async with async_playwright() as playwright, AsyncExitStack() as stack:
        if context_factory is not None:
            context = await stack.enter_async_context(context_factory(playwright))
        elif owner:
            from modules.tiktok_remote import remote_tiktok_context
            outcome: dict[str, Any] = {}
            context = await stack.enter_async_context(
                remote_tiktok_context(playwright, owner, timeout_seconds=run_seconds, outcome=outcome))
            stack.push_async_callback(_note_sign_in, context, outcome)
        else:
            context = await _local_context(stack, playwright, headless)
        # A run that could need longer than RUN_SECONDS stops short of the remote browser's own limit,
        # which counts from before it opened. Otherwise each source's own limit is enough.
        deadline = time.monotonic() + run_seconds - RUN_MARGIN_SECONDS if needed > RUN_SECONDS else float("inf")
        for index, url in enumerate(sources):
            def activity(message: str, count: int, url: str = url) -> None:
                if on_activity:
                    on_activity(url, message, count)
            left = deadline - time.monotonic()
            try:
                if left < MIN_SOURCE_SECONDS:
                    raise TikTokError(f"Not collected: this collection reached its {RUN_SECONDS // 3600}-hour "
                                      "limit. Collect this source in another run.")
                async with asyncio.timeout(min(budgets[index], left)):
                    await collect_source(context, url, max_videos=max_videos, max_comments=max_comments,
                                         seen=seen, on_record=record, on_activity=activity)
            except TimeoutError:
                if left < budgets[index]:
                    rows.append(warning(url, f"This collection reached its {RUN_SECONDS // 3600}-hour limit "
                                             "while reading this source. Finished videos were kept."))
                else:
                    rows.append(warning(url, "This TikTok source took too long. Finished videos were kept. "
                                             "Try fewer videos or comments."))
            except TikTokError as exc:
                rows.append(warning(url, str(exc)))
            except Exception as exc:
                log.warning("TikTok source failed (%s)", type(exc).__name__)
                rows.append(warning(url, "This TikTok page could not be read. Finished videos were kept. "
                                         "Please try again."))
            publish()
            activity("Source finished", sum(1 for row in rows if row.get("target_url") == url
                                            and row.get("source_type") not in NON_CONTENT_TYPES))
            if on_progress:
                on_progress(index + 1, len(sources), url)
    return rows


async def tiktok_signed_in(context: Any) -> bool:
    try:
        cookies = await context.cookies(["https://www.tiktok.com"])
    except Exception:
        return False
    return any(cookie.get("name") in SIGNED_IN_COOKIES and cookie.get("value") for cookie in cookies)


async def _note_sign_in(context: Any, outcome: dict[str, Any]) -> None:
    """Keep the saved sign-in status true to the profile after each collection."""
    outcome["signed_in"] = await tiktok_signed_in(context)


def collection_summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    videos = [row for row in rows if row.get("source_type") not in NON_CONTENT_TYPES]
    return {"videos": len(videos), "comments": sum(int(row.get("comment_count") or 0) for row in videos),
            "warnings": len(rows) - len(videos)}


def estimate(sources: list[str], max_videos: int, max_comments: int) -> dict[str, int]:
    """Upper bounds shown before collecting: each video with comments opens its own page, and every
    source has its own time limit."""
    singles = sum(source_kind(url) in {"video", "short"} for url in sources)
    feeds = len(sources) - singles
    videos = singles + feeds * max_videos
    pages = singles + feeds * (1 + (max_videos if max_comments > 0 else 0))
    seconds = sum(source_seconds(url, max_videos, max_comments) for url in sources)
    return {"videos": videos, "comments": videos * max_comments, "pages": pages, "seconds": seconds}
