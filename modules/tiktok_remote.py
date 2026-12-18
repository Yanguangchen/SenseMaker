"""Private Browserbase profiles for TikTok collection and optional TikTok sign-in.

Each approved Google account gets its own persistent Browserbase context for TikTok,
separate from its Facebook profile. The context keeps TikTok's cookies, including a
sign-in and any verification TikTok has accepted, so later collections look like a
returning visitor. Only the context ID and sign-in status reach Firestore. API keys,
connection URLs and cookies never do.

Sessions use Browserbase's residential proxy by default (TIKTOK_PROXY), solve the
captchas Browserbase supports, and record neither video nor logs.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from browserbase import AsyncBrowserbase, Browserbase, NotFoundError
from firebase_admin import firestore

from modules.config import get_setting
from modules.database import init_db
from modules.saved_links import library_owner_id
from modules.tiktok import VIEWPORT, TikTokError, ZoomCheck, check_zoom, tiktok_signed_in

PROFILE_COLLECTION = "sensemaker_tiktok_profiles"
SIGN_IN_SECONDS = 600
SIGN_IN_MINUTES = SIGN_IN_SECONDS // 60
CHECK_SECONDS = 2  # How often the window looks for a finished TikTok sign-in.
SETTLE_SECONDS = 2  # Wait for sign-in redirects to finish before saving.
CLOSE_SECONDS = 10
# The live window has no address bar, so the person switches between these with buttons.
# tiktok.com/login only lists sign-in methods; the email page has the username and password fields.
SIGN_IN_PAGES = {
    "email": "https://www.tiktok.com/login/phone-or-email/email",
    "qrcode": "https://www.tiktok.com/login/qrcode",
}
_FIRST_FIELD = 'form input:not([type="hidden"])'
# A Chrome extension the sign-in window's sessions load, which keeps each page at 100% zoom: a zoom
# saved in the profile can hide TikTok's sign-in fields, and Chrome's remote control cannot reset it.
ZOOM_EXTENSION = Path(__file__).with_name("tiktok_zoom_extension")
# Chrome's own windows open outside the page, where the live window's clicks cannot reach them,
# and the page ignores every click until someone answers them. Chrome opens one ("Open xdg-open?")
# when a page tries to open an app through a link such as snssdk1233: (the TikTok app) or mailto:.
# This stops those links before Chrome sees them: in the page, in links and in frames. It runs in
# every page in the sign-in window. Chrome's own pages (chrome:) open no app; the window uses its settings.
_APP_LINK_GUARD = """(() => {
  const web = new Set(["http:", "https:", "about:", "blob:", "data:", "javascript:", "chrome:"]);
  const opensApp = url => {
    try { return !web.has(new URL(url, location.href).protocol); } catch (error) { return false; }
  };
  if (window.navigation) {
    navigation.addEventListener("navigate", event => {
      if (event.cancelable && opensApp(event.destination.url)) event.preventDefault();
    });
  }
  const check = frame => { if (opensApp(frame.getAttribute("src") || "")) frame.remove(); };
  new MutationObserver(changes => {
    for (const change of changes) {
      if (change.target instanceof HTMLIFrameElement) check(change.target);
      for (const node of change.addedNodes) {
        if (node instanceof HTMLIFrameElement) check(node);
        else if (node.querySelectorAll) node.querySelectorAll("iframe").forEach(check);
      }
    }
  }).observe(document, {childList: true, subtree: true, attributes: true, attributeFilter: ["src"]});
})();"""
_OFF = {"off", "false", "0", "no", "none"}
_ON = {"", "on", "true", "1", "yes", "auto"}
_jobs: dict[tuple[str, str], "SignInJob"] = {}
_jobs_lock = threading.Lock()
log = logging.getLogger(__name__)


def remote_tiktok_configured() -> bool:
    return bool(get_setting("BROWSERBASE_API_KEY"))


def tiktok_proxies() -> bool | list[dict[str, Any]] | None:
    """TIKTOK_PROXY: on (default), off, or a two-letter country code such as TH or KH."""
    value = str(get_setting("TIKTOK_PROXY") or "").strip()
    if value.lower() in _OFF:
        return None
    if value.lower() in _ON:  # Checked first: "on" is also two letters.
        return True
    if re.fullmatch(r"[A-Za-z]{2}", value):
        return [{"type": "browserbase", "geolocation": {"country": value.upper()}}]
    log.warning("TIKTOK_PROXY is not on, off or a two-letter country code; using the default proxy")
    return True


def session_options(context_id: str, timeout_seconds: int) -> dict[str, Any]:
    browser_settings: dict[str, Any] = {
        "context": {"id": context_id, "persist": True},
        "record_session": False, "log_session": False, "solve_captchas": True,
        "viewport": dict(VIEWPORT),
    }
    if str(get_setting("TIKTOK_VERIFIED_BROWSER") or "").strip().lower() in _ON - {""}:
        browser_settings["verified"] = True  # Browserbase's Verified browser, on plans that include it.
    options: dict[str, Any] = {"api_timeout": timeout_seconds + 15, "browser_settings": browser_settings}
    proxies = tiktok_proxies()
    if proxies:
        options["proxies"] = proxies
    return options


def zoom_extension_zip() -> bytes:
    """The zoom extension as the zip file Browserbase takes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(ZOOM_EXTENSION.iterdir()):
            archive.write(path, path.name)
    return buffer.getvalue()


def _profile_ref(email: str):
    return init_db().collection(PROFILE_COLLECTION).document(library_owner_id(email))


def tiktok_sign_in_status(email: str) -> dict[str, Any]:
    """Whether this account's TikTok profile was signed in when last used."""
    if not remote_tiktok_configured():
        return {"signed_in": False, "busy": False}
    record = _profile_ref(email).get(timeout=15).to_dict() or {}
    return {"signed_in": bool(record.get("signed_in") and record.get("context_id")),
            "busy": record.get("busy_until", 0) > time.time()}


def _check_available(record: dict) -> None:
    if record.get("busy_until", 0) > time.time():
        raise TikTokError("TikTok is already open in another sign-in or collection. Finish that task, "
                          "or wait a few minutes and try again.")


def _ensure_profile(email: str) -> str:
    """Reuse the account's context; replace it only when Browserbase no longer has it."""
    ref = _profile_ref(email)
    record = ref.get(timeout=15).to_dict() or {}
    old_context_id = record.get("context_id")
    _check_available(record)
    with Browserbase(api_key=get_setting("BROWSERBASE_API_KEY"), max_retries=0, timeout=20) as bb:
        if old_context_id:
            try:
                bb.contexts.retrieve(old_context_id)
                return old_context_id
            except NotFoundError:
                log.warning("Saved TikTok browser context was not found; creating a new profile")
        context = bb.contexts.create()

        @firestore.transactional
        def save(transaction):
            current = ref.get(transaction=transaction).to_dict() or {}
            _check_available(current)
            if current.get("context_id") != old_context_id:
                if current.get("context_id"):
                    return current["context_id"]
                raise TikTokError("TikTok's saved browser profile changed. Please try again.")
            transaction.set(ref, {"context_id": context.id, "signed_in": False, "signed_in_at": 0}, merge=True)
            return context.id

        saved = None
        try:
            saved = save(init_db().transaction())
            return saved
        finally:
            if saved != context.id:
                try:
                    bb.contexts.delete(context.id)
                except Exception:
                    log.warning("Unused TikTok browser context could not be removed")


def _acquire(email: str, seconds: int) -> tuple[str, str]:
    """One sign-in or collection per profile, across browser tabs and hosted containers."""
    context_id = _ensure_profile(email)
    ref = _profile_ref(email)
    lease = uuid4().hex

    @firestore.transactional
    def acquire(transaction):
        record = ref.get(transaction=transaction).to_dict() or {}
        _check_available(record)
        if record.get("context_id") != context_id:
            raise TikTokError("TikTok's saved browser profile changed. Please try again.")
        transaction.update(ref, {"lease": lease, "busy_until": time.time() + seconds + 30})

    acquire(init_db().transaction())
    return context_id, lease


def _delete_browser_profile(context_id: str) -> None:
    with Browserbase(api_key=get_setting("BROWSERBASE_API_KEY"), max_retries=0, timeout=20) as bb:
        try:
            bb.contexts.delete(context_id)
        except NotFoundError:
            pass


def _release(email: str, lease: str, outcome: dict[str, Any]) -> None:
    """Unlock the profile and save its sign-in status.

    outcome["replace_profile"] asks for a new browser profile next time, if this one is not signed in.
    """
    ref = _profile_ref(email)

    @firestore.transactional
    def release(transaction) -> str:
        record = ref.get(transaction=transaction).to_dict() or {}
        if record.get("lease") != lease:
            return ""  # A stale worker must not unlock or relabel a newer task's profile.
        updates: dict[str, Any] = {"lease": "", "busy_until": 0}
        if "signed_in" in outcome:
            updates["signed_in"] = bool(outcome["signed_in"])
            if outcome["signed_in"] and not record.get("signed_in"):
                updates["signed_in_at"] = time.time()
        replaced = ""
        if outcome.get("replace_profile") and outcome.get("signed_in") is False:
            replaced = record.get("context_id") or ""
            updates["context_id"] = ""  # The next task creates a new profile.
        transaction.update(ref, updates)
        return replaced

    replaced = release(init_db().transaction())
    if replaced:
        try:
            _delete_browser_profile(replaced)
        except Exception:
            log.warning("A replaced TikTok browser profile could not be deleted at Browserbase")


def safe_error(exc: Exception) -> str:
    if isinstance(exc, TikTokError):
        return str(exc)
    status = getattr(exc, "status_code", 0)
    if status in {402, 429}:
        return ("The Browserbase usage or concurrency limit has been reached. Please try again later "
                "or check your Browserbase plan.")
    if status in {400, 403} and tiktok_proxies():
        return ("Browserbase could not start a TikTok browser with a proxy. Check that your Browserbase plan "
                "includes proxies, or ask an administrator to set TIKTOK_PROXY=off.")
    log.error("Remote TikTok browser failed (%s, status=%s)", type(exc).__name__, status or "unknown")
    return "TikTok's remote browser could not connect. Please try again."


def _failure(exc: Exception) -> str:
    """A provider error in brief, without its message, which can hold connection details."""
    status = getattr(exc, "status_code", 0)
    return f"status {status}" if status else type(exc).__name__


async def _upload_zoom_extension(bb: Any, outcome: dict[str, Any]) -> str:
    """Upload the zoom extension for one session: its ID, or "" if Browserbase did not take it."""
    try:
        extension = await bb.extensions.create(
            file=("sensemaker-page-zoom.zip", zoom_extension_zip(), "application/zip"))
        return extension.id
    except Exception as exc:
        outcome["zoom_extension"] = f"not uploaded ({_failure(exc)})"
        log.warning("Browserbase did not take the TikTok page zoom extension (%s)", _failure(exc))
        return ""


async def _start_session(bb: Any, options: dict[str, Any], extension_id: str, outcome: dict[str, Any]) -> Any:
    """Start a session with the zoom extension, or without it if Browserbase refuses it."""
    if extension_id:
        try:
            session = await bb.sessions.create(**options, extension_id=extension_id)
        except Exception as exc:
            if getattr(exc, "status_code", 0) in {402, 429}:
                raise  # A usage limit refuses a session without the extension too.
            outcome["zoom_extension"] = f"refused ({_failure(exc)})"
            log.warning("Browserbase did not start a TikTok session with the page zoom extension (%s)",
                        _failure(exc))
        else:
            outcome["zoom_extension"] = "in the session"
            return session
    return await bb.sessions.create(**options)


@asynccontextmanager
async def remote_tiktok_context(playwright: Any, email: str, *, timeout_seconds: int,
                                outcome: dict[str, Any] | None = None, on_ready=None,
                                zoom_extension: bool = False):
    """The account's TikTok browser profile, saved and unlocked however the task ends.

    Set outcome["signed_in"] inside the block to update the saved sign-in status. With zoom_extension,
    the session also loads the zoom extension if Browserbase takes it, and outcome["zoom_extension"]
    says how that went.
    """
    if not remote_tiktok_configured():
        raise TikTokError("TikTok's remote browser is not configured yet.")
    outcome = {} if outcome is None else outcome
    lease = extension_id = ""
    browser = session = None
    try:
        context_id, lease = await asyncio.to_thread(_acquire, email, timeout_seconds)
        async with AsyncBrowserbase(api_key=get_setting("BROWSERBASE_API_KEY"), max_retries=0, timeout=20) as bb:
            try:
                if zoom_extension:
                    extension_id = await _upload_zoom_extension(bb, outcome)
                session = await _start_session(bb, session_options(context_id, timeout_seconds), extension_id,
                                               outcome)
                browser = await playwright.chromium.connect_over_cdp(session.connect_url, timeout=30_000)
                context = browser.contexts[0]
                if on_ready:
                    links = await bb.sessions.debug(session.id)
                    url = links.debugger_fullscreen_url
                    parsed = urlsplit(url)
                    if parsed.scheme != "https" or parsed.hostname not in {"www.browserbase.com", "browserbase.com"}:
                        raise TikTokError("The TikTok sign-in window could not be opened. Please try again.")
                    on_ready(url)
                yield context
            finally:
                try:
                    if browser:
                        try:
                            await asyncio.wait_for(browser.close(), timeout=CLOSE_SECONDS)
                        except Exception:
                            pass  # Releasing the provider session below also ends a stalled browser.
                finally:
                    if session:
                        try:
                            await bb.sessions.update(session.id, status="REQUEST_RELEASE")
                        except Exception:
                            pass
                        # Browserbase saves profile changes shortly after the session closes.
                        await asyncio.sleep(3)
                    if extension_id:
                        try:
                            await bb.extensions.delete(extension_id)
                        except Exception:
                            log.warning("The TikTok page zoom extension could not be removed from Browserbase")
    except Exception as exc:
        raise TikTokError(safe_error(exc)) from None
    finally:
        if lease:
            await asyncio.to_thread(_release, email, lease, outcome)


def forget_tiktok_profile(email: str) -> None:
    """Sign out by deleting the account's TikTok browser profile and its saved status."""
    ref = _profile_ref(email)
    record = ref.get(timeout=15).to_dict() or {}
    _check_available(record)
    if record.get("context_id"):
        _delete_browser_profile(record["context_id"])
    ref.delete()


@dataclass
class SignInJob:
    status: str = "starting"
    live_url: str = ""
    error: str = ""
    notice: str = ""
    signed_in: bool = False
    timed_out: bool = False
    closes_at: float = 0  # Wall-clock time the window closes by itself.
    show: str = ""  # A SIGN_IN_PAGES key the person asked the window to open.
    fresh_profile: bool = False  # A zoom the window could not undo: the next window gets a new profile.
    finish: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)
    finished_at: float = 0


def sign_in_job(email: str, job_id: str) -> SignInJob | None:
    with _jobs_lock:
        return _jobs.get((library_owner_id(email), job_id))


def forget_sign_in_job(email: str, job_id: str) -> None:
    with _jobs_lock:
        _jobs.pop((library_owner_id(email), job_id), None)


async def _confirmed_sign_in(context: Any) -> bool:
    """TikTok's session cookie, still there a moment later so a sign-in redirect has finished."""
    if not await tiktok_signed_in(context):
        return False
    await asyncio.sleep(SETTLE_SECONDS)
    return await tiktok_signed_in(context)


async def _turn_off_passkey_window(page: Any) -> None:
    """Keep a passkey request from opening Chrome's passkey window, which would freeze the page.

    In Chrome's WebAuthn test mode a passkey request just waits, so the person can go back and
    choose another way to verify. A passkey on their own device could not be used here anyway.
    """
    try:
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("WebAuthn.enable", {"enableUI": False})
    except Exception:
        log.info("Passkey requests could not be kept out of the TikTok sign-in window")


def _zoom_notice(check: ZoomCheck, extension: str, fresh_profile: bool) -> str:
    """What the window says when TikTok's page stays zoomed in, with what it found for support."""
    details = "; ".join(part for part in (check.seen, extension and f"zoom extension: {extension}", *check.steps)
                        if part).replace("`", "'")
    notice = ("TikTok's page opened zoomed in and this window could not undo it, so TikTok's sign-in fields "
              "may not show.")
    if fresh_profile:
        notice += (" Click **Close window**, then open the TikTok window again: it will start with a new TikTok "
                   "browser profile.")
    return (f"{notice} If the page stays zoomed in, send a screenshot of this message to your SenseMaker "
            f"administrator. Details: `{details}`")


async def _sign_in(email: str, job: SignInJob) -> None:
    from playwright.async_api import Error as BrowserError, async_playwright

    outcome: dict[str, Any] = {}
    async with async_playwright() as playwright:
        async with remote_tiktok_context(playwright, email, timeout_seconds=SIGN_IN_SECONDS + 30, outcome=outcome,
                                         on_ready=lambda url: setattr(job, "live_url", url),
                                         zoom_extension=True) as context:
            await context.add_init_script(_APP_LINK_GUARD)
            page = context.pages[0] if context.pages else await context.new_page()
            prepared = None
            # A profile that is already signed in opened the window for a puzzle or another account,
            # so only a new sign-in saves and closes the window by itself.
            watch = not await tiktok_signed_in(context)
            zoom_notice = ""

            def report(check: ZoomCheck) -> None:
                nonlocal zoom_notice
                if check.shrunk and not check.fixed:
                    # The zoom may be kept in the profile, and would hide the fields in every window:
                    # a profile that is not signed in is replaced when this window closes.
                    outcome["replace_profile"] = watch
                    job.notice = zoom_notice = _zoom_notice(check, outcome.get("zoom_extension", ""), watch)
                elif not check.shrunk and not check.steps:  # Measured at full width.
                    outcome.pop("replace_profile", None)
                    if zoom_notice and job.notice == zoom_notice:
                        job.notice = zoom_notice = ""

            async def show(name: str) -> None:
                nonlocal page, prepared
                if page.is_closed():
                    pages = [candidate for candidate in context.pages if not candidate.is_closed()]
                    page = pages[0] if pages else await context.new_page()
                if page is not prepared:
                    await _turn_off_passkey_window(page)
                    prepared = page
                try:
                    # A blank page first closes any window Chrome left open over the page; reloading
                    # or opening another TikTok page would not, and the page would stay frozen.
                    await page.goto("about:blank", timeout=10_000)
                    await page.goto(SIGN_IN_PAGES[name], wait_until="domcontentloaded", timeout=30_000)
                    report(await check_zoom(page))
                    if name == "email":
                        # Bring the fields into view even if TikTok still lays the form out in a short box.
                        await page.wait_for_selector(_FIRST_FIELD, state="attached", timeout=8_000)
                        await page.evaluate(
                            "selector => document.querySelector(selector)?.scrollIntoView({block: 'center'})",
                            _FIRST_FIELD)
                except BrowserError:
                    pass  # The person can finish a slow page load in the live window.

            await show("email")
            job.status = "waiting"
            job.closes_at = time.time() + SIGN_IN_SECONDS
            deadline = time.monotonic() + SIGN_IN_SECONDS
            next_check = time.monotonic() + CHECK_SECONDS
            while time.monotonic() < deadline:
                if job.cancel.is_set():
                    break  # Closing is not a failure: the profile keeps any puzzle or sign-in finished so far.
                if not context.browser.is_connected():
                    raise TikTokError("The TikTok sign-in window disconnected. Open it again to continue.")
                if job.show:
                    requested, job.show = job.show, ""
                    if requested in SIGN_IN_PAGES:
                        await show(requested)
                due = time.monotonic() >= next_check
                if due:
                    next_check = time.monotonic() + CHECK_SECONDS
                asked = job.finish.is_set()
                if asked or (watch and due):
                    if asked:
                        job.status = "checking"
                        job.notice = ""
                    if await _confirmed_sign_in(context):
                        job.finish.clear()
                        outcome["signed_in"] = job.signed_in = True
                        job.status = "saving"
                        job.live_url = ""
                        return
                    if asked:
                        job.finish.clear()
                        job.notice = ("TikTok has not confirmed sign-in yet. Finish signing in or any puzzle in "
                                      "the window, then click Save TikTok sign-in again.")
                        job.status = "waiting"
                await asyncio.sleep(0.5)
            else:
                job.timed_out = True
            # Closed or out of time: keep whatever was finished and record whether TikTok is signed in.
            outcome["signed_in"] = job.signed_in = await tiktok_signed_in(context)
            job.fresh_profile = bool(outcome.get("replace_profile")) and not job.signed_in
            job.status = "saving"
            job.live_url = ""


def start_sign_in(email: str) -> str:
    owner = library_owner_id(email)
    with _jobs_lock:
        for key, value in list(_jobs.items()):
            if value.finished_at and time.time() - value.finished_at > 600:
                _jobs.pop(key)
            elif key[0] == owner and value.status not in {"complete", "error"}:
                return key[1]
        job_id, job = uuid4().hex, SignInJob()
        _jobs[(owner, job_id)] = job

    def run() -> None:
        try:
            asyncio.run(_sign_in(email, job))
            job.status = "complete"
        except Exception as exc:
            job.error = safe_error(exc)
            job.status = "error"
        finally:
            job.live_url = ""
            job.finished_at = time.time()

    threading.Thread(target=run, name="tiktok-sign-in", daemon=True).start()
    return job_id
