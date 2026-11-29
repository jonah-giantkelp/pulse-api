"""Audit and repair `artists.dice_slug` against DICE's public artist directory.

For every active artist:
  • stored slug present in the directory          → keep
  • stored slug missing (404 / fabricated) …
      – exact-name directory match (one slug)     → replace
      – several same-name entries                 → leave, report (manual pick)
      – no entry                                  → clear (not on DICE)
  • no stored slug, exact single match            → set

Replacements are verified with a live page fetch (200 + profile) before writing.
Dry run by default; --apply writes.

  poetry run python scripts/relink_dice.py            # report only
  poetry run python scripts/relink_dice.py --apply
"""

import argparse
import asyncio
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s  %(message)s",
                    datefmt="%H:%M:%S")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("relink_dice")

from pulse_api.db import supabase  # noqa: E402
from pulse_api.sources import dice_directory as d  # noqa: E402
from pulse_api.sources.dice import DiceSource  # noqa: E402

LETTERS = [chr(c) for c in range(ord("a"), ord("z") + 1)] + ["other"]


async def _verify(slug: str) -> bool:
    try:
        await DiceSource().get_events(slug)  # raises SourceError on 404/non-200
        return True
    except Exception as e:
        logger.warning("   verify failed for %s: %s", slug, str(e)[:100])
        return False


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only-tracked", action="store_true", help="limit to artists someone tracks")
    args = ap.parse_args()

    q = supabase.table("artists").select("id,name,dice_slug").eq("active", True)
    if args.only_tracked:
        ids = list({r["artist_id"] for r in supabase.table("user_artists").select("artist_id").execute().data})
        rows = []
        for i in range(0, len(ids), 100):
            rows += q.in_("id", ids[i:i + 100]).execute().data
    else:
        rows = q.execute().data
    rows.sort(key=lambda a: a["name"].lower())
    logger.info("🔎 %d artist(s)%s", len(rows), "" if args.apply else " (DRY RUN)")

    await asyncio.gather(*(d.load_letter(l) for l in LETTERS))
    known: set[str] = set()
    for l in LETTERS:
        known |= await d.all_slugs(l)
    logger.info("📚 directory loaded: %d slugs", len(known))

    keep = replace = clear = setnew = ambiguous = failed = 0
    changes: list[tuple[str, str | None, str | None]] = []  # (id, old, new)

    for a in rows:
        name, old = a["name"], a["dice_slug"]
        if old and old in known:
            keep += 1
            continue
        matches = await d.lookup(name)
        if len(matches) > 1:
            ambiguous += 1
            logger.warning("  🟡 %-28s %d same-name entries: %s (old=%s)", name, len(matches), ", ".join(matches), old)
            continue
        new = matches[0] if matches else None
        if new and not await _verify(new):
            failed += 1
            continue
        if old and new:
            replace += 1; logger.info("  🔁 %-28s %s → %s", name, old, new)
        elif old and not new:
            clear += 1; logger.info("  🧹 %-28s %s → (not on DICE)", name, old)
        elif new:
            setnew += 1; logger.info("  ➕ %-28s (none) → %s", name, new)
        else:
            continue  # no slug, not on DICE — nothing to do
        changes.append((a["id"], old, new))

    logger.info("📊 keep=%d replace=%d clear=%d set=%d ambiguous=%d verify-failed=%d",
                keep, replace, clear, setnew, ambiguous, failed)
    if not args.apply:
        logger.info("Dry run — re-run with --apply to write %d change(s)", len(changes))
        return 0
    for artist_id, _old, new in changes:
        supabase.table("artists").update({"dice_slug": new}).eq("id", artist_id).execute()
    logger.info("✅ wrote %d change(s)", len(changes))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
