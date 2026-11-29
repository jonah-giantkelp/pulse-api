"""Songkick source — artist calendar pages via the shared browser session.

Plain HTTP clients get a 406 from songkick.com (client fingerprinting), but
headless Chromium loads it with no challenge. The calendar page embeds one
JSON-LD ``MusicEvent`` per upcoming show; the site search page lists artists
as ``/artists/<id>-<slug>`` links, which gives us linking without AI.

``songkick_id`` is stored as ``"<id>-<slug>"`` (e.g. ``97789-pulp``).
"""

import html as htmllib
import logging
import re
from datetime import date
import unicodedata
from urllib.parse import quote

from pulse_api.sources.base import EventResult, EventSource, SearchResult, SourceError
from pulse_api.sources.scraping import extract_json_ld

logger = logging.getLogger(__name__)

_ARTIST_LINK = re.compile(r'<a[^>]+href="/artists/(\d+-[a-z0-9-]+)"[^>]*>(.*?)</a>', re.S)
_TZ_IN_DESC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}")


def _norm(s: str) -> str:
    ascii_ = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().replace("&", "and")
    out = re.sub(r"[^a-z0-9]+", "", ascii_)
    # Non-Latin names (みんなのきもち) would collapse to "" and match everything;
    # compare them casefolded with whitespace removed instead.
    return out or re.sub(r"\s+", "", s.casefold())


def _slugify(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().replace("&", "and")
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", s)).strip("-")


class SongkickSource(EventSource):
    async def search_artist(self, name: str) -> list[SearchResult]:
        """Exact (normalised) name matches from Songkick's artist search page."""
        from pulse_api.sources.browser import get_session

        url = f"https://www.songkick.com/search?query={quote(name)}&type=artists"
        status, html = await get_session().fetch_html(url)
        if status != 200:
            raise SourceError(f"Songkick search HTTP {status} for {name!r}")
        seen: dict[str, str] = {}
        for slug, inner in _ARTIST_LINK.findall(html):
            text = htmllib.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
            if text and slug not in seen:
                seen[slug] = text
        target = _norm(name)
        matches = {slug: text for slug, text in seen.items() if _norm(text) == target}
        if len(matches) > 1:
            # "Justice" vs "Just-Ice" both normalise the same; prefer the entry whose
            # URL slug is exactly ours, so punctuation/spacing still decides.
            want = _slugify(name)
            exact = {sl: t for sl, t in matches.items() if sl.split("-", 1)[1] == want}
            if len(exact) == 1:
                matches = exact
        hits = [
            SearchResult(platform="songkick", platform_id=slug, name=text,
                         url=f"https://www.songkick.com/artists/{slug}")
            for slug, text in matches.items()
        ]
        logger.info("Songkick: search %r → %d exact match(es)", name, len(hits))
        return hits

    async def get_events(self, artist_id: str, city: str | None = None) -> list[EventResult]:
        """Upcoming events from the calendar page's JSON-LD.

        The page also embeds JSON-LD for the "past concerts" summary, so
        anything dated before today is dropped. (Songkick ignores ?page=; the
        calendar lists every upcoming show on one page.)
        """
        from pulse_api.sources.browser import get_session

        url = f"https://www.songkick.com/artists/{artist_id}/calendar"
        status, html = await get_session().fetch_html(url)
        if status == 404:
            raise SourceError(f"Songkick HTTP 404 for {url} (stale id?)")
        if status != 200:
            raise SourceError(f"Songkick HTTP {status} for {url}")
        if "application/ld+json" not in html and "event-listings" not in html:
            raise SourceError(f"Songkick: unrecognised page layout at {url}")
        today = date.today().isoformat()
        results: list[EventResult] = []
        seen: set[str] = set()
        for d in extract_json_ld(html):
            if d.get("@type") != "MusicEvent":
                continue
            ev = _to_event(d)
            if ev and ev.date[:10] >= today and ev.source_id not in seen:
                seen.add(ev.source_id)
                results.append(ev)
        logger.info("Songkick: %d upcoming event(s) for %s", len(results), artist_id)
        return results


def _to_event(d: dict) -> EventResult | None:
    url = (d.get("url") or "").split("?")[0]
    m = re.search(r"/(concerts|festivals)/(\d+)", url)
    if not m:
        return None
    source_id = m.group(2) if m.group(1) == "concerts" else f"f{m.group(2)}"
    desc = d.get("description") or ""
    tz_match = _TZ_IN_DESC.search(desc)
    date = tz_match.group(0) if tz_match else (d.get("startDate") or "")
    if not date:
        return None
    if re.search(r"[+-]\d{4}$", date):           # +0300 → +03:00
        date = date[:-2] + ":" + date[-2:]
    loc = d.get("location") or {}
    addr = loc.get("address") or {}
    offers = d.get("offers") or []
    ticket = next((o.get("url", "").split("?")[0] for o in offers if o.get("url")), None)
    return EventResult(
        source="songkick",
        source_id=source_id,
        title=d.get("name") or "Live show",
        date=date,
        venue=loc.get("name") or None,
        city=addr.get("addressLocality") or None,
        ticket_url=ticket or url or None,
        raw_data=d,
        image_url=d.get("image") or None,
    )


async def fetch_profile(artist_id: str) -> tuple[str | None, list[EventResult]]:
    """(name Songkick shows, upcoming events) for a candidate id. Raises SourceError on 404."""
    from pulse_api.sources.browser import get_session

    url = f"https://www.songkick.com/artists/{artist_id}/calendar"
    status, html = await get_session().fetch_html(url)
    if status != 200:
        raise SourceError(f"Songkick HTTP {status} for {url}" + (" (stale id?)" if status == 404 else ""))
    m = re.search(r"<h1[^>]*>\s*<a[^>]*>(.*?)</a>", html, re.S) or re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
    name = htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else None
    if name:
        name = re.sub(r"\s+tour dates.*$", "", name, flags=re.I).strip()
    today = date.today().isoformat()
    events = []
    for d in extract_json_ld(html):
        if d.get("@type") == "MusicEvent":
            ev = _to_event(d)
            if ev and ev.date[:10] >= today:
                events.append(ev)
    return name, events
