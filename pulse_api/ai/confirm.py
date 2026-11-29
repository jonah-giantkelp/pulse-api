"""AI confirmation for the few artist↔platform matches a name rule can't settle.

Used only when a source's own search gives no exact match (we fell back to
web search) or several same-name entries. One cheap completion per case,
given what we already know about the artist (genres, upcoming shows from
other sources) and what the candidate page shows.
"""

import json
import logging

from pulse_api.db import supabase

logger = logging.getLogger(__name__)

CONFIRM_PROMPT = """Are these the same musical act? Answer strictly from the evidence.

OUR ARTIST
name: {name}
genres: {genres}
upcoming shows we already know (date | city | venue):
{our_events}

CANDIDATE PAGE on {platform}
id: {candidate_id}
name shown: {candidate_name}
upcoming shows listed (date | city | venue):
{cand_events}
{extra}
SHOW OVERLAP (computed by us, authoritative): {overlap} show(s) on the same date in the same city.

Rules: overlap ≥ 1 is strong evidence of a match. Do not claim an overlap that
the computed count does not support.
Suffixes like "(UK)", "(IE)", "(US)" are the platform's own disambiguation tags,
not part of the act's name — "THE SMILE (UK)" is the same name as "The Smile".
A different act with a similar name (e.g. "The Shee" folk band vs "SHEE" house DJ)
is NOT a match even if names look close. If neither side lists shows and the
names differ beyond punctuation/"The"/"Ms.", say no.

Reply JSON: {{"same": true|false, "confidence": "high"|"medium"|"low", "reason": "<one sentence>"}}"""


def known_upcoming(artist_id: str, limit: int = 12) -> list[tuple[str, str, str]]:
    rows = (supabase.table("event_artists").select("events(date,city,venue)")
            .eq("artist_id", artist_id).limit(200).execute().data)
    out = []
    for r in rows:
        e = r.get("events") or {}
        if e.get("date") and e["date"][:10] >= __import__("datetime").date.today().isoformat():
            out.append((e["date"][:10], e.get("city") or "?", e.get("venue") or "?"))
    return sorted(set(out))[:limit]


def _fmt(rows) -> str:
    return "\n".join(f"  {d} | {c} | {v}" for d, c, v in rows) or "  (none)"


def confirm_match(artist: dict, platform: str, candidate_id: str, candidate_name: str | None,
                  candidate_events: list[tuple[str, str, str]], extra: str = "") -> tuple[bool, str]:
    """Return (same_act, reason). Never raises; on AI failure returns (False, reason)."""
    try:
        from giantkelp_ai import AIAgent
        ours = known_upcoming(artist["id"])
        overlap = len({(d, c.lower()) for d, c, _ in ours} & {(d, c.lower()) for d, c, _ in candidate_events})
        prompt = CONFIRM_PROMPT.format(
            name=artist["name"], genres=", ".join(artist.get("genres") or []) or "unknown",
            our_events=_fmt(ours), platform=platform, overlap=overlap,
            candidate_id=candidate_id, candidate_name=candidate_name or "?",
            cand_events=_fmt(candidate_events[:12]), extra=extra,
        )
        agent = AIAgent(provider="openai", agent_name="pulse:match_confirm")
        resp = agent.fast_completion(user_prompt=prompt, json_output=True)
        data = json.loads(resp) if isinstance(resp, str) else resp
        same = bool(data.get("same")) and data.get("confidence") in ("high", "medium")
        return same, data.get("reason") or ""
    except Exception as e:
        logger.warning("confirm_match failed for %s/%s: %s", artist.get("name"), candidate_id, str(e)[:80])
        return False, f"AI check failed: {str(e)[:60]}"
