#!/usr/bin/env sh
# Catch Dice up from this machine (Dice 403s Railway's IP; works from here).
# Safe to re-run: already-known events are skipped. Pass --dry-run to only look.
#
#   ./scripts/sync_dice.sh            # fetch + write
#   ./scripts/sync_dice.sh --dry-run  # fetch + report only
set -eu
cd "$(dirname "$0")/.."
exec poetry run python scripts/sync_source.py --source dice "$@"
