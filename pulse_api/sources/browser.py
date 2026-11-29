"""Headless-browser fetcher for Cloudflare-challenged sites (Bandsintown).

Bandsintown fronts artist pages with Cloudflare's *managed* challenge. Plain
HTTP, browser headers, TLS impersonation and stock headless Chromium all get
a 403. What works (tested 2026-11-23): run the page in headless Chromium,
intercept Turnstile's render() to capture the challenge params, have 2captcha
solve them (~10 s, ~$0.0015), hand the token to the page's callback. The
clearance is tied to the browser session (TLS fingerprint), so all fetches
happen in that session — one solve then carries across hundreds of pages.

One session per process, created lazily, closed by `close_session()` at the
end of a sync run. Requires `playwright` + Chromium and TWO_CAPTCHA_API_KEY;
without them `fetch_html` raises SourceError so the source logs an error
rather than a fake zero.
"""

import asyncio
import json
import logging
import time

import httpx

from pulse_api.config import settings
from pulse_api.sources.base import SourceError

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TWO_CAPTCHA = "https://api.2captcha.com"
SOLVE_TIMEOUT_S = 120
PACE_S = 3.0                     # polite gap between page loads
MAX_CONSECUTIVE_FAILURES = 5
ROTATE_EVERY = 60                # fresh context+cookies every N loads (clearance throttles ~100)

# Captures Cloudflare's Turnstile params and stashes the page callback.
_TURNSTILE_HOOK = """
(() => {
  const i = setInterval(() => {
    if (window.turnstile) {
      clearInterval(i);
      window.turnstile.render = (el, params) => {
        window.__tsParams = { sitekey: params.sitekey, action: params.action,
                              cData: params.cData, chlPageData: params.chlPageData,
                              userAgent: navigator.userAgent };
        window.tsCallback = params.callback;
        return 'intercepted';
      };
    }
  }, 10);
})();
"""


class BrowserSession:
    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._page = None
        self._lock = asyncio.Lock()
        self.solves = 0
        self.consecutive_failures = 0
        self.loads = 0
        self._rotated_on_failure = False

    async def _ensure(self) -> None:
        if self._page is not None:
            return
        if not settings.two_captcha_api_key:
            raise SourceError("TWO_CAPTCHA_API_KEY not set — cannot pass Cloudflare challenge")
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:
            raise SourceError("playwright not installed — cannot run browser fetch") from e
        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.launch(
                headless=True, channel="chromium",
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as e:
            raise SourceError(f"Chromium launch failed (run `playwright install chromium`): {e}") from e
        await self._new_context()
        logger.info("Browser: Chromium session started")

    async def _new_context(self) -> None:
        """Fresh context = fresh cookies/clearance. Used on start and rotation."""
        for ctx in list(self._browser.contexts):
            try:
                await ctx.close()
            except Exception:
                pass
        ctx = await self._browser.new_context(
            user_agent=UA, locale="en-GB", viewport={"width": 1366, "height": 768},
        )
        await ctx.add_init_script(_TURNSTILE_HOOK)
        self._page = await ctx.new_page()
        self.loads = 0

    async def _new_page(self):
        """Replace the page (a failed navigation leaves the old one unusable)."""
        if self._page is not None:
            try:
                await self._page.close()
            except Exception:
                pass
        ctx = self._browser.contexts[0]
        self._page = await ctx.new_page()

    async def fetch_html(self, url: str, *, timeout_ms: int = 60_000) -> tuple[int, str]:
        """Load *url*, solving a Cloudflare challenge if one appears. Returns (status, html).

        One retry on a fresh page after a navigation failure. After
        MAX_CONSECUTIVE_FAILURES in a row the session is treated as blocked
        and every further call fails fast — so a block shows up in the health
        table as one clear error per artist instead of a 10-minute hammering.
        """
        async with self._lock:
            if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                raise SourceError(
                    f"browser session blocked ({self.consecutive_failures} consecutive failures) — skipping"
                )
            await self._ensure()
            if self.loads >= ROTATE_EVERY:
                logger.info("Browser: rotating context after %d loads", self.loads)
                await self._new_context()
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    result = await self._load(url, timeout_ms)
                    self.loads += 1
                    self.consecutive_failures = 0
                    self._rotated_on_failure = False
                    await asyncio.sleep(PACE_S)
                    return result
                except SourceError:
                    raise
                except Exception as e:
                    last_err = e
                    logger.warning("Browser: load failed (%s) attempt %d: %s",
                                   url.rsplit("/", 1)[-1], attempt + 1, str(e).split("\n")[0][:100])
                    await self._new_page()
                    await asyncio.sleep(3)
            self.consecutive_failures += 1
            if self.consecutive_failures == 2 and not self._rotated_on_failure:
                # Bandsintown throttles per clearance cookie, not per IP — a fresh
                # context with a new challenge solve usually clears it.
                logger.info("Browser: repeated failures — rotating context")
                self._rotated_on_failure = True
                await self._new_context()
            raise SourceError(f"browser navigation failed: {str(last_err).split(chr(10))[0][:120]}")

    async def _load(self, url: str, timeout_ms: int) -> tuple[int, str]:
        page = self._page
        try:
            await page.evaluate("() => { window.__tsParams = null; window.tsCallback = null; }")
        except Exception:
            pass
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        status = resp.status if resp else 0
        title = (await page.title()).lower()
        if "just a moment" in title or "attention required" in title:
            await self._solve(url)
            status = 200
            await page.wait_for_timeout(1000)
        return status, await page.content()

    async def _solve(self, url: str) -> None:
        page = self._page
        params = None
        for _ in range(40):
            params = await page.evaluate("() => window.__tsParams || null")
            if params:
                break
            await page.wait_for_timeout(500)
        if not params:
            raise SourceError(f"Cloudflare challenge on {url} but Turnstile params not captured")

        t0 = time.time()
        async with httpx.AsyncClient(timeout=60) as c:
            task = (await c.post(f"{TWO_CAPTCHA}/createTask", json={
                "clientKey": settings.two_captcha_api_key,
                "task": {
                    "type": "TurnstileTaskProxyless", "websiteURL": url,
                    "websiteKey": params["sitekey"], "action": params["action"],
                    "data": params["cData"], "pagedata": params["chlPageData"],
                    "userAgent": params["userAgent"],
                },
            })).json()
            if task.get("errorId"):
                raise SourceError(f"2captcha createTask failed: {task.get('errorDescription') or task}")
            token = None
            while time.time() - t0 < SOLVE_TIMEOUT_S:
                await asyncio.sleep(3)
                res = (await c.post(f"{TWO_CAPTCHA}/getTaskResult", json={
                    "clientKey": settings.two_captcha_api_key, "taskId": task["taskId"],
                })).json()
                if res.get("errorId"):
                    raise SourceError(f"2captcha solve failed: {res.get('errorDescription') or res}")
                if res.get("status") == "ready":
                    token = res["solution"]["token"]
                    break
        if not token:
            raise SourceError("2captcha solve timed out")

        await page.evaluate("(t) => window.tsCallback(t)", token)
        try:
            await page.wait_for_function("() => !document.title.includes('moment')", timeout=30_000)
        except Exception as e:
            raise SourceError(f"Cloudflare did not clear after 2captcha token: {str(e)[:80]}") from e
        self.solves += 1
        logger.info("Browser: Cloudflare challenge solved via 2captcha in %.0fs (solve #%d)",
                    time.time() - t0, self.solves)

    async def close(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
        finally:
            self._pw = self._browser = self._page = None


_session: BrowserSession | None = None


def get_session() -> BrowserSession:
    global _session
    if _session is None:
        _session = BrowserSession()
    return _session


async def close_session() -> None:
    global _session
    if _session is not None:
        await _session.close()
        logger.info("Browser: session closed (%d challenge solve(s) this run)", _session.solves)
        _session = None
