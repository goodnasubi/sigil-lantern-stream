#!/bin/sh
set -eu

sigil=${SIGIL:-sigil}
repo=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
out=${1:?Usage: scripts/build-stage2.sh OUTPUT_DIRECTORY}
mkdir -p "$out"
out=$(CDPATH='' cd -- "$out" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
trap 'exit 1' HUP INT TERM

fetch_pinned() {
  source_dir=$1
  url=$2
  revision=$3
  if [ ! -d "$source_dir" ]; then
    git init -q "$source_dir"
    git -C "$source_dir" fetch -q --no-tags --depth=1 "$url" "$revision"
    git -C "$source_dir" checkout -q --detach FETCH_HEAD
  fi
  test "$(git -C "$source_dir" rev-parse HEAD)" = "$revision"
  test -z "$(git -C "$source_dir" status --porcelain)"
}

db=${SIGIL_DB_CORE:-"$scratch/sigil-db"}
rune=${SIGIL_RUNE_AUTH:-"$scratch/rune-auth"}
stash=${SIGIL_STASH_KV:-"$scratch/stash-kv"}
fetch_pinned "$db" https://github.com/goodnasubi/sigil-db.git 9483e36f08c35bfc62b3beeb008a531887506037
fetch_pinned "$rune" https://github.com/goodnasubi/sigil-rune-auth.git 1aa36a7b571dd6ef1c211edb9514d6398c7d593d
fetch_pinned "$stash" https://github.com/goodnasubi/sigil-stash-kv.git 860185225ca88beea5a1d45e6ebde94cc4c4162d

# The compiler resolves modules only under its source root.
root=$scratch/root
mkdir -p "$root/stash"
cp -R "$db/db" "$root/db"
cp "$rune"/sigil/rune*.sigil "$root/"
cp "$stash"/stash/*.sigil "$root/stash/"
cp "$repo"/contract.sigil "$repo"/toro_*.sigil "$root/"

"$sigil" check --trust-base toro_server --root "$root" "$root/toro_server.sigil"
"$sigil" build --trust-base toro_server --root "$root" "$root/toro_server.sigil" main -o "$out/toro"
"$sigil" build --raw-argv --root "$root" "$root/rune_cli.sigil" main -o "$out/rune-cli"

if [ "${TORO_TEST_FIXTURES:-0}" = 1 ]; then
  cp "$repo/tests/stage2_fixture.sigil" "$root/"
  "$sigil" check --root "$root" "$root/stage2_fixture.sigil"
  "$sigil" build --root "$root" "$root/stage2_fixture.sigil" main -o "$out/stage2-fixture"
fi
