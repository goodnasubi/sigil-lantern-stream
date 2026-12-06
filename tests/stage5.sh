#!/bin/sh
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
parent=$(CDPATH='' cd -- "$root/.." && pwd)
sigil=${SIGIL:-/home/antigravity/goodnasubi/sigil/target/release/sigil}
if [ ! -x "$sigil" ]; then
  sigil=${SIGIL:-sigil}
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 1' HUP INT TERM

export SIGIL="$sigil"
[ -d "$parent/sigil-db" ] && export SIGIL_DB_CORE="${SIGIL_DB_CORE:-$parent/sigil-db}"
[ -d "$parent/sigil-rune-auth" ] && export SIGIL_RUNE_AUTH="${SIGIL_RUNE_AUTH:-$parent/sigil-rune-auth}"
[ -d "$parent/sigil-stash-kv" ] && export SIGIL_STASH_KV="${SIGIL_STASH_KV:-$parent/sigil-stash-kv}"
[ -d "$parent/sigil-container" ] && export SIGIL_CONTAINER="${SIGIL_CONTAINER:-$parent/sigil-container}"
[ -d "$parent/sigil-herald-queue" ] && export SIGIL_HERALD="${SIGIL_HERALD:-$parent/sigil-herald-queue}"
[ -d "$parent/sigil-argus-observe" ] && export SIGIL_ARGUS_OBSERVE="${SIGIL_ARGUS_OBSERVE:-$parent/sigil-argus-observe}"

toro_out=${TORO_STAGE5_TORO:-"$tmp/toro"}
if [ ! -x "$toro_out/toro" ]; then
  TORO_STAGE3=1 TORO_STAGE4_FIXTURES=1 "$root/scripts/build-stage2.sh" "$toro_out"
fi

deps_out=${TORO_STAGE5_DEPS:-"$tmp/deps"}
mkdir -p "$deps_out"

if [ ! -x "$deps_out/atlas-dns" ]; then
  r="$tmp/build-atlas"
  mkdir -p "$r"
  cp -R "$parent/sigil-atlas-dns/sigil"/* "$r/"
  cp "$parent/sigil-argus-observe/argus_observe.sigil" "$r/"
  cp -R "$parent/sigil-db/db" "$r/db"
  cp -R "$parent/sigix/sigix" "$r/sigix"
  "$sigil" build --root "$r" "$r/dns/atlas.sigil" main -o "$deps_out/atlas-dns"
fi

if [ ! -x "$deps_out/shield-tls" ]; then
  "$sigil" build --root "$parent/sigil-shield-tls/sigil" \
    "$parent/sigil-shield-tls/sigil/stage7_interop_server.sigil" main -o "$deps_out/shield-tls"
fi

if [ ! -x "$deps_out/aegis-waf" ]; then
  r="$tmp/build-aegis"
  mkdir -p "$r"
  cp "$parent/sigil-aegis-waf/sigil"/*.sigil "$r/"
  cp "$parent/sigil-shield-tls/sigil/shield_proxy_v2.sigil" "$r/"
  cp "$parent/sigil-argus-observe/argus_observe.sigil" "$r/"
  "$sigil" build --root "$r" "$r/aegis_gateway.sigil" main -o "$deps_out/aegis-waf"
fi

if [ ! -x "$deps_out/sigix" ]; then
  "$sigil" build --root "$parent/sigix" "$parent/sigix/main.sigil" main -o "$deps_out/sigix"
fi

if [ ! -x "$deps_out/argus-observe" ]; then
  r="$tmp/build-argus"
  mkdir -p "$r"
  cp "$parent/sigil-argus-observe"/*.sigil "$r/"
  cp -R "$parent/sigil-db/db" "$r/db"
  cp "$parent/sigil-aegis-waf/tests/argus_collector.sigil" "$r/"
  "$sigil" build --root "$r" "$r/argus_collector.sigil" main -o "$deps_out/argus-observe"
fi

PYTHONDONTWRITEBYTECODE=1 python3 "$root/tests/stage5.py" "$toro_out" "$deps_out"
