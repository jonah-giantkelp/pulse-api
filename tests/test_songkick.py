import json
from datetime import date, timedelta

import pytest

from pulse_api.sources import songkick
from pulse_api.sources.songkick import SongkickSource, _to_event


def _ld(start, cid="43171554", kind="concerts"):
    return {"@type": "MusicEvent", "name": "X @ Y", "startDate": start,
            "url": f"https://www.songkick.com/{kind}/{cid}-x-at-y?utm=1",
            "description": f"X at Y at {start}+0300" if "T" in start else "",
            "location": {"name": "Y", "address": {"addressLocality": "Athens"}},
            "offers": [{"url": "http://tix/1?a=b"}]}


def test_event_mapping_uses_description_timezone_and_cleans_urls():
    e = _to_event(_ld("2027-06-09T19:00:00"))
    assert e.date == "2027-06-09T19:00:00+03:00"
    assert e.venue == "Y" and e.city == "Athens" and e.ticket_url == "http://tix/1"
    assert e.source_id == "43171554"
    assert _to_event(_ld("2027-06-09", cid="119", kind="festivals")).source_id == "f119"


class _Fake:
    def __init__(self, html): self.html = html
    async def fetch_html(self, url): return 200, self.html


def test_past_events_are_dropped(monkeypatch):
    past = (date.today() - timedelta(days=400)).isoformat()
    future = (date.today() + timedelta(days=30)).isoformat()
    html = "".join(f'<script type="application/ld+json">{json.dumps(_ld(d, cid=str(i)))}</script>'
                   for i, d in enumerate([past, future, future]))
    from pulse_api.sources import browser
    monkeypatch.setattr(browser, "get_session", lambda: _Fake(html))
    import asyncio
    events = asyncio.run(SongkickSource().get_events("1-x"))
    assert [e.source_id for e in events] == ["1", "2"]


def test_search_exact_name_only(monkeypatch):
    html = ('<a href="/artists/99-breaking-benjamin">Breaking Benjamin</a>'
            '<a href="/artists/97789-pulp"><img></a><a href="/artists/97789-pulp">Pulp</a>'
            '<a href="/artists/5-pulp-fiction">Pulp Fiction</a>')
    from pulse_api.sources import browser
    monkeypatch.setattr(browser, "get_session", lambda: _Fake(html))
    import asyncio
    hits = asyncio.run(SongkickSource().search_artist("PULP"))
    assert [h.platform_id for h in hits] == ["97789-pulp"]


def test_ambiguous_normalised_names_tie_break_on_slug(monkeypatch):
    html = ('<a href="/artists/301499-justice">Justice</a>'
            '<a href="/artists/307918-just-ice">Just-Ice</a>')
    from pulse_api.sources import browser
    monkeypatch.setattr(browser, "get_session", lambda: _Fake(html))
    import asyncio
    assert [h.platform_id for h in asyncio.run(SongkickSource().search_artist("Justice"))] == ["301499-justice"]


def test_non_latin_names_do_not_match_everything(monkeypatch):
    html = ('<a href="/artists/1-minna">みんなのきもち</a><a href="/artists/2-iki">いきものがかり</a>')
    from pulse_api.sources import browser
    monkeypatch.setattr(browser, "get_session", lambda: _Fake(html))
    import asyncio
    assert [h.platform_id for h in asyncio.run(SongkickSource().search_artist("みんなのきもち"))] == ["1-minna"]


def test_songkick_geo_maps_boroughs_to_london_and_uk_to_gb():
    from pulse_api.sync.geo import extract_geo
    raw = {"location": {"address": {"postalCode": "SW9 9SL", "addressCountry": "UK", "addressLocality": "Brixton"}}}
    assert extract_geo("songkick", raw) == ("London", "GB")
    raw = {"location": {"address": {"postalCode": "90010", "addressCountry": "US", "addressLocality": "Los Angeles (LA)"}}}
    assert extract_geo("songkick", raw) == ("Los Angeles", "US")
    raw = {"location": {"address": {"postalCode": "LS2 8LX", "addressCountry": "UK", "addressLocality": "Leeds"}}}
    assert extract_geo("songkick", raw) == ("Leeds", "GB")
