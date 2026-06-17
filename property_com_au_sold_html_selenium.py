"""
Crawl property.com.au SOLD search results and save raw detail-page HTML files.

Example:
    python property_com_au_sold_html_selenium.py --bucket-limit 2 --max-pages-per-bucket 1 --limit 5 --headed
"""

from __future__ import annotations

import argparse
import csv
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from property_com_au_sold_index_selenium import (
    DEFAULT_STATE_SLUGS,
    SearchBucket,
    SeleniumFetcher,
    SoldIndexRecord,
    build_search_url,
    clean_text,
    extract_records,
    extract_total_results,
    load_buckets,
    looks_like_access_challenge,
    parse_states,
)


DEFAULT_OUTPUT_DIR = "qdrant_raw_html_by_address"
DEFAULT_CHECKPOINT = "property_sold_html_checkpoint.json"


def filename_slug(value: str, max_length: int = 150) -> str:
    text = clean_text(value).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    if not text:
        return "no-address"
    return text[:max_length].rstrip("-")


def property_id_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    match = re.search(r"-pid-(\d+)$", path, re.IGNORECASE)
    if match:
        return match.group(1)
    return re.sub(r"[^a-zA-Z0-9]+", "-", path).strip("-") or "unknown"


def output_path_for_record(output_dir: Path, record: SoldIndexRecord) -> Path:
    address_slug = filename_slug(record.address)
    property_id = property_id_from_url(record.url)
    return output_dir / "sold" / record.state_slug / f"{address_slug}-{property_id}.html"


def write_manifest_row(manifest_path: Path, row: dict, include_header: bool) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "saved_at",
        "status",
        "state_slug",
        "suburb",
        "postcode",
        "property_id",
        "address",
        "url",
        "html_path",
        "search_url",
        "search_page",
        "result_status",
    ]
    with manifest_path.open("a", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        if include_header:
            writer.writeheader()
        writer.writerow(row)


def load_checkpoint(path: Path) -> dict | None:
    if not path.exists():
        return None
    import json

    with path.open("r", encoding="utf-8") as file:
        checkpoint = json.load(file)
    if not isinstance(checkpoint, dict):
        raise RuntimeError(f"Invalid checkpoint file: {path}")
    return checkpoint


def save_checkpoint(path: Path, bucket_index: int, bucket: SearchBucket, page: int) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "bucket_index": bucket_index,
        "state_slug": bucket.state_slug,
        "suburb": bucket.suburb,
        "postcode": bucket.postcode,
        "page": page,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(path)


def save_debug_html(debug_dir: str | None, bucket: SearchBucket, page: int, html_text: str) -> Path | None:
    if not debug_dir:
        return None
    path = Path(debug_dir) / bucket.state_slug / bucket.suburb / f"{bucket.postcode}-page-{page}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html_text, encoding="utf-8")
    return path


def save_detail_html(
    fetcher: SeleniumFetcher,
    record: SoldIndexRecord,
    output_dir: Path,
    manifest_path: Path,
    manifest_needs_header: bool,
    args,
) -> tuple[bool, bool]:
    html_path = output_path_for_record(output_dir, record)
    if args.resume and html_path.exists():
        return False, manifest_needs_header

    print(f"    -> detail {property_id_from_url(record.url)} {record.url}", flush=True)
    result_status = "saved"
    try:
        html_text = fetcher.fetch(record.url)
        if looks_like_access_challenge(html_text):
            result_status = "challenge"
            if not args.save_challenges:
                print("       challenge page skipped", flush=True)
                return False, manifest_needs_header

        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html_text, encoding="utf-8")
    except Exception as exc:
        result_status = f"failed: {exc.__class__.__name__}"
        print(f"       {result_status}: {exc}", flush=True)
        if not args.keep_going:
            raise
        return False, manifest_needs_header

    write_manifest_row(
        manifest_path,
        {
            "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "status": record.status,
            "state_slug": record.state_slug,
            "suburb": record.suburb,
            "postcode": record.postcode,
            "property_id": property_id_from_url(record.url),
            "address": record.address,
            "url": record.url,
            "html_path": str(html_path),
            "search_url": record.search_url,
            "search_page": record.page,
            "result_status": result_status,
        },
        manifest_needs_header,
    )
    return True, False


def collect_and_save(args) -> int:
    states = parse_states(args.states)
    buckets = load_buckets(Path(args.postcodes_csv), states, args.include_non_delivery_areas)
    if args.bucket_limit:
        buckets = buckets[: args.bucket_limit]
    if not buckets:
        raise RuntimeError("No suburb/postcode buckets found after filtering.")

    output_dir = Path(args.output_dir)
    manifest_path = output_dir / "manifest.csv"
    checkpoint_path = Path(args.checkpoint)
    checkpoint = load_checkpoint(checkpoint_path) if args.resume else None
    start_bucket_index = int(checkpoint.get("bucket_index", 0)) if checkpoint else 0
    manifest_needs_header = not manifest_path.exists() or not args.resume

    if not args.resume and manifest_path.exists():
        manifest_path.unlink()

    print(f"States     : {', '.join(states)}")
    print(f"Buckets    : {len(buckets)}")
    print("Status     : sold")
    print(f"Output dir : {output_dir}")
    print(f"Resume     : {'enabled' if args.resume else 'disabled'}")
    if checkpoint:
        print(
            "Checkpoint : "
            f"bucket={checkpoint.get('bucket_index')} "
            f"{checkpoint.get('state_slug')}/{checkpoint.get('suburb')} "
            f"page={checkpoint.get('page')}"
        )
    print("-" * 72)

    total_saved = 0
    access_challenge_count = 0

    with SeleniumFetcher(
        headed=args.headed,
        timeout=args.timeout,
        page_settle=args.page_settle,
        challenge_wait=args.challenge_wait,
        retries=args.selenium_retries,
        proxy=args.proxy,
        uc=not args.no_uc,
    ) as fetcher:
        for bucket_index, bucket in enumerate(buckets):
            if bucket_index < start_bucket_index:
                continue

            start_page = 1
            if checkpoint and bucket_index == start_bucket_index:
                start_page = int(checkpoint.get("page") or 0) + 1

            bucket_seen_urls: set[str] = set()
            total_results = None

            for page in range(start_page, args.max_pages_per_bucket + 1):
                search_url = build_search_url(bucket, page)
                print(f"[{bucket_index + 1}/{len(buckets)}] {bucket.state_slug}/{bucket.suburb}-{bucket.postcode} page={page}")
                search_html = fetcher.fetch(search_url)
                debug_path = save_debug_html(args.debug_html_dir, bucket, page, search_html)

                if looks_like_access_challenge(search_html):
                    access_challenge_count += 1
                    message = f"  -> Access challenge for search page {search_url}"
                    if debug_path:
                        message += f" debug={debug_path}"
                    print(message)
                    if not args.skip_access_challenges:
                        raise RuntimeError(message)
                    if args.max_access_challenges is not None and access_challenge_count >= args.max_access_challenges:
                        raise RuntimeError(f"Stopped after {access_challenge_count} access challenges.")
                    break

                access_challenge_count = 0
                if total_results is None:
                    total_results = extract_total_results(search_html)

                records = extract_records(search_html, bucket, search_url, page)
                page_urls = {record.url for record in records}
                repeat_page = bool(records) and page > start_page and page_urls.issubset(bucket_seen_urls)
                if repeat_page:
                    print("  -> repeat page detected; pagination did not advance, moving to next bucket")
                    break
                bucket_seen_urls.update(page_urls)

                page_saved = 0
                for record in records:
                    saved, manifest_needs_header = save_detail_html(
                        fetcher,
                        record,
                        output_dir,
                        manifest_path,
                        manifest_needs_header,
                        args,
                    )
                    if saved:
                        page_saved += 1
                        total_saved += 1
                    if args.limit and total_saved >= args.limit:
                        save_checkpoint(checkpoint_path, bucket_index, bucket, page)
                        print(f"Limit reached: {args.limit}")
                        return total_saved
                    if args.detail_delay > 0:
                        time.sleep(args.detail_delay)

                save_checkpoint(checkpoint_path, bucket_index, bucket, page)
                print(
                    f"  total_results={total_results or 'unknown'} extracted={len(records)} "
                    f"html_saved={page_saved} total={total_saved}"
                )

                if not records:
                    break
                if total_results is not None and page * 20 >= total_results:
                    break
                if args.delay > 0:
                    time.sleep(args.delay)

    return total_saved


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Crawl property.com.au SOLD search results and save raw detail-page HTML."
    )
    parser.add_argument("--postcodes-csv", default="australian_postcodes.csv")
    parser.add_argument("--states", nargs="+", default=list(DEFAULT_STATE_SLUGS))
    parser.add_argument(
        "--include-non-delivery-areas",
        action="store_true",
        help="Include non-residential postcode rows such as LVR. Default keeps Delivery Area plus typed-empty rows with SA2 data.",
    )
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--checkpoint", default=DEFAULT_CHECKPOINT)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--no-uc", action="store_true")
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--max-pages-per-bucket", type=int, default=50)
    parser.add_argument("--bucket-limit", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None, help="Stop after this many saved HTML files.")
    parser.add_argument("--delay", type=float, default=3.0, help="Delay between search pages.")
    parser.add_argument("--detail-delay", type=float, default=1.0, help="Delay between detail pages.")
    parser.add_argument("--page-settle", type=float, default=2.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--selenium-retries", type=int, default=2)
    parser.add_argument("--challenge-wait", type=float, default=0.0)
    parser.add_argument("--debug-html-dir", default=None)
    parser.add_argument("--skip-access-challenges", action="store_true")
    parser.add_argument("--max-access-challenges", type=int, default=None)
    parser.add_argument("--save-challenges", action="store_true", help="Save challenge HTML pages instead of skipping them.")
    parser.add_argument("--keep-going", action="store_true")
    args = parser.parse_args()

    total = collect_and_save(args)
    print("-" * 72)
    print(f"Saved {total} property.com.au SOLD HTML files")


if __name__ == "__main__":
    main()
