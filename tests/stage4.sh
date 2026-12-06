#!/bin/sh
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 1' HUP INT TERM

TORO_STAGE3=1 TORO_STAGE4_FIXTURES=1 "$root/scripts/build-stage2.sh" "$tmp"
PYTHONDONTWRITEBYTECODE=1 python3 "$root/tests/stage4.py" "$tmp"
