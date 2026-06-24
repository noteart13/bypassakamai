"""
Collect property.com.au FOR_SALE listings for Queensland by postcode bucket.

This script is the primary FOR_SALE index crawler for property.com.au.
It replaces the old realestate.com.au address collector and targets the
correct site and search endpoint used by the actual Queensland crawl.

Outputs
-------
JSONL  : property_for_sale_qld_postcodes.jsonl
         Each record: url, address, status, state_slug, source, suburb,
                      postcode, search_url, page, collected_at,
                      sold_date, price, listing_key, rea_url
Audit  : property_for_sale_qld_postcodes_audit.jsonl
Failed : property_for_sale_qld_postcodes_failed.csv
Overflow: property_for_sale_qld_postcodes_overflow.csv
Checkpoint: property_for_sale_qld_postcodes_checkpoint[.worker.N].json

Qdrant collection: PropertyForSaleQld
  - Used for cross-worker dedup and resume across crawl sessions.

Examples
--------
# Single-worker dry run, Brisbane postcode only:
    python real_estate_property_addresses_selenium.py \\
        --bucket-limit 1 --max-pages-per-bucket 3 --dry-run --headed

# Resume a previous run with 4 parallel workers:
    python real_estate_property_addresses_selenium.py \\
        --workers 4 --resume

# Full production run:
    python real_estate_property_addresses_selenium.py \\
        --workers 4 --collection PropertyForSaleQld \\
        --output property_for_sale_qld_postcodes.jsonl --resume
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import multiprocessing
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlparse, urlunparse

from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)
from seleniumbase import SB
from urllib3.exceptions import HTTPError as Urllib3HTTPError

# ---------------------------------------------------------------------------
# Constants & defaults
# ---------------------------------------------------------------------------

BASE_URL = "https://www.property.com.au"
SEARCH_URL = "https://www.property.com.au/search/"
POSTCODES_CSV = "australian_postcodes.csv"

DEFAULT_COLLECTION = "PropertyForSaleQld"
DEFAULT_OUTPUT = "property_for_sale_qld_postcodes.jsonl"
DEFAULT_AUDIT = "property_for_sale_qld_postcodes_audit.jsonl"
DEFAULT_FAILED = "property_for_sale_qld_postcodes_failed.csv"
DEFAULT_OVERFLOW = "property_for_sale_qld_postcodes_overflow.csv"
DEFAULT_CHECKPOINT = "property_for_sale_qld_postcodes_checkpoint.json"

PROPERTY_STATUS = "FOR_SALE"
STATE_SLUG = "queensland"
STATE_CODE = "QLD"
STATE_SLUGS: dict[str, str] = {
    "queensland": "QLD",
    "new-south-wales": "NSW",
    "victoria": "VIC",
    "south-australia": "SA",
    "western-australia": "WA",
    "tasmania": "TAS",
    "northern-territory": "NT",
    "australian-capital-territory": "ACT",
}
DEFAULT_STATE_SLUGS = list(STATE_SLUGS.keys())

# Reverse mapping: state code (lowercase) → slug, e.g. "qld" → "queensland"
STATE_CODE_TO_SLUG: dict[str, str] = {code.lower(): slug for slug, code in STATE_SLUGS.items()}


_SUFFIX_MAP = {
    "st": "St", "ave": "Ave", "rd": "Rd", "cct": "Cct",
    "dr": "Dr", "pl": "Pl", "cr": "Cr", "ln": "Ln",
    "way": "Way", "pde": "Pde", "cl": "Cl",
}

def _extract_address_from_url(url: str) -> str:
    """Derive street address from a property.com.au URL path.

    URL: /qld/moranbah-4744/sava-st/54-pid-20399288
    Returns: "54 Sava St"
    """
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        segs = urlparse(url).path.strip("/").split("/")
        if len(segs) < 3:
            return ""
        raw = segs[2]
        parts = raw.split("-")
        street = " ".join(p.capitalize() for p in parts)
        words = street.split()
        if words and words[-1].lower() in _SUFFIX_MAP:
            words[-1] = _SUFFIX_MAP[words[-1].lower()]
        street = " ".join(words)
        number = ""
        if len(segs) >= 4:
            m = re.search(r"(\d+)-pid-", segs[3])
            if m:
                number = m.group(1) + " "
        return number + street
    except Exception:
        return ""

# Extract pid number from property URL: "76-pid-11131556" → "11131556"
_PID_PATTERN = re.compile(r"-pid-(\d+)", re.IGNORECASE)

# Extract 4-digit postcode from address: "Eagleby QLD 4207" → "4207"
_ADDRESS_POSTCODE_PATTERN = re.compile(
    r"\b(?:ACT|NSW|NT|QLD|SA|TAS|VIC|WA)\s+(\d{4})\b",
    re.IGNORECASE,
)

# Canonical Qdrant payload schema — exactly these 8 fields, nothing more
CANONICAL_PAYLOAD_FIELDS: list[str] = [
    "url",
    "address",
    "status",
    "state_slug",
    "source",
    "suburb",
    "postcode",
    "search_url",
]

# Template — missing fields become empty string
CANONICAL_PAYLOAD_TEMPLATE: dict[str, Any] = {
    "url": "",
    "address": "",
    "status": "",
    "state_slug": "",
    "source": "",
    "suburb": "",
    "postcode": "",
    "search_url": "",
}

# Search URL patterns
SORT_OPTION = "NEW_DESC"

# Extraction patterns
_RECORD_EXTRACT_PATTERN = re.compile(
    r'\{"address"\s*:\s*"([^"]+)"\s*,\s*"path"\s*:\s*"([^"]+)"\s*[,}]',
    re.IGNORECASE,
)
_PROPERTY_URL_PATTERN = re.compile(
    r'href="(/[a-z]{2,3}/[^"]*-pid-\d+[^"]*)"',
    re.IGNORECASE,
)
_LISTING_KEY_PATTERN = re.compile(r'"listingId"\s*:\s*"?(\d+)"?', re.IGNORECASE)
_REA_URL_PATTERN = re.compile(
    r'"(https://www\.realestate\.com\.au/\d+[^"]*)"',
    re.IGNORECASE,
)
_PRICE_PATTERN = re.compile(
    r'"priceLabel"\s*:\s*"([^"]*)"',
    re.IGNORECASE,
)
_URL_LOCATION_PATTERN = re.compile(
    r"^/[a-z]{2,3}/(?P<suburb>.+)-(?P<postcode>\d{4})(?:/|$)",
    re.IGNORECASE,
)
_TOTAL_RESULTS_PATTERN = re.compile(r'"totalResults"\s*:\s*(\d+)', re.IGNORECASE)
_GRAPHQL_SEARCH_RESULT = re.compile(
    r'"SearchPageResult"\s*:\s*\{[^}]*"totalCount"\s*:\s*(\d+)',
    re.IGNORECASE,
)

ACCESS_CHALLENGE_MARKERS = [
    "window.kpsdk",
    "kp_uid",
    "access denied",
    "pardon our interruption",
    "_cf_chl",
    "challenge-platform",
]


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class SearchBucket:
    state_slug: str
    state_code: str
    suburb: str
    postcode: str

    @property
    def label(self) -> str:
        return f"{self.suburb}-{self.postcode}"


@dataclass
class ForSaleRecord:
    url: str
    address: str
    status: str
    state_slug: str
    source: str
    suburb: str
    postcode: str
    search_url: str
    page: int
    collected_at: str
    sold_date: str = ""
    price: str = ""
    listing_key: str = ""
    rea_url: str = ""

    def record_key(self) -> str:
        """Primary identity dedup key: prefer listing_key, fall back to URL."""
        return _identity_key(self.listing_key, self.url)

    def identity_keys(self) -> set[str]:
        """All deterministic identity keys known for this listing."""
        return _identity_keys(self.listing_key, self.url)

    def address_key(self) -> str:
        """Address-level dedup key."""
        return _address_key(self.address, self.suburb, self.postcode)

    def point_id(self) -> str:
        """Deterministic Qdrant point ID derived from the strongest identity."""
        return _point_id_for(self.listing_key, self.url, self.address, self.postcode)

    def point_ids(self) -> set[str]:
        """All Qdrant point IDs that may represent this listing."""
        return _point_ids_for(
            self.listing_key, self.url, self.address, self.suburb, self.postcode
        )


class _EarlyExit(Exception):
    """Raised when the global --limit is reached."""


# ---------------------------------------------------------------------------
# URL / text helpers
# ---------------------------------------------------------------------------

def _clean_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _normalise_url_key(url: str | None) -> str:
    if not url:
        return ""
    return _clean_url(url).lower()


def _identity_key(listing_key: str | None, url: str | None) -> str:
    listing_key = (listing_key or "").strip()
    if listing_key:
        return f"listing:{listing_key}"
    url_key = _normalise_url_key(url)
    return f"url:{url_key}" if url_key else ""


def _identity_keys(listing_key: str | None, url: str | None) -> set[str]:
    keys: set[str] = set()
    listing_key = (listing_key or "").strip()
    if listing_key:
        keys.add(f"listing:{listing_key}")
    url_key = _normalise_url_key(url)
    if url_key:
        keys.add(f"url:{url_key}")
    return keys


def _address_key(address: str | None, suburb: str | None, postcode: str | None) -> str:
    address = _clean_text(address).lower()
    suburb = _clean_text(suburb).lower()
    postcode = _clean_text(postcode).lower()
    if not address:
        return ""
    return f"address:{address}|{suburb}|{postcode}"


def _point_id_for(
    listing_key: str | None,
    url: str | None,
    address: str | None,
    postcode: str | None,
) -> str:
    identity = _identity_key(listing_key, url)
    if not identity:
        identity = _address_key(address, "", postcode)
    if not identity:
        identity = _normalise_url_key(url)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def _point_ids_for(
    listing_key: str | None,
    url: str | None,
    address: str | None,
    suburb: str | None,
    postcode: str | None,
) -> set[str]:
    ids = {str(uuid.uuid5(uuid.NAMESPACE_URL, key)) for key in _identity_keys(listing_key, url)}
    address_key = _address_key(address, suburb, postcode)
    if address_key:
        ids.add(str(uuid.uuid5(uuid.NAMESPACE_URL, address_key)))
    url_key = _normalise_url_key(url)
    if url_key:
        ids.add(str(uuid.uuid5(uuid.NAMESPACE_URL, url_key)))
    if not ids:
        ids.add(_point_id_for(listing_key, url, address, postcode))
    return ids


def _build_search_url(suburb: str, state_code: str, postcode: str, page: int) -> str:
    """Build a property.com.au search URL for the given suburb/postcode/page."""
    location = f"{suburb.replace('-', ' ').title()}, {state_code} {postcode}"
    params: dict[str, str] = {
        "locations": location,
        "sortOption": SORT_OPTION,
        "view": "list",
    }
    if page > 1:
        params["pageNumber"] = str(page)
    return SEARCH_URL + "?" + urlencode(params, quote_via=quote)


def _looks_like_access_challenge(html: str) -> bool:
    lower = html.lower()
    has_marker = any(m in lower for m in ACCESS_CHALLENGE_MARKERS)
    has_property_link = "-pid-" in html
    return has_marker and not has_property_link


# ---------------------------------------------------------------------------
# Qdrant canonical schema helpers
# ---------------------------------------------------------------------------


def _normalize_value(val: Any) -> str:
    """Lowercase, strip, collapse multiple spaces. Returns empty string for None."""
    if not val:
        return ""
    return re.sub(r"\s+", " ", str(val).strip().lower())


def _extract_state_slug_from_url(url: str) -> str:
    """Parse property URL path to extract state slug.

    URL: https://www.property.com.au/qld/brisbane-city-4000/queen-st/76-pid-11131556
    Path: /qld/brisbane-city-4000/queen-st/76-pid-11131556
    Returns "queensland" or empty string on failure.
    """
    if not url:
        return ""
    try:
        path = urlparse(url).path.strip("/")
        state_code = path.split("/")[0] if path else ""
        return STATE_CODE_TO_SLUG.get(state_code.lower(), "")
    except Exception:
        return ""


def _extract_url_location(url: str) -> tuple[str, str, str]:
    """Return (state_slug, suburb_slug, postcode) parsed from a property URL."""
    if not url:
        return "", "", ""
    try:
        path = urlparse(url).path
        state_slug = _extract_state_slug_from_url(url)
        match = _URL_LOCATION_PATTERN.search(path)
        if not match:
            return state_slug, "", ""
        return (
            state_slug,
            match.group("suburb").lower().strip("-"),
            match.group("postcode"),
        )
    except Exception:
        return "", "", ""


def _extract_postcode_from_address(address: str) -> str:
    """Extract 4-digit postcode from address if present.

    "Eagleby QLD 4207" → "4207"
    "1/123 Smith Street, Sydney NSW 2000" → "2000"
    Returns empty string if postcode cannot be parsed.
    """
    if not address:
        return ""
    m = _ADDRESS_POSTCODE_PATTERN.search(address)
    return m.group(1) if m else ""


def _extract_listing_key_from_url(url: str) -> str:
    """Extract the numeric listing key from a property URL pid segment.

    ".../76-pid-11131556" → "11131556"
    Returns empty string if not found.
    """
    if not url:
        return ""
    m = _PID_PATTERN.search(url)
    return m.group(1) if m else ""


def _matches_search_bucket(
    url: str,
    bucket: SearchBucket,
    postcode_from_address: str = "",
) -> bool:
    """Reject search-result bleed from other states or suburb/postcode buckets.

    FIX: Changed final fallthrough from False → True.
    When we cannot determine suburb/postcode from the URL (non-standard URL patterns,
    new development URLs, rural land), we accept the record and let Qdrant dedup
    handle it — dropping valid listings silently is worse than a small amount of
    cross-bucket noise.
    """
    url_state, url_suburb, url_postcode = _extract_url_location(url)
    if url_state and url_state != bucket.state_slug:
        return False  # definitive state mismatch → reject
    if not bucket.suburb and not bucket.postcode:
        return True
    if url_suburb and url_postcode:
        return url_suburb == bucket.suburb.lower() and url_postcode == bucket.postcode
    if postcode_from_address:
        # Have postcode from address — use it to decide
        return postcode_from_address == bucket.postcode
    # Cannot determine match from URL or address → accept (do not silently drop)
    return True


def build_canonical_payload(rec: ForSaleRecord) -> dict[str, Any]:
    """Build a complete Qdrant payload dict with every canonical field present.

    Starts from the template (all fields → zero values) then fills in
    the record's data. This guarantees every upserted point has the same schema.
    """
    payload = dict(CANONICAL_PAYLOAD_TEMPLATE)
    payload.update({
        "url": rec.url,
        "address": rec.address,
        "status": _normalize_value(rec.status),
        "state_slug": _normalize_value(rec.state_slug),
        "source": rec.source,
        "suburb": _normalize_value(rec.suburb),
        "postcode": rec.postcode,
        "search_url": rec.search_url,
    })
    return payload


def validate_payload(payload: dict[str, Any]) -> list[str]:
    """Validate that a payload dict satisfies the canonical schema.

    Returns a list of error messages (empty list = valid).
    """
    errors: list[str] = []
    for field in CANONICAL_PAYLOAD_FIELDS:
        if field not in payload:
            errors.append(f"Missing required field: {field}")
            continue
        val = payload[field]
        if val is None:
            errors.append(f"Field '{field}' is None (should be str)")
        elif not isinstance(val, str):
            errors.append(f"Field '{field}' should be str, got {type(val).__name__}")
    return errors


# ---------------------------------------------------------------------------
# Postcode bucket loader
# ---------------------------------------------------------------------------

def _parse_states(values: list[str]) -> list[str]:
    if values == ["all"]:
        return list(DEFAULT_STATE_SLUGS)
    aliases: dict[str, str] = {}
    for slug, code in STATE_SLUGS.items():
        aliases[slug] = slug
        aliases[code.lower()] = slug
    result = []
    for v in values:
        key = v.strip().lower()
        if key not in aliases:
            raise ValueError(f"Unknown state '{v}'. Choose from: all, {', '.join(STATE_SLUGS)}")
        result.append(aliases[key])
    return list(dict.fromkeys(result))


def load_buckets(
    postcodes_csv: Path,
    states: list[str],
    include_non_delivery: bool = False,
) -> list[SearchBucket]:
    """Load suburb/postcode buckets from the Australian postcodes CSV."""
    buckets: list[SearchBucket] = []
    seen: set[str] = set()

    if not postcodes_csv.exists():
        raise RuntimeError(f"Postcodes CSV not found: {postcodes_csv}")

    state_codes = {STATE_SLUGS[s] for s in states if s in STATE_SLUGS}

    with postcodes_csv.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            state_code = (row.get("state") or "").strip().upper()
            if state_code not in state_codes:
                continue

            delivery_area = (row.get("type") or "").strip().upper()
            if not include_non_delivery and delivery_area not in ("DELIVERY AREA", ""):
                continue

            suburb_raw = (row.get("locality") or row.get("suburb") or "").strip()
            postcode = (row.get("postcode") or "").strip()
            if not suburb_raw or not postcode:
                continue

            suburb_slug = re.sub(r"[^a-z0-9]+", "-", suburb_raw.lower()).strip("-")
            state_slug = next(
                (slug for slug, code in STATE_SLUGS.items() if code == state_code),
                state_code.lower(),
            )
            key = f"{state_code}:{suburb_slug}:{postcode}"
            if key in seen:
                continue
            seen.add(key)
            buckets.append(
                SearchBucket(
                    state_slug=state_slug,
                    state_code=state_code,
                    suburb=suburb_slug,
                    postcode=postcode,
                )
            )

    return buckets


# ---------------------------------------------------------------------------
# Seen-record loaders  (for resume / dedup)
# ---------------------------------------------------------------------------

def load_seen_record_keys(output_path: Path) -> set[str]:
    """Return identity keys already in the JSONL output."""
    keys: set[str] = set()
    if not output_path.exists():
        return keys
    with output_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = _identity_key(rec.get("listing_key"), rec.get("url"))
            if key:
                keys.add(key)
    return keys


def load_seen_address_keys(output_path: Path) -> set[str]:
    """Return address-level dedup keys (address|suburb|postcode)."""
    keys: set[str] = set()
    if not output_path.exists():
        return keys
    with output_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = _address_key(rec.get("address"), rec.get("suburb"), rec.get("postcode"))
            if key:
                keys.add(key)
    return keys


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------

def load_checkpoint(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_checkpoint(
    path: Path,
    bucket_index: int,
    bucket: SearchBucket,
    page: int,
    worker_id: int | None = None,
    next_page: int | None = None,
    completed: bool = False,
) -> None:
    payload = {
        "bucket_index": bucket_index,
        "state_slug": bucket.state_slug,
        "suburb": bucket.suburb,
        "postcode": bucket.postcode,
        "page": page,
        "next_page": next_page if next_page is not None else page + 1,
        "bucket_completed": completed,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if worker_id is not None:
        payload["worker_id"] = worker_id

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        tmp.replace(path)
    except PermissionError:
        # Another process has the checkpoint file locked — skip silently
        pass


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------

def append_jsonl(
    path: Path,
    records: list[ForSaleRecord],
    lock=None,
) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(asdict(r), ensure_ascii=False) + "\n" for r in records]

    if lock:
        with lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.writelines(lines)
    else:
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(lines)


def audit_event(path: Path, event: str, lock=None, **fields: Any) -> None:
    payload = {
        "event": event,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    payload.update(fields)
    line = json.dumps(payload, ensure_ascii=False) + "\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    if lock:
        with lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    else:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def append_failed(
    path: Path,
    row: dict,
    lock=None,
) -> None:
    fieldnames = [
        "state_slug", "state_code", "suburb", "postcode",
        "page", "reason", "detail", "total_results", "search_url",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not path.exists()

    def _write() -> None:
        with path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            if needs_header:
                writer.writeheader()
            writer.writerow({k: row.get(k, "") for k in fieldnames})

    if lock:
        with lock:
            _write()
    else:
        _write()


def append_overflow(
    path: Path,
    bucket: SearchBucket,
    total_results: int,
    threshold: int,
    lock=None,
) -> None:
    row = {
        "state_slug": bucket.state_slug,
        "state_code": bucket.state_code,
        "suburb": bucket.suburb,
        "postcode": bucket.postcode,
        "total_results": total_results,
        "threshold": threshold,
        "flagged_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    fieldnames = list(row.keys())
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not path.exists()

    def _write() -> None:
        with path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            if needs_header:
                writer.writeheader()
            writer.writerow(row)

    if lock:
        with lock:
            _write()
    else:
        _write()


# ---------------------------------------------------------------------------
# Runtime metrics / buffered storage
# ---------------------------------------------------------------------------

@dataclass
class PageSaveResult:
    extracted: int
    saved: int
    duplicates: int
    qdrant: int


class SharedCounter:
    """Small adapter over local ints and multiprocessing manager values."""

    def __init__(self, value: Any = 0, lock: Any = None) -> None:
        self.value = value
        self.lock = lock

    def add(self, amount: int) -> int:
        if amount == 0:
            return self.get()
        if hasattr(self.value, "value"):
            if self.lock:
                with self.lock:
                    self.value.value += amount
                    return int(self.value.value)
            self.value.value += amount
            return int(self.value.value)
        self.value += amount
        return int(self.value)

    def get(self) -> int:
        if hasattr(self.value, "value"):
            return int(self.value.value)
        return int(self.value)


@dataclass
class CrawlMetrics:
    worker_id: int | None = None
    started_at: float = field(default_factory=time.monotonic)
    buckets_started: int = 0
    buckets_completed: int = 0
    pages: int = 0
    extracted: int = 0
    saved: int = 0
    duplicates: int = 0
    qdrant: int = 0
    fetch_errors: int = 0
    access_challenges: int = 0
    last_report_at: float = field(default_factory=time.monotonic)

    def report(self, prefix: str, total_saved: int, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_report_at < 10:
            return
        elapsed = max(0.001, now - self.started_at)
        rate = self.saved / elapsed * 60
        print(
            f"{prefix}METRICS buckets={self.buckets_completed}/{self.buckets_started} "
            f"pages={self.pages} extracted={self.extracted} saved={self.saved} "
            f"duplicates={self.duplicates} qdrant={self.qdrant} "
            f"errors={self.fetch_errors} challenges={self.access_challenges} "
            f"speed={rate:.1f}/min total={total_saved}",
            flush=True,
        )
        self.last_report_at = now


class BufferedRecordStore:
    """
    Dedup and durable writes behind one interface.

    The store batches Qdrant existence checks and output writes. Callers still
    get page-level save counts, while checkpoints can force a flush before
    marking work complete.
    """

    def __init__(
        self,
        output_path: Path,
        sink: QdrantSink | None,
        seen_record_keys: set[str],
        seen_address_keys: set[str],
        buffer_size: int = 100,
        lock: Any = None,
        seen_urls_path: Path | None = None,
        target_state_codes: set[str] | None = None,
    ) -> None:
        self.output_path = output_path
        self.sink = sink
        self.seen_record_keys = seen_record_keys
        self.seen_address_keys = seen_address_keys
        self.buffer_size = max(1, buffer_size)
        self.lock = lock
        self._buffer: list[ForSaleRecord] = []
        self._written = 0
        self._qdrant_written = 0
        self._seen_urls_path = seen_urls_path
        if seen_urls_path:
            # Touch the file on init so we can confirm it's being tracked
            seen_urls_path.parent.mkdir(parents=True, exist_ok=True)
            seen_urls_path.touch(exist_ok=True)
        self._target_state_codes = target_state_codes or set()

    def _is_target_state(self, url: str) -> bool:
        """Check if URL's state path segment matches target state codes."""
        if not self._target_state_codes or not url:
            return True
        try:
            from urllib.parse import urlparse
            path = urlparse(url).path.strip("/")
            state_code = path.split("/")[0].lower() if path else ""
            return state_code in self._target_state_codes
        except Exception:
            return True

    def save_page(self, records: list[ForSaleRecord]) -> PageSaveResult:
        # Record all seen URLs (for post-crawl reconciliation)
        if self._seen_urls_path and records:
            lines = [
                json.dumps({
                    "url": r.url,
                    "suburb": r.suburb,
                    "postcode": r.postcode,
                    "listing_key": r.listing_key,
                }, ensure_ascii=False) + "\n"
                for r in records
            ]
            if self.lock:
                with self.lock:
                    with self._seen_urls_path.open("a", encoding="utf-8") as fh:
                        fh.writelines(lines)
            else:
                with self._seen_urls_path.open("a", encoding="utf-8") as fh:
                    fh.writelines(lines)

        extracted = len(records)
        candidates: list[ForSaleRecord] = []
        duplicate_keys = 0

        for rec in records:
            # Skip records from non-target states (e.g., VIC in QLD crawl)
            if not self._is_target_state(rec.url):
                duplicate_keys += 1
                continue
            rkeys = rec.identity_keys()
            akey = rec.address_key()
            if (rkeys and any(k in self.seen_record_keys for k in rkeys)) or (
                akey and akey in self.seen_address_keys
            ):
                duplicate_keys += 1
                continue
            candidates.append(rec)

        existing_points: set[str] = set()
        if self.sink and candidates:
            point_ids = sorted({pid for rec in candidates for pid in rec.point_ids()})
            existing_points = self.sink.exists_any(point_ids)

        # Candidates that passed UUID check but may be old-scheme duplicates
        content_check_candidates: list[ForSaleRecord] = []
        new_records: list[ForSaleRecord] = []
        qdrant_duplicates = 0

        for rec in candidates:
            rkeys = rec.identity_keys()
            akey = rec.address_key()
            if rec.point_ids() & existing_points:
                qdrant_duplicates += 1
                self.seen_record_keys.update(rkeys)
                if akey:
                    self.seen_address_keys.add(akey)
                continue

            # Content-based fallback in Qdrant (catches old UUID schemes)
            if self.sink and rec.suburb and rec.postcode and rec.url:
                content_check_candidates.append(rec)
            else:
                new_records.append(rec)
                self.seen_record_keys.update(rkeys)
                if akey:
                    self.seen_address_keys.add(akey)

        # Batch content checks: one scroll per unique (suburb, postcode)
        if self.sink and content_check_candidates:
            from collections import defaultdict

            sp_to_records: dict[tuple[str, str], list[ForSaleRecord]] = defaultdict(list)
            for rec in content_check_candidates:
                sp_to_records[(rec.suburb.strip().lower(), rec.postcode.strip())].append(rec)

            for (suburb, postcode), group in sp_to_records.items():
                existing_urls = self.sink.exists_by_content_batch(suburb, postcode)
                norm_map = {
                    _normalise_url_key(rec.url): rec
                    for rec in group
                    if rec.url
                }
                for norm_url, rec in norm_map.items():
                    rkeys = rec.identity_keys()
                    akey = rec.address_key()
                    if norm_url in existing_urls:
                        qdrant_duplicates += 1
                        self.seen_record_keys.update(rkeys)
                        if akey:
                            self.seen_address_keys.add(akey)
                    else:
                        new_records.append(rec)
                        self.seen_record_keys.update(rkeys)
                        if akey:
                            self.seen_address_keys.add(akey)

        self._buffer.extend(new_records)
        qdrant_count = 0
        if len(self._buffer) >= self.buffer_size:
            qdrant_count = self.flush()

        return PageSaveResult(
            extracted=extracted,
            saved=len(new_records),
            duplicates=duplicate_keys + qdrant_duplicates,
            qdrant=qdrant_count,
        )

    def flush(self) -> int:
        if not self._buffer:
            return 0
        records = self._buffer
        self._buffer = []
        append_jsonl(self.output_path, records, lock=self.lock)
        qdrant_count = self.sink.upsert(records) if self.sink else 0
        self._written += len(records)
        self._qdrant_written += qdrant_count
        return qdrant_count


# ---------------------------------------------------------------------------
# Qdrant sink
# ---------------------------------------------------------------------------

class QdrantSink:
    """Qdrant upsert sink for PropertyForSaleQld collection."""

    def __init__(
        self,
        url: str,
        collection: str,
        api_key: str | None = None,
        batch_size: int = 100,
        recreate: bool = False,
    ) -> None:
        try:
            from qdrant_client import QdrantClient
            from qdrant_client.http import models as qdrant_models
        except ImportError as exc:
            raise RuntimeError(
                "qdrant-client is required. Install with: pip install qdrant-client"
            ) from exc

        self.client = QdrantClient(url=url, api_key=api_key)
        self.models = qdrant_models
        self.url = url
        self.collection = collection
        self.batch_size = batch_size
        self._ensure_collection(recreate)

    def _ensure_collection(self, recreate: bool) -> None:
        try:
            if recreate and self.client.collection_exists(self.collection):
                self.client.delete_collection(self.collection)
            if not self.client.collection_exists(self.collection):
                self.client.create_collection(
                    collection_name=self.collection,
                    vectors_config=self.models.VectorParams(
                        size=1, distance=self.models.Distance.COSINE
                    ),
                )
        except Exception as exc:
            raise RuntimeError(
                f"Cannot connect to Qdrant at {self.url}. "
                "Start Qdrant first or use --dry-run. "
                "Docker: docker run -p 6333:6333 qdrant/qdrant"
            ) from exc

    def upsert(self, records: list[ForSaleRecord]) -> int:
        if not records:
            return 0
        count = 0
        batch = []
        for rec in records:
            payload = build_canonical_payload(rec)

            # Validate payload — warn on errors but do not block ingestion
            val_errors = validate_payload(payload)
            if val_errors:
                print(
                    f"Payload validation errors for {rec.url}: {'; '.join(val_errors)}",
                    flush=True,
                )

            batch.append(
                self.models.PointStruct(
                    id=rec.point_id(),
                    vector=[0.0],
                    payload=payload,
                )
            )
            if len(batch) >= self.batch_size:
                try:
                    self.client.upsert(collection_name=self.collection, points=batch)
                    count += len(batch)
                except Exception as exc:
                    print(f"Qdrant batch upsert failed: {exc}", flush=True)
                batch = []
        if batch:
            try:
                self.client.upsert(collection_name=self.collection, points=batch)
                count += len(batch)
            except Exception as exc:
                print(f"Qdrant final batch upsert failed: {exc}", flush=True)
        return count

    def exists_any(self, point_ids: list[str]) -> set[str]:
        """Return the subset of point_ids already present in the collection."""
        if not point_ids:
            return set()
        try:
            points = self.client.retrieve(
                collection_name=self.collection,
                ids=point_ids,
                with_payload=False,
                with_vectors=False,
            )
            return {str(p.id) for p in points}
        except Exception:
            return set()

    def exists_by_content_batch(
        self,
        suburb: str,
        postcode: str,
    ) -> set[str]:
        """Return normalized URLs that already exist for this suburb+postcode.

        Used as a content-based fallback when UUID-based checks fail
        (e.g. records stored by an older scraper with a different UUID
        scheme). One scroll per unique (suburb, postcode) pair, then
        the caller matches individual URLs in Python.
        """
        if not suburb or not postcode:
            return set()

        batch_size = 1000
        try:
            urls: set[str] = set()
            offset: object = None
            while True:
                points, offset = self.client.scroll(
                    collection_name=self.collection,
                    limit=batch_size,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                    scroll_filter=self.models.Filter(
                        must=[
                            self.models.FieldCondition(
                                key="suburb",
                                match=self.models.MatchValue(
                                    value=suburb.strip().lower(),
                                ),
                            ),
                            self.models.FieldCondition(
                                key="postcode",
                                match=self.models.MatchValue(value=postcode.strip()),
                            ),
                        ],
                    ),
                )
                for p in points:
                    stored_url = (p.payload or {}).get("url")
                    if stored_url:
                        urls.add(_normalise_url_key(stored_url))
                if offset is None:
                    break
            return urls
        except Exception:
            return set()


# ---------------------------------------------------------------------------
# Selenium browser wrapper
# ---------------------------------------------------------------------------

class SeleniumFetcher:
    """SeleniumBase UC-mode browser wrapper with auto-restart on failure."""

    def __init__(
        self,
        headed: bool = False,
        timeout: float = 30.0,
        page_settle: float = 1.0,
        challenge_wait: float = 0.0,
        retries: int = 2,
        proxy: str | None = None,
        uc: bool = True,
        user_data_dir: str | None = None,
        restart_backoff: float = 2.0,
    ) -> None:
        self.headed = headed
        self.timeout = timeout
        self.page_settle = page_settle
        self.challenge_wait = challenge_wait
        self.retries = retries
        self.proxy = proxy
        self.uc = uc
        self.user_data_dir = user_data_dir
        self.restart_backoff = restart_backoff
        self._ctx = None
        self._sb = None

    def __enter__(self) -> SeleniumFetcher:
        self._start()
        return self

    def __exit__(self, *_) -> None:
        self._stop()

    def _start(self) -> None:
        self._ctx = SB(
            uc=self.uc,
            headless=not self.headed,
            proxy=self.proxy,
            user_data_dir=self.user_data_dir,
        )
        self._sb = self._ctx.__enter__()
        try:
            self._sb.driver.set_page_load_timeout(self.timeout)
            self._sb.driver.set_script_timeout(self.timeout)
        except Exception:
            pass

    def _stop(self) -> None:
        if self._ctx:
            try:
                self._ctx.__exit__(None, None, None)
            except Exception:
                pass
        self._ctx = None
        self._sb = None

    def restart(self) -> None:
        print("  -> Browser session died; restarting.", flush=True)
        self._stop()
        time.sleep(self.restart_backoff)
        self._start()

    def fetch(self, url: str, settle: bool = True) -> str:
        last_err = None
        for attempt in range(1, self.retries + 2):
            if not self._sb:
                raise RuntimeError("Fetcher used outside of context manager.")
            try:
                self._sb.open(url)
                self._sb.wait_for_ready_state_complete(timeout=self.timeout)
                if settle and self.page_settle > 0:
                    time.sleep(self.page_settle)

                html = self._sb.driver.page_source

                if _looks_like_access_challenge(html) and self.challenge_wait > 0:
                    print(
                        f"  -> Access challenge detected; waiting up to {self.challenge_wait}s",
                        flush=True,
                    )
                    deadline = time.time() + self.challenge_wait
                    while time.time() < deadline and _looks_like_access_challenge(html):
                        time.sleep(2.0)
                        html = self._sb.driver.page_source

                return html
            except (
                InvalidSessionIdException,
                NoSuchWindowException,
                TimeoutException,
                WebDriverException,
                Urllib3HTTPError,
                TimeoutError,
            ) as exc:
                last_err = exc
                if attempt > self.retries:
                    break
                print(
                    f"  -> Fetch failed attempt {attempt}/{self.retries + 1}: "
                    f"{exc.__class__.__name__}",
                    flush=True,
                )
                time.sleep(min(10.0, self.restart_backoff * attempt))
                self.restart()

        raise RuntimeError(
            f"Selenium failed after {self.retries + 1} attempts for {url}: {last_err}"
        )


# ---------------------------------------------------------------------------
# HTML / GraphQL extraction
# ---------------------------------------------------------------------------

def _extract_total_results(html: str) -> int | None:
    """Extract totalResults or totalCount from the page source."""
    m = _TOTAL_RESULTS_PATTERN.search(html)
    if m:
        return int(m.group(1))
    m = _GRAPHQL_SEARCH_RESULT.search(html)
    if m:
        return int(m.group(1))
    return None


def _extract_records_from_graphql(
    html: str,
    bucket: SearchBucket,
    search_url: str,
    page: int,
) -> list[ForSaleRecord]:
    """
    Extract ForSaleRecord list from GraphQL/JSON embedded in page HTML.

    Searches for SearchPageResult embedded JSON structures that contain
    property listing data with address, path, listingId, priceLabel, etc.
    """
    records: list[ForSaleRecord] = []
    seen_keys: set[str] = set()
    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # Attempt 1: structured {"address": "...", "path": "..."} pairs
    for m in _RECORD_EXTRACT_PATTERN.finditer(html):
        address = _clean_text(m.group(1))
        path = m.group(2)
        if not address or not path:
            continue

        url = _clean_url(BASE_URL + path if path.startswith("/") else path)
        if not url or "-pid-" not in url:
            continue

        # Look for listing key nearby this match
        nearby = html[max(0, m.start() - 500): m.end() + 500]
        listing_key = ""
        lk_m = _LISTING_KEY_PATTERN.search(nearby)
        if lk_m:
            listing_key = lk_m.group(1)

        price = ""
        price_m = _PRICE_PATTERN.search(nearby)
        if price_m:
            price = _clean_text(price_m.group(1))

        rea_url = ""
        rea_m = _REA_URL_PATTERN.search(nearby)
        if rea_m:
            rea_url = rea_m.group(1)

        # Fallback: derive address from URL if GraphQL didn't provide one
        if not address:
            address = _extract_address_from_url(url)
        # Derive state_slug/postcode/listing_key from URL and address
        state_slug_from_url = _extract_state_slug_from_url(url)
        postcode_from_address = _extract_postcode_from_address(address)
        listing_key_from_url = _extract_listing_key_from_url(url)
        if not _matches_search_bucket(url, bucket, postcode_from_address):
            continue

        dedup_key = listing_key_from_url or listing_key or url
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        records.append(
            ForSaleRecord(
                url=url,
                address=address,
                status="for_sale",
                state_slug=state_slug_from_url or bucket.state_slug,
                source="property.com.au",
                suburb=bucket.suburb,
                postcode=postcode_from_address or bucket.postcode,
                search_url=search_url,
                page=page,
                collected_at=collected_at,
                price=price,
                listing_key=listing_key_from_url or listing_key,
                rea_url=rea_url,
            )
        )

    if records:
        return records

    # Attempt 2: href="/qld/.../path-pid-XXXXX" links
    for m in _PROPERTY_URL_PATTERN.finditer(html):
        path = m.group(1)
        url = _clean_url(BASE_URL + path)
        if url in seen_keys:
            continue
        seen_keys.add(url)

        nearby = html[max(0, m.start() - 300): m.end() + 300]
        listing_key = ""
        lk_m = _LISTING_KEY_PATTERN.search(nearby)
        if lk_m:
            listing_key = lk_m.group(1)

        price = ""
        price_m = _PRICE_PATTERN.search(nearby)
        if price_m:
            price = _clean_text(price_m.group(1))

        rea_url = ""
        rea_m = _REA_URL_PATTERN.search(nearby)
        if rea_m:
            rea_url = rea_m.group(1)

        # Derive state_slug and listing_key from URL
        state_slug_from_url = _extract_state_slug_from_url(url)
        listing_key_from_url = _extract_listing_key_from_url(url)
        if not _matches_search_bucket(url, bucket):
            continue

        records.append(
            ForSaleRecord(
                url=url,
                address=_extract_address_from_url(url),
                status="for_sale",
                state_slug=state_slug_from_url or bucket.state_slug,
                source="property.com.au",
                suburb=bucket.suburb,
                postcode=bucket.postcode,
                search_url=search_url,
                page=page,
                collected_at=collected_at,
                price=price,
                listing_key=listing_key_from_url or listing_key,
                rea_url=rea_url,
            )
        )

    if records:
        return records

    # Attempt 3: BeautifulSoup fallback (if installed)
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for a_tag in soup.find_all("a", href=True):
            href = a_tag.get("href", "")
            if "-pid-" not in href:
                continue
            url = _clean_url(BASE_URL + href if href.startswith("/") else href)
            if url in seen_keys:
                continue
            seen_keys.add(url)

            # Try to extract address from nearby elements
            address = ""
            card = a_tag
            for parent in a_tag.parents:
                tag = getattr(parent, "name", None)
                if not tag:
                    continue
                if tag in ("article", "li", "div"):
                    card = parent
                    break

            for selector in [
                "[data-testid*='address']",
                "[class*='address']",
                "[class*='Address']",
                "h2", "h3",
            ]:
                try:
                    el = card.select_one(selector)
                    if el:
                        text = _clean_text(el.get_text(" "))
                        if text:
                            address = text
                            break
                except Exception:
                    continue

            if not address:
                address = _extract_address_from_url(url)
            # Derive state_slug, postcode, listing_key from URL and address
            state_slug_from_url = _extract_state_slug_from_url(url)
            postcode_from_address = _extract_postcode_from_address(address)
            listing_key_from_url = _extract_listing_key_from_url(url)
            if not _matches_search_bucket(url, bucket, postcode_from_address):
                continue

            records.append(
                ForSaleRecord(
                    url=url,
                    address=address,
                    status="for_sale",
                    state_slug=state_slug_from_url or bucket.state_slug,
                    source="property.com.au",
                    suburb=bucket.suburb,
                    postcode=postcode_from_address or bucket.postcode,
                    search_url=search_url,
                    page=page,
                    collected_at=collected_at,
                    listing_key=listing_key_from_url,
                )
            )
    except ImportError:
        pass

    return records


def fetch_search(
    fetcher: SeleniumFetcher,
    bucket: SearchBucket,
    page: int,
) -> tuple[str, str]:
    """Fetch a search page and return (html, search_url)."""
    search_url = _build_search_url(bucket.suburb, bucket.state_code, bucket.postcode, page)
    html = fetcher.fetch(search_url)
    return html, search_url


# ---------------------------------------------------------------------------
# Bucket processing loop
# ---------------------------------------------------------------------------

def _process_bucket_loop(
    buckets: list[SearchBucket],
    start_bucket_index: int,
    start_page_for_resume: int,
    args: argparse.Namespace,
    seen_record_keys: set[str],
    seen_address_keys: set[str],
    output_path: Path,
    audit_path: Path,
    failed_path: Path,
    overflow_path: Path,
    checkpoint_path: Path,
    sink: QdrantSink | None,
    total_saved_shared: SharedCounter | list[int],
    lock=None,
    worker_id: int | None = None,
) -> int:
    """
    Core bucket iteration loop — runs in the calling process/thread.

    Returns total saved count for this worker.
    """
    prefix = f"[W{worker_id}] " if worker_id is not None else ""
    metrics = CrawlMetrics(worker_id=worker_id)
    total_saved = 0
    total_counter = (
        total_saved_shared
        if isinstance(total_saved_shared, SharedCounter)
        else SharedCounter(total_saved_shared[0] if total_saved_shared else 0)
    )
    store = BufferedRecordStore(
        output_path=output_path,
        sink=sink,
        seen_record_keys=seen_record_keys,
        seen_address_keys=seen_address_keys,
        buffer_size=args.write_buffer_size,
        lock=lock,
        seen_urls_path=Path(args.seen_urls_output) if args.seen_urls_output else None,
        target_state_codes=set(args.states) if hasattr(args, "states") and args.states else None,
    )

    user_dir = None
    if worker_id is not None:
        user_dir = str(Path.home() / f".seleniumbase_user_data_{worker_id}")
    try:
        with SeleniumFetcher(
            headed=args.headed,
            timeout=args.timeout,
            page_settle=args.page_settle,
            challenge_wait=args.challenge_wait,
            retries=args.selenium_retries,
            proxy=args.proxy,
            uc=not args.no_uc,
            user_data_dir=user_dir,
            restart_backoff=args.restart_backoff,
        ) as fetcher:
            for bucket_index, bucket in enumerate(buckets):
                if bucket_index < start_bucket_index:
                    continue

                start_page = 1
                if bucket_index == start_bucket_index and start_page_for_resume > 1:
                    start_page = start_page_for_resume

                metrics.buckets_started += 1
                empty_save_pages = 0
                total_results: int | None = None
                page = start_page
                bucket_completed = False
                incomplete_reason = ""

                for page in range(start_page, args.max_pages_per_bucket + 1):
                    label = f"{prefix}[{bucket_index + 1}/{len(buckets)}] {bucket.label} p={page}"

                    # -- A. Fetch --
                    try:
                        html, search_url = fetch_search(fetcher, bucket, page)
                    except Exception as exc:
                        metrics.fetch_errors += 1
                        detail = f"{exc.__class__.__name__}: {exc}"
                        print(f"{label} FETCH ERROR: {detail}", flush=True)
                        append_failed(
                            failed_path,
                            {
                                "state_slug": bucket.state_slug,
                                "state_code": bucket.state_code,
                                "suburb": bucket.suburb,
                                "postcode": bucket.postcode,
                                "page": page,
                                "reason": "fetch_error",
                                "detail": detail,
                                "total_results": total_results or "",
                                "search_url": _build_search_url(
                                    bucket.suburb, bucket.state_code, bucket.postcode, page
                                ),
                            },
                            lock=lock,
                        )
                        audit_event(
                            audit_path, "fetch_error",
                            lock=lock,
                            bucket_index=bucket_index,
                            state_slug=bucket.state_slug,
                            suburb=bucket.suburb,
                            postcode=bucket.postcode,
                            page=page,
                            detail=detail,
                        )
                        metrics.report(prefix, total_counter.get(), force=True)
                        if args.continue_on_fetch_errors:
                            continue
                        incomplete_reason = "fetch_error"
                        break  # Stop this bucket

                    # -- B. Access challenge check --
                    if _looks_like_access_challenge(html):
                            # FIX: flush buffer BEFORE abort — records saved to JSONL
                            # are now also upserted to Qdrant (fixes qdrant=0 bug)
                    store.flush()
                    metrics.access_challenges += 1
                    print(f"{label} ACCESS CHALLENGE", flush=True)
                        audit_event(
                            audit_path, "access_challenge",
                            lock=lock,
                            bucket_index=bucket_index,
                            state_slug=bucket.state_slug,
                            suburb=bucket.suburb,
                            postcode=bucket.postcode,
                            page=page,
                            search_url=search_url,
                        )
                        append_failed(
                            failed_path,
                            {
                                "state_slug": bucket.state_slug,
                                "state_code": bucket.state_code,
                                "suburb": bucket.suburb,
                                "postcode": bucket.postcode,
                                "page": page,
                                "reason": "access_challenge",
                                "detail": "Akamai/bot protection detected",
                                "total_results": total_results or "",
                                "search_url": search_url,
                            },
                            lock=lock,
                        )
                        metrics.report(prefix, total_counter.get(), force=True)
                        incomplete_reason = "access_challenge"
                        fetcher.restart()
                        break

                    # -- C. Extract total_results on first page of bucket --
                    if total_results is None:
                        total_results = _extract_total_results(html)
                        if total_results is not None:
                            expected_pages = max(1, math.ceil(total_results / 20))
                            print(
                                f"{label} total_results={total_results} "
                                f"(~{expected_pages} pages)",
                                flush=True,
                            )
                            # Overflow check
                            if (
                                args.overflow_threshold is not None
                                and total_results > args.overflow_threshold
                            ):
                                append_overflow(
                                    overflow_path, bucket, total_results,
                                    args.overflow_threshold, lock=lock,
                                )
                                print(
                                    f"{label} OVERFLOW: {total_results} > "
                                    f"{args.overflow_threshold}; skipping bucket.",
                                    flush=True,
                                )
                                bucket_completed = True
                                break

                    # -- D. Extract records --
                    records = _extract_records_from_graphql(html, bucket, search_url, page)

                    # -- E. Save records (dedup + buffered write) --
                    save_result = store.save_page(records)
                    extracted = save_result.extracted
                    saved = save_result.saved
                    qdrant_count = save_result.qdrant
                    total_saved += saved
                    total_after_save = total_counter.add(saved)
                    metrics.pages += 1
                    metrics.extracted += extracted
                    metrics.saved += saved
                    metrics.duplicates += save_result.duplicates
                    metrics.qdrant += qdrant_count

                    if saved == 0:
                        empty_save_pages += 1
                    else:
                        empty_save_pages = 0

                    print(
                        f"{label} extracted={extracted} saved={saved} "
                        f"duplicates={save_result.duplicates} qdrant={qdrant_count} "
                        f"total={total_after_save} empty_pages={empty_save_pages}",
                        flush=True,
                    )
                    audit_event(
                        audit_path, "page_saved",
                        lock=lock,
                        bucket_index=bucket_index,
                        state_slug=bucket.state_slug,
                        state_code=bucket.state_code,
                        suburb=bucket.suburb,
                        postcode=bucket.postcode,
                        page=page,
                        search_url=search_url,
                        total_results=total_results,
                        extracted=extracted,
                        saved=saved,
                        duplicates=save_result.duplicates,
                        qdrant=qdrant_count,
                        total_saved=total_after_save,
                        empty_save_pages=empty_save_pages,
                    )

                    # -- F. Durable page checkpoint --
                    if page % max(1, args.checkpoint_every_pages) == 0:
                        flushed_qdrant = store.flush()
                        if flushed_qdrant:
                            metrics.qdrant += flushed_qdrant
                        save_checkpoint(
                            checkpoint_path,
                            bucket_index,
                            bucket,
                            page,
                            worker_id,
                            next_page=page + 1,
                        )
                    metrics.report(prefix, total_after_save)

                    # -- G. Stop conditions --

                    # G1. Global limit
                    if args.limit and total_counter.get() >= args.limit:
                        print(f"{prefix}Global limit reached: {args.limit}", flush=True)
                        flushed_qdrant = store.flush()
                        if flushed_qdrant:
                            metrics.qdrant += flushed_qdrant
                        save_checkpoint(
                            checkpoint_path,
                            bucket_index,
                            bucket,
                            page,
                            worker_id,
                            next_page=page + 1,
                        )
                        raise _EarlyExit(f"limit={args.limit}")

                    # G2. Consecutive empty-save pages
                    if (
                        args.stop_bucket_after_empty_save_pages
                        and empty_save_pages >= args.stop_bucket_after_empty_save_pages
                    ):
                        print(
                            f"{label} stopping bucket: {empty_save_pages} consecutive empty-save pages",
                            flush=True,
                        )
                        audit_event(
                            audit_path, "bucket_stopped_empty_saves",
                            lock=lock,
                            bucket_index=bucket_index,
                            suburb=bucket.suburb,
                            postcode=bucket.postcode,
                            empty_save_pages=empty_save_pages,
                        )
                        bucket_completed = True
                        break

                    # G3. No records at all on this page
                    if not records:
                        print(f"{label} no records - end of results", flush=True)
                        bucket_completed = True
                        break

                    # G4. All results exhausted (pagination math)
                    if total_results is not None and page * 20 >= total_results:
                        print(
                            f"{label} bucket complete ({page * 20} >= {total_results})",
                            flush=True,
                        )
                        bucket_completed = True
                        break

                    # G5. Max pages per bucket
                    if page >= args.max_pages_per_bucket:
                        print(f"{label} max_pages_per_bucket={args.max_pages_per_bucket} reached", flush=True)
                        bucket_completed = True
                        break

                    # G6. Inter-page delay
                    if args.delay > 0:
                        time.sleep(args.delay)

                flushed_qdrant = store.flush()
                if flushed_qdrant:
                    metrics.qdrant += flushed_qdrant
                if bucket_completed:
                    metrics.buckets_completed += 1
                    audit_event(
                        audit_path, "bucket_completed",
                        lock=lock,
                        bucket_index=bucket_index,
                        suburb=bucket.suburb,
                        postcode=bucket.postcode,
                    )
                    save_checkpoint(
                        checkpoint_path,
                        bucket_index + 1,
                        bucket,
                        page,
                        worker_id,
                        next_page=1,
                        completed=True,
                    )
                else:
                    audit_event(
                        audit_path,
                        "bucket_incomplete",
                        lock=lock,
                        bucket_index=bucket_index,
                        suburb=bucket.suburb,
                        postcode=bucket.postcode,
                        page=page,
                        reason=incomplete_reason or "interrupted",
                    )
                    save_checkpoint(
                        checkpoint_path,
                        bucket_index,
                        bucket,
                        page,
                        worker_id,
                        next_page=page,
                        completed=False,
                    )
                metrics.report(prefix, total_counter.get(), force=True)
                if not bucket_completed:
                    # Stop the entire crawl unless skip_access_challenges is set,
                    # in which case an incomplete bucket is treated as "skip it".
                    if args.skip_access_challenges and incomplete_reason == "access_challenge":
                        print(
                            f"{prefix}Skipping bucket due to access challenge "
                            f"(--skip-access-challenges); continuing to next bucket.",
                            flush=True,
                        )
                    else:
                        break
    finally:
        flushed_qdrant = store.flush()
        if flushed_qdrant:
            metrics.qdrant += flushed_qdrant
        metrics.report(prefix, total_counter.get(), force=True)

    return total_saved


# ---------------------------------------------------------------------------
# Worker entry point (used by multiprocessing)
# ---------------------------------------------------------------------------

def _worker_entry(
    worker_id: int,
    bucket_chunk: list[SearchBucket],
    args: argparse.Namespace,
    output_path: Path,
    audit_path: Path,
    failed_path: Path,
    overflow_path: Path,
    shared_total: Any,  # multiprocessing.Value('i', 0)
    lock: Any,          # multiprocessing.Manager().Lock()
) -> int:
    """Run inside a separate process for one chunk of buckets."""
    # Stagger startup to avoid undetected-chromedriver patching race
    if worker_id > 0:
        time.sleep(worker_id * 2)

    checkpoint_path = Path(
        str(args.checkpoint).replace(".json", f".worker.{worker_id}.json")
    )

    # Load per-worker seen-keys from the shared output file
    seen_record_keys = load_seen_record_keys(output_path) if args.resume else set()
    seen_address_keys = load_seen_address_keys(output_path) if args.resume else set()

    # Worker-level checkpoint resume
    checkpoint = load_checkpoint(checkpoint_path) if args.resume else None
    start_bucket_index = int(checkpoint.get("bucket_index", 0)) if checkpoint else 0
    start_page = int(checkpoint.get("next_page", checkpoint.get("page", 0) + 1)) if checkpoint else 1

    sink: QdrantSink | None = None
    if not args.dry_run:
        try:
            sink = QdrantSink(
                args.qdrant_url,
                args.collection,
                args.qdrant_api_key,
                recreate=False,  # never recreate from a worker
            )
        except Exception as exc:
            print(f"[W{worker_id}] Cannot init Qdrant: {exc}", flush=True)
            sink = None

    total_shared = SharedCounter(shared_total, lock=lock)

    try:
        return _process_bucket_loop(
            buckets=bucket_chunk,
            start_bucket_index=start_bucket_index,
            start_page_for_resume=start_page,
            args=args,
            seen_record_keys=seen_record_keys,
            seen_address_keys=seen_address_keys,
            output_path=output_path,
            audit_path=audit_path,
            failed_path=failed_path,
            overflow_path=overflow_path,
            checkpoint_path=checkpoint_path,
            sink=sink,
            total_saved_shared=total_shared,
            lock=lock,
            worker_id=worker_id,
        )
    except _EarlyExit:
        return total_shared.get()
    except Exception as exc:
        print(f"[W{worker_id}] Fatal: {exc}", flush=True)
        return total_shared.get()


# ---------------------------------------------------------------------------
# Parallel coordinator
# ---------------------------------------------------------------------------

def _collect_parallel(
    buckets: list[SearchBucket],
    args: argparse.Namespace,
    output_path: Path,
    audit_path: Path,
    failed_path: Path,
    overflow_path: Path,
) -> int:
    """Split buckets across N worker processes."""
    n = args.workers
    chunk_size = math.ceil(len(buckets) / n)
    if args.worker_strategy == "round-robin":
        chunks = [buckets[i::n] for i in range(n)]
    else:
        chunks = [buckets[i: i + chunk_size] for i in range(0, len(buckets), chunk_size)]
    chunks = [chunk for chunk in chunks if chunk]

    manager = multiprocessing.Manager()
    lock = manager.Lock()
    shared_total = manager.Value("i", 0)

    print(f"Workers  : {n}")
    print(f"Chunks   : {len(chunks)} (strategy={args.worker_strategy}, ≈{chunk_size} buckets each)")
    print("-" * 72)

    with multiprocessing.Pool(processes=n) as pool:
        results = []
        for wid, chunk in enumerate(chunks):
            r = pool.apply_async(
                _worker_entry,
                args=(
                    wid,
                    chunk,
                    args,
                    output_path,
                    audit_path,
                    failed_path,
                    overflow_path,
                    shared_total,
                    lock,
                ),
            )
            results.append(r)

        total = 0
        for r in results:
            try:
                total += r.get()
            except Exception as exc:
                print(f"Worker error: {exc}", flush=True)

    return total


# ---------------------------------------------------------------------------
# Main collect() entry point
# ---------------------------------------------------------------------------

def collect(args: argparse.Namespace) -> int:
    if args.resume and args.recreate_collection:
        raise RuntimeError("--resume cannot be combined with --recreate-collection.")

    # Resolve paths
    output_path = Path(args.output)
    audit_path = Path(args.audit_output)
    failed_path = Path(args.failed_output)
    overflow_path = Path(args.overflow_output)
    checkpoint_path = Path(args.checkpoint)
    seen_urls_path = Path(args.seen_urls_output) if args.seen_urls_output else None

    # Load buckets
    states = _parse_states(args.states)
    buckets = load_buckets(
        Path(args.postcodes_csv),
        states,
        args.include_non_delivery_areas,
    )
    if args.bucket_start > 0:
        buckets = buckets[args.bucket_start:]
    if args.bucket_limit:
        buckets = buckets[: args.bucket_limit]
    if not buckets:
        raise RuntimeError("No suburb/postcode buckets found after filtering.")

    print(f"Target     : property.com.au FOR_SALE")
    print(f"States     : {', '.join(states)}")
    print(f"Buckets    : {len(buckets)}")
    print(f"Output     : {output_path}")
    print(f"Audit      : {audit_path}")
    print(f"Failed     : {failed_path}")
    print(f"Overflow   : {overflow_path}")
    print(f"Checkpoint : {checkpoint_path}")
    if seen_urls_path:
        print(f"Seen URLs  : {seen_urls_path}")
    print(f"Collection : {args.collection}")
    print(f"Qdrant     : {'disabled (dry-run)' if args.dry_run else args.qdrant_url}")
    print(f"Resume     : {'enabled' if args.resume else 'disabled'}")

    # Parallel path
    if args.workers > 1:
        return _collect_parallel(
            buckets, args,
            output_path, audit_path, failed_path, overflow_path,
        )

    # --- Single-worker path ---

    # Resume state
    checkpoint = load_checkpoint(checkpoint_path) if args.resume else None
    start_bucket_index = int(checkpoint.get("bucket_index", 0)) if checkpoint else 0
    start_page = int(checkpoint.get("next_page", checkpoint.get("page", 0) + 1)) if checkpoint else 1
    if checkpoint:
        print(
            f"Resuming   : bucket_index={start_bucket_index} "
            f"suburb={checkpoint.get('suburb')} page={start_page}"
        )

    seen_record_keys = load_seen_record_keys(output_path) if args.resume else set()
    seen_address_keys = load_seen_address_keys(output_path) if args.resume else set()
    if args.resume:
        print(
            f"Seen       : {len(seen_record_keys)} record keys, "
            f"{len(seen_address_keys)} address keys"
        )
    print("-" * 72)

    # Qdrant sink
    sink: QdrantSink | None = None
    if not args.dry_run:
        sink = QdrantSink(
            args.qdrant_url,
            args.collection,
            args.qdrant_api_key,
            recreate=args.recreate_collection,
        )

    total_shared = SharedCounter(0)
    try:
        _process_bucket_loop(
            buckets=buckets,
            start_bucket_index=start_bucket_index,
            start_page_for_resume=start_page,
            args=args,
            seen_record_keys=seen_record_keys,
            seen_address_keys=seen_address_keys,
            output_path=output_path,
            audit_path=audit_path,
            failed_path=failed_path,
            overflow_path=overflow_path,
            checkpoint_path=checkpoint_path,
            sink=sink,
            total_saved_shared=total_shared,
            lock=None,
            worker_id=None,
        )
    except _EarlyExit:
        pass

    return total_shared.get()


# ---------------------------------------------------------------------------
# Migration helpers
# ---------------------------------------------------------------------------


def migrate_qdrant_records(
    qdrant_url: str,
    collection: str,
    api_key: str | None = None,
    batch_size: int = 100,
    dry_run: bool = False,
) -> int:
    """Read all existing points from a Qdrant collection, transform each
    payload to the canonical schema, and upsert the migrated point back.

    Returns the total number of points processed (or counted in dry-run mode).

    Normalisation applied during migration:
    • state_slug, suburb, status → lowercased
    • state_slug derived from URL if missing
    • postcode extracted from address if missing
    • listing_key extracted from URL pid if missing
    """
    from qdrant_client import QdrantClient
    from qdrant_client.http import models as qdrant_models

    client = QdrantClient(url=qdrant_url, api_key=api_key)
    migrated = 0
    batch: list[qdrant_models.PointStruct] = []
    offset: Any = None  # type: ignore[assignment]

    while True:
        points, offset = client.scroll(
            collection_name=collection,
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )

        for point in points:
            raw = dict(point.payload or {})

            # Start from canonical template and fill in what we have
            canonical: dict[str, Any] = dict(CANONICAL_PAYLOAD_TEMPLATE)
            for field in CANONICAL_PAYLOAD_FIELDS:
                val = raw.get(field)
                if val is not None and val != "":
                    canonical[field] = str(val)

            # Derive missing values from URL/address
            url = canonical.get("url", "")
            address = canonical.get("address", "")
            slug_from_url = _extract_state_slug_from_url(url) if url else ""
            if slug_from_url:
                canonical["state_slug"] = slug_from_url
            if not canonical["postcode"] and address:
                canonical["postcode"] = _extract_postcode_from_address(address)

            # Always set source — this collection is always property.com.au
            canonical["source"] = "property.com.au"

            # Normalise string fields
            canonical["status"] = _normalize_value(canonical["status"])
            canonical["state_slug"] = _normalize_value(canonical["state_slug"])
            canonical["suburb"] = _normalize_value(canonical["suburb"])

            if dry_run:
                migrated += 1
                continue

            batch.append(
                qdrant_models.PointStruct(
                    id=point.id,
                    vector=point.vector or [0.0],
                    payload=canonical,
                )
            )
            if len(batch) >= batch_size:
                client.upsert(collection_name=collection, points=batch)
                migrated += len(batch)
                batch = []

            if migrated > 0 and migrated % 1000 == 0:
                print(f"Migration progress: {migrated} points", flush=True)

        if offset is None:
            break

    if batch and not dry_run:
        client.upsert(collection_name=collection, points=batch)
        migrated += len(batch)

    return migrated


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Collect property.com.au FOR_SALE listings for Queensland "
            "by postcode bucket, saving to JSONL + Qdrant."
        )
    )

    # --- Preset ---
    parser.add_argument(
        "--preset",
        choices=["qld-for-sale"],
        default=None,
        help=(
            "Apply preset configuration. "
            "'qld-for-sale': states=qld, collection=PropertyForSaleQld, "
            "output=property_for_sale_qld_postcodes.jsonl, resume=True"
        ),
    )

    # --- Input / scope ---
    parser.add_argument(
        "--postcodes-csv",
        default=POSTCODES_CSV,
        help=f"Path to Australian postcodes CSV (default: {POSTCODES_CSV})",
    )
    parser.add_argument(
        "--states",
        nargs="+",
        default=["qld"],
        help="State slugs or codes (default: qld). Use 'all' for all states.",
    )
    parser.add_argument(
        "--include-non-delivery-areas",
        action="store_true",
        help="Include postcode rows that are not standard delivery areas.",
    )
    parser.add_argument(
        "--bucket-limit",
        type=int,
        default=None,
        help="Process only the first N buckets (useful for smoke tests).",
    )
    parser.add_argument(
        "--bucket-start",
        type=int,
        default=0,
        help="Skip the first N buckets (for splitting across terminals).",
    )

    # --- Output ---
    parser.add_argument("--output", default=None, help="JSONL output path (default: derived from preset)")
    parser.add_argument("--audit-output", default=None, help="Audit JSONL path (default: derived from preset)")
    parser.add_argument("--failed-output", default=None, help="Failed CSV path (default: derived from preset)")
    parser.add_argument("--overflow-output", default=None, help="Overflow CSV path (default: derived from preset)")
    parser.add_argument("--checkpoint", default=None, help="Checkpoint JSON path (default: derived from preset)")
    parser.add_argument(
        "--seen-urls-output",
        default=None,
        help="JSONL output for ALL URLs seen during crawl (for reconciliation)."
        " Default: derived from --output name with _seen_urls suffix.",
    )
    parser.add_argument(
        "--debug-html-dir",
        default=None,
        help="Optional folder to save captured search-page HTML (for debugging).",
    )

    # --- Qdrant ---
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="Qdrant collection name")
    parser.add_argument("--qdrant-url", default="http://localhost:6333", help="Qdrant URL")
    parser.add_argument("--qdrant-api-key", default=None, help="Qdrant API key (if required)")
    parser.add_argument(
        "--recreate-collection",
        action="store_true",
        help="Delete and recreate the Qdrant collection before starting.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Write JSONL and audit only; skip all Qdrant writes.",
    )

    # --- Resume ---
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue from the last checkpoint (skip already-seen records).",
    )

    # --- Workers ---
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of parallel worker processes (default: 1).",
    )
    parser.add_argument(
        "--worker-strategy",
        choices=["round-robin", "contiguous"],
        default="round-robin",
        help="Bucket distribution strategy for multi-worker crawls (default: round-robin).",
    )

    # --- Crawl limits ---
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Stop after saving this many unique records (global across all workers).",
    )
    parser.add_argument(
        "--max-pages-per-bucket",
        type=int,
        default=200,
        help="Maximum pages to crawl per suburb/postcode bucket.",
    )
    parser.add_argument(
        "--overflow-threshold",
        type=int,
        default=5000,  # FIX: was None; default 5000 prevents crawling site-wide 143K result buckets
        help=(
                  "Skip buckets with more than this many total_results listings. "
                  "Default 5000 prevents the 143,479 site-wide cap from causing runaway pagination."
              ),
    )
    parser.add_argument(
        "--stop-bucket-after-empty-save-pages",
        type=int,
        default=10,  # FIX: was None; 10 consecutive empty-save pages triggers early bucket exit
        help=(
        "Stop a bucket after this many consecutive pages that saved 0 new records. "
        "Default 10 prevents phantom pagination loops on recycled search results."
        ),
    )
    parser.add_argument(
        "--checkpoint-every",
        type=int,
        default=5,
        help="Deprecated alias retained for compatibility; use --checkpoint-every-pages.",
    )
    parser.add_argument(
        "--checkpoint-every-pages",
        type=int,
        default=None,
        help="Flush buffers and checkpoint after every N successfully processed pages.",
    )
    parser.add_argument(
        "--write-buffer-size",
        type=int,
        default=100,
        help="Buffer this many unique records before writing JSONL/Qdrant (default: 100).",
    )

    # --- Timing / browser ---
    parser.add_argument("--delay", type=float, default=1.0, help="Delay between search pages (s).")
    parser.add_argument("--page-settle", type=float, default=1.0, help="Extra wait after page load (s).")
    parser.add_argument("--timeout", type=float, default=30.0, help="Page load timeout (s).")
    parser.add_argument("--challenge-wait", type=float, default=0.0, help="Seconds to wait for challenge clear.")
    parser.add_argument(
        "--selenium-retries",
        type=int,
        default=2,
        help="Number of Selenium restart retries on browser/session failure.",
    )
    parser.add_argument(
        "--restart-backoff",
        type=float,
        default=2.0,
        help="Base seconds to wait before restarting a failed browser session.",
    )
    parser.add_argument("--proxy", default=None, help="Selenium proxy (e.g. socks5://host:port).")
    parser.add_argument("--headed", action="store_true", help="Show the browser window.")
    parser.add_argument("--no-uc", action="store_true", help="Disable SeleniumBase undetected-Chrome mode.")

    # --- Error handling ---
    parser.add_argument(
        "--skip-access-challenges",
        action="store_true",
        help="Skip (break) a bucket when an access challenge is detected.",
    )
    parser.add_argument(
        "--continue-on-fetch-errors",
        action="store_true",
        help="Continue to the next page on Selenium/fetch errors instead of stopping the bucket.",
    )

    # --- Migration ---
    parser.add_argument(
        "--migrate",
        action="store_true",
        help="Migrate existing Qdrant records to the canonical payload schema.",
    )
    parser.add_argument(
        "--migrate-dry-run",
        action="store_true",
        help="Preview migration changes without writing to Qdrant.",
    )

    args = parser.parse_args()

    # --- Apply preset (without overriding explicit user flags) ---
    if args.preset == "qld-for-sale":
        args.states = ["qld"]
        args.collection = args.collection or DEFAULT_COLLECTION
        args.output = args.output or DEFAULT_OUTPUT
        args.audit_output = args.audit_output or DEFAULT_AUDIT
        args.failed_output = args.failed_output or DEFAULT_FAILED
        args.overflow_output = args.overflow_output or DEFAULT_OVERFLOW
        args.checkpoint = args.checkpoint or DEFAULT_CHECKPOINT
        args.resume = True

    if args.checkpoint_every_pages is None:
        args.checkpoint_every_pages = max(1, args.checkpoint_every)
    args.checkpoint_every_pages = max(1, args.checkpoint_every_pages)
    args.write_buffer_size = max(1, args.write_buffer_size)

    # Default seen-urls output to JSONL name + "_seen_urls.jsonl"
    if not args.seen_urls_output:
        out = Path(args.output or DEFAULT_OUTPUT)
        args.seen_urls_output = str(out.with_name(out.stem + "_seen_urls").with_suffix(".jsonl"))

    if args.migrate:
        count = migrate_qdrant_records(
            qdrant_url=args.qdrant_url,
            collection=args.collection,
            api_key=args.qdrant_api_key,
            dry_run=args.migrate_dry_run,
        )
        label = " (dry-run)" if args.migrate_dry_run else ""
        print(f"Migration{label} complete: {count} points processed")
        return

    try:
        total = collect(args)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    print("-" * 72)
    print(f"Saved {total} unique FOR_SALE property records")


if __name__ == "__main__":
    main()
