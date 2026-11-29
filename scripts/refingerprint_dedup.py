"""Recompute fingerprints for every event, then merge same-artist same-day duplicates.

Dry run by default: prints every proposed merge with its reason and writes
nothing. `--apply` writes the new fingerprints and performs the merges
(external ids, artists, favourites, notifications and images move to the
winner; the loser row is deleted).

Run this after ANY change to fingerprint.py or geo canonicalisation, and after
scripts/geo_backfill_apply.py — a city rewrite alone leaves the stale
fingerprints (and any duplicates they allowed) in place.

  poetry run python scripts/refingerprint_dedup.py            # dry run
  poetry run python scripts/refingerprint_dedup.py --no-ai    # dry run, show ambiguous pairs as ASK
  poetry run python scripts/refingerprint_dedup.py --apply
"""

import argparse
import logging
import sys
from collections import defaultdict
from datetime import timedelta

from dateutil import parser as dateparser

logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("refingerprint")

from pulse_api.db import supabase  # noqa: E402
from pulse_api.sync.dedup import TICKETING_SOURCES  # noqa: E402
from pulse_api.sync.fingerprint import date_bucket, make_fingerprint, make_fingerprint_loose  # noqa: E402
from pulse_api.sync.persistence import store_external_id  # noqa: E402
from pulse_api.sync.sameday import SAME_DAY_WINDOW_H, is_same_show, same_show_verdict  # noqa: E402

FIELDS = ("id, artist_id, title, date, date_precision, venue, city, country, source, source_id, "
          "ticket_url, fingerprint, fingerprint_loose, created_at")


def _all(table: str, select: str, order: str = "id") -> list[dict]:
    rows, page = [], 0
    while True:
        batch = (supabase.table(table).select(select).order(order)
                 .range(page * 1000, page * 1000 + 999).execute().data)
        rows.extend(batch)
        if len(batch) < 1000:
            return rows
        page += 1


def _score(e: dict, n_ext: int) -> tuple:
    return (
        e.get("source") in TICKETING_SOURCES,
        bool(e.get("ticket_url")),
        bool(e.get("venue")),
        n_ext,
        -(dateparser.parse(e["created_at"]).timestamp()),   # older wins ties
    )


class _UF:
    def __init__(self): self.p = {}
    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x
    def union(self, a, b): self.p[self.find(a)] = self.find(b)


def plan_fingerprints(events: list[dict]) -> list[dict]:
    """Rows whose fingerprints change under the current fingerprint rules."""
    changes = []
    for e in events:
        fp = make_fingerprint(e["artist_id"], e.get("venue"), e.get("date"), e.get("city"))
        fpl = make_fingerprint_loose(e.get("date"), e.get("city"))
        if fp != e.get("fingerprint") or fpl != e.get("fingerprint_loose"):
            changes.append({"id": e["id"], "fingerprint": fp, "fingerprint_loose": fpl})
    return changes


def plan_merges(events: list[dict], links: list[dict], *, use_ai: bool) -> tuple[list[list[dict]], list[tuple]]:
    """Group duplicate events. Returns (groups, decisions) where decisions are
    (a, b, same, reason) for every same-day pair examined."""
    by_id = {e["id"]: e for e in events}
    per_artist: dict[str, set[str]] = defaultdict(set)
    for e in events:
        if e.get("artist_id"):
            per_artist[e["artist_id"]].add(e["id"])
    for l in links:
        if l["event_id"] in by_id:
            per_artist[l["artist_id"]].add(l["event_id"])

    uf = _UF()
    decisions: list[tuple] = []
    seen_pairs: set[tuple] = set()
    window = timedelta(hours=SAME_DAY_WINDOW_H)
    for artist_id, ids in per_artist.items():
        evs = sorted((by_id[i] for i in ids if (by_id[i].get("date_precision") or "exact") == "exact"),
                     key=lambda e: e["date"])
        for i, a in enumerate(evs):
            ta = dateparser.parse(a["date"])
            for b in evs[i + 1:]:
                if dateparser.parse(b["date"]) - ta > window:
                    break
                if date_bucket(a["date"]) != date_bucket(b["date"]):
                    continue   # neighbouring nights, not the same day
                key = tuple(sorted((a["id"], b["id"])))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                if uf.find(a["id"]) == uf.find(b["id"]):
                    continue
                if use_ai:
                    same, reason = is_same_show(a, b)
                else:
                    verdict, reason = same_show_verdict(a, b)
                    same = verdict == "merge"
                    if verdict == "ask":
                        reason = "ASK " + reason
                decisions.append((a, b, same, reason))
                if same:
                    uf.union(a["id"], b["id"])

    groups: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        if e["id"] in uf.p:
            groups[uf.find(e["id"])].append(e)
    return [g for g in groups.values() if len(g) > 1], decisions


def merge_group(group: list[dict], n_ext: dict[str, int]) -> None:
    group.sort(key=lambda e: _score(e, n_ext.get(e["id"], 0)), reverse=True)
    winner, losers = group[0], group[1:]
    wid = winner["id"]
    for loser in losers:
        lid = loser["id"]
        # External ids: move, dropping any (source, external_id) the winner already has.
        w_ext = {(r["source"], r["external_id"]) for r in
                 supabase.table("event_external_ids").select("source,external_id").eq("event_id", wid).execute().data}
        for r in supabase.table("event_external_ids").select("id,source,external_id").eq("event_id", lid).execute().data:
            if (r["source"], r["external_id"]) in w_ext:
                supabase.table("event_external_ids").delete().eq("id", r["id"]).execute()
            else:
                supabase.table("event_external_ids").update({"event_id": wid}).eq("id", r["id"]).execute()
        if loser.get("source_id"):
            store_external_id(wid, loser["source"], loser["source_id"], loser.get("ticket_url"))
        # Artists on the bill.
        for r in supabase.table("event_artists").select("artist_id,billing,source").eq("event_id", lid).execute().data:
            supabase.table("event_artists").upsert(
                {"event_id": wid, **r}, on_conflict="event_id,artist_id").execute()
        # Per-user rows: move unless the user already has one on the winner.
        for table in ("user_event_favourites", "user_notifications"):
            w_users = {r["user_id"] for r in supabase.table(table).select("user_id").eq("event_id", wid).execute().data}
            for r in supabase.table(table).select("id,user_id").eq("event_id", lid).execute().data:
                if r["user_id"] not in w_users:
                    supabase.table(table).update({"event_id": wid}).eq("id", r["id"]).execute()
        supabase.table("event_images").update({"event_id": wid}).eq("event_id", lid).execute()
        # Fill gaps on the winner from the loser.
        fill = {k: loser[k] for k in ("venue", "city", "country", "ticket_url")
                if not winner.get(k) and loser.get(k) and loser[k] != "Unknown"}
        if fill:
            supabase.table("events").update(fill).eq("id", wid).execute()
        supabase.table("events").delete().eq("id", lid).execute()   # cascades the rest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-ai", action="store_true", help="don't call the AI for ambiguous pairs (dry run only)")
    args = ap.parse_args()
    use_ai = not args.no_ai or args.apply

    events = _all("events", FIELDS)
    links = _all("event_artists", "event_id, artist_id")
    ext = _all("event_external_ids", "id, event_id")
    n_ext: dict[str, int] = defaultdict(int)
    for r in ext:
        n_ext[r["event_id"]] += 1
    logger.info("Fetched %d events, %d artist links, %d external ids", len(events), len(links), len(ext))

    fp_changes = plan_fingerprints(events)
    logger.info("Fingerprints to rewrite: %d", len(fp_changes))
    if args.apply and fp_changes:
        for i in range(0, len(fp_changes), 200):
            for c in fp_changes[i:i + 200]:
                supabase.table("events").update(
                    {"fingerprint": c["fingerprint"], "fingerprint_loose": c["fingerprint_loose"]}
                ).eq("id", c["id"]).execute()
        logger.info("✅ fingerprints rewritten")

    groups, decisions = plan_merges(events, links, use_ai=use_ai)
    kept = [d for d in decisions if not d[2]]
    logger.info("\nSame-day pairs examined: %d  → merge %d, keep apart %d",
                len(decisions), len(decisions) - len(kept), len(kept))
    for a, b, _, reason in kept:
        logger.info("  KEEP  %s | %-28.28s | %-16.16s  vs  %-28.28s | %-16.16s  [%s]",
                    a["date"][:10], a.get("venue") or "?", a.get("city") or "?",
                    b.get("venue") or "?", b.get("city") or "?", reason)
    logger.info("\nMerge groups: %d (%d rows to delete)", len(groups), sum(len(g) - 1 for g in groups))
    reason_for: dict[tuple, str] = {tuple(sorted((a["id"], b["id"]))): r for a, b, s, r in decisions if s}
    for g in groups:
        g.sort(key=lambda e: _score(e, n_ext.get(e["id"], 0)), reverse=True)
        w = g[0]
        logger.info("  WINNER %s | %-40.40s | %-25.25s | %-14.14s | %s", w["date"][:10], w["title"], w.get("venue") or "?",
                    w.get("city") or "?", w["source"])
        for l in g[1:]:
            r = reason_for.get(tuple(sorted((w["id"], l["id"]))), "via group")
            logger.info("     drop %s | %-40.40s | %-25.25s | %-14.14s | %s  [%s]", l["date"][:10], l["title"],
                        l.get("venue") or "?", l.get("city") or "?", l["source"], r)

    if not args.apply:
        logger.info("\nDRY RUN — nothing written. Re-run with --apply to perform the above.")
        return 0
    for g in groups:
        merge_group(g, n_ext)
    logger.info("✅ merged %d group(s)", len(groups))
    return 0


if __name__ == "__main__":
    sys.exit(main())
