"""
Post-crawl pipeline: reconcile (Phase-2) + dedupe (Phase-3).

Run this AFTER all crawl sessions finish to:
1. Remove stale/sold records from Qdrant (reconcile)
2. Clean up any remaining URL-path duplicates (dedupe)

Usage
-----
    python pipeline.py ^
        --seen-urls property_qld_p1_seen_urls.jsonl,property_qld_p2_seen_urls.jsonl ^
        --audit property_qld_p1_audit.jsonl,property_qld_p2_audit.jsonl ^
        --collection PropertyForSaleQld ^
        --apply

Dry-run is the default. Add --apply to actually delete records.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


SCRIPT_DIR = Path(__file__).parent


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Post-crawl pipeline: reconcile (Phase-2) + dedupe (Phase-3)."
    )
    parser.add_argument("--collection", default="PropertyForSaleQld", help="Qdrant collection name")
    parser.add_argument("--qdrant-url", default="http://localhost:6333", help="Qdrant URL")
    parser.add_argument("--qdrant-api-key", default=None, help="Qdrant API key")
    parser.add_argument(
        "--seen-urls",
        required=True,
        help="Comma-separated list of seen_urls JSONL files from crawl sessions.",
    )
    parser.add_argument(
        "--audit",
        required=True,
        help="Comma-separated list of audit JSONL files from crawl sessions.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete stale records and deduplicate.",
    )
    parser.add_argument(
        "--dedupe-only",
        action="store_true",
        help="Skip reconciliation, run dedupe only.",
    )
    parser.add_argument(
        "--reconcile-only",
        action="store_true",
        help="Skip dedupe, run reconciliation only.",
    )
    args = parser.parse_args()

    # ----- Phase 2: Reconcile -----
    if not args.dedupe_only:
        print("=" * 60)
        print("Phase 2: Reconcile (remove stale records)")
        print("=" * 60)
        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "reconcile_qdrant.py"),
            "--collection", args.collection,
            "--qdrant-url", args.qdrant_url,
            "--seen-urls", args.seen_urls,
            "--audit", args.audit,
        ]
        if args.apply:
            cmd.append("--apply")
        result = subprocess.run(cmd)
        if result.returncode != 0:
            print(f"[ERROR] Reconciliation failed (exit code {result.returncode})")
            sys.exit(result.returncode)
        print()

    # ----- Phase 3: Dedupe -----
    if not args.reconcile_only:
        print("=" * 60)
        print("Phase 3: Dedupe (remove remaining URL-path duplicates)")
        print("=" * 60)
        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "dedupe_property_sold_records.py"),
            "--collection", args.collection,
            "--qdrant-url", args.qdrant_url,
            "--qdrant-only",
        ]
        if args.qdrant_api_key:
            cmd += ["--qdrant-api-key", args.qdrant_api_key]
        if args.apply:
            cmd.append("--apply")
        result = subprocess.run(cmd)
        if result.returncode != 0:
            print(f"[ERROR] Dedupe failed (exit code {result.returncode})")
            sys.exit(result.returncode)
        print()

    print("=" * 60)
    print("Pipeline complete.")
    print("=" * 60)


if __name__ == "__main__":
    main()
