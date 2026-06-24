"""
Reconcile Qdrant FOR_SALE collection against crawl results.

After crawling finishes, remove Qdrant records that are no longer
present on the website (stale/sold/delisted) by comparing against
the set of URLs that were actually seen during the crawl.

Usage
-----
    python reconcile_qdrant.py \
        --seen-urls property_qld_p1_seen_urls.jsonl,property_qld_p2_seen_urls.jsonl \
        --audit property_qld_p1_audit.jsonl,property_qld_p2_audit.jsonl \
        --apply

Dry-run is the default. Add --apply to delete records.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse, urlunparse

DEFAULT_COLLECTION = "PropertyForSaleQld"
QDURL = "http://localhost:6333"


# ---------------------------------------------------------------------------
# Helpers (mirrored from the scraper for consistency)
# ---------------------------------------------------------------------------


def _clean_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _normalise_url_key(url: str | None) -> str:
    if not url:
        return ""
    return _clean_url(url).lower()


# ---------------------------------------------------------------------------
# Load seen URLs from JSONL files produced by the scraper
# ---------------------------------------------------------------------------


def load_seen_urls(paths: list[Path]) -> dict[tuple[str, str], set[str]]:
    """Load seen URLs grouped by (suburb, postcode).

    Each line in the JSONL is:
      {"url": "...", "suburb": "...", "postcode": "..."}
    Returns:
      {(suburb, postcode): {normalized_url, ...}}
    """
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    total_lines = 0
    total_skipped = 0

    for path in paths:
        if not path.exists():
            print(f"  [SKIP] Seen URLs file not found: {path}")
            continue
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                total_lines += 1
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    total_skipped += 1
                    continue
                sub = (rec.get("suburb") or "").strip().lower()
                pc = (rec.get("postcode") or "").strip()
                url = rec.get("url") or ""
                if sub and pc and url:
                    seen[(sub, pc)].add(_normalise_url_key(url))
                else:
                    total_skipped += 1

    print(f"  Seen URLs files : {len(paths)}")
    print(f"  Total lines     : {total_lines}")
    print(f"  Skipped (bad)   : {total_skipped}")
    print(f"  Unique buckets  : {len(seen)}")
    return dict(seen)


# ---------------------------------------------------------------------------
# Load audit events to determine completed buckets
# ---------------------------------------------------------------------------


def load_completed_buckets(paths: list[Path]) -> set[tuple[str, str]]:
    """Return {(suburb, postcode)} for buckets that completed successfully."""
    completed: set[tuple[str, str]] = set()
    error_buckets: set[tuple[str, str]] = set()

    for path in paths:
        if not path.exists():
            print(f"  [SKIP] Audit file not found: {path}")
            continue
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue

                event = rec.get("event")
                sub = (rec.get("suburb") or "").strip().lower()
                pc = (rec.get("postcode") or "").strip()
                if not sub or not pc:
                    continue
                key = (sub, pc)

                if event == "bucket_completed":
                    completed.add(key)
                elif event in ("fetch_error", "access_challenge", "bucket_incomplete"):
                    error_buckets.add(key)

    # Remove completed-but-also-errored (shouldn't happen, but be safe)
    completed -= error_buckets

    print(f"  Audit files     : {len(paths)}")
    print(f"  Completed       : {len(completed)}")
    print(f"  Errored/skipped : {len(error_buckets)}")

    return completed


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


def reconcile(
    seen_urls: dict[tuple[str, str], set[str]],
    completed_buckets: set[tuple[str, str]],
    collection: str,
    qdrant_url: str,
    api_key: str | None,
    batch_size: int,
    apply: bool,
) -> tuple[int, int, int]:
    """Compare Qdrant records against seen URLs and delete stale ones.

    Returns (total_checked, stale_found, stale_deleted).
    """
    try:
        from qdrant_client import QdrantClient
        from qdrant_client.http import models
    except ImportError as exc:
        raise RuntimeError("Install qdrant-client: pip install qdrant-client") from exc

    client = QdrantClient(url=qdrant_url, api_key=api_key)

    total_checked = 0
    stale_found = 0
    stale_deleted = 0

    for (suburb, postcode) in sorted(completed_buckets):
        if (suburb, postcode) not in seen_urls:
            # Bucket was completed but no URLs were seen — this means
            # the website had 0 listings for this suburb. ALL Qdrant
            # records here are stale.
            known_urls: set[str] = set()
        else:
            known_urls = seen_urls[(suburb, postcode)]

        # Scroll Qdrant for all points in this suburb+postcode
        offset: object = None
        delete_ids: list[object] = []

        while True:
            points, offset = client.scroll(
                collection_name=collection,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
                scroll_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="suburb",
                            match=models.MatchValue(value=suburb),
                        ),
                        models.FieldCondition(
                            key="postcode",
                            match=models.MatchValue(value=postcode),
                        ),
                    ],
                ),
            )
            for p in points:
                total_checked += 1
                stored_url = (p.payload or {}).get("url", "")
                norm_url = _normalise_url_key(stored_url)
                if norm_url and norm_url not in known_urls:
                    delete_ids.append(p.id)
                    stale_found += 1
                elif not norm_url:
                    # No URL in payload — cannot verify, keep it
                    pass

            if offset is None:
                break

        # Delete in batches
        if apply and delete_ids:
            for start in range(0, len(delete_ids), batch_size):
                batch = delete_ids[start : start + batch_size]
                client.delete(
                    collection_name=collection,
                    points_selector=models.PointIdsList(points=batch),
                )
            stale_deleted += len(delete_ids)

        # Report progress periodically
        if total_checked % 5000 == 0 and total_checked > 0:
            print(f"  Progress: checked={total_checked} stale={stale_found} deleted={stale_deleted}")

    return total_checked, stale_found, stale_deleted


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile Qdrant FOR_SALE collection against crawl results."
    )
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--qdrant-url", default=QDURL)
    parser.add_argument("--qdrant-api-key", default=None)
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument(
        "--seen-urls",
        required=True,
        help="Comma-separated list of seen_urls JSONL files from scrape sessions.",
    )
    parser.add_argument(
        "--audit",
        required=True,
        help="Comma-separated list of audit JSONL files from scrape sessions.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete stale records from Qdrant.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Skip safety checks (use when you're sure seen_urls are complete).",
    )
    args = parser.parse_args()

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"Mode       : {mode}")
    print(f"Collection : {args.collection}")
    print(f"Qdrant     : {args.qdrant_url}")
    print()

    # Load data
    print("Loading seen URLs...")
    seen_paths = [Path(p.strip()) for p in args.seen_urls.split(",")]
    seen_urls = load_seen_urls(seen_paths)

    print()
    print("Loading audit events...")
    audit_paths = [Path(p.strip()) for p in args.audit.split(",")]
    completed_buckets = load_completed_buckets(audit_paths)

    # Safety check: if no seen URLs were loaded and Qdrant has records,
    # refuse to proceed — this would delete everything.
    if not seen_urls and not args.force:
        print()
        print("[SAFETY] No seen URLs loaded. If Qdrant has records, this would "
              "delete them all.")
        print("[SAFETY] Add --force to override, or check your --seen-urls paths.")
        print("Aborting.")
        return

    print()
    print("Reconciling...")
    total_checked, stale_found, stale_deleted = reconcile(
        seen_urls=seen_urls,
        completed_buckets=completed_buckets,
        collection=args.collection,
        qdrant_url=args.qdrant_url,
        api_key=args.qdrant_api_key,
        batch_size=args.batch_size,
        apply=args.apply,
    )

    print()
    print("=" * 60)
    print(f"Checked  : {total_checked}")
    print(f"Stale    : {stale_found}")
    print(f"Deleted  : {stale_deleted}")
    if not args.apply:
        print("Dry-run only. Re-run with --apply to delete.")
    print("Done.")


if __name__ == "__main__":
    main()
