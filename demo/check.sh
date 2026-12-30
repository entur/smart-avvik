#!/usr/bin/env bash
# Runs the web image and checks routes, cache headers, the SSO page gate and the dev icon swap.
# Usage: check.sh <image>
#
# Runs as 101:101, the uid and gid the smart-avvik-web chart deploys with (the common chart sets
# runAsUser, runAsGroup and fsGroup from one value). Two containers: prd with SSO on, spelled "1"
# as sso.required() also accepts it, and dev with SSO off. Every failure prints a FAIL line;
# nothing exits early on a failed curl or grep.
set -uo pipefail

image=${1:?image}
here=$(cd "$(dirname "$0")" && pwd)
web_py="$here/../disruptions/api/web.py"
failed=0
names=()

fail() { echo "FAIL: $*"; failed=1; }

cleanup() { [ ${#names[@]} -gt 0 ] && docker rm -f "${names[@]}" >/dev/null 2>&1; }
trap cleanup EXIT

start() { # env sso -> prints the base URL
  local name="saw-check-$1-$$"
  names+=("$name")
  docker run -d --name "$name" --user 101:101 -p 127.0.0.1::8080 \
    -e "SMART_AVVIK_ENVIRONMENT=$1" -e "SSO_REQUIRED=$2" "$image" >/dev/null || return 1
  local port
  port=$(docker port "$name" 8080/tcp | head -1 | sed 's/.*://')
  for _ in $(seq 1 40); do
    if curl -fs -o /dev/null "http://127.0.0.1:$port/health"; then
      echo "http://127.0.0.1:$port"
      return 0
    fi
    sleep 0.25
  done
  docker logs "$name" >&2
  return 1
}

# Response headers, CR stripped; a connection failure reads as status 000 rather than exiting.
headers() { curl -s -o /dev/null -D - "$@" | tr -d '\r' || true; }
status_line() { head -1 <<<"$1"; }

expect() { # description url status [header-regex...]
  local desc=$1 url=$2 status=$3 h
  shift 3
  h=$(headers "$url")
  [ -n "$h" ] || h="HTTP/0 000"
  if ! grep -q "^HTTP/[0-9.]* $status" <<<"$h"; then
    fail "$desc: want $status, got $(status_line "$h")"
    return
  fi
  local re
  for re in "$@"; do
    grep -qi -- "$re" <<<"$h" || fail "$desc: no header matching '$re'"
  done
}

expect_absent() { # description url header-regex
  local h
  h=$(headers "$2")
  if grep -qi -- "$3" <<<"$h"; then fail "$1: unexpected header matching '$3'"; fi
}

prd=$(start prd 1) || { echo "FAIL: the prd container did not start"; exit 1; }
dev=$(start dev false) || { echo "FAIL: the dev container did not start"; exit 1; }
cookie=(-H "Cookie: smart_avvik_sso=present")

# --- Every app, with a session where one is needed. --------------------------------------------
for p in varsel historikk rushvarsel rushhistorikk meldinger demo; do
  h=$(headers "${cookie[@]}" "$prd/$p/")
  grep -q '^HTTP/[0-9.]* 200' <<<"$h" || fail "/$p/: want 200, got $(status_line "${h:-HTTP/0 000}")"
  grep -qi '^cache-control: no-cache' <<<"$h" || fail "/$p/: index.html is not no-cache"
  grep -qi '^etag:' <<<"$h" || fail "/$p/: no ETag"
  h=$(headers "${cookie[@]}" "$prd/$p")
  grep -q '^HTTP/[0-9.]* 301' <<<"$h" && grep -qi "^location: /$p/\$" <<<"$h" \
    || fail "/$p must redirect to /$p/, got $(status_line "${h:-HTTP/0 000}")"

  asset=$(curl -s "${cookie[@]}" "$prd/$p/" | grep -o "/$p/assets/[^\"]*\.js" | head -1 || true)
  if [ -z "$asset" ]; then
    fail "/$p/ names no asset"
    continue
  fi
  expect "$asset" "$prd$asset" 200 '^cache-control: public, max-age=31536000, immutable'
done

# --- Assets. -----------------------------------------------------------------------------------
asset=$(curl -s "$prd/varsel/" | grep -o '/varsel/assets/[^"]*\.js' | head -1 || true)
etag=$(headers "$prd$asset" | sed -n 's/^[Ee][Tt][Aa][Gg]: //p')
h=$(headers -H "If-None-Match: $etag" "$prd$asset")
grep -q '^HTTP/[0-9.]* 304' <<<"$h" && grep -qi 'immutable' <<<"$h" \
  || fail "an asset's 304 must keep the immutable cache-control"
# A rolling deploy can send a new index.html's asset request to an old pod; that 404 must not be
# cached for a year.
expect "missing asset" "$prd/varsel/assets/missing-0000.js" 404
expect_absent "missing asset" "$prd/varsel/assets/missing-0000.js" 'immutable'
h=$(headers -H 'Accept-Encoding: gzip' "$prd$asset")
if grep -qi '^content-encoding: gzip' <<<"$h"; then
  grep -qi '^vary: accept-encoding' <<<"$h" || fail "a gzipped response has no Vary: Accept-Encoding"
  [ "$(curl -s -H 'Accept-Encoding: gzip' "$prd$asset" | gzip -dc | shasum)" = "$(curl -s "$prd$asset" | shasum)" ] \
    || fail "the gzipped asset is not the asset"
else
  fail "assets are not gzipped (the node stage writes a .gz beside each text file)"
fi
expect_absent "an asset without Accept-Encoding" "$prd$asset" '^content-encoding'

# --- The PWA's own files. ----------------------------------------------------------------------
expect "sw.js" "$prd/varsel/sw.js" 200 '^cache-control: no-cache' '^content-type: \(text\|application\)/javascript'
expect "manifest" "$prd/varsel/manifest.webmanifest" 200 '^cache-control: no-cache' '^content-type: application/manifest+json'
expect "personvern" "$prd/varsel/personvern/" 200 '^cache-control: no-cache'
expect "personvern redirects" "$prd/varsel/personvern" 301 '^location: /varsel/personvern/$'
expect "version" "$prd/varsel/version.txt" 200 '^cache-control: no-cache'
etag=$(headers "$prd/varsel/" | sed -n 's/^[Ee][Tt][Aa][Gg]: //p')
h=$(headers -H "If-None-Match: $etag" "$prd/varsel/")
grep -q '^HTTP/[0-9.]* 304' <<<"$h" && grep -qi '^cache-control: no-cache' <<<"$h" \
  || fail "index.html's 304 must keep cache-control"
expect "unknown file" "$prd/varsel/nope" 404
expect "root" "$prd/" 404
expect "the notification API is not here" "$prd/notification-api/v1/journey-alerts" 404

# --- The SSO page gate (web.py). -----------------------------------------------------------------
expect "gated page without a session" "$prd/historikk/" 302 '^location: /auth/login?next=%2Fhistorikk%2F$'
expect "gated query rides inside next" "$prd/demo/?from=A&to=B" 302 '^location: /auth/login?next=%2Fdemo%2F%3Ffrom%3DA%26to%3DB$'
expect "gated bare prefix" "$prd/meldinger" 302 '^location: /auth/login?next=%2Fmeldinger$'
h=$(headers -H "Cookie: smart_avvik_sso=" "$prd/historikk/")
grep -q '^HTTP/[0-9.]* 302' <<<"$h" || fail "an empty cookie must not count as a session: $(status_line "${h:-HTTP/0 000}")"
# A decoded %0d%0a in the path must not write a header into the redirect.
h=$(headers "$prd/demo/%0d%0aX-Injected:%20yes")
grep -qi '^x-injected' <<<"$h" && fail "an encoded CR/LF in the path injects a response header"
grep -qi '^location: /auth/login?next=%2Fdemo%2F%250d%250aX-Injected%3A%2520yes$' <<<"$h" \
  || fail "the login redirect does not carry the raw path, encoded: $(grep -i '^location' <<<"$h")"
# A dot segment after assets/ must not pass the gate as an asset. curl sends it as written.
for p in /historikk/assets/../ /historikk/assets/%2e%2e/index.html; do
  h=$(headers --path-as-is "$prd$p")
  grep -q '^HTTP/[0-9.]* 404' <<<"$h" || fail "$p: want 404, got $(status_line "${h:-HTTP/0 000}")"
done
h=$(headers -X OPTIONS --request-target '*' "$prd")
grep -q '^HTTP/[0-9.]* 404' <<<"$h" || fail "OPTIONS *: want 404, got $(status_line "${h:-HTTP/0 000}")"
expect "public page without a session" "$prd/varsel/" 200
expect "public rushvarsel without a session" "$prd/rushvarsel/" 200
gated_asset=$(curl -s "${cookie[@]}" "$prd/historikk/" | grep -o '/historikk/assets/[^"]*\.js' | head -1 || true)
expect "gated app's assets need no session" "$prd$gated_asset" 200
expect "SSO_REQUIRED=false serves gated pages" "$dev/historikk/" 200

# --- dev's icon set under the prd names: every entry in web.DEV_ICONS. ----------------------------
swaps=$(python3 - "$web_py" <<'PY'
import ast, sys
for node in ast.parse(open(sys.argv[1]).read()).body:
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "DEV_ICONS" for t in node.targets):
        for name, variant in ast.literal_eval(node.value).items():
            print(name, variant)
PY
)
[ "$(wc -l <<<"$swaps")" -ge 7 ] || fail "web.DEV_ICONS: expected at least 7 swaps, parsed: $swaps"
while read -r name variant; do
  [ -n "$name" ] || continue
  prd_bytes=$(curl -sf "$prd$name" | shasum || true)
  dev_bytes=$(curl -sf "$dev$name" | shasum || true)
  variant_bytes=$(curl -sf "$prd$variant" | shasum || true)
  empty=$(printf '' | shasum)
  if [ "$variant_bytes" = "$empty" ]; then fail "$variant does not exist in the image"; continue; fi
  [ "$dev_bytes" = "$variant_bytes" ] || fail "dev does not serve $variant at $name"
  [ "$prd_bytes" != "$variant_bytes" ] || fail "prd serves the dev icon at $name"
  expect "dev $name" "$dev$name" 200 '^cache-control: no-cache'
done <<<"$swaps"

[ "$failed" = 0 ] && echo "ok"
exit "$failed"
