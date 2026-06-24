"""
Export property listing HTML from Qdrant to local files and Google Cloud Storage.

Pipeline:
  Qdrant scroll → filter new targets → fetch HTML via Selenium → save locally → upload GCS

Reuses existing components from the codebase:
  - iter_qdrant_targets / ListingTarget  (qdrant_to_raw_html_selenium.py)
  - SeleniumRawFetcher                   (qdrant_to_raw_html_selenium.py)
  - GcsHtmlSink                          (qdrant_to_raw_html_selenium.py)
  - filename_slug / clean_text           (qdrant_to_raw_html_selenium.py)
  - ProcessPoolExecutor + spawn pattern  (property_com_au_sold_index_selenium.py)

Usage:
  python export_property_html.py --limit 100
  python export_property_html.py --all
  python export_property_html.py --all --workers 4 --resume
  python export_property_html.py --all --gcs-bucket my-bucket --gcs-prefix properties --workers 4
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from qdrant_to_raw_html_selenium import (
    ListingTarget,
    SeleniumRawFetcher,
    GcsHtmlSink,
    clean_text,
    filename_slug,
    iter_qdrant_targets,
    looks_like_access_challenge,
)


DEFAULT_OUTPUT_DIR = "exported_html"
DEFAULT_BATCH_SIZE = 100
DEFAULT_STATE_FILE = "export_property_state.json"


STATE_ABBR = {
    "queensland": "Qld",
    "new-south-wales": "NSW",
    "victoria": "Vic",
    "western-australia": "WA",
    "south-australia": "SA",
    "tasmania": "Tas",
    "northern-territory": "NT",
    "australian-capital-territory": "ACT",
}


# ── Path helpers ──────────────────────────────────────────────────────────

def build_export_path(output_dir: Path, target: ListingTarget) -> Path:
    """Local file path: <output_dir>/ForSale/<StateAbbr>/<address>.html"""
    state = STATE_ABBR.get(target.state_slug, target.state_slug)
    slug = filename_slug(target.address)
    return output_dir / "ForSale" / state / f"{slug}.html"


def build_gcs_blob(prefix: str, target: ListingTarget) -> str:
    """GCS blob path: <prefix>/ForSale/<StateAbbr>/<address>.html"""
    state = STATE_ABBR.get(target.state_slug, target.state_slug)
    slug = filename_slug(target.address)
    parts = [clean_text(prefix).strip("/"), "ForSale", state, f"{slug}.html"]
    return "/".join(p for p in parts if p)


# ── State tracking (resume support) ──────────────────────────────────────

def load_state(path: Path) -> set[str]:
    """Load previously-processed URL set from state file."""
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(data.get("processed", []))
    except (json.JSONDecodeError, OSError):
        return set()


def save_state(path: Path, seen: set[str], lock: Any = None) -> None:
    """Atomically persist processed URL set."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "processed": sorted(seen),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    with _file_lock(lock):
        for attempt in range(6):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.2 * (attempt + 1))


@contextmanager
def _file_lock(lock: Any | None):
    """Serialise file writes across processes; no-op when lock is None."""
    if lock is None:
        yield
    else:
        with lock:
            yield


# ── Worker ────────────────────────────────────────────────────────────────

def _worker_process(task: tuple) -> dict:
    """Worker entry point. Each worker has its own browser and GCS sink.
    Returns dict with worker_id, ok, skipped, failed, errors, and
    processed_urls (list of successfully-processed URLs for state tracking).
    """
    (
        worker_id,
        chunk,
        output_dir,
        gcs_bucket,
        gcs_prefix,
        state_path,
        args_dict,
        lock,
    ) = task

    # Reconstruct namespace from serialised dict
    from argparse import Namespace
    worker_args = Namespace(**args_dict)

    result = {
        "worker_id": worker_id,
        "ok": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "processed_urls": [],
    }
    fetcher = None
    gcs_sink = None

    # Each worker creates its own GCS sink if configured
    if gcs_bucket:
        try:
            gcs_sink = GcsHtmlSink(gcs_bucket, prefix=gcs_prefix)
        except Exception as exc:
            print(f"[worker {worker_id}] GCS init failed: {exc}", flush=True)
            result["errors"].append(f"gcs_init:{exc}")
            # Continue without GCS — at least save locally

    try:
        # Create per-worker Selenium fetcher
        fetcher = SeleniumRawFetcher(
            headed=worker_args.headed,
            timeout=worker_args.timeout,
            page_settle=worker_args.page_settle,
            challenge_wait=worker_args.challenge_wait,
            retries=worker_args.selenium_retries,
            proxy=worker_args.proxy,
            uc=not worker_args.no_uc,
        )
        fetcher.__enter__()

        for target in chunk:
            local_path = build_export_path(Path(output_dir), target)

            # Skip if local file already exists and --resume
            if worker_args.resume and local_path.exists():
                result["skipped"] += 1
                result["processed_urls"].append(target.url)
                continue

            # Skip if already on GCS and --resume
            if worker_args.resume and gcs_sink and gcs_sink.exists(target):
                result["skipped"] += 1
                result["processed_urls"].append(target.url)
                continue

            # Fetch HTML
            try:
                html = fetcher.fetch(target.url)
            except Exception as exc:
                print(
                    f"[worker {worker_id}] fetch error {target.url}: {exc}",
                    flush=True,
                )
                result["failed"] += 1
                result["errors"].append(f"fetch:{target.url}:{exc}")
                continue

            # Check for access challenge after fetch
            if looks_like_access_challenge(html):
                print(
                    f"[worker {worker_id}] challenge {target.url}",
                    flush=True,
                )
                result["failed"] += 1
                result["errors"].append(f"challenge:{target.url}")
                continue

            # Save locally
            local_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                local_path.write_text(html, encoding="utf-8")
            except OSError as exc:
                print(
                    f"[worker {worker_id}] write error {local_path}: {exc}",
                    flush=True,
                )
                result["failed"] += 1
                result["errors"].append(f"write:{local_path}:{exc}")
                continue

            # Upload to GCS if configured
            if gcs_sink:
                try:
                    gcs_sink.upload_html(target, html)
                except Exception as exc:
                    print(
                        f"[worker {worker_id}] gcs upload error {target.url}: {exc}",
                        flush=True,
                    )
                    result["failed"] += 1
                    result["errors"].append(f"gcs:{target.url}:{exc}")
                    continue

            result["ok"] += 1
            result["processed_urls"].append(target.url)

    finally:
        if fetcher is not None:
            try:
                fetcher.__exit__(None, None, None)
            except Exception:
                pass

    return result


# ── Main ──────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export property listing HTML from Qdrant: fetch via Selenium, "
                    "save locally, and optionally upload to GCS."
    )
    # Qdrant
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument("--qdrant-api-key", default=None)
    parser.add_argument("--collection", default="PropertyForSaleQld",
                        help="Qdrant collection to export from.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help="Qdrant scroll batch size (default: %(default)s).")

    # Target selection
    limit_group = parser.add_mutually_exclusive_group()
    limit_group.add_argument("--limit", type=int, default=None,
                             help="Number of records to process.")
    limit_group.add_argument("--all", action="store_true",
                             help="Process all records in the collection.")

    # Filters (applied before processing)
    parser.add_argument("--states", nargs="+", default=None,
                        help="Filter by state slug(s).")
    parser.add_argument("--modes", nargs="+", default=None,
                        help="Filter by mode(s).")
    parser.add_argument("--urls", nargs="+", default=None,
                        help="Specific URLs to export (space-separated).")
    parser.add_argument("--skip-unknown", action="store_true",
                        help="Skip targets with unknown mode/state.")

    # Output
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR,
                        help="Local output directory (default: %(default)s).")
    parser.add_argument("--gcs-bucket", default=None,
                        help="GCS bucket name. If omitted, only save locally.")
    parser.add_argument("--gcs-prefix", default="",
                        help="GCS object prefix (path before ForSale/...).")

    # Resume / state
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE,
                        help="State file for resume tracking (default: %(default)s).")
    parser.add_argument("--resume", action="store_true",
                        help="Skip already-processed URLs (checks local file + GCS + state file).")

    # Selenium
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--page-settle", type=float, default=2.0)
    parser.add_argument("--challenge-wait", type=float, default=0.0)
    parser.add_argument("--selenium-retries", type=int, default=2)
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--no-uc", action="store_true",
                        help="Disable SeleniumBase UC mode.")

    # Parallel
    parser.add_argument("--workers", type=int, default=1,
                        help="Number of parallel browser processes (default: 1).")

    args = parser.parse_args()

    # ── Collect targets from Qdrant ────────────────────────────────────
    state_path = Path(args.state_file)
    seen = load_state(state_path) if args.resume else set()

    print(f"Qdrant     : {args.qdrant_url}")
    print(f"Collection : {args.collection}")
    print(f"Limit      : {'all' if args.all else args.limit}")
    print(f"Output dir : {args.output_dir}")
    print(f"GCS bucket : {args.gcs_bucket or '(local only)'}")
    print(f"Workers    : {args.workers}")
    print(f"Resume     : {'enabled' if args.resume else 'disabled'}")
    if args.resume and seen:
        print(f"State      : {len(seen)} previously processed")
    print("-" * 60)

    # Wrap args into a namespace-compatible dict for worker serialisation
    args_dict = dict(vars(args))

    # Scroll Qdrant and collect targets
    all_targets: list[ListingTarget] = []
    for target in iter_qdrant_targets(args):
        if args.resume and target.url in seen:
            continue
        all_targets.append(target)

    if not all_targets:
        print("No new targets to process.")
        return

    print(f"Targets    : {len(all_targets)} to process")
    print("-" * 60)

    output_dir = Path(args.output_dir)
    gcs_bucket = args.gcs_bucket
    gcs_prefix = clean_text(args.gcs_prefix)

    if args.workers > 1:
        # ── Parallel path ──────────────────────────────────────────────
        n_workers = min(args.workers, len(all_targets))
        chunk_size = (len(all_targets) + n_workers - 1) // n_workers
        chunks: list[list[ListingTarget]] = []
        for i in range(n_workers):
            start = i * chunk_size
            end = min(start + chunk_size, len(all_targets))
            chunks.append(all_targets[start:end])

        manager = multiprocessing.Manager()
        lock = manager.Lock()

        tasks = [
            (i, chunks[i], str(output_dir), gcs_bucket, gcs_prefix,
             str(state_path), args_dict, lock)
            for i in range(len(chunks))
        ]

        ctx = multiprocessing.get_context("spawn")
        total_ok = total_skipped = total_failed = 0
        any_error = None

        try:
            with ProcessPoolExecutor(max_workers=n_workers, mp_context=ctx) as pool:
                futures = {pool.submit(_worker_process, t): t[0] for t in tasks}
                for future in as_completed(futures):
                    wid = futures[future]
                    try:
                        r = future.result()
                    except Exception as exc:
                        print(f"[worker {wid}] raised: {exc}", flush=True)
                        any_error = exc
                        continue
                    total_ok += r["ok"]
                    total_skipped += r["skipped"]
                    total_failed += r["failed"]
                    if args.resume:
                        seen.update(r.get("processed_urls", []))
                    if r["errors"]:
                        # Show up to 3 errors per worker
                        for err in r["errors"][:3]:
                            print(f"  [worker {wid}] {err}", flush=True)
                    print(
                        f"[worker {wid}] done: ok={r['ok']} "
                        f"skipped={r['skipped']} failed={r['failed']}",
                        flush=True,
                    )
        finally:
            manager.shutdown()

        # Save final state
        if args.resume:
            save_state(state_path, seen)

        print("-" * 60)
        print(f"Total      : ok={total_ok} skipped={total_skipped} failed={total_failed}")

    else:
        # ── Sequential path ────────────────────────────────────────────
        fetcher = SeleniumRawFetcher(
            headed=args.headed,
            timeout=args.timeout,
            page_settle=args.page_settle,
            challenge_wait=args.challenge_wait,
            retries=args.selenium_retries,
            proxy=args.proxy,
            uc=not args.no_uc,
        )
        gcs_sink = None
        if gcs_bucket:
            try:
                gcs_sink = GcsHtmlSink(gcs_bucket, prefix=gcs_prefix)
            except Exception as exc:
                print(f"GCS init failed: {exc}", file=sys.stderr)
                print("Continuing without GCS upload.", file=sys.stderr)

        ok = skipped = failed = 0
        fetcher.__enter__()
        try:
            for idx, target in enumerate(all_targets):
                local_path = build_export_path(output_dir, target)
                print(
                    f"[{idx + 1}/{len(all_targets)}] "
                    f"{target.state_slug}/{target.address[:40]}"
                )

                # Skip if already processed
                if args.resume and local_path.exists():
                    skipped += 1
                    seen.add(target.url)
                    continue
                if args.resume and gcs_sink and gcs_sink.exists(target):
                    skipped += 1
                    seen.add(target.url)
                    continue

                # Fetch
                try:
                    html = fetcher.fetch(target.url)
                except Exception as exc:
                    print(f"  -> fetch failed: {exc}", flush=True)
                    failed += 1
                    continue

                if looks_like_access_challenge(html):
                    print(f"  -> access challenge", flush=True)
                    failed += 1
                    continue

                # Save locally
                local_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    local_path.write_text(html, encoding="utf-8")
                except OSError as exc:
                    print(f"  -> write failed: {exc}", flush=True)
                    failed += 1
                    continue

                # Upload to GCS
                if gcs_sink:
                    try:
                        gcs_sink.upload_html(target, html)
                    except Exception as exc:
                        print(f"  -> gcs upload failed: {exc}", flush=True)
                        failed += 1
                        continue

                ok += 1
                seen.add(target.url)

                # Periodic state save (every batch)
                if args.resume and ok % args.batch_size == 0:
                    save_state(state_path, seen)
                    print(f"  -> checkpoint: {ok} processed, {failed} failed")

        finally:
            fetcher.__exit__(None, None, None)

        # Final state save
        if args.resume:
            save_state(state_path, seen)

        print("-" * 60)
        print(f"Done       : ok={ok} skipped={skipped} failed={failed}")
        if gcs_sink:
            print(f"GCS        : gs://{gcs_bucket}/{gcs_prefix}")


if __name__ == "__main__":
    main()
