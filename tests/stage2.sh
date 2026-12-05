#!/bin/sh
set -eu

sigil=${SIGIL:-sigil}
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 1' HUP INT TERM

"$sigil" fmt --check "$root"/toro_*.sigil "$root/tests/stage2_fixture.sigil"
TORO_TEST_FIXTURES=1 "$root/scripts/build-stage2.sh" "$tmp"
python3 "$root/tests/stage2.py" "$tmp"
