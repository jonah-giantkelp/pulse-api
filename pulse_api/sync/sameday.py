"""Same-artist, same-day matching — the tier the fingerprints can't reach.

An artist is not in two cities at once. So for the *same artist* on the
*same local day*, an incoming event and an existing one are the same show
unless the evidence says otherwise. Fingerprints find the easy matches
(same venue, or same canonical city); this module handles the rest using the
details we already hold — venue similarity, city, country — to decide
merge / separate, and asks the AI only for the genuinely ambiguous pair.

Why not just merge everything same-artist-same-day? Two real cases exist:
a DJ playing a day party and a club the same night, and festival artists
with two slots in two countries. Both show up as two confidently different
venues in two different places, so the rules below keep them apart.
"""

import json
import logging
from datetime import timedelta
from difflib import SequenceMatcher

from dateutil import parser as dateparser

from pulse_api.db import supabase
from pulse_api.sync.fingerprint import date_bucket, fold, normalise_city, normalise_venue

logger = logging.getLogger(__name__)

# Query window around the incoming event; candidates are then kept only when
# date_bucket (local calendar day) matches, so consecutive nights never collide
# however the timestamps happen to fall.
SAME_DAY_WINDOW_H = 30
VENUE_SIMILAR = 0.6              # worth merging when nothing else contradicts
VENUE_SAME = 0.8                 # merge regardless of city strings

EVENT_FIELDS = (
    "id, artist_id, title, date, date_precision, venue, city, country, source, source_id, "
    "ticket_url, raw_data, fingerprint, fingerprint_loose"
)


def venue_similarity(a: str | None, b: str | None) -> float | None:
    """0..1 similarity of two venue names, None if either is unknown."""
    na, nb = normalise_venue(a), normalise_venue(b)
    if na == "unknown" or nb == "unknown":
        return None
    if na == nb or (len(na) >= 4 and na in nb) or (len(nb) >= 4 and nb in na):
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _city(e: dict) -> str | None:
    c = normalise_city(e.get("city"))
    return None if c in ("unknown", "") else c


def _country(e: dict) -> str | None:
    c = (e.get("country") or "").strip().upper()
    return c or None


def same_show_verdict(a: dict, b: dict) -> tuple[str, str]:
    """Decide for two same-artist same-day events: ("merge"|"separate"|"ask", reason).

    Order matters:
      1. near-identical venue                 → merge (city string irrelevant)
      2. different known countries            → separate (Munich and Florence tonight? no)
      3. similar venue, cities not in conflict → merge
      4. same city and one venue unknown      → merge (same place, one source just lacks it)
      5. otherwise                            → ask (Assago vs Milan; two venues in one city;
                                                      "Circus Osaka" vs "Circus Tokyo")
    """
    sim = venue_similarity(a.get("venue"), b.get("venue"))
    cia, cib = _city(a), _city(b)
    cities_conflict = bool(cia and cib and cia != cib)
    if sim is not None and sim >= VENUE_SAME:
        return "merge", f"venue match {sim:.2f}"
    ca, cb = _country(a), _country(b)
    if ca and cb and ca != cb:
        return "separate", f"different countries {ca}/{cb}"
    if sim is not None and sim >= VENUE_SIMILAR and not cities_conflict:
        return "merge", f"venue match {sim:.2f}"
    if cia and cib and cia == cib and sim is None:
        return "merge", f"same city '{cia}', venue missing on one side"
    if sim is not None and sim >= VENUE_SIMILAR:
        return "ask", f"similar venue ({sim:.2f}) but cities differ {cia}/{cib}"
    if cities_conflict:
        return "ask", f"different venue and city {cia}/{cib}"
    return "ask", "insufficient overlap"


_AI_PROMPT = """Are these two listings the same concert? They are the same artist on the same day.

A: {ta} | {da} | venue: {va} | city: {ca} | country: {coa} | source: {sa}
B: {tb} | {db} | venue: {vb} | city: {cb} | country: {cob} | source: {sb}

Context: cities may be spelt differently or given as a suburb (Assago is Milan,
South Yarra is Melbourne, Praha 9 is Prague, Brno-město is Brno). A venue known
by two names (Nilson Nelson Gymnasium / Arena Nilson Nelson), a hall and the
organisation resident in it (Walt Disney Concert Hall / LA Phil), or a club
inside a hotel (SONO Music Club / Sono Hotel) is the same venue. Two clearly
different venues in two clearly different places means two different shows.

Reply JSON: {{"same": true|false, "confidence": "high"|"medium"|"low", "reason": "<one sentence>"}}"""


def ai_same_show(a: dict, b: dict) -> tuple[bool, str]:
    """One cheap completion for an ambiguous pair. Never raises; failure → not same."""
    try:
        from giantkelp_ai import AIAgent
        prompt = _AI_PROMPT.format(
            ta=(a.get("title") or "?")[:60], da=(a.get("date") or "?")[:10], va=a.get("venue") or "?",
            ca=a.get("city") or "?", coa=a.get("country") or "?", sa=a.get("source"),
            tb=(b.get("title") or "?")[:60], db=(b.get("date") or "?")[:10], vb=b.get("venue") or "?",
            cb=b.get("city") or "?", cob=b.get("country") or "?", sb=b.get("source"),
        )
        agent = AIAgent(provider="openai", agent_name="pulse:same_show")
        resp = agent.fast_completion(user_prompt=prompt, json_output=True)
        data = json.loads(resp) if isinstance(resp, str) else resp
        same = bool(data.get("same")) and data.get("confidence") in ("high", "medium")
        return same, data.get("reason") or ""
    except Exception as e:
        logger.warning("ai_same_show failed: %s", str(e)[:80])
        return False, f"AI check failed: {str(e)[:60]}"


def is_same_show(a: dict, b: dict, *, use_ai: bool = True) -> tuple[bool, str]:
    verdict, reason = same_show_verdict(a, b)
    if verdict == "merge":
        return True, reason
    if verdict == "separate" or not use_ai:
        return False, reason
    same, ai_reason = ai_same_show(a, b)
    return same, f"ai: {ai_reason}"


def _exact(e: dict) -> bool:
    return (e.get("date_precision") or "exact") == "exact"


def find_same_day_candidates(event: dict) -> list[dict]:
    """Existing exact-dated events of this artist within SAME_DAY_WINDOW_H of *event*.

    Includes events the artist is linked to via event_artists but does not own
    (support slots, festivals first found through another tracked artist).
    """
    artist_id = event.get("artist_id")
    if not artist_id or not event.get("date") or not _exact(event):
        return []
    try:
        when = dateparser.parse(event["date"])
    except (ValueError, OverflowError, TypeError):
        return []
    if when.tzinfo is None:
        when = when.replace(tzinfo=__import__("datetime").timezone.utc)
    lo = (when - timedelta(hours=SAME_DAY_WINDOW_H)).isoformat()
    hi = (when + timedelta(hours=SAME_DAY_WINDOW_H)).isoformat()
    try:
        linked = supabase.table("event_artists").select("event_id").eq("artist_id", artist_id).execute().data
        ids = list({r["event_id"] for r in linked})
        rows: list[dict] = []
        q = supabase.table("events").select(EVENT_FIELDS).gte("date", lo).lte("date", hi)
        owned = q.eq("artist_id", artist_id).execute().data
        rows.extend(owned)
        seen = {r["id"] for r in rows}
        for i in range(0, len(ids), 100):
            chunk = [x for x in ids[i:i + 100] if x not in seen]
            if not chunk:
                continue
            more = (supabase.table("events").select(EVENT_FIELDS).gte("date", lo).lte("date", hi)
                    .in_("id", chunk).execute().data)
            rows.extend(more)
        bucket = date_bucket(event["date"])
        return [r for r in rows if _exact(r) and date_bucket(r.get("date")) == bucket]
    except Exception as e:
        logger.warning("same-day lookup failed: %s", str(e)[:80])
        return []


def find_same_day_match(event: dict) -> dict | None:
    """The existing event *event* is a duplicate of, or None."""
    for cand in find_same_day_candidates(event):
        if cand.get("source") == event.get("source") and cand.get("source_id") == event.get("source_id"):
            continue
        same, reason = is_same_show(event, cand)
        if same:
            logger.info("    🗓  Same-day match (%s): '%s' ≈ '%s'", reason,
                        (event.get("title") or "?")[:40], (cand.get("title") or "?")[:40])
            return cand
        logger.info("    🗓  Same-day but kept apart (%s): '%s' vs '%s'", reason,
                    (event.get("title") or "?")[:40], (cand.get("title") or "?")[:40])
    return None
