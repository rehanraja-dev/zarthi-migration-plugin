#!/usr/bin/env bash
# Run one service's unit tests without reaching dev.
#   run_tests.sh <service> [-Dtest=Pattern | --package] [--online]
# --online needs a granted `net_build` approval. Exit 76 when an offline build misses a dependency.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
ZM() { python3 -I "$DIR/zmlib.py" "$@"; }
MVN="${ZMIG_MVN:-mvn}"

case "${1:-}" in -h|--help|"") sed -n '2,4p' "$0"; [ -n "${1:-}" ] && exit 0 || exit 2 ;; esac
svc="$1"; shift
online=0; dtest=""; package=0
for a in "$@"; do
  case "$a" in
    --online) online=1 ;;
    --package) package=1 ;;
    -Dtest=*) dtest="$a" ;;
    *) echo "run_tests: unknown argument $a" >&2; exit 2 ;;
  esac
done
case "$svc" in *[!a-z0-9-]*) echo "run_tests: bad service name" >&2; exit 2 ;; esac

REPO="$(ZM app-repo)" || exit 2
[ -d "$REPO/backend/services/$svc" ] || { echo "run_tests: no service $svc" >&2; exit 2; }
if [ $online -eq 1 ]; then ZM approval net_build >/dev/null || exit 77; fi

nested="$(grep -rl '@Nested' "$REPO/backend/services/$svc/src/test" 2>/dev/null | head -5)"
[ -n "$nested" ] && echo "warning: @Nested classes found (surefire default excludes may skip them): $(echo $nested | tr '\n' ' ')"

out="$(mktemp "${TMPDIR:-/tmp}/zmig-tests.XXXXXX")"
off="-o"; [ $online -eq 1 ] && off=""
cd "$REPO/backend" || exit 75
if [ $package -eq 1 ]; then
  POSTGRAPHILE_API_URL=http://127.0.0.1:9 "$MVN" -q $off -pl "services/$svc" -am package \
    -Dmaven.test.skip=true >"$out" 2>&1
else
  POSTGRAPHILE_API_URL=http://127.0.0.1:9 "$MVN" -q $off -pl "services/$svc" -am test \
    -Dsurefire.failIfNoSpecifiedTests=false ${dtest:+"$dtest"} >"$out" 2>&1
fi
rc=$?
ZM event run_tests "rc=$rc" "online=$online" >/dev/null 2>&1

if [ $rc -ne 0 ] && grep -Eq 'offline mode|has not been downloaded from it before|Cannot access .* in offline|Could not resolve dependencies' "$out"; then
  echo "run_tests: offline build is missing a dependency; rerun with --online (needs approval net_build)"
  grep -Em 3 'offline mode|not been downloaded|Could not resolve' "$out" | cut -c1-200
  rm -f "$out"; exit 76
fi
grep -E 'Tests run:|BUILD (SUCCESS|FAILURE)' "$out" | tail -5
if [ $rc -eq 0 ] && [ $package -eq 1 ]; then
  echo "package built: backend/services/$svc/target"
fi
if [ $rc -ne 0 ]; then
  awk '/<<< (FAILURE|ERROR)!|\[ERROR\]/{p=1} p{print; n++} n>=40{exit}' "$out"
fi
rm -f "$out"
exit $([ $rc -eq 0 ] && echo 0 || echo 1)
