#!/usr/bin/env bash
# Uploads files to a release, replacing older ones of the same name, and tries again when GitHub has an error.
#   scripts/upload.sh TAG FILE...
# "gh release upload --clobber" deletes the old file before it sends the new one, so one failed request can leave a state
# without its map or its file list. Trying again puts that right.
set -u
TAG=$1; shift
for f in "$@"; do
  for TRY in 1 2 3 4 5 6; do
    gh release upload "$TAG" "$f" --clobber && continue 2
    [ "$TRY" = 6 ] || { echo "$f: try $TRY failed" >&2; sleep $((TRY * ${UPLOAD_PAUSE:-15})); }
  done
  echo "::error::$TAG: couldn't upload $f"; exit 1
done
