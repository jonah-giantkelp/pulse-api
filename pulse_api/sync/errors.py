"""Turn raw sync errors into one plain sentence each — and only pay for it once.

A raw message is normalised into a *shape* (URLs, ids, numbers and quoted
strings stripped), hashed, and looked up in `error_explanations`. Known
shapes come from the RULES table below for free; a genuinely new shape gets
a single AI call at the end of a run, and the sentence is stored for reuse.
"""

import hashlib
import json
import logging
import re

from pulse_api.db import supabase

logger = logging.getLogger(__name__)

SEVERITIES = ("stale_id", "blocked", "rate_limited", "budget", "transient", "bug", "unknown")

# Order matters. HTTP status codes (3 digits) are kept — they carry meaning.
_SUBS = [
    (re.compile(r"https?://([^/\s'\"]+)[^\s'\"]*"), r"<url:\1>"),   # keep the host: it carries meaning
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<hex>"),
    (re.compile(r"'(?!<)[^'\s]{1,60}'"), "<str>"),   # single quoted token (a slug/id), not a quoted phrase
    (re.compile(r"\b\d{4,}\b|\b\d{1,2}\b|\b\d+\.\d+\b"), "<n>"),
    (re.compile(r"\s+"), " "),
]


def normalise(message: str) -> str:
    s = (message or "").split("\n")[0].strip()
    for pat, rep in _SUBS:
        s = pat.sub(rep, s)
    return s[:300]


def shape_hash(message: str) -> str:
    return hashlib.sha1(normalise(message).encode()).hexdigest()[:16]


# (regex on the normalised shape, severity, sentence). First match wins.
RULES: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"^$"), "unknown",
     "The source failed without giving a reason. If it keeps happening it needs looking at in the logs."),
    (re.compile(r"could not resolve slug|unknown artist|no artist", re.I), "stale_id",
     "The source doesn't recognise the id stored for this artist. It needs re-linking."),
    (re.compile(r"404.*stale (id|slug)|stale (id|slug)", re.I), "stale_id",
     "The id stored for this artist doesn't exist on the source any more. It needs re-linking."),
    (re.compile(r"HTTP 404|not found", re.I), "stale_id",
     "The source returned 'not found' for this artist's id. It probably needs re-linking."),
    (re.compile(r"cloudflare|just a moment|turnstile|challenge", re.I), "blocked",
     "The source is blocking our requests with a bot check. This affects every artist on it, not just this one."),
    (re.compile(r"browser session blocked|consecutive failures", re.I), "blocked",
     "The source started refusing our browser session mid-run, so the remaining artists were skipped."),
    (re.compile(r"exceeded the .*quota|quota|budget|billing|upgrade your plan", re.I), "budget",
     "Our paid allowance for this source is used up for the period. It needs topping up or waiting for the reset."),
    (re.compile(r"rapidapi.*\b429\b|\b429\b.*rapidapi", re.I), "budget",
     "RapidAPI returned 429, which for these plans means the monthly request budget is spent, not a temporary rate limit."),
    (re.compile(r"\b429\b|too many requests|rate.?limit", re.I), "rate_limited",
     "The source is rate-limiting us. This usually clears by the next run."),
    (re.compile(r"\b403\b|forbidden", re.I), "blocked",
     "The source refused the request (403). It is likely blocking our server's address."),
    (re.compile(r"timed? ?out|timeout", re.I), "transient",
     "The source was too slow to respond and the request timed out. Usually a one-off."),
    (re.compile(r"connect|ECONNRESET|ERR_HTTP_RESPONSE_CODE_FAILURE|network|ssl|certificate", re.I), "transient",
     "We couldn't reach the source because of a network problem. Usually a one-off."),
    (re.compile(r"neither __NEXT_DATA__|unrecognised|path missing|no window\.__data|layout", re.I), "bug",
     "The source's page layout has changed and our parser no longer understands it. Needs a code fix."),
    (re.compile(r"api.?key|unauthori[sz]ed|\b401\b", re.I), "bug",
     "The source rejected our API credentials. The key is missing, expired or wrong."),
    (re.compile(r"\b5\d\d\b|server error|bad gateway|unavailable", re.I), "transient",
     "The source itself is having an outage. Nothing to do on our side; it should recover."),
]


def explain_by_rule(shape: str) -> tuple[str, str] | None:
    for pat, severity, sentence in RULES:
        if pat.search(shape):
            return severity, sentence
    return None


def _ai_explain(shape: str, source: str | None) -> tuple[str, str]:
    """One cheap completion for a shape no rule covers."""
    from giantkelp_ai import AIAgent
    agent = AIAgent(provider="openai", agent_name="pulse:error_explainer")
    prompt = (
        "You explain scraper errors to a non-engineer who runs a gig-listing app.\n"
        f"Source: {source or 'unknown'}\nError (ids and urls already stripped): {shape}\n\n"
        "Reply as JSON: {\"sentence\": one plain sentence (max 25 words) saying what went wrong "
        "and whether it is likely a wrong id, the source blocking us, rate limiting, a one-off, "
        f"or a bug in our code; \"severity\": one of {list(SEVERITIES)}}}"
    )
    resp = agent.fast_completion(user_prompt=prompt, json_output=True)
    data = json.loads(resp) if isinstance(resp, str) else resp
    severity = data.get("severity") if data.get("severity") in SEVERITIES else "unknown"
    sentence = (data.get("sentence") or "").strip() or f"Unexplained error: {shape[:120]}"
    return severity, sentence


def explain_shapes(messages_by_source: dict[str, set[str]], *, use_ai: bool = True) -> int:
    """Ensure an explanation row exists for each (source, raw message). Returns rows added.

    Rules are free; AI is only called for shapes with no rule match and no stored row.
    """
    wanted: dict[str, tuple[str, str | None]] = {}
    for source, msgs in messages_by_source.items():
        for m in msgs:
            wanted[shape_hash(m)] = (normalise(m), source)
    if not wanted:
        return 0
    hashes = list(wanted)
    known: set[str] = set()
    for i in range(0, len(hashes), 200):
        rows = supabase.table("error_explanations").select("shape_hash").in_("shape_hash", hashes[i:i + 200]).execute().data
        known |= {r["shape_hash"] for r in rows}
    new_rows = []
    for h, (shape, source) in wanted.items():
        if h in known:
            continue
        ruled = explain_by_rule(shape)
        if ruled:
            severity, sentence, origin = ruled[0], ruled[1], "rule"
        elif use_ai:
            try:
                severity, sentence = _ai_explain(shape, source)
                origin = "ai"
            except Exception as e:
                logger.warning("error_explainer AI failed for %r: %s", shape[:60], str(e)[:80])
                continue
        else:
            continue
        new_rows.append({"shape_hash": h, "shape": shape, "source": source,
                         "sentence": sentence, "severity": severity, "origin": origin})
    for i in range(0, len(new_rows), 200):
        supabase.table("error_explanations").upsert(new_rows[i:i + 200], on_conflict="shape_hash").execute()
    if new_rows:
        logger.info("🧾 %d new error explanation(s) (%d via AI)", len(new_rows),
                    sum(r["origin"] == "ai" for r in new_rows))
    return len(new_rows)
