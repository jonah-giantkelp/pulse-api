"""Automatic repair of stale platform ids — the inputless answer to a 404.

A 404 from a source means one of two things: the artist's page moved (new slug)
or it is gone. Either way the stored id is wrong and the nightly run will fail
for that artist forever unless someone fixes it. This module fixes it:

  * only for sources that were otherwise healthy this run (≥ MIN_SUCCESS_RATE),
    so a site-wide change or a block never triggers hundreds of re-searches;
  * only after the same artist 404'd on at least two distinct days;
  * at most MAX_PER_SOURCE repairs per source per run;
  * using the source's own search with the same matching rules as discovery
    (normalised exact name, else AI confirmation against the shows we already
    know), never a looser guess;
  * clearing the id when nothing confident comes back, so the artist reads as
    "not on <source>" instead of failing nightly;
  * writing a sync_log row (status relinked / unlinked) with old → new so the
    admin artist view shows what changed and the id editor can revert it.

Ticketmaster and Skiddle ids are opaque API ids: a 404 there means the entity
is gone, so they are only ever cleared.
"""

import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

from pulse_api.db import supabase
from pulse_api.sync.health import MIN_ATTEMPTS, SourceHealth

logger = logging.getLogger(__name__)

MIN_SUCCESS_RATE = 0.8     # source must be this healthy before we trust its 404s
MIN_STALE_DAYS = 2         # distinct days the same artist must have 404'd
LOOKBACK_DAYS = 4
MAX_PER_SOURCE = 10
STALE_RE = re.compile(r"\b404\b|stale id", re.I)

# source → (artists column, searchable?)
SOURCES: dict[str, tuple[str, bool]] = {
    "bandsintown": ("bandsintown_name", True),
    "songkick": ("songkick_id", True),
    "dice": ("dice_slug", True),
    "ra": ("ra_id", True),
    "ticketmaster": ("ticketmaster_id", False),
    "skiddle": ("skiddle_id", False),
}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("&", "and")
    return re.sub(r"[^a-z0-9]+", "", s)


def name_match(ours: str, theirs: str | None) -> str | None:
    """"exact" for normalised (near-)equality, "weak" when ours is a whole
    component of theirs ("Chic" in "Nile Rodgers & Chic" — but also "SHEE" in
    "The Shee", which is a different act), None otherwise."""
    if not theirs:
        return None
    na, nb = _norm(ours), _norm(theirs)
    if not na or not nb:
        return None
    if na == nb:
        return "exact"
    if SequenceMatcher(None, na, nb).ratio() >= 0.85:
        # Near-equal letters: a casing style clash ("SHEE" vs "The Shee") is a
        # real signal — stylised caps are part of an act's identity. Platforms
        # that shout everything only matter when the letters differ too.
        return "weak" if casing_clash(ours, theirs) else "exact"
    if len(na) >= 4 and na in nb:
        return "weak"
    return None


def casing_clash(a: str, b: str) -> bool:
    """True when one name is stylised all-caps and the other is not."""
    def style(s: str) -> str:
        letters = [c for c in s if c.isalpha()]
        if not letters:
            return "none"
        if all(c.isupper() for c in letters):
            return "caps"
        if all(c.islower() for c in letters):
            return "lower"
        return "mixed"
    sa, sb = style(a), style(b)
    return sa != sb and "caps" in (sa, sb)


def same_name(ours: str, theirs: str | None) -> bool:
    return name_match(ours, theirs) == "exact"


def choose(ours: str, candidates: list[tuple[str, str | None]], current: str | None) -> tuple[str, list[str]]:
    """Pure decision from (id, shown_name) candidates.

    ("set", [id])  exactly one exact-name match
    ("ask", ids)   several exact matches, or only weak (containment) matches →
                   the AI decides against the shows we already know
    ("clear", [])  nothing shares our name
    The current (404ing) id is never a candidate.
    """
    exact = [cid for cid, shown in candidates if cid != current and name_match(ours, shown) == "exact"]
    weak = [cid for cid, shown in candidates if cid != current and name_match(ours, shown) == "weak"]
    if len(exact) == 1:
        return "set", exact
    if exact or weak:
        return "ask", (exact + weak)[:3]
    return "clear", []


def stale_artists(source: str, since: datetime | None = None) -> list[str]:
    """Artists whose *source* sync 404'd on ≥ MIN_STALE_DAYS distinct recent days."""
    since = since or datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    rows = (supabase.table("sync_log").select("artist_id,error_message,synced_at")
            .eq("source", source).eq("status", "error").gte("synced_at", since.isoformat())
            .limit(5000).execute().data)
    days: dict[str, set[str]] = {}
    for r in rows:
        if r.get("error_message") and STALE_RE.search(r["error_message"]):
            days.setdefault(r["artist_id"], set()).add(r["synced_at"][:10])
    return [a for a, d in days.items() if len(d) >= MIN_STALE_DAYS]


def _log(artist_id: str, source: str, status: str, message: str) -> None:
    try:
        supabase.table("sync_log").insert({
            "artist_id": artist_id, "source": source, "status": status,
            "error_message": message, "events_found": 0,
        }).execute()
    except Exception as e:
        logger.warning("relink log failed: %s", str(e)[:80])


def _write(artist: dict, source: str, column: str, new_id: str | None, reason: str) -> None:
    old = artist.get(column)
    supabase.table("artists").update({column: new_id}).eq("id", artist["id"]).execute()
    if new_id:
        logger.info("  🔗 %-28s %s: %s → %s (%s)", artist["name"], source, old, new_id, reason)
        _log(artist["id"], source, "relinked", f"{old} → {new_id}: {reason}")
    else:
        logger.info("  🧹 %-28s %s: %s cleared (%s)", artist["name"], source, old, reason)
        _log(artist["id"], source, "unlinked", f"{old} cleared: {reason}")


async def _candidates(source: str, src, name: str) -> list[tuple[str, str | None]]:
    """(id, name the platform shows) for each search hit."""
    hits = await src.search_artist(name)
    out: list[tuple[str, str | None]] = []
    for h in hits[:5]:
        shown = h.name
        if source == "bandsintown":
            # Web search hands back a slug with OUR name attached; read the page's own.
            from pulse_api.sources.bandsintown import fetch_page_name
            try:
                shown = await fetch_page_name(h.platform_id)
            except Exception as e:
                logger.info("     %s: %s", h.platform_id, str(e)[:80])
                shown = None
        out.append((h.platform_id, shown))
    return out


async def _ai_pick(artist: dict, source: str, src, ids: list[str],
                   shown_names: dict[str, str | None]) -> tuple[str | None, str]:
    from pulse_api.ai.confirm import confirm_match
    for cid in ids:
        try:
            events = await src.get_events(cid, None)
        except Exception as e:
            logger.info("     %s: %s", cid, str(e)[:80])
            continue
        shown = shown_names.get(cid)
        extra = ""
        if shown and casing_clash(artist["name"], shown):
            extra = (f"NOTE: our name is written {artist['name']!r} and the platform shows {shown!r}. "
                     "A stylised all-caps name versus a proper-case one is evidence of a different act "
                     "unless the shows overlap.")
        same, reason = confirm_match(
            artist, source, cid, shown,
            [(e.date[:10], e.city or "?", e.venue or "?") for e in events if e.date],
            extra=extra,
        )
        if same:
            return cid, f"AI confirmed: {reason}"
    return None, "no candidate confirmed by AI"


def _source_instance(source: str):
    from pulse_api.sources.bandsintown import BandsintownSource
    from pulse_api.sources.dice import DiceSource
    from pulse_api.sources.ra import RASource
    from pulse_api.sources.songkick import SongkickSource
    return {"bandsintown": BandsintownSource, "songkick": SongkickSource,
            "dice": DiceSource, "ra": RASource}[source]()


async def relink_stale(health: SourceHealth, skip: set[str] = frozenset()) -> dict[str, int]:
    """Repair stale ids for every healthy source. Returns {source: repairs}."""
    done: dict[str, int] = {}
    for source, (column, searchable) in SOURCES.items():
        if source in skip:
            continue
        st = health.sources.get(source)
        if not st or st.attempts < MIN_ATTEMPTS or (1 - st.error_rate) < MIN_SUCCESS_RATE:
            continue
        stale = stale_artists(source)
        if not stale:
            continue
        if len(stale) > MAX_PER_SOURCE:
            logger.info("🔎 %s: %d stale ids, repairing %d this run", source, len(stale), MAX_PER_SOURCE)
            stale = stale[:MAX_PER_SOURCE]
        rows = (supabase.table("artists").select(f"id,name,genres,{column}")
                .in_("id", stale).eq("active", True).not_.is_(column, "null").execute().data)
        src = _source_instance(source) if searchable else None
        for artist in rows:
            try:
                if not searchable:
                    _write(artist, source, column, None, "404 on two days; id is an API key, not re-searchable")
                    done[source] = done.get(source, 0) + 1
                    continue
                cands = await _candidates(source, src, artist["name"])
                verdict, ids = choose(artist["name"], cands, artist.get(column))
                if verdict == "set":
                    _write(artist, source, column, ids[0], "404 on two days; exact name match on re-search")
                elif verdict == "ask":
                    picked, reason = await _ai_pick(artist, source, src, ids, dict(cands))
                    _write(artist, source, column, picked, reason if picked
                           else f"404 on two days; {len(ids)} same-name entries, {reason}")
                else:
                    _write(artist, source, column, None, "404 on two days; no same-name entry on re-search")
                done[source] = done.get(source, 0) + 1
            except Exception as e:
                logger.warning("  ❌ relink %s/%s failed: %s", source, artist["name"], str(e)[:100])
    return done
