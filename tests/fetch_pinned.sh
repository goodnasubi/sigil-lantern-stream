#!/bin/sh
# Issue #13: fetch_pinned が、ピン留めと違う HEAD・汚れた作業ツリーを、理由つきのエラーで拒否することの確認
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# build-stage2.sh から fetch_pinned だけを取り出す
sed -n '/^fetch_pinned() {/,/^}/p' "$root/scripts/build-stage2.sh" > "$tmp/fn.sh"

git init -q "$tmp/src"
git -C "$tmp/src" -c user.email=t@example.com -c user.name=t commit -q --allow-empty -m one
head=$(git -C "$tmp/src" rev-parse HEAD)
other=0000000000000000000000000000000000000001

run() {
  ( . "$tmp/fn.sh"; fetch_pinned "$tmp/src" https://example.invalid/x.git "$1" ) 2> "$tmp/err"
}

run "$head" || { echo "fetch_pinned_test: 一致する HEAD が拒否された" >&2; cat "$tmp/err" >&2; exit 1; }

if run "$other"; then echo "fetch_pinned_test: 不一致の HEAD が受理された" >&2; exit 1; fi
grep -q "$other" "$tmp/err" && grep -q "$head" "$tmp/err" || { echo "fetch_pinned_test: 期待と実際のコミットが出力に無い" >&2; cat "$tmp/err" >&2; exit 1; }

touch "$tmp/src/dirty"
if run "$head"; then echo "fetch_pinned_test: 汚れた作業ツリーが受理された" >&2; exit 1; fi
grep -q "未コミット" "$tmp/err" || { echo "fetch_pinned_test: 汚れの理由が出力に無い" >&2; cat "$tmp/err" >&2; exit 1; }

echo "fetch_pinned tests passed."
