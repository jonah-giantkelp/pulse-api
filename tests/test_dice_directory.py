import asyncio

import httpx
import pytest

from pulse_api.sources import dice_directory as d
from pulse_api.sources.base import SourceError

PAGE = (
    '<a href="/artist/the-cure-8gy7">The Cure</a>'
    '<a href="/artist/the-cureheads-5d7yd">The Cureheads</a>'
    '<a href="/artist/royksopp-ab12c">R&ouml;yksopp</a>'
    '<a href="/artist/two-shell-k83oo">Two Shell</a>'
    '<a href="/artist/two-shell-zzzz">Two Shell</a>'
)


@pytest.fixture(autouse=True)
def _clear_cache():
    d._cache.clear()


def _fake(status, text):
    async def fetch(url, *, source_name="x", timeout=15.0):
        return httpx.Response(status, text=text, request=httpx.Request("GET", url))
    return fetch


def test_normalise_and_letter():
    assert d.normalise("Röyksopp") == "royksopp"
    assert d.normalise("Simon & Garfunkel") == "simonandgarfunkel"
    assert d.letter_for("The Cure") == "t"
    assert d.letter_for("808 State") == "other"


def test_exact_match_ignores_near_names(monkeypatch):
    monkeypatch.setattr(d, "direct_fetch", _fake(200, PAGE))
    assert asyncio.run(d.lookup("The Cure")) == ["the-cure-8gy7"]
    assert asyncio.run(d.lookup("the cure")) == ["the-cure-8gy7"]


def test_diacritics_and_entities(monkeypatch):
    monkeypatch.setattr(d, "direct_fetch", _fake(200, PAGE))
    assert asyncio.run(d.lookup("Röyksopp")) == ["royksopp-ab12c"]


def test_duplicate_names_return_all(monkeypatch):
    monkeypatch.setattr(d, "direct_fetch", _fake(200, PAGE))
    assert asyncio.run(d.lookup("Two Shell")) == ["two-shell-k83oo", "two-shell-zzzz"]


def test_missing_artist_is_empty_not_error(monkeypatch):
    monkeypatch.setattr(d, "direct_fetch", _fake(200, PAGE))
    assert asyncio.run(d.lookup("Totally Unknown")) == []


def test_blocked_or_changed_page_raises(monkeypatch):
    monkeypatch.setattr(d, "direct_fetch", _fake(403, "Cloudflare"))
    with pytest.raises(SourceError):
        asyncio.run(d.lookup("The Cure"))
    d._cache.clear()
    monkeypatch.setattr(d, "direct_fetch", _fake(200, "<html>no anchors</html>"))
    with pytest.raises(SourceError, match="layout"):
        asyncio.run(d.lookup("The Cure"))
