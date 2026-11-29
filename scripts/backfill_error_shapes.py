"""Backfill sync_log.error_shape and seed error_explanations from history.

Dry run by default: prints distinct shapes, how many a rule covers, and how
many would need one AI call each. --apply writes shapes + explanations.

  poetry run python scripts/backfill_error_shapes.py
  poetry run python scripts/backfill_error_shapes.py --apply [--no-ai]
"""

import argparse
import logging
import sys
from collections import Counter


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s  %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("backfill_shapes")

from pulse_api.db import supabase  # noqa: E402
from pulse_api.sync.errors import explain_by_rule, explain_shapes, normalise, shape_hash  # noqa: E402


def _unshaped_errors() -> list[tuple[str, str]]:
    out, start = [], 0
    while True:
        page = (supabase.table("sync_log").select("source,error_message").eq("status", "error")
                .is_("error_shape", "null").not_.is_("error_message", "null")
                .range(start, start + 999).execute().data)
        out += [(r["source"], r["error_message"]) for r in page]
        if len(page) < 1000:
            return out
        start += 1000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-ai", action="store_true", help="rules only; leave unknown shapes unexplained")
    args = ap.parse_args()
    rows = _unshaped_errors()
    logger.info("%d error rows without a shape", len(rows))
    by_source: dict[str, set[str]] = {}
    shapes = Counter()
    for source, msg in rows:
        by_source.setdefault(source, set()).add(msg.split("\n")[0][:300])
        shapes[(source, normalise(msg))] += 1
    ruled = sum(1 for (s, sh) in shapes if explain_by_rule(sh))
    logger.info("%d distinct shapes: %d covered by rules, %d would need AI", len(shapes), ruled, len(shapes) - ruled)
    for (source, sh), n in shapes.most_common(40):
        r = explain_by_rule(sh)
        logger.info("  %5d  %-16s %-9s %s", n, source, r[0] if r else "AI", sh[:110])
    if not args.apply:
        return 0

    added = explain_shapes(by_source, use_ai=not args.no_ai)
    logger.info("explanations added: %d", added)
    for msg in {m for _, m in rows}:
        supabase.table("sync_log").update({"error_shape": shape_hash(msg)}).eq("error_message", msg).is_("error_shape", "null").execute()
    logger.info("remaining unshaped error rows: %d", len(_unshaped_errors()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
