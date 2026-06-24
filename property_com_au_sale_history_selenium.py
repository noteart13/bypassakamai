"""
Crawl property.com.au detail pages from a source JSONL of property URLs, extract the
"Property timeline" section (sale + listed + leased + withdrawn + built history), and
save structured records to JSONL and Qdrant.

Why this exists:
  property.com.au exposes a "Property timeline" section on each detail page with the
  full event history for that address. The existing index crawler
  (property_com_au_sold_index_selenium.py) only records the most recent SOLD event
  from the search index. This script goes one level deeper to collect the timeline.

Usage:
  # Dry run on 5 URLs (no Qdrant writes)
  python property_com_au_sale_history_selenium.py \\
      --source-jsonl property_sold_qld_graphql_postcodes.jsonl \\
      --limit 5 --dry-run --headed

  # Production with resume
  python property_com_au_sale_history_selenium.py \\
      --source-jsonl property_sold_qld_graphql_postcodes.jsonl \\
      --qdrant-url http://localhost:6333 \\
      --collection PropertySaleHistoryQld \\
      --resume --best-effort --delay 2.0
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup

from property_com_au_sold_index_selenium import (
    SeleniumFetcher,
    clean_text,
    looks_like_access_challenge,
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
BASE_URL = "https://www.property.com.au"
DEFAULT_COLLECTION = "PropertySaleHistoryQld"
DEFAULT_OUTPUT = "property_sale_history_qld.jsonl"
DEFAULT_CHECKPOINT = "property_sale_history_qld_checkpoint.json"
DEFAULT_AUDIT = "property_sale_history_qld_audit.jsonl"
DEFAULT_FAILED = "property_sale_history_qld_failed.csv"
DEFAULT_SEEN = "property_sale_history_qld_seen.json"

PRICE_RE = re.compile(r"\$([\d,]+)")
DATE_RE = re.compile(r"(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4})")
AGENT_RE = re.compile(r"\sby\s+(.+)$")
PID_RE = re.compile(r"-pid-(\d+)", re.IGNORECASE)
TIMELINE_SECTION = "Property timeline"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class TimelineEvent:
    year: str
    status: str
    title: str
    details: str
    date: str
    agent: str
    price_value: Optional[int]
    price_display: str

    def is_sale(self) -> bool:
        return self.status.lower() == "sold"


@dataclass
class SaleHistoryRecord:
    url: str
    address: str
    state_slug: str
    suburb: str
    postcode: str
    pid: str
    events: list[TimelineEvent]
    events_count: int
    sales_count: int
    has_history: bool
    source: str = "property.com.au"
    source_listing_key: str = ""
    source_sold_date: str = ""
    source_price: str = ""
    source_search_url: str = ""
    scraped_at: str = ""

    def to_payload(self) -> dict:
        payload = asdict(self)
        payload["events"] = [asdict(ev) for ev in self.events]
        return payload


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------
def _first_class(node, prefix_regex: str):
    """Find the first descendant whose class list contains a class matching prefix_regex.

    Returns the first element whose `class` attribute (a list) contains any class
    that matches the given regex pattern. Searches descendants, not the node itself.
    """
    if node is None:
        return None
    rx = re.compile(prefix_regex)
    # The article may itself be a match, but typically we want descendants.
    if any(rx.match(c) for c in (node.get("class") or [])):
        return node
    for desc in node.descendants:
        if not getattr(desc, "get", None):
            continue
        if any(rx.match(c) for c in (desc.get("class") or [])):
            return desc
    return None


def extract_sale_timeline(html: str) -> list[TimelineEvent]:
    """Extract property.com.au Property timeline events from rendered HTML.

    Returns a list of TimelineEvent objects. Empty list if the section is not found.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    section = soup.find("section", attrs={"aria-label": TIMELINE_SECTION})
    if not section:
        return []

    articles = section.find_all(
        "article", class_=re.compile(r"PropertyTimelineEvent__TimelineEventWrapper")
    )
    events: list[TimelineEvent] = []
    for article in articles:
        # year is on the parent year's <time datetime="YYYY">
        year_node = None
        parent = article
        for _ in range(8):
            parent = parent.parent if parent else None
            if parent is None:
                break
            time_node = parent.find("time", attrs={"datetime": True})
            if time_node and re.fullmatch(r"\d{4}", (time_node.get("datetime") or "").strip()):
                year_node = time_node
                break

        # status badge — span with class styles__Content-* contains "Sold"/"Listed for sale"/...
        status_node = article.find(
            "span", class_=re.compile(r"^styles__Content-")
        )
        status = status_node.get_text(" ", strip=True) if status_node else ""
        if status and not re.match(
            r"^(Sold|Listed for sale|Listed for rent|Leased|Withdrawn|Built)$", status
        ):
            status = ""

        # title (often the price for Sold events)
        title_node = _first_class(article, r"^PropertyTimelineEvent__EventTitle-")
        title = title_node.get_text(" ", strip=True) if title_node else ""

        # details (date + agent)
        details_node = _first_class(article, r"^PropertyTimelineEvent__EventDetails-")
        details = details_node.get_text(" ", strip=True) if details_node else ""

        date_iso = ""
        m = DATE_RE.search(details)
        if m:
            try:
                date_iso = datetime.strptime(m.group(1), "%d %b %Y").strftime("%Y-%m-%d")
            except ValueError:
                date_iso = ""

        agent = ""
        m = AGENT_RE.search(details)
        if m:
            agent = m.group(1).strip()

        price_value: Optional[int] = None
        m = PRICE_RE.search(title or "")
        if m:
            try:
                price_value = int(m.group(1).replace(",", ""))
            except ValueError:
                price_value = None

        price_display = title if price_value else ""

        events.append(
            TimelineEvent(
                year=(year_node.get("datetime") if year_node else "").strip(),
                status=status,
                title=title,
                details=details,
                date=date_iso,
                agent=agent,
                price_value=price_value,
                price_display=price_display,
            )
        )
    return events


def pid_from_url(url: str) -> str:
    m = PID_RE.search(url or "")
    if m:
        return m.group(1)
    return ""


# ---------------------------------------------------------------------------
# Qdrant sink
# ---------------------------------------------------------------------------
class QdrantHistorySink:
    def __init__(self, url: str, collection: str, api_key: str | None = None, batch_size: int = 50, recreate: bool = False):
        try:
            from qdrant_client import QdrantClient
            from qdrant_client.http import models
        except ImportError as exc:
            raise RuntimeError("Missing qdrant-client. Install with: pip install qdrant-client") from exc

        self.client = QdrantClient(url=url, api_key=api_key)
        self.models = models
        self.url = url
        self.collection = collection
        self.batch_size = batch_size
        self.recreate = recreate
        self.ensure_collection()

    def ensure_collection(self) -> None:
        try:
            if self.recreate and self.client.collection_exists(self.collection):
                self.client.delete_collection(self.collection)
            if self.client.collection_exists(self.collection):
                return
            self.client.create_collection(
                collection_name=self.collection,
                vectors_config=self.models.VectorParams(size=1, distance=self.models.Distance.COSINE),
            )
        except Exception as exc:
            raise RuntimeError(
                f"Cannot connect to Qdrant at {self.url}. Start Qdrant first or use --dry-run."
            ) from exc

    def upsert(self, records: list[SaleHistoryRecord]) -> int:
        count = 0
        batch = []
        for rec in records:
            payload = rec.to_payload()
            pid = pid_from_url(rec.url) or uuid.uuid5(
                uuid.NAMESPACE_URL, rec.url
            ).hex
            batch.append(
                self.models.PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"history:{pid}")),
                    vector=[0.0],
                    payload=payload,
                )
            )
            if len(batch) >= self.batch_size:
                self.client.upsert(collection_name=self.collection, points=batch)
                count += len(batch)
                batch = []
        if batch:
            self.client.upsert(collection_name=self.collection, points=batch)
            count += len(batch)
        return count

    def load_existing_pids(self, batch_size: int = 1000) -> set[str]:
        """Scroll the collection and return pids already present."""
        pids: set[str] = set()
        offset = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                payload = point.payload or {}
                pid = clean_text(payload.get("pid"))
                if pid:
                    pids.add(pid)
                else:
                    url = clean_text(payload.get("url"))
                    if url:
                        pids.add(url)
            if offset is None:
                break
        return pids


# ---------------------------------------------------------------------------
# JSONL / checkpoint helpers
# ---------------------------------------------------------------------------
def load_source_urls(jsonl_path: Path) -> list[dict]:
    """Read source JSONL and return list of records (each with at least 'url')."""
    if not jsonl_path.exists():
        raise RuntimeError(f"source-jsonl not found: {jsonl_path}")
    records = []
    with jsonl_path.open("r", encoding="utf-8") as file:
        for line in file:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if clean_text(rec.get("url")) and "-pid-" in rec["url"]:
                records.append(rec)
    return records


def load_seen_pids(seen_path: Path) -> set[str]:
    if not seen_path.exists():
        return set()
    try:
        data = json.loads(seen_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data}
    except Exception:
        pass
    return set()


def save_seen_pids(seen_path: Path, seen: set[str]) -> None:
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = seen_path.with_suffix(seen_path.suffix + ".tmp")
    tmp.write_text(json.dumps(sorted(seen), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(seen_path)


def load_checkpoint(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_checkpoint(path: Path, source_index: int, processed: int, saved: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source_index": source_index,
        "processed": processed,
        "saved": saved,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def append_jsonl(path: Path, records: list[SaleHistoryRecord]) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        for rec in records:
            file.write(json.dumps(rec.to_payload(), ensure_ascii=False) + "\n")


def append_failed(path: Path, row: dict, include_header: bool) -> None:
    fieldnames = [
        "source_index", "url", "pid", "reason", "detail",
        "suburb", "postcode", "events_count", "scraped_at",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = include_header and not path.exists()
    with path.open("a", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        if needs_header:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in fieldnames})


def append_audit(path: Path, event: str, **fields) -> None:
    payload = {
        "event": event,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    payload.update(fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(payload, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def collect(args) -> dict:
    source_path = Path(args.source_jsonl)
    output_path = Path(args.output)
    checkpoint_path = Path(args.checkpoint)
    audit_path = Path(args.audit)
    failed_path = Path(args.failed)
    seen_path = Path(args.seen)

    source_records = load_source_urls(source_path)
    if args.start_index is not None:
        source_records = source_records[args.start_index :]
    if args.limit is not None:
        source_records = source_records[: args.limit]
    if not source_records:
        raise RuntimeError("No source records after filtering.")

    seen_pids = load_seen_pids(seen_path)
    if args.resume:
        # also use checkpoint to know where we are
        checkpoint = load_checkpoint(checkpoint_path) or {}
        ck_index = int(checkpoint.get("source_index", 0))
        if args.start_index is None:
            source_records = source_records[ck_index:]
        print(f"Resuming from checkpoint: source_index={ck_index}")
    else:
        # start fresh: remove old outputs
        if output_path.exists():
            output_path.unlink()
        if audit_path.exists():
            audit_path.unlink()
        if failed_path.exists():
            failed_path.unlink()

    sink: QdrantHistorySink | None = None
    if not args.dry_run:
        sink = QdrantHistorySink(
            args.qdrant_url, args.collection, args.qdrant_api_key,
            batch_size=args.batch_size, recreate=args.recreate_collection,
        )
        existing_pids = sink.load_existing_pids()
        seen_pids.update(existing_pids)
        print(f"Pre-loaded {len(existing_pids)} pids from Qdrant collection '{args.collection}'.")

    print(f"Source        : {source_path}")
    print(f"Source count  : {len(source_records)}")
    print(f"Output        : {output_path}")
    print(f"Audit         : {audit_path}")
    print(f"Failed        : {failed_path}")
    print(f"Seen pids     : {seen_path}")
    print(f"Qdrant        : {'disabled (dry-run)' if args.dry_run else args.qdrant_url}")
    print(f"Collection    : {args.collection}")
    print(f"Resume        : {'enabled' if args.resume else 'disabled'}")
    print(f"Best effort   : {'enabled' if args.best_effort else 'disabled'}")
    print(f"Workers       : 1 (sequential)")
    print(f"Delay         : {args.delay}s")
    print("-" * 78)

    total_processed = 0
    total_saved = 0
    total_with_history = 0
    total_failed = 0
    total_challenges = 0
    access_challenge_streak = 0
    failed_needs_header = not failed_path.exists() or args.resume

    with SeleniumFetcher(
        headed=args.headed,
        timeout=args.timeout,
        page_settle=args.page_settle,
        challenge_wait=args.challenge_wait,
        retries=args.selenium_retries,
        proxy=args.proxy,
        uc=not args.no_uc,
    ) as fetcher:
        for idx, src in enumerate(source_records):
            url = clean_text(src.get("url"))
            pid = pid_from_url(url)
            if pid and pid in seen_pids:
                continue
            total_processed += 1
            print(f"[{total_processed}/{len(source_records)}] pid={pid or '-'} {url}")

            events: list[TimelineEvent] = []
            try:
                html = fetcher.fetch(url, settle=True)
            except Exception as exc:
                detail = f"{exc.__class__.__name__}: {clean_text(exc)}"
                print(f"  -> fetch error: {detail}")
                total_failed += 1
                append_failed(
                    failed_path,
                    {
                        "source_index": idx,
                        "url": url,
                        "pid": pid,
                        "reason": "fetch_error",
                        "detail": detail,
                        "suburb": src.get("suburb", ""),
                        "postcode": src.get("postcode", ""),
                        "events_count": 0,
                    },
                    failed_needs_header,
                )
                failed_needs_header = False
                append_audit(audit_path, "fetch_error", url=url, pid=pid, error=detail)
                if not args.best_effort:
                    raise
                save_checkpoint(checkpoint_path, idx, total_processed, total_saved)
                continue

            if looks_like_access_challenge(html):
                total_challenges += 1
                access_challenge_streak += 1
                print(f"  -> access challenge ({total_challenges} total, streak={access_challenge_streak})")
                append_failed(
                    failed_path,
                    {
                        "source_index": idx,
                        "url": url,
                        "pid": pid,
                        "reason": "access_challenge",
                        "detail": "Akamai challenge page",
                        "suburb": src.get("suburb", ""),
                        "postcode": src.get("postcode", ""),
                        "events_count": 0,
                    },
                    failed_needs_header,
                )
                failed_needs_header = False
                append_audit(audit_path, "access_challenge", url=url, pid=pid)
                if access_challenge_streak >= args.max_access_challenges:
                    save_checkpoint(checkpoint_path, idx, total_processed, total_saved)
                    raise RuntimeError(
                        f"Stopped after {access_challenge_streak} consecutive access challenges."
                    )
                save_checkpoint(checkpoint_path, idx, total_processed, total_saved)
                if args.delay > 0:
                    time.sleep(args.delay)
                continue

            access_challenge_streak = 0

            events = extract_sale_timeline(html)
            sales_count = sum(1 for ev in events if ev.is_sale())
            has_history = sales_count >= 2
            if has_history:
                total_with_history += 1

            record = SaleHistoryRecord(
                url=url,
                address=clean_text(src.get("address")) or "",
                state_slug=clean_text(src.get("state_slug")) or "queensland",
                suburb=clean_text(src.get("suburb")) or "",
                postcode=clean_text(src.get("postcode")) or "",
                pid=pid,
                events=events,
                events_count=len(events),
                sales_count=sales_count,
                has_history=has_history,
                source_listing_key=clean_text(src.get("listing_key")),
                source_sold_date=clean_text(src.get("sold_date")),
                source_price=clean_text(src.get("price")),
                source_search_url=clean_text(src.get("search_url")),
                scraped_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )

            append_jsonl(output_path, [record])
            qdrant_count = 0
            if sink is not None and events:
                qdrant_count = sink.upsert([record])
            total_saved += 1
            if pid:
                seen_pids.add(pid)

            print(
                f"   events={len(events):>2d} sales={sales_count:>2d} "
                f"has_history={'Y' if has_history else 'N'} qdrant={qdrant_count}"
            )
            append_audit(
                audit_path,
                "url_saved",
                url=url,
                pid=pid,
                events_count=len(events),
                sales_count=sales_count,
                has_history=has_history,
                qdrant=qdrant_count,
            )

            if total_processed % 25 == 0:
                save_seen_pids(seen_path, seen_pids)
                save_checkpoint(checkpoint_path, idx, total_processed, total_saved)
            if args.delay > 0:
                time.sleep(args.delay)

    save_seen_pids(seen_path, seen_pids)
    save_checkpoint(checkpoint_path, len(source_records), total_processed, total_saved)

    summary = {
        "processed": total_processed,
        "saved": total_saved,
        "with_history": total_with_history,
        "failed": total_failed,
        "challenges": total_challenges,
        "collection": args.collection if not args.dry_run else None,
    }
    print("-" * 78)
    print(f"Summary: {summary}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Crawl property.com.au detail pages, extract Property timeline, "
                    "save to JSONL + Qdrant collection."
    )
    parser.add_argument("--source-jsonl", required=True, help="JSONL with at minimum {url, address, ...}")
    parser.add_argument("--states", nargs="+", default=["qld"], help="filter by state_slug (e.g. qld)")
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--checkpoint", default=DEFAULT_CHECKPOINT)
    parser.add_argument("--audit", default=DEFAULT_AUDIT)
    parser.add_argument("--failed", default=DEFAULT_FAILED)
    parser.add_argument("--seen", default=DEFAULT_SEEN)
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument("--qdrant-api-key", default=None)
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--recreate-collection", action="store_true",
                        help="Delete and recreate the Qdrant collection before starting.")
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--dry-run", action="store_true",
                        help="Write JSONL only; skip Qdrant. Do not use --resume with this for a real run.")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--best-effort", action="store_true",
                        help="Skip individual fetch errors and continue with the next URL.")
    parser.add_argument("--start-index", type=int, default=None,
                        help="Skip the first N records in the source JSONL.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--delay", type=float, default=2.0, help="Delay between detail pages (seconds).")
    parser.add_argument("--page-settle", type=float, default=2.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--selenium-retries", type=int, default=2)
    parser.add_argument("--challenge-wait", type=float, default=0.0)
    parser.add_argument("--proxy", default=None)
    parser.add_argument("--no-uc", action="store_true")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--max-access-challenges", type=int, default=20,
                        help="Abort after this many consecutive access challenges.")
    parser.add_argument("--workers", type=int, default=1, help="Reserved for future parallel mode.")
    args = parser.parse_args()

    if args.dry_run and args.resume:
        print("[warn] --dry-run with --resume will keep appending to the same output file; "
              "use --start-index or a separate output for repeatable smoke tests.",
              file=sys.stderr)

    try:
        collect(args)
    except Exception as exc:
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
