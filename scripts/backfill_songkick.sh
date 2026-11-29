#!/usr/bin/env bash
# Songkick backfill: link ids from Songkick's own search (AI only for the few
# leftovers), then fetch and upsert every linked artist's upcoming events.
#
#   scripts/backfill_songkick.sh            # full run (writes ids + events)
#   scripts/backfill_songkick.sh --dry-run  # report only, writes nothing
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" == "--dry-run" ]]; then
  poetry run python scripts/relink_songkick.py
  echo; echo "(dry run: ids not written, so the event sync below only covers artists already linked)"
  poetry run python scripts/sync_source.py --source songkick --dry-run
else
  poetry run python scripts/relink_songkick.py --apply
  poetry run python scripts/sync_source.py --source songkick
fi
