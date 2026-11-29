"""Run ONE event source for every tracked artist, from this machine.

Use when a source is blocked from Railway but works locally (Dice, Nov 2026).
Events go through the exact same path as the nightly sync: filter known
external ids → AI geo fill → upsert_events (AI clean, geo, dedup, link).
Each call is logged to sync_log with the normal source name.

  poetry run python scripts/sync_source.py --source dice
  poetry run python scripts/sync_source.py --source dice --dry-run
  poetry run python scripts/sync_source.py --source dice --artist "Jon Hopkins"
"""

import argparse
import asyncio
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s  %(message)s",
                    datefmt="%H:%M:%S")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("sync_source")

from pulse_api.db import supabase  # noqa: E402
from pulse_api.sources.bandsintown import BandsintownSource  # noqa: E402
from pulse_api.sources.base import SourceError  # noqa: E402
from pulse_api.sources.dice import DiceSource  # noqa: E402
from pulse_api.sources.ra import RASource  # noqa: E402
from pulse_api.sources.skiddle import SkiddleSource  # noqa: E402
from pulse_api.sources.songkick import SongkickSource
from pulse_api.sources.ticketmaster import TicketmasterSource  # noqa: E402
from pulse_api.sync.adapters import event_to_row  # noqa: E402
from pulse_api.sync.dedup import filter_known_external_ids  # noqa: E402
from pulse_api.sync.enrichment import ai_fill_geo  # noqa: E402
from pulse_api.sync.health import SourceHealth  # noqa: E402
from pulse_api.sources.browser import close_session  # noqa: E402
from pulse_api.sync.orchestrator import _log_sync, upsert_events  # noqa: E402

SOURCES = {
    "dice": (DiceSource, "dice_slug"),
    "bandsintown": (BandsintownSource, "bandsintown_name"),
    "ra": (RASource, "ra_id"),
    "ticketmaster": (TicketmasterSource, "ticketmaster_id"),
    "skiddle": (SkiddleSource, "skiddle_id"),
    "songkick": (SongkickSource, "songkick_id"),
}


def _tracked_artists(id_field: str, name_filter: str | None) -> list[dict]:
    tracked = supabase.table("user_artists").select("artist_id").execute()
    ids = list({r["artist_id"] for r in tracked.data})
    rows: list[dict] = []
    for i in range(0, len(ids), 100):
        q = (supabase.table("artists").select("*").in_("id", ids[i:i + 100])
             .eq("active", True).not_.is_(id_field, "null"))
        rows.extend(q.execute().data)
    if name_filter:
        rows = [a for a in rows if name_filter.lower() in a["name"].lower()]
    return sorted(rows, key=lambda a: a["name"].lower())


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, choices=sorted(SOURCES))
    ap.add_argument("--dry-run", action="store_true", help="fetch + report, write nothing")
    ap.add_argument("--artist", help="only artists whose name contains this")
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()

    source_cls, id_field = SOURCES[args.source]
    artists = _tracked_artists(id_field, args.artist)
    logger.info("🚀 %s: %d tracked artist(s) with %s%s", args.source, len(artists), id_field,
                " (DRY RUN)" if args.dry_run else "")

    health = SourceHealth()
    sem = asyncio.Semaphore(args.concurrency)
    found: list[dict] = []
    stale: list[str] = []

    async def one(artist: dict) -> None:
        async with sem:
            try:
                events = await source_cls().get_events(artist[id_field], artist.get("city"))
            except SourceError as e:
                logger.warning("  ❌ %-28s %s", artist["name"], str(e)[:110])
                health.record_error(args.source, str(e))
                if "404" in str(e) or "stale" in str(e):
                    stale.append(f"{artist['name']} ({artist[id_field]})")
                if not args.dry_run:
                    _log_sync(artist["id"], args.source, "error", error=str(e))
                return
            except Exception as e:
                logger.error("  ❌ %-28s %s", artist["name"], str(e)[:110])
                health.record_error(args.source, str(e))
                if not args.dry_run:
                    _log_sync(artist["id"], args.source, "error", error=str(e))
                return
            health.record_success(args.source, len(events))
            if not args.dry_run:
                _log_sync(artist["id"], args.source, "success", events_found=len(events))
            if events:
                logger.info("  🎫 %-28s %d event(s)", artist["name"], len(events))
                for e in events:
                    row = event_to_row(artist["id"], e, artist.get("city"))
                    if row is not None:
                        found.append(row)
            else:
                logger.info("  ⚪ %-28s 0 events", artist["name"])

    await asyncio.gather(*(one(a) for a in artists))
    await close_session()

    before = len(found)
    new = filter_known_external_ids(found)
    logger.info("📊 fetched %d event(s), %d already known, %d new", before, before - len(new), len(new))
    for line in health.summary_lines():
        logger.info(line)
    if stale:
        logger.warning("🧹 %d stale id(s) to re-link: %s", len(stale), "; ".join(stale[:15])
                       + (" …" if len(stale) > 15 else ""))

    if args.dry_run or not new:
        return 0

    # Upsert per artist, like the nightly run — small AI-clean prompts, visible progress.
    by_artist: dict[str, list[dict]] = {}
    for e in new:
        by_artist.setdefault(e["artist_id"], []).append(e)
    names = {a["id"]: a["name"] for a in artists}
    done = 0
    for i, (artist_id, batch) in enumerate(by_artist.items(), 1):
        logger.info("💾 [%d/%d] %s — %d new event(s)", i, len(by_artist), names.get(artist_id, artist_id), len(batch))
        try:
            missing_geo = [e for e in batch if not e.get("city")]
            if missing_geo:
                await ai_fill_geo(missing_geo, all_events=batch)
            upsert_events(batch)
            done += len(batch)
        except Exception as e:
            logger.error("  ❌ upsert failed for %s: %s", names.get(artist_id, artist_id), str(e)[:120])
    logger.info("✅ upserted %d/%d new event(s) from %s", done, len(new), args.source)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
