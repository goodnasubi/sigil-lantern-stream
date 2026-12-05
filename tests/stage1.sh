#!/bin/sh
set -eu

sigil=${SIGIL:-sigil}
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
entry="$root/tests/stage1.sigil"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 1' HUP INT TERM

"$sigil" fmt --check "$root/contract.sigil" "$entry"
"$sigil" check --root "$root" "$entry"
"$sigil" run --root "$root" "$entry" main > "$tmp/evaluator.out"
"$sigil" build --root "$root" "$entry" main -o "$tmp/stage1"
"$tmp/stage1" > "$tmp/native.out"

printf 'stage1 ok\n()\n' > "$tmp/expected.out"
diff -u "$tmp/expected.out" "$tmp/evaluator.out"
diff -u "$tmp/expected.out" "$tmp/native.out"
printf 'stage1 ok (evaluator and native)\n'
