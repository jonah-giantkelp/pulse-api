"""Discover `artists.songkick_id` from Songkick's own search (no AI).

For each active artist without a Songkick id (or every artist with --all):
  • exactly one exact-name match on the search page → verify the calendar
    page loads, record how many upcoming events it lists → set
  • no exact match, or several                        → leave null (report)
Dry run by default; --apply writes.

  poetry run python scripts/relink_songkick.py            # discovery report
  poetry run python scripts/relink_songkick.py --apply
"""

import argparse
import asyncio
import logging
import re
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s  %(message)s", datefmt="%H:%M:%S")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("relink_songkick")

from pulse_api.db import supabase  # noqa: E402
from pulse_api.sources.browser import close_session  # noqa: E402
from pulse_api.sources.scraping import search_url  # noqa: E402
from pulse_api.sources.songkick import SongkickSource, fetch_profile  # noqa: E402
from pulse_api.ai.confirm import confirm_match  # noqa: E402

_SLUG_RE = re.compile(r"songkick\.com/artists/(\d+-[a-z0-9-]+)")


async def _ai_pick(artist: dict, candidates: list[str]) -> tuple[str | None, str]:
    """Confirm candidate ids one by one with AI; first confirmed wins."""
    for slug in candidates[:3]:
        try:
            shown, events = await fetch_profile(slug)
        except Exception as e:
            logger.warning("     %s: %s", slug, str(e)[:80]); continue
        same, reason = confirm_match(artist, "songkick", slug, shown,
                                     [(e.date[:10], e.city or "?", e.venue or "?") for e in events])
        logger.info("     🤖 %s (%r) → %s: %s", slug, shown, "same" if same else "different", reason)
        if same:
            return slug, reason
    return None, "no candidate confirmed"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--all", action="store_true", help="re-check artists that already have an id")
    ap.add_argument("--artist", help="only artists whose name contains this")
    args = ap.parse_args()

    rows = supabase.table("artists").select("id,name,genres,songkick_id").eq("active", True).execute().data
    if not args.all:
        rows = [r for r in rows if not r["songkick_id"]]
    if args.artist:
        rows = [r for r in rows if args.artist.lower() in r["name"].lower()]
    rows.sort(key=lambda a: a["name"].lower())
    logger.info("🔎 %d artist(s)%s", len(rows), "" if args.apply else " (DRY RUN)")

    src = SongkickSource()
    setnew = none = ambiguous = failed = 0
    total_events = 0
    changes: list[tuple[str, str]] = []
    try:
        for a in rows:
            name = a["name"]
            try:
                hits = await src.search_artist(name)
            except Exception as e:
                failed += 1; logger.warning("  ❌ %-28s search: %s", name, str(e)[:90]); continue
            slug = None
            if len(hits) == 1:
                slug = hits[0].platform_id
            elif len(hits) > 1:
                logger.info("  🟡 %-28s %d same-name entries — asking AI", name, len(hits))
                slug, _ = await _ai_pick(a, [h.platform_id for h in hits])
                if not slug:
                    ambiguous += 1; continue
            else:
                # Songkick's own search missed it: web search for the page, then AI-confirm.
                url = await search_url(name, "songkick.com", path_pattern="/artists/", source_name="Songkick")
                m = _SLUG_RE.search(url or "")
                if not m:
                    none += 1; logger.info("  ⚪ %-28s no exact match, nothing via web search", name); continue
                logger.info("  🔎 %-28s web search → %s — asking AI", name, m.group(1))
                slug, _ = await _ai_pick(a, [m.group(1)])
                if not slug:
                    none += 1; continue
            try:
                events = await src.get_events(slug)
            except Exception as e:
                failed += 1; logger.warning("  ❌ %-28s %s: %s", name, slug, str(e)[:90]); continue
            setnew += 1; total_events += len(events)
            logger.info("  ➕ %-28s → %-34s %d upcoming", name, slug, len(events))
            changes.append((a["id"], slug))
    finally:
        await close_session()

    logger.info("📊 set=%d none=%d ambiguous=%d failed=%d | %d upcoming events across matched artists",
                setnew, none, ambiguous, failed, total_events)
    if not args.apply:
        logger.info("Dry run — re-run with --apply to write %d id(s)", len(changes))
        return 0
    for artist_id, slug in changes:
        supabase.table("artists").update({"songkick_id": slug}).eq("id", artist_id).execute()
    logger.info("✅ wrote %d id(s)", len(changes))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
