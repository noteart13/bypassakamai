#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${DATA_DIR:-/data}"
QDRANT_URL="${QDRANT_URL:-http://qdrant:6333}"
COLLECTION="${COLLECTION:-PropertyAddress}"
BROWSER_DISPLAY="${BROWSER_DISPLAY:-none}"
XVFB_SCREEN="${XVFB_SCREEN:-1920x1080x24}"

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

run_python() {
  if [[ "$BROWSER_DISPLAY" == "xvfb" ]]; then
    export DISPLAY="${DISPLAY:-:99}"
    Xvfb "$DISPLAY" -screen 0 "$XVFB_SCREEN" >/tmp/xvfb.log 2>&1 &
    xvfb_pid="$!"
    trap 'kill "$xvfb_pid" >/dev/null 2>&1 || true' EXIT
    sleep 1
  fi
  exec python "$@"
}

print_help() {
  cat <<EOF
Usage:
  HOST_DATA_DIR=/host/output docker compose run --rm app collect [script args]
  HOST_DATA_DIR=/host/output docker compose run --rm app collect-property-sold [script args]
  HOST_DATA_DIR=/host/output docker compose run --rm app collect-property-sold-html [script args]
  HOST_DATA_DIR=/host/output docker compose run --rm app download-html [script args]
  HOST_DATA_DIR=/host/output docker compose run --rm app qdrant-snapshot
  HOST_DATA_DIR=/host/output docker compose run --rm app qdrant-restore /data/PropertyAddress.snapshot

Environment:
  DATA_DIR=$DATA_DIR
  QDRANT_URL=$QDRANT_URL
  COLLECTION=$COLLECTION
  BROWSER_DISPLAY=$BROWSER_DISPLAY
  XVFB_SCREEN=$XVFB_SCREEN

Examples:
  HOST_DATA_DIR=/tmp/realestate docker compose run --rm app collect --modes buy sold --states queensland --resume
  HOST_DATA_DIR=/tmp/realestate docker compose run --rm app collect-property-sold --bucket-limit 3 --resume
  HOST_DATA_DIR=/tmp/realestate docker compose run --rm app collect-property-sold-html --bucket-limit 3 --limit 10 --resume
  BROWSER_DISPLAY=xvfb HOST_DATA_DIR=/tmp/realestate docker compose run --rm app collect --headed --modes buy --states queensland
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
    run_python /app/real_estate_property_addresses_selenium.py \
      --qdrant-url "$QDRANT_URL" \
      --collection "$COLLECTION" \
      --output "$DATA_DIR/realestate_property_addresses.jsonl" \
      --checkpoint "$DATA_DIR/realestate_bucket_checkpoint.json" \
      --debug-html-dir "$DATA_DIR/realestate_debug_html_buckets" \
      "$@"
    ;;

  collect-property-sold)
    if ! has_arg "--dry-run" "$@"; then
      wait_for_qdrant
    fi
    run_python /app/property_com_au_sold_index_selenium.py \
      --qdrant-url "$QDRANT_URL" \
      --collection "${PROPERTY_SOLD_COLLECTION:-PropertySoldIndex}" \
      --postcodes-csv "${POSTCODES_CSV:-/app/australian_postcodes.csv}" \
      --output "$DATA_DIR/property_sold_index.jsonl" \
      --checkpoint "$DATA_DIR/property_sold_checkpoint.json" \
      --overflow-output "$DATA_DIR/property_sold_overflow.csv" \
      --debug-html-dir "$DATA_DIR/property_sold_debug_html" \
      "$@"
    ;;

  collect-property-sold-html)
    run_python /app/property_com_au_sold_html_selenium.py \
      --postcodes-csv "${POSTCODES_CSV:-/app/australian_postcodes.csv}" \
      --output-dir "$DATA_DIR/qdrant_raw_html_by_address" \
      --checkpoint "$DATA_DIR/property_sold_html_checkpoint.json" \
      --debug-html-dir "$DATA_DIR/property_sold_html_debug" \
      "$@"
    ;;

  download-html)
    wait_for_qdrant
    run_python /app/qdrant_to_raw_html_selenium.py \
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
