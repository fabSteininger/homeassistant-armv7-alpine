#!/bin/bash
# Build every HA release in VERSIONS below (fork default: just 2026.12.2; the
# commented-out older releases work too - 6.x dropped: av-16.0.1 cannot compile
# in the 2026.06.0 builder).
# Usage: ./build-3.sh [stages...] (default: all), e.g.
#   ./build-3.sh hacs_requirements hacs_resolve hacs_plan hacs_download hacs_wheels ha_compiled
# Exits on the first failed build with: notify "build-3 error"
# On full success: notify "build-3 success"
set -o nounset
set -o errexit
set -o pipefail
cd "$(dirname "$0")"

# Upstream relied on a shell function/alias from the author's environment; fall back to echo.
if ! declare -F notify >/dev/null 2>&1; then
  notify() { echo "notify: $*"; }
fi

STAGES=("$@")
if [ "${#STAGES[@]}" -eq 0 ]; then
  STAGES=(all)
fi

VERSIONS=(
  2026.12.2
#  2026.11.3
#  2026.11.2
#  2026.11.1
#  2026.11.0
#  2026.10.4
#  2026.10.3
#  2026.10.2
#  2026.10.1
#  2026.10.0
#  2026.9.4
#  2026.9.3
#  2026.9.2
#  2026.9.1
#  2026.9.0
#  2026.8.3
#  2026.8.2
#  2026.8.1
#  2026.8.0
#  2026.7.4
#  2026.7.3
#  2026.7.2
#  2026.7.1
#  2026.7.0
)

TOTAL=${#VERSIONS[@]}
N=0
for VER in "${VERSIONS[@]}"; do
  N=$((N+1))
  HA_VERSION="$VER" HACS_TOP=100000 HACS_CHECK_INDEX=local ./build.py --wheels build-3 --python-optimize "${STAGES[@]}" || {
    notify "build-3 error - $VER failed $N/$TOTAL"
    exit 1
  }
  notify "build-3 $VER succeeded $N/$TOTAL"
done

notify "build-3 success"
