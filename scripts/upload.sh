#!/usr/bin/env bash
# Uploads files to a release, replacing older ones of the same name, and tries again when GitHub has an error.
#   scripts/upload.sh TAG FILE...
# "gh release upload --clobber" deletes the old file before it sends the new one, so one failed request can leave a state
# without its map or its file list. Trying again puts that right.
# Every file that the app checks gets its signature beside it, FILE.sig (scripts/sign_data.py). Both go up together: a
# phone that gets the new file with the old signature keeps what it has, and tries again later.
set -u
TAG=$1; shift
SIGS=$(mktemp -d); trap 'rm -rf "$SIGS"' EXIT
for f in "$@"; do
  SIG=$(python3 "$(dirname "$0")/sign_data.py" file "$TAG" "$f" "$SIGS") || { echo "::error::$TAG: couldn't sign $f"; exit 1; }
  for TRY in 1 2 3 4 5 6; do
    gh release upload "$TAG" "$f" ${SIG:+"$SIG"} --clobber && continue 2
    [ "$TRY" = 6 ] || { echo "$f: try $TRY failed" >&2; sleep $((TRY * ${UPLOAD_PAUSE:-15})); }
  done
  echo "::error::$TAG: couldn't upload $f"; exit 1
done
