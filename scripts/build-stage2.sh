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
  actual=$(git -C "$source_dir" rev-parse HEAD) || {
    echo "build-stage2: $source_dir の HEAD を読めない（git のリポジトリではない）" >&2
    return 1
  }
  if [ "$actual" != "$revision" ]; then
    echo "build-stage2: $source_dir の HEAD がピン留めと一致しない（期待 $revision / 実際 $actual）。" >&2
    echo "build-stage2: 未作成のディレクトリを環境変数（SIGIL_CONTAINER など）で指すと、ピン留めのリビジョンを自動で取得する。" >&2
    return 1
  fi
  if [ -n "$(git -C "$source_dir" status --porcelain)" ]; then
    echo "build-stage2: $source_dir に未コミットの変更がある（ピン留め $revision の検証は作業ツリーが清潔なことを求める）。" >&2
    return 1
  fi
}

db=${SIGIL_DB_CORE:-"$scratch/sigil-db"}
rune=${SIGIL_RUNE_AUTH:-"$scratch/rune-auth"}
stash=${SIGIL_STASH_KV:-"$scratch/stash-kv"}
argus=${SIGIL_ARGUS_OBSERVE:-""}
if [ -z "$argus" ]; then
  if [ -f "/home/antigravity/goodnasubi/sigil-argus-observe/argus_observe.sigil" ]; then
    argus="/home/antigravity/goodnasubi/sigil-argus-observe"
  else
    argus="$scratch/argus-observe"
  fi
fi
fetch_pinned "$db" https://github.com/goodnasubi/sigil-db.git 9483e36f08c35bfc62b3beeb008a531887506037
fetch_pinned "$rune" https://github.com/goodnasubi/sigil-rune-auth.git 1aa36a7b571dd6ef1c211edb9514d6398c7d593d
fetch_pinned "$stash" https://github.com/goodnasubi/sigil-stash-kv.git 860185225ca88beea5a1d45e6ebde94cc4c4162d
if [ ! -f "$argus/argus_observe.sigil" ]; then
  fetch_pinned "$argus" https://github.com/goodnasubi/sigil-argus-observe.git 113aeed4932d841d752d752e77dc767ed6b4c886
fi

# The compiler resolves modules only under its source root.
root=$scratch/root
mkdir -p "$root/stash"
cp -R "$db/db" "$root/db"
cp "$rune"/sigil/rune*.sigil "$root/"
cp "$stash"/stash/*.sigil "$root/stash/"
cp "$argus/argus_observe.sigil" "$root/"
cp "$repo"/contract.sigil "$repo"/toro_*.sigil "$root/"

if [ "${TORO_STAGE3:-0}" = 1 ]; then
  container=${SIGIL_CONTAINER:-"$scratch/container"}
  herald=${SIGIL_HERALD:-"$scratch/herald"}
  fetch_pinned "$container" https://github.com/goodnasubi/sigil-container.git 6d42183935ffce211e2841da4c175ff58abee8d0
  fetch_pinned "$herald" https://github.com/goodnasubi/sigil-herald-queue.git c02dd0db5c52d3f5fe455d975c9c11d824b4de42
  cp -R "$container/container" "$root/"
  cp "$herald"/herald_*.sigil "$repo"/worker/toro_herald.sigil "$root/"
  "$sigil" build --root "$root" "$root/toro_container.sigil" main -o "$out/toro-container-config"
  "$sigil" build --root "$root" "$root/toro_herald.sigil" main -o "$out/toro-herald"
fi

"$sigil" check --trust-base toro_server --root "$root" "$root/toro_server.sigil"
"$sigil" build --trust-base toro_server --root "$root" "$root/toro_server.sigil" main -o "$out/toro"
"$sigil" build --raw-argv --root "$root" "$root/rune_cli.sigil" main -o "$out/rune-cli"

if [ "${TORO_TEST_FIXTURES:-0}" = 1 ]; then
  cp "$repo/tests/stage2_fixture.sigil" "$root/"
  "$sigil" check --root "$root" "$root/stage2_fixture.sigil"
  "$sigil" build --root "$root" "$root/stage2_fixture.sigil" main -o "$out/stage2-fixture"
fi

if [ "${TORO_STAGE4_FIXTURES:-0}" = 1 ]; then
  cp "$repo/tests/stage4_fixture.sigil" "$root/"
  "$sigil" build --root "$root" "$root/stage4_fixture.sigil" main -o "$out/stage4-fixture"
fi
