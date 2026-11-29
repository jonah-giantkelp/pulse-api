"""Unit tests for source health tracking and adapter failure semantics."""

import asyncio

import httpx
import pytest

from pulse_api.sources import bandsintown, dice
from pulse_api.sources.base import SourceError
from pulse_api.sync.health import MIN_ATTEMPTS, SourceHealth


def _fake_fetch(status: int, text: str):
    async def fetch(url, *, source_name="x", timeout=15.0):
        return httpx.Response(status, text=text, request=httpx.Request("GET", url))
    return fetch


# ---- SourceHealth -----------------------------------------------------------

def test_zero_events_across_many_artists_is_unhealthy():
    h = SourceHealth()
    for _ in range(MIN_ATTEMPTS):
        h.record_success("bandsintown", 0)
    assert "bandsintown" in h.unhealthy()


def test_some_events_is_healthy():
    h = SourceHealth()
    for _ in range(MIN_ATTEMPTS):
        h.record_success("ra", 0)
    h.record_success("ra", 3)
    assert h.unhealthy() == {}


def test_high_error_rate_is_unhealthy_with_last_error():
    h = SourceHealth()
    for _ in range(MIN_ATTEMPTS):
        h.record_error("dice", "DICE HTTP 403\nstack...")
    reason = h.unhealthy()["dice"]
    assert "errored" in reason and "DICE HTTP 403" in reason


def test_too_few_attempts_never_flags():
    h = SourceHealth()
    for _ in range(MIN_ATTEMPTS - 1):
        h.record_error("skiddle", "boom")
    assert h.unhealthy() == {}


def test_summary_and_alert_text_mention_bad_source():
    h = SourceHealth()
    for _ in range(MIN_ATTEMPTS):
        h.record_success("bandsintown", 0)
        h.record_success("ra", 2)
    text = h.alert_text()
    assert "bandsintown" in text and "❌" in "\n".join(h.summary_lines())


# ---- Bandsintown ------------------------------------------------------------

class _FakeSession:
    def __init__(self, status, html): self.status, self.html = status, html
    async def fetch_html(self, url, **kw): return self.status, self.html


def test_bandsintown_cloudflare_block_raises(monkeypatch):
    from pulse_api.sources import browser
    monkeypatch.setattr(browser, "get_session",
                        lambda: _FakeSession(403, "<title>Attention Required! | Cloudflare</title>"))
    with pytest.raises(SourceError, match="Cloudflare"):
        asyncio.run(bandsintown.BandsintownSource().get_events("1-x"))


def test_bandsintown_stale_id_raises(monkeypatch):
    from pulse_api.sources import browser
    monkeypatch.setattr(browser, "get_session", lambda: _FakeSession(404, "<html>nope</html>"))
    with pytest.raises(SourceError, match="404"):
        asyncio.run(bandsintown.BandsintownSource().get_events("12345-fake"))


def test_bandsintown_empty_upcoming_is_definitive_zero(monkeypatch):
    from pulse_api.sources import browser
    html = (
        '<script>window.__data={"artistView":{"body":{"topSection":{"name":"X"},'
        '"events":{"upcomingEvents":{"events":[]}}}}}</script>'
    )
    monkeypatch.setattr(browser, "get_session", lambda: _FakeSession(200, html))
    assert asyncio.run(bandsintown.BandsintownSource().get_events("1-x")) == []


# ---- DICE -------------------------------------------------------------------

def test_dice_404_raises_stale_slug(monkeypatch):
    monkeypatch.setattr(dice, "direct_fetch", _fake_fetch(404, "nope"))
    with pytest.raises(SourceError, match="404"):
        asyncio.run(dice.DiceSource().get_events("gone-1234"))


def test_dice_no_events_profile_is_definitive_zero(monkeypatch):
    html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"initialProfile":{"sections":[],"profile_has_events":false}}}}'
        '</script></html>'
    )
    monkeypatch.setattr(dice, "direct_fetch", _fake_fetch(200, html))
    assert asyncio.run(dice.DiceSource().get_events("jon-hopkins-jvg7")) == []


def test_dice_unrecognised_page_raises(monkeypatch):
    monkeypatch.setattr(dice, "direct_fetch", _fake_fetch(200, "<html>new layout</html>"))
    with pytest.raises(SourceError, match="neither"):
        asyncio.run(dice.DiceSource().get_events("x"))


def test_failing_uses_70_percent_threshold():
    h = SourceHealth()
    for i in range(10):
        if i < 7:
            h.record_error("dice", "DICE: fetch returned 403 for https://dice.fm/x")
        else:
            h.record_success("dice", 1)
    for i in range(10):
        if i < 6:
            h.record_error("ra", "boom")
        else:
            h.record_success("ra", 1)
    assert set(h.failing(0.7)) == {"dice"}


def test_budget_failures_do_not_page_admins():
    import asyncio
    from unittest.mock import patch
    from pulse_api.sync import orchestrator
    h = SourceHealth()
    for _ in range(10):
        h.record_error("instagram", "HTTP 429 from instagram-scraper-api2.p.rapidapi.com: "
                       "{'message':'You have exceeded the MONTHLY quota'}")
    with patch.object(orchestrator, "supabase") as db:
        asyncio.run(orchestrator.notify_admins_of_failures(h))
        db.table.assert_not_called()
