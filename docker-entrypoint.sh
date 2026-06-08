#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${DATA_DIR:-/data}"
QDRANT_URL="${QDRANT_URL:-http://qdrant:6333}"
COLLECTION="${COLLECTION:-PropertyAddress}"

mkdir -p "$DATA_DIR"

wait_for_qdrant() {
  local retries="${QDRANT_WAIT_RETRIES:-60}"
  local sleep_seconds="${QDRANT_WAIT_SLEEP:-2}"

  for _ in $(seq 1 "$retries"); do
    if curl -fsS "$QDRANT_URL" >/dev/null; then
      return 0
    fi
    sleep "$sleep_seconds"
  done

  echo "Qdrant is not reachable at $QDRANT_URL" >&2
  return 1
}

has_arg() {
  local needle="$1"
  shift
  for arg in "$@"; do
    if [[ "$arg" == "$needle" ]]; then
      return 0
    fi
  done
  return 1
}

print_help() {
  cat <<EOF
Usage:
  HOST_DATA_DIR=/host/output docker compose run --rm app collect [script args]
  HOST_DATA_DIR=/host/output docker compose run --rm app download-html [script args]
  HOST_DATA_DIR=/host/output docker compose run --rm app qdrant-snapshot
  HOST_DATA_DIR=/host/output docker compose run --rm app qdrant-restore /data/PropertyAddress.snapshot

Environment:
  DATA_DIR=$DATA_DIR
  QDRANT_URL=$QDRANT_URL
  COLLECTION=$COLLECTION

Examples:
  HOST_DATA_DIR=/tmp/realestate docker compose run --rm app collect --modes buy sold --states queensland --resume
  HOST_DATA_DIR=/tmp/realestate docker compose run --rm app download-html --modes buy --states queensland --resume --keep-going
EOF
}

command="${1:-help}"
if [[ $# -gt 0 ]]; then
  shift
fi

case "$command" in
  collect)
    if ! has_arg "--dry-run" "$@"; then
      wait_for_qdrant
    fi
    exec python /app/real_estate_property_addresses_selenium.py \
      --qdrant-url "$QDRANT_URL" \
      --collection "$COLLECTION" \
      --output "$DATA_DIR/realestate_property_addresses.jsonl" \
      --checkpoint "$DATA_DIR/realestate_bucket_checkpoint.json" \
      --debug-html-dir "$DATA_DIR/realestate_debug_html_buckets" \
      "$@"
    ;;

  download-html)
    wait_for_qdrant
    exec python /app/qdrant_to_raw_html_selenium.py \
      --qdrant-url "$QDRANT_URL" \
      --collection "$COLLECTION" \
      --output-dir "$DATA_DIR/qdrant_raw_html_by_address" \
      "$@"
    ;;

  qdrant-snapshot)
    wait_for_qdrant
    response="$(curl -fsS -X POST "$QDRANT_URL/collections/$COLLECTION/snapshots")"
    snapshot_name="$(python -c 'import json,sys; print(json.load(sys.stdin)["result"]["name"])' <<< "$response")"
    output_path="$DATA_DIR/$snapshot_name"
    curl -fsS "$QDRANT_URL/collections/$COLLECTION/snapshots/$snapshot_name" -o "$output_path"
    echo "Saved snapshot: $output_path"
    ;;

  qdrant-restore)
    wait_for_qdrant
    snapshot_path="${1:-}"
    if [[ -z "$snapshot_path" ]]; then
      echo "Usage: qdrant-restore /data/PropertyAddress.snapshot" >&2
      exit 2
    fi
    curl -fsS -X POST "$QDRANT_URL/collections/$COLLECTION/snapshots/upload?wait=true" \
      -F "snapshot=@$snapshot_path"
    echo
    echo "Restored snapshot into collection: $COLLECTION"
    ;;

  help|-h|--help)
    print_help
    ;;

  *)
    echo "Unknown command: $command" >&2
    print_help >&2
    exit 2
    ;;
esac
