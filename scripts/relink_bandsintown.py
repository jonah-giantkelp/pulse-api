"""Re-link fabricated `artists.bandsintown_name` values.

Earlier AI resolution invented ids like ``12345-foo`` / ``123456-foo`` when web
search found nothing. For each such artist:
  • web search (site:bandsintown.com/a/) → candidate slug
  • verify: load the page via the browser session, read the artist name
    Bandsintown shows, compare to ours (normalised, ≥0.85 similarity)
      – match     → replace
      – mismatch  → clear (wrong page; the nightly resolver may re-link later)
  • no candidate → clear (not on Bandsintown)
No step needs a human.

Dry run by default; --apply writes.

  poetry run python scripts/relink_bandsintown.py
  poetry run python scripts/relink_bandsintown.py --apply
"""

import argparse
import asyncio
import logging
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s  %(message)s",
                    datefmt="%H:%M:%S")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("relink_bit")

from pulse_api.db import supabase  # noqa: E402
from pulse_api.sources.bandsintown import BandsintownSource, fetch_page_name  # noqa: E402
from pulse_api.sources.browser import close_session  # noqa: E402

FAKE_RE = re.compile(r"^(1234567?8?|12345|999999|000000|1039)(-|$)")


def _latest_404_artist_ids() -> set[str]:
    """Artists with a bandsintown 404 in sync_log over the last 7 days."""
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    logs = (supabase.table("sync_log").select("artist_id,error_message")
            .eq("source", "bandsintown").eq("status", "error").gte("synced_at", since)
            .ilike("error_message", "%404%").limit(5000).execute().data)
    return {row["artist_id"] for row in logs}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.lower().replace("&", "and")
    return re.sub(r"[^a-z0-9]+", "", s)


def _same(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if na == nb or SequenceMatcher(None, na, nb).ratio() >= 0.85:
        return True
    # "Chic" vs "Nile Rodgers & Chic" — our name is a whole component of theirs
    return len(na) >= 4 and na in nb


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--artist", help="only artists whose name contains this")
    args = ap.parse_args()

    rows = supabase.table("artists").select("id,name,bandsintown_name").eq("active", True).execute().data
    rows = [r for r in rows if r["bandsintown_name"]]
    # scope: fabricated-looking ids, plus anything whose latest Bandsintown sync was a 404
    last404 = _latest_404_artist_ids()
    rows = [r for r in rows if FAKE_RE.match(r["bandsintown_name"]) or r["id"] in last404]
    if args.artist:
        rows = [r for r in rows if args.artist.lower() in r["name"].lower()]
    rows.sort(key=lambda a: a["name"].lower())
    logger.info("🔎 %d fabricated id(s)%s", len(rows), "" if args.apply else " (DRY RUN)")

    src = BandsintownSource()
    replace = clear = mismatch = failed = 0
    changes: list[tuple[str, str, str | None]] = []

    try:
        for a in rows:
            name, old = a["name"], a["bandsintown_name"]
            hits = await src.search_artist(name)
            if not hits:
                clear += 1
                logger.info("  🧹 %-28s %s → (not found)", name, old)
                changes.append((a["id"], old, None))
                continue
            slug = hits[0].platform_id
            try:
                shown = await fetch_page_name(slug)
            except Exception as e:
                failed += 1
                logger.warning("  ❌ %-28s %s: %s", name, slug, str(e)[:100])
                continue
            if shown and _same(name, shown):
                replace += 1
                logger.info("  🔁 %-28s %s → %s  (page: %s)", name, old, slug, shown)
                changes.append((a["id"], old, slug))
            else:
                mismatch += 1
                logger.info("  🧹 %-28s %s → (search gave %s, page shows %r) cleared", name, old, slug, shown)
                changes.append((a["id"], old, None))
    finally:
        await close_session()

    logger.info("📊 replace=%d clear=%d mismatch=%d verify-failed=%d", replace, clear, mismatch, failed)
    if not args.apply:
        logger.info("Dry run — re-run with --apply to write %d change(s)", len(changes))
        return 0
    for artist_id, _old, new in changes:
        supabase.table("artists").update({"bandsintown_name": new}).eq("id", artist_id).execute()
    logger.info("✅ wrote %d change(s)", len(changes))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
