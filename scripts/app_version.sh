#!/usr/bin/env bash
# Writes app-version.json: the published one with CHANNEL's newest build set to BUILD. The other channels stay.
#   scripts/app_version.sh main|direct|play BUILD
# The number for main never goes down, so two merges whose runs finish in the wrong order do no harm. The other two can, to
# put a mistake right.
set -euo pipefail
CHANNEL=$1 BUILD=$2
[[ $CHANNEL =~ ^(main|direct|play)$ ]] || { echo "::error::channel must be main, direct or play"; exit 1; }
[[ $BUILD =~ ^[1-9][0-9]{0,8}$ ]] || { echo "::error::build must be a whole number, like 900"; exit 1; }
OLD='{"format":1,"newest":{}}'
# A failed request stops here: starting over would drop the other channels.
ASSETS=$(gh release view app-files --json assets --jq '.assets[].name')
if grep -qx app-version.json <<<"$ASSETS"; then OLD=$(gh release download app-files -p app-version.json -O -); fi
jq -e --arg c "$CHANNEL" --argjson b "$BUILD" \
  'if .format != 1 then error("unknown format") else . end | .newest[$c] = (if $c == "main" then ([.newest[$c] // 0, $b] | max) else $b end)' \
  <<<"$OLD" > app-version.json
cat app-version.json
