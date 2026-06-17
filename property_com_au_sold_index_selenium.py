"""
Collect property.com.au SOLD search-result URLs and addresses into JSONL and Qdrant.

Example:
    python property_com_au_sold_index_selenium.py --seed-mode state --states queensland --bucket-limit 1 --headed
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import multiprocessing
import re
import sys
import time
import traceback
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse, urlunparse

from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from seleniumbase import SB
from urllib3.exceptions import HTTPError as Urllib3HTTPError


@contextmanager
def _file_lock(lock):
    """Acquire `lock` if not None; otherwise no-op. Used to serialise file
    writes between worker processes in --workers > 1 mode."""
    if lock is None:
        yield
    else:
        with lock:
            yield


BASE_URL = "https://www.property.com.au"
DEFAULT_COLLECTION = "PropertySoldIndex"
DEFAULT_OUTPUT = "property_sold_index.jsonl"
DEFAULT_CHECKPOINT = "property_sold_checkpoint.json"
DEFAULT_OVERFLOW = "property_sold_overflow.csv"
DEFAULT_AUDIT = "property_sold_audit.jsonl"
DEFAULT_FAILED = "property_sold_failed.csv"
PRESETS = {
    "qld-postcodes-to-propertyaddressindex": {
        "seed_mode": "postcode-csv",
        "states": ["qld"],
        "collection": "PropertyAddressIndex",
        "output": "property_sold_qld_graphql_postcodes.jsonl",
        "checkpoint": "property_sold_qld_graphql_postcodes_checkpoint.json",
        "audit_output": "property_sold_qld_graphql_postcodes_audit.jsonl",
        "failed_output": "property_sold_qld_graphql_postcodes_failed.csv",
        "overflow_output": "property_sold_qld_graphql_postcodes_overflow.csv",
        "max_pages_per_bucket": 200,
        "best_effort": True,
        "delay": 1.0,
        "page_settle": 1.0,
        "overflow_threshold": 999999,
    },
    "qld-postcodes-incremental-to-propertyaddressindex": {
        "seed_mode": "postcode-csv",
        "states": ["qld"],
        "collection": "PropertyAddressIndex",
        "output": "property_sold_qld_graphql_postcodes.jsonl",
        "checkpoint": "property_sold_qld_graphql_postcodes_checkpoint.json",
        "audit_output": "property_sold_qld_graphql_postcodes_audit.jsonl",
        "failed_output": "property_sold_qld_graphql_postcodes_failed.csv",
        "overflow_output": "property_sold_qld_graphql_postcodes_overflow.csv",
        "max_pages_per_bucket": 200,
        "stop_bucket_after_empty_save_pages": 8,
        "best_effort": True,
        "delay": 1.0,
        "page_settle": 1.0,
        "overflow_threshold": 999999,
    },
    "qld-state-to-propertyaddressindex": {
        "seed_mode": "state",
        "states": ["qld"],
        "collection": "PropertyAddressIndex",
        "output": "property_sold_qld_graphql_into_propertyaddressindex.jsonl",
        "checkpoint": "property_sold_qld_graphql_into_propertyaddressindex_checkpoint.json",
        "audit_output": "property_sold_qld_graphql_into_propertyaddressindex_audit.jsonl",
        "failed_output": "property_sold_qld_graphql_into_propertyaddressindex_failed.csv",
        "overflow_output": "property_sold_qld_graphql_into_propertyaddressindex_overflow.csv",
        "max_pages_per_bucket": 2600,
        "best_effort": True,
        "delay": 1.0,
        "page_settle": 1.0,
        "overflow_threshold": 999999,
    },
}
SEARCH_PAGE_GRAPHQL_QUERY = """
query SearchPageBySlug($slug: String!, $searchModelVariant: String, $imageSearchModelVariant: String) {
  searchPageBySlug(
    slug: $slug
    searchModelVariant: $searchModelVariant
    imageSearchModelVariant: $imageSearchModelVariant
  ) {
    __typename
    ... on SearchPage {
      searchQuery
      tracking {
        searchResultsContextV2 {
          data {
            results_total
            page_number
            results_count
          }
        }
      }
      splitView {
        listView {
          content {
            itemsV3 {
              __typename
              ... on SearchPageResult {
                slugV2
                key
                reaLinkV2
                address
                soldDate
                priceV2 {
                  display
                }
              }
            }
            pagination {
              summaryMessage
            }
          }
        }
      }
    }
    ... on ErrorPage {
      errorCode
      title
    }
  }
}
""".strip()

STATE_CODE_TO_SLUG = {
    "ACT": "australian-capital-territory",
    "NSW": "new-south-wales",
    "VIC": "victoria",
    "QLD": "queensland",
    "SA": "south-australia",
    "WA": "western-australia",
    "TAS": "tasmania",
    "NT": "northern-territory",
}
STATE_SLUG_TO_CODE = {slug: code for code, slug in STATE_CODE_TO_SLUG.items()}
DEFAULT_STATE_SLUGS = list(STATE_SLUG_TO_CODE)


@dataclass(frozen=True)
class SearchBucket:
    state_slug: str
    state_code: str
    suburb: str
    postcode: str


@dataclass(frozen=True)
class SoldIndexRecord:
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


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def clean_url(url: str) -> str:
    parsed = urlparse(urljoin(BASE_URL, clean_text(url)))
    path = re.sub(r"/+", "/", parsed.path)
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", "")).rstrip("/")


def point_id_for_url(url: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, clean_url(url)))


def title_from_locality(value: str) -> str:
    text = clean_text(value).lower()
    return " ".join(part.capitalize() for part in re.split(r"[\s_-]+", text) if part)


def slug_from_locality(value: str) -> str:
    text = clean_text(value).lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return re.sub(r"-+", "-", text).strip("-")


def address_from_property_url(url: str) -> str:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 4:
        return ""

    state_code = parts[0].upper()
    suburb_match = re.match(r"(.+)-(\d{4})$", parts[1])
    suburb = title_from_locality(suburb_match.group(1) if suburb_match else parts[1])
    postcode = suburb_match.group(2) if suburb_match else ""
    street = title_from_locality(parts[2])
    number_match = re.match(r"(.+?)-pid-\d+$", parts[3], re.IGNORECASE)
    number = title_from_locality(number_match.group(1) if number_match else parts[3])

    address = f"{number} {street}, {suburb}"
    if state_code and postcode:
        return f"{address}, {state_code} {postcode}"
    if state_code:
        return f"{address}, {state_code}"
    return address


def bucket_from_property_url(url: str) -> SearchBucket | None:
    parsed = urlparse(clean_url(url))
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2:
        return None

    state_code = parts[0].upper()
    if state_code not in STATE_CODE_TO_SLUG:
        return None

    suburb_match = re.match(r"(.+)-(\d{4})$", parts[1])
    if not suburb_match:
        return None

    return SearchBucket(
        state_slug=STATE_CODE_TO_SLUG[state_code],
        state_code=state_code,
        suburb=slug_from_locality(suburb_match.group(1)),
        postcode=suburb_match.group(2),
    )


def build_search_url(bucket: SearchBucket, page: int) -> str:
    if bucket.suburb and bucket.postcode:
        location = f"{title_from_locality(bucket.suburb)}, {bucket.state_code} {bucket.postcode}"
    else:
        location = bucket.state_code
    query = f"locations={quote_plus(location)}&propertyStatus=SOLD"
    if page > 1:
        query = f"{query}&pageNumber={page}"
    return f"{BASE_URL}/search/?{query}"


def parse_states(values: list[str]) -> list[str]:
    if values == ["all"]:
        return list(DEFAULT_STATE_SLUGS)

    states = []
    for value in values:
        key = clean_text(value).lower()
        if key.upper() in STATE_CODE_TO_SLUG:
            key = STATE_CODE_TO_SLUG[key.upper()]
        if key not in STATE_SLUG_TO_CODE:
            choices = ", ".join(["all", *DEFAULT_STATE_SLUGS])
            raise ValueError(f"Unknown state '{value}'. Choose from: {choices}")
        states.append(key)

    return list(dict.fromkeys(states))


def has_sa2(row: dict) -> bool:
    return bool(clean_text(row.get("SA2_CODE_2021")) or clean_text(row.get("SA2_NAME_2021")))


def is_residential_bucket_row(row: dict, include_non_delivery_areas: bool = False) -> bool:
    row_type = clean_text(row.get("type")).lower()
    status = clean_text(row.get("status")).lower()
    if status.startswith("removed"):
        return False
    if row_type == "post office boxes":
        return False
    if include_non_delivery_areas:
        return True
    if row_type == "delivery area":
        return True
    return row_type == "" and has_sa2(row)


def load_buckets(csv_path: Path, state_slugs: list[str], include_non_delivery_areas: bool = False) -> list[SearchBucket]:
    allowed_codes = {STATE_SLUG_TO_CODE[state] for state in state_slugs}
    seen = set()
    buckets: list[SearchBucket] = []

    with csv_path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        required = {"postcode", "locality", "state", "type"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise RuntimeError(f"{csv_path} is missing columns: {', '.join(sorted(missing))}")

        for row in reader:
            state_code = clean_text(row.get("state")).upper()
            if state_code not in allowed_codes:
                continue
            if not is_residential_bucket_row(row, include_non_delivery_areas):
                continue

            suburb = slug_from_locality(row.get("locality") or "")
            postcode = clean_text(row.get("postcode"))
            if not suburb or not re.fullmatch(r"\d{4}", postcode):
                continue

            key = (state_code, suburb, postcode)
            if key in seen:
                continue
            seen.add(key)
            buckets.append(
                SearchBucket(
                    state_slug=STATE_CODE_TO_SLUG[state_code],
                    state_code=state_code,
                    suburb=suburb,
                    postcode=postcode,
                )
            )

    return buckets


def load_state_buckets(state_slugs: list[str]) -> list[SearchBucket]:
    return [
        SearchBucket(
            state_slug=state_slug,
            state_code=STATE_SLUG_TO_CODE[state_slug],
            suburb="",
            postcode="",
        )
        for state_slug in state_slugs
    ]


def load_buckets_from_jsonl(jsonl_path: Path, state_slugs: list[str]) -> list[SearchBucket]:
    allowed = set(state_slugs)
    seen = set()
    buckets: list[SearchBucket] = []

    with jsonl_path.open("r", encoding="utf-8") as file:
        for line in file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue

            bucket = bucket_from_property_url(clean_text(record.get("url")))
            if not bucket or bucket.state_slug not in allowed:
                continue

            key = (bucket.state_code, bucket.suburb, bucket.postcode)
            if key in seen:
                continue
            seen.add(key)
            buckets.append(bucket)

    return buckets


def decoded_html(html_text: str) -> str:
    text = html_text
    for _ in range(3):
        next_text = text.replace("\\u002F", "/").replace("\\/", "/").replace('\\"', '"')
        next_text = next_text.replace("\\\\u002F", "/").replace("\\\\/", "/").replace('\\\\"', '"')
        if next_text == text:
            break
        text = next_text
    return html.unescape(text)


def looks_like_access_challenge(html_text: str) -> bool:
    lower_html = html_text.lower()
    hard_markers = [
        "access denied",
        "pardon our interruption",
        "please verify you are a human",
        "unusual traffic",
    ]
    if any(marker in lower_html for marker in hard_markers):
        return True

    search_markers = [
        "properties sold in",
        "property.com.au/search",
        "propertycard",
        "propertycard_propertycard",
        "-pid-",
    ]
    if any(marker in lower_html for marker in search_markers):
        return False

    return any(marker in lower_html for marker in ["window.kpsdk", "kp_uid"])


def extract_total_results(html_text: str) -> int | None:
    """Extract total result count from search page HTML.

    The caller is expected to pass already-decoded HTML (see
    `_process_bucket_loop` where `decoded_html` is invoked once per page).
    Passing raw HTML here will still work because `decoded_html` is idempotent,
    but it costs an extra scan.
    """
    if not html_text:
        return None
    text = html_text
    if "\\u002F" in text or "\\\\/" in text:
        text = decoded_html(text)
    patterns = [
        r"\b\d+\s*-\s*\d+\s+of\s+([\d,]+)\s+results\b",
        r'"totalResults"\s*:\s*(\d+)',
        r'"total"\s*:\s*(\d+)',
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def graphql_search_page(payload: dict | None) -> dict:
    if not isinstance(payload, dict):
        return {}
    page = as_dict(payload.get("data")).get("searchPageBySlug")
    return page if isinstance(page, dict) else {}


def extract_total_results_from_graphql(payload: dict | None) -> int | None:
    page = graphql_search_page(payload)
    tracking = as_dict(page.get("tracking"))
    context = as_dict(tracking.get("searchResultsContextV2"))
    data = as_dict(context.get("data"))
    total = data.get("results_total")
    if isinstance(total, int):
        return total
    if isinstance(total, str) and total.isdigit():
        return int(total)
    split_view = as_dict(page.get("splitView"))
    list_view = as_dict(split_view.get("listView"))
    content = as_dict(list_view.get("content"))
    pagination = as_dict(content.get("pagination"))
    summary = pagination.get("summaryMessage")
    if summary:
        match = re.search(r"\bof\s+([\d,]+)\s+results\b", clean_text(summary), flags=re.IGNORECASE)
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def extract_graphql_items(payload: dict | None) -> list[dict]:
    page = graphql_search_page(payload)
    split_view = as_dict(page.get("splitView"))
    list_view = as_dict(split_view.get("listView"))
    content = as_dict(list_view.get("content"))
    items = content.get("itemsV3", [])
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("__typename") == "SearchPageResult"]


def extract_records_from_graphql(
    payload: dict | None,
    bucket: SearchBucket,
    search_url: str,
    page: int,
) -> list[SoldIndexRecord]:
    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    records = []
    seen = set()
    for item in extract_graphql_items(payload):
        tracking = as_dict(item.get("clickThroughTracking"))
        path = clean_text(item.get("slugV2") or tracking.get("pathname"))
        if not path or "-pid-" not in path:
            continue
        url = clean_url(path)
        if url in seen or "property.com.au" not in urlparse(url).netloc:
            continue
        seen.add(url)
        record_bucket = bucket_from_property_url(url)
        price = item.get("priceV2") or {}
        records.append(
            SoldIndexRecord(
                url=url,
                address=clean_text(item.get("address")) or address_from_property_url(url),
                status="sold",
                state_slug=record_bucket.state_slug if record_bucket else bucket.state_slug,
                source="property.com.au",
                suburb=record_bucket.suburb if record_bucket else bucket.suburb,
                postcode=record_bucket.postcode if record_bucket else bucket.postcode,
                search_url=search_url,
                page=page,
                collected_at=collected_at,
                sold_date=clean_text(item.get("soldDate")),
                price=clean_text(price.get("display") if isinstance(price, dict) else ""),
                listing_key=clean_text(item.get("key")),
                rea_url=clean_text(item.get("reaLinkV2")),
            )
        )
    return records


# Fix 6: pre-compile the combined record-extraction pattern.
# 4 JSON "address<->path" patterns + 1 href pattern, all merged into one
# alternation. Single pass over the HTML instead of 5.
_RECORD_EXTRACT_PATTERN = re.compile(
    r"(?:"
    # address then path/slugV2/pathname
    r'"address"\s*:\s*"([^"]+)".{0,2500}?"(?:path(?:V2)?|slugV2|pathname)"\s*:\s*"([^"]+-pid-\d+/?)"'
    r"|"
    # path/slugV2/pathname then address
    r'"(?:path(?:V2)?|slugV2|pathname)"\s*:\s*"([^"]+-pid-\d+/?)".{0,2500}?"address"\s*:\s*"([^"]+)"'
    r"|"
    # href=... fallback
    r'href="([^"]+-pid-\d+/?)(?:[?#][^"]*)?"'
    r")",
    re.IGNORECASE | re.DOTALL,
)


def extract_records(html_text: str, bucket: SearchBucket, search_url: str, page: int) -> list[SoldIndexRecord]:
    """Extract SoldIndexRecords from search page HTML.

    The caller is expected to pass already-decoded HTML (see
    `_process_bucket_loop`). Passing raw HTML still works because
    `decoded_html` is idempotent, but it costs an extra scan.
    """
    if not html_text:
        return []
    text = html_text
    if "\\u002F" in text or "\\\\/" in text:
        text = decoded_html(text)
    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    candidates: dict[str, str] = {}

    # Fix 6: single regex pass over the entire HTML.
    for match in _RECORD_EXTRACT_PATTERN.finditer(text):
        if match.group(1) is not None and match.group(2) is not None:
            # address-then-path
            address, path = match.group(1), match.group(2)
            url = clean_url(path)
            if "-pid-" in url:
                candidates[url] = clean_text(address)
        elif match.group(3) is not None and match.group(4) is not None:
            # path-then-address
            path, address = match.group(3), match.group(4)
            url = clean_url(path)
            if "-pid-" in url:
                candidates[url] = clean_text(address)
        elif match.group(5) is not None:
            # href fallback
            url = clean_url(match.group(5))
            if "-pid-" in url:
                candidates.setdefault(url, address_from_property_url(url))

    records = []
    for url, address in candidates.items():
        if "property.com.au" not in urlparse(url).netloc:
            continue
        record_bucket = bucket_from_property_url(url)
        records.append(
            SoldIndexRecord(
                url=url,
                address=address or address_from_property_url(url),
                status="sold",
                state_slug=record_bucket.state_slug if record_bucket else bucket.state_slug,
                source="property.com.au",
                suburb=record_bucket.suburb if record_bucket else bucket.suburb,
                postcode=record_bucket.postcode if record_bucket else bucket.postcode,
                search_url=search_url,
                page=page,
                collected_at=collected_at,
            )
        )

    return records


def append_jsonl(path: Path, records: list[SoldIndexRecord], file_lock=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(file_lock):
        with path.open("a", encoding="utf-8") as file:
            for record in records:
                file.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")


def append_jsonl_dict(path: Path, payload: dict, file_lock=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(file_lock):
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(payload, ensure_ascii=False) + "\n")


def load_seen_urls(path: Path) -> set[str]:
    seen = set()
    if not path.exists():
        return seen

    with path.open("r", encoding="utf-8") as file:
        for line in file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            url = record.get("url")
            if url:
                seen.add(clean_url(url))
    return seen


def address_dedupe_key(address: object, suburb: object, postcode: object) -> str:
    normalized_address = clean_text(address).lower()
    normalized_address = re.sub(r"\s+", " ", normalized_address)
    normalized_suburb = slug_from_locality(clean_text(suburb))
    normalized_postcode = clean_text(postcode)
    return f"{normalized_address}|{normalized_suburb}|{normalized_postcode}"


def record_address_dedupe_key(record: SoldIndexRecord) -> str:
    return address_dedupe_key(record.address, record.suburb, record.postcode)


def load_seen_address_keys(path: Path) -> set[str]:
    seen = set()
    if not path.exists():
        return seen

    with path.open("r", encoding="utf-8") as file:
        for line in file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = address_dedupe_key(record.get("address"), record.get("suburb"), record.get("postcode"))
            if key.strip("|"):
                seen.add(key)
    return seen


def save_debug_html(debug_dir: str | None, bucket: SearchBucket, page: int, html_text: str) -> Path | None:
    if not debug_dir:
        return None
    path = Path(debug_dir) / bucket.state_slug / bucket.suburb / f"{bucket.postcode}-page-{page}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html_text, encoding="utf-8")
    return path


def load_checkpoint(path: Path) -> dict | None:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as file:
        checkpoint = json.load(file)
    if not isinstance(checkpoint, dict):
        raise RuntimeError(f"Invalid checkpoint file: {path}")
    return checkpoint


def save_checkpoint(path: Path, bucket_index: int, bucket: SearchBucket, page: int, file_lock=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "bucket_index": bucket_index,
        "state_slug": bucket.state_slug,
        "suburb": bucket.suburb,
        "postcode": bucket.postcode,
        "page": page,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    temp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    with _file_lock(file_lock):
        for attempt in range(6):
            try:
                temp_path.replace(path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.2 * (attempt + 1))


def append_overflow(path: Path, row: dict, include_header: bool, file_lock=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["state_slug", "suburb", "postcode", "total_results", "reason", "search_url"]
    with _file_lock(file_lock):
        with path.open("a", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            if include_header:
                writer.writeheader()
            writer.writerow(row)


def append_failed(path: Path, row: dict, include_header: bool, file_lock=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "state_slug",
        "state_code",
        "suburb",
        "postcode",
        "page",
        "reason",
        "detail",
        "total_results",
        "search_url",
    ]
    with _file_lock(file_lock):
        with path.open("a", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            if include_header:
                writer.writeheader()
            writer.writerow({field: row.get(field, "") for field in fieldnames})


def audit_event(
    path: Path,
    event: str,
    bucket_index: int,
    bucket: SearchBucket,
    page: int | None = None,
    search_url: str | None = None,
    file_lock=None,
    **extra,
) -> None:
    payload = {
        "event": event,
        "bucket_index": bucket_index,
        "state_slug": bucket.state_slug,
        "state_code": bucket.state_code,
        "suburb": bucket.suburb,
        "postcode": bucket.postcode,
        "page": page,
        "search_url": search_url,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    payload.update(extra)
    append_jsonl_dict(path, payload, file_lock)


class QdrantSoldSink:
    def __init__(self, url: str, collection: str, api_key: str | None = None, batch_size: int = 100, recreate: bool = False):
        try:
            from qdrant_client import QdrantClient
            from qdrant_client.http import models
        except ImportError as exc:
            raise RuntimeError("Missing qdrant-client. Install with: python -m pip install qdrant-client") from exc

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
            raise RuntimeError(f"Cannot connect to Qdrant at {self.url}. Start Qdrant first or use --dry-run.") from exc

    def upsert(self, records: list[SoldIndexRecord]) -> int:
        batch = []
        count = 0
        for record in records:
            payload = {
                "url": record.url,
                "address": record.address,
                "status": record.status,
                "state_slug": record.state_slug,
                "source": record.source,
                "suburb": record.suburb,
                "postcode": record.postcode,
                "search_url": record.search_url,
                "sold_date": record.sold_date,
                "price": record.price,
                "listing_key": record.listing_key,
                "rea_url": record.rea_url,
                "collected_at": record.collected_at,
            }
            batch.append(
                self.models.PointStruct(
                    id=point_id_for_url(record.url),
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

    def load_existing_keys(self, batch_size: int = 1000) -> tuple[set[str], set[str]]:
        """Scroll the collection once and return (address_keys, urls).

        Replaces the old load_existing_address_keys + load_existing_urls pair
        which scrolled the same collection twice. With large collections this
        halved the startup I/O.
        """
        keys: set[str] = set()
        urls: set[str] = set()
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
                key = address_dedupe_key(
                    payload.get("address"), payload.get("suburb"), payload.get("postcode")
                )
                if key.strip("|"):
                    keys.add(key)
                url = payload.get("url")
                if url:
                    urls.add(clean_url(url))
            if offset is None:
                break
        return keys, urls

    def load_existing_address_keys(self, batch_size: int = 1000) -> set[str]:
        return self.load_existing_keys(batch_size)[0]

    def load_existing_urls(self, batch_size: int = 1000) -> set[str]:
        return self.load_existing_keys(batch_size)[1]


class SeleniumFetcher:
    def __init__(
        self,
        headed: bool,
        timeout: float,
        page_settle: float,
        challenge_wait: float,
        retries: int,
        proxy: str | None,
        uc: bool,
        content_selector: str | None = None,
    ) -> None:
        self.headed = headed
        self.timeout = timeout
        self.page_settle = page_settle
        self.challenge_wait = challenge_wait
        self.retries = retries
        self.proxy = proxy
        self.uc = uc
        self.content_selector = content_selector
        self._context = None
        self._sb = None

    def __enter__(self):
        self._start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop()
        return None

    def _start(self) -> None:
        self._context = SB(uc=self.uc, headless=not self.headed, proxy=self.proxy)
        self._sb = self._context.__enter__()
        self._sb.driver.set_page_load_timeout(self.timeout)

    def _stop(self) -> None:
        if self._context:
            try:
                self._context.__exit__(None, None, None)
            except Exception:
                pass
        self._context = None
        self._sb = None

    def restart(self) -> None:
        print("  -> Selenium session died; restarting browser session.", flush=True)
        self._stop()
        time.sleep(2)
        self._start()

    def fetch(self, url: str, settle: bool = True) -> str:
        last_error = None
        for attempt in range(1, self.retries + 2):
            try:
                self._sb.driver.set_page_load_timeout(self.timeout)
                self._sb.open(url)
                self._sb.wait_for_ready_state_complete(timeout=self.timeout)
                if settle and self.page_settle > 0:
                    self._wait_for_settle()
                html_text = self._sb.driver.page_source
                if looks_like_access_challenge(html_text) and self.challenge_wait > 0:
                    print(f"  -> Access challenge detected; waiting up to {self.challenge_wait}s", flush=True)
                    deadline = time.time() + self.challenge_wait
                    while time.time() < deadline and looks_like_access_challenge(html_text):
                        time.sleep(2)
                        html_text = self._sb.driver.page_source
                return html_text
            except (TimeoutException, WebDriverException, Urllib3HTTPError, TimeoutError) as exc:
                last_error = exc
                if attempt > self.retries:
                    break
                print(f"  -> Selenium fetch failed attempt {attempt}/{self.retries + 1}: {exc.__class__.__name__}")
                self.restart()
        raise RuntimeError(f"Selenium failed after {self.retries + 1} attempts for {url}: {last_error}")

    def _wait_for_settle(self) -> None:
        """Wait for SPA-rendered content, falling back to a fixed sleep."""
        if self.page_settle <= 0:
            return
        if self.content_selector:
            try:
                WebDriverWait(self._sb.driver, self.page_settle).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, self.content_selector))
                )
                return
            except (TimeoutException, WebDriverException):
                # selector not found within settle window — fall back to sleep
                pass
        time.sleep(self.page_settle)

    def fetch_search(self, url: str, use_graphql: bool) -> tuple[str, dict | None]:
        # Fast path: skip the settle sleep when we plan to use GraphQL.
        # If GraphQL fails we add the settle wait as a fallback (no re-fetch).
        if not use_graphql:
            return self.fetch(url, settle=True), None
        html_text = self.fetch(url, settle=False)
        if looks_like_access_challenge(html_text):
            return html_text, None
        try:
            return html_text, self.fetch_graphql(url)
        except Exception as exc:
            print(f"  -> GraphQL fetch failed; falling back to page HTML: {exc.__class__.__name__}: {clean_text(exc)}")
            if self.page_settle > 0 and not self.content_selector:
                time.sleep(self.page_settle)
            elif self.page_settle > 0:
                self._wait_for_settle()
            return self._sb.driver.page_source, None

    def fetch_graphql(self, url: str) -> dict:
        parsed = urlparse(url)
        slug = parsed.path
        if parsed.query:
            slug = f"{slug}?{parsed.query}"
        self._sb.driver.set_script_timeout(self.timeout)
        result = self._sb.driver.execute_async_script(
            """
            const slug = arguments[0];
            const query = arguments[1];
            const done = arguments[arguments.length - 1];
            fetch('/api/graphql', {
              method: 'POST',
              credentials: 'include',
              headers: {
                'accept': 'application/graphql-response+json, application/graphql+json, application/json',
                'content-type': 'application/json'
              },
              body: JSON.stringify({
                operationName: 'SearchPageBySlug',
                query,
                variables: {
                  slug,
                  searchModelVariant: 'off',
                  imageSearchModelVariant: 'off'
                }
              })
            }).then(async response => {
              done({ok: response.ok, status: response.status, text: await response.text()});
            }).catch(error => {
              done({ok: false, status: 0, text: String(error)});
            });
            """,
            slug,
            SEARCH_PAGE_GRAPHQL_QUERY,
        )
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected GraphQL result: {type(result).__name__}")
        if not result.get("ok"):
            raise RuntimeError(f"GraphQL HTTP {result.get('status')}: {clean_text(result.get('text'))[:300]}")
        try:
            payload = json.loads(result.get("text") or "")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"GraphQL returned non-JSON response: {clean_text(result.get('text'))[:300]}") from exc
        page = graphql_search_page(payload)
        if page.get("__typename") == "ErrorPage":
            raise RuntimeError(f"GraphQL ErrorPage: {page.get('errorCode')} {page.get('title')}")
        return payload


def save_records(
    records: list[SoldIndexRecord],
    seen_urls: set[str],
    seen_address_keys: set[str],
    output_path: Path,
    sink: QdrantSoldSink | None,
    max_new: int | None = None,
    dedupe_addresses: bool = True,
    file_lock=None,
) -> tuple[int, int, int]:
    new_records = []
    for record in records:
        url_key = clean_url(record.url)
        if url_key in seen_urls:
            continue
        address_key = record_address_dedupe_key(record)
        if dedupe_addresses and address_key in seen_address_keys:
            continue
        if max_new is not None and len(new_records) >= max_new:
            break
        seen_urls.add(url_key)
        if address_key.strip("|"):
            seen_address_keys.add(address_key)
        new_records.append(record)

    append_jsonl(output_path, new_records, file_lock)
    qdrant_count = sink.upsert(new_records) if sink and new_records else 0
    return len(records), len(new_records), qdrant_count


def collect(args) -> int:
    if args.resume and args.recreate_collection:
        raise RuntimeError("--resume cannot be used with --recreate-collection.")
    if args.best_effort:
        args.skip_access_challenges = True
        args.continue_on_fetch_errors = True

    states = parse_states(args.states)
    if args.seed_mode == "state":
        buckets = load_state_buckets(states)
    elif args.seed_mode == "jsonl":
        buckets = load_buckets_from_jsonl(Path(args.seed_jsonl), states)
    else:
        buckets = load_buckets(Path(args.postcodes_csv), states, args.include_non_delivery_areas)
    if args.bucket_limit:
        buckets = buckets[: args.bucket_limit]
    if not buckets:
        raise RuntimeError("No search buckets found after filtering.")

    output_path = Path(args.output)
    checkpoint_path = Path(args.checkpoint)
    overflow_path = Path(args.overflow_output)
    audit_path = Path(args.audit_output)
    failed_path = Path(args.failed_output)
    checkpoint = load_checkpoint(checkpoint_path) if args.resume else None
    start_bucket_index = int(checkpoint.get("bucket_index", 0)) if checkpoint else 0
    if checkpoint and start_bucket_index >= len(buckets):
        raise RuntimeError(
            f"Checkpoint {checkpoint_path} is not compatible with this run: "
            f"bucket_index={start_bucket_index}, but current seed has only {len(buckets)} bucket(s). "
            "Use a different --checkpoint for this seed/state run, or run without --resume."
        )
    seen_urls = load_seen_urls(output_path)
    seen_address_keys = load_seen_address_keys(output_path)

    sink = None if args.dry_run else QdrantSoldSink(
        args.qdrant_url,
        args.collection,
        args.qdrant_api_key,
        recreate=args.recreate_collection,
    )
    # One scroll covers both URL and address-key preload (Fix 4).
    if sink:
        existing_qdrant_address_keys, existing_qdrant_urls = sink.load_existing_keys()
        if args.address_dedupe:
            seen_address_keys.update(existing_qdrant_address_keys)
        seen_urls.update(existing_qdrant_urls)
    else:
        existing_qdrant_address_keys = set()
        existing_qdrant_urls = set()

    print(f"States     : {', '.join(states)}")
    print(f"Seed mode  : {args.seed_mode}")
    print(f"Buckets    : {len(buckets)}")
    print(f"Status     : sold")
    print(f"Output     : {output_path}")
    print(f"Audit      : {audit_path}")
    print(f"Failed     : {failed_path}")
    print(f"Qdrant     : {'disabled (dry-run)' if args.dry_run else args.qdrant_url}")
    print(f"Collection : {args.collection}")
    print(f"Addr dedupe: {'enabled' if args.address_dedupe else 'disabled'}")
    if args.address_dedupe:
        print(f"Known addr : {len(seen_address_keys)} ({len(existing_qdrant_address_keys)} from Qdrant)")
    print(f"Known URLs : {len(seen_urls)} ({len(existing_qdrant_urls)} from Qdrant)")
    print(f"Resume     : {'enabled' if args.resume else 'disabled'}")
    print(f"Best effort: {'enabled' if args.best_effort else 'disabled'}")
    print(f"Workers    : {args.workers}")
    if checkpoint:
        print(
            "Checkpoint : "
            f"bucket={checkpoint.get('bucket_index')} "
            f"{checkpoint.get('state_slug')}/{checkpoint.get('suburb')} "
            f"page={checkpoint.get('page')}"
        )
    print("-" * 72)

    paths = {
        "output": str(output_path),
        "checkpoint": str(checkpoint_path),
        "overflow": str(overflow_path),
        "audit": str(audit_path),
        "failed": str(failed_path),
    }

    # Dispatch to parallel path when --workers > 1
    if args.workers > 1:
        return _collect_parallel(
            args,
            buckets,
            paths,
            start_bucket_index=start_bucket_index,
            checkpoint=checkpoint,
        )

    total_saved, total_failed = _process_bucket_loop(
        args,
        fetcher=None,  # will create below
        sink=sink,
        paths=paths,
        seen_urls=seen_urls,
        seen_address_keys=seen_address_keys,
        buckets=buckets,
        start_bucket_index=start_bucket_index,
        checkpoint=checkpoint,
        file_lock=None,  # sequential — no inter-process file lock needed
    )
    print(f"Reported incomplete buckets/pages: {total_failed}")
    return total_saved


class _EarlyExit(Exception):
    """Raised by the bucket loop when --limit is reached."""

    def __init__(self, total_saved: int) -> None:
        self.total_saved = total_saved


def _process_bucket_loop(
    args,
    fetcher,
    sink,
    paths: dict,
    seen_urls: set,
    seen_address_keys: set,
    buckets: list,
    start_bucket_index: int = 0,
    checkpoint: dict | None = None,
    file_lock=None,
) -> tuple[int, int]:
    """Run the per-bucket processing loop. Shared by sequential and parallel paths.

    Returns (total_saved, total_failed). Raises _EarlyExit when --limit is reached.
    `fetcher` may be None; in that case a fresh SeleniumFetcher is created.
    """
    output_path = Path(paths["output"])
    checkpoint_path = Path(paths["checkpoint"])
    overflow_path = Path(paths["overflow"])
    audit_path = Path(paths["audit"])
    failed_path = Path(paths["failed"])

    total_saved = 0
    total_failed = 0
    access_challenge_count = 0
    overflow_needs_header = not overflow_path.exists() or not args.resume
    failed_needs_header = not failed_path.exists() or not args.resume
    fetcher_created_locally = fetcher is None

    def _ensure_fetcher():
        nonlocal fetcher
        if fetcher is None:
            fetcher = SeleniumFetcher(
                headed=args.headed,
                timeout=args.timeout,
                page_settle=args.page_settle,
                challenge_wait=args.challenge_wait,
                retries=args.selenium_retries,
                proxy=args.proxy,
                uc=not args.no_uc,
                content_selector=args.content_selector,
            )
            fetcher.__enter__()
        return fetcher

    _ensure_fetcher()
    try:
        for bucket_index, bucket in enumerate(buckets):
            if bucket_index < start_bucket_index:
                continue

            start_page = 1
            if checkpoint and bucket_index == start_bucket_index:
                start_page = int(checkpoint.get("page") or 0) + 1

            total_results = None
            bucket_seen_urls: set[str] = set()
            empty_save_pages = 0
            pages_since_checkpoint = 0
            for page in range(start_page, args.max_pages_per_bucket + 1):
                search_url = build_search_url(bucket, page)
                print(f"[{bucket_index + 1}/{len(buckets)}] {bucket.state_slug}/{bucket.suburb}-{bucket.postcode} page={page}")
                try:
                    html_text, graphql_payload = fetcher.fetch_search(search_url, not args.no_graphql)
                except Exception as exc:
                    detail = f"{exc.__class__.__name__}: {clean_text(exc)}"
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
                            "search_url": search_url,
                        },
                        failed_needs_header,
                        file_lock=file_lock,
                    )
                    failed_needs_header = False
                    total_failed += 1
                    audit_event(
                        audit_path,
                        "fetch_error",
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        error=detail,
                    )
                    if not args.continue_on_fetch_errors:
                        raise
                    save_checkpoint(checkpoint_path, bucket_index, bucket, page, file_lock=file_lock)
                    print(f"  -> fetch error reported; moving to next bucket: {detail}")
                    break
                # Fix 5: decode HTML once and pass the decoded text to all
                # downstream extractors. They remain tolerant of raw HTML, but
                # the redundant scan is skipped on the hot path.
                decoded_text = decoded_html(html_text)
                debug_path = save_debug_html(args.debug_html_dir, bucket, page, html_text)

                if looks_like_access_challenge(decoded_text):
                    access_challenge_count += 1
                    message = f"  -> Access challenge for {search_url}"
                    if debug_path:
                        message += f" debug={debug_path}"
                    print(message)
                    append_failed(
                        failed_path,
                        {
                            "state_slug": bucket.state_slug,
                            "state_code": bucket.state_code,
                            "suburb": bucket.suburb,
                            "postcode": bucket.postcode,
                            "page": page,
                            "reason": "access_challenge",
                            "detail": debug_path or "",
                            "total_results": total_results or "",
                            "search_url": search_url,
                        },
                        failed_needs_header,
                        file_lock=file_lock,
                    )
                    failed_needs_header = False
                    total_failed += 1
                    audit_event(
                        audit_path,
                        "access_challenge",
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        debug_path=str(debug_path) if debug_path else "",
                    )
                    if not args.skip_access_challenges:
                        raise RuntimeError(message)
                    if args.max_access_challenges is not None and access_challenge_count >= args.max_access_challenges:
                        raise RuntimeError(f"Stopped after {access_challenge_count} access challenges.")
                    save_checkpoint(checkpoint_path, bucket_index, bucket, page, file_lock=file_lock)
                    break

                access_challenge_count = 0
                if total_results is None:
                    total_results = extract_total_results_from_graphql(graphql_payload) or extract_total_results(decoded_text)
                    if total_results and total_results > args.overflow_threshold:
                        overflow_row = {
                            "state_slug": bucket.state_slug,
                            "suburb": bucket.suburb,
                            "postcode": bucket.postcode,
                            "total_results": total_results,
                            "reason": "total_results_exceeds_threshold",
                            "search_url": search_url,
                        }
                        append_overflow(
                            overflow_path,
                            overflow_row,
                            overflow_needs_header,
                            file_lock=file_lock,
                        )
                        overflow_needs_header = False
                        append_failed(
                            failed_path,
                            {
                                **overflow_row,
                                "state_code": bucket.state_code,
                                "page": page,
                                "detail": f"total_results={total_results} exceeds overflow_threshold={args.overflow_threshold}",
                            },
                            failed_needs_header,
                            file_lock=file_lock,
                        )
                        failed_needs_header = False
                        total_failed += 1
                        audit_event(
                            audit_path,
                            "overflow",
                            bucket_index,
                            bucket,
                            page,
                            search_url,
                            file_lock=file_lock,
                            total_results=total_results,
                            overflow_threshold=args.overflow_threshold,
                        )

                records = extract_records_from_graphql(graphql_payload, bucket, search_url, page)
                if not records:
                    records = extract_records(decoded_text, bucket, search_url, page)
                page_urls = {record.url for record in records}
                repeat_page = bool(records) and page > start_page and page_urls.issubset(bucket_seen_urls)
                if repeat_page:
                    save_checkpoint(checkpoint_path, bucket_index, bucket, page, file_lock=file_lock)
                    append_failed(
                        failed_path,
                        {
                            "state_slug": bucket.state_slug,
                            "state_code": bucket.state_code,
                            "suburb": bucket.suburb,
                            "postcode": bucket.postcode,
                            "page": page,
                            "reason": "repeat_page",
                            "detail": "pagination returned only URLs already seen in this bucket",
                            "total_results": total_results or "",
                            "search_url": search_url,
                        },
                        failed_needs_header,
                        file_lock=file_lock,
                    )
                    failed_needs_header = False
                    total_failed += 1
                    audit_event(
                        audit_path,
                        "repeat_page",
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        total_results=total_results,
                    )
                    print("  -> repeat page detected; pagination did not advance, moving to next bucket")
                    break
                bucket_seen_urls.update(page_urls)

                max_new = args.limit - total_saved if args.limit else None
                if max_new is not None and max_new <= 0:
                    audit_event(audit_path, "limit_reached", bucket_index, bucket, page, search_url, file_lock=file_lock, total_saved=total_saved)
                    raise _EarlyExit(total_saved)
                extracted_count, saved_count, qdrant_count = save_records(
                    records,
                    seen_urls,
                    seen_address_keys,
                    output_path,
                    sink,
                    max_new=max_new,
                    dedupe_addresses=args.address_dedupe,
                    file_lock=file_lock,
                )
                total_saved += saved_count
                if records and saved_count == 0:
                    empty_save_pages += 1
                else:
                    empty_save_pages = 0
                # Fix 7: throttle checkpoint writes to every N pages
                pages_since_checkpoint += 1
                if pages_since_checkpoint >= max(1, args.checkpoint_every):
                    save_checkpoint(checkpoint_path, bucket_index, bucket, page, file_lock=file_lock)
                    pages_since_checkpoint = 0
                print(
                    f"  total_results={total_results or 'unknown'} extracted={extracted_count} "
                    f"saved={saved_count} qdrant={qdrant_count} total={total_saved}"
                )
                audit_event(
                    audit_path,
                    "page_saved",
                    bucket_index,
                    bucket,
                    page,
                    search_url,
                    file_lock=file_lock,
                    total_results=total_results,
                    extracted=extracted_count,
                    saved=saved_count,
                    qdrant=qdrant_count,
                    total_saved=total_saved,
                    empty_save_pages=empty_save_pages,
                )

                if args.limit and total_saved >= args.limit:
                    print(f"Limit reached: {args.limit}")
                    audit_event(audit_path, "limit_reached", bucket_index, bucket, page, search_url, file_lock=file_lock, total_saved=total_saved)
                    raise _EarlyExit(total_saved)
                if (
                    args.stop_bucket_after_empty_save_pages
                    and empty_save_pages >= args.stop_bucket_after_empty_save_pages
                ):
                    audit_event(
                        audit_path,
                        "bucket_stopped_no_new_records",
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        total_results=total_results,
                        empty_save_pages=empty_save_pages,
                        threshold=args.stop_bucket_after_empty_save_pages,
                    )
                    print(
                        "  -> no new records for "
                        f"{empty_save_pages} consecutive page(s); moving to next bucket"
                    )
                    break
                if not records:
                    event_name = "zero_records_first_page" if page == 1 else "pagination_complete_empty_page"
                    audit_event(
                        audit_path,
                        event_name,
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        total_results=total_results,
                    )
                    break
                if total_results is not None and page * 20 >= total_results:
                    audit_event(
                        audit_path,
                        "bucket_completed",
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        total_results=total_results,
                    )
                    break
                if page == args.max_pages_per_bucket:
                    append_failed(
                        failed_path,
                        {
                            "state_slug": bucket.state_slug,
                            "state_code": bucket.state_code,
                            "suburb": bucket.suburb,
                            "postcode": bucket.postcode,
                            "page": page,
                            "reason": "max_pages_reached",
                            "detail": f"stopped at max_pages_per_bucket={args.max_pages_per_bucket}",
                            "total_results": total_results or "",
                            "search_url": search_url,
                        },
                        failed_needs_header,
                        file_lock=file_lock,
                    )
                    failed_needs_header = False
                    total_failed += 1
                    audit_event(
                        audit_path,
                        "max_pages_reached",
                        bucket_index,
                        bucket,
                        page,
                        search_url,
                        file_lock=file_lock,
                        total_results=total_results,
                        max_pages_per_bucket=args.max_pages_per_bucket,
                    )
                if args.delay > 0:
                    time.sleep(args.delay)
            else:
                # Inner for-else: completed the for loop without break.
                # Ensure the final page gets a checkpoint if throttled.
                if pages_since_checkpoint:
                    save_checkpoint(checkpoint_path, bucket_index, bucket, args.max_pages_per_bucket, file_lock=file_lock)
    finally:
        if fetcher_created_locally and fetcher is not None:
            try:
                fetcher.__exit__(None, None, None)
            except Exception:
                pass

    return total_saved, total_failed


# ---------------------------------------------------------------------------
# Parallel crawl path
# ---------------------------------------------------------------------------


def _process_buckets_worker(task: tuple) -> dict:
    """Worker process entry point. Processes a chunk of buckets independently.

    Each worker has its own SeleniumFetcher, Qdrant sink, and seen sets.
    Buckets across workers are disjoint, so cross-worker dedup is not needed.
    A shared file_lock is passed in to serialise writes to the shared
    output / audit / failed / overflow / checkpoint files.
    """
    worker_id, chunk_buckets, chunk_indices, args_dict, paths, file_lock = task

    # Reconstruct an argparse-like namespace
    from argparse import Namespace
    args = Namespace(**args_dict)

    output_path = Path(paths["output"])

    print(f"[worker {worker_id}] starting: {len(chunk_buckets)} buckets", flush=True)

    # Each worker loads its own seen sets (buckets are disjoint across workers,
    # so no shared state needed; Qdrant uuid5 dedups any rare cross-bucket overlap)
    seen_urls = load_seen_urls(output_path)
    seen_address_keys = load_seen_address_keys(output_path)

    # Per-worker Qdrant sink. Recreate is handled in the main process; workers
    # never recreate, only upsert.
    sink = None
    if not args.dry_run:
        try:
            sink = QdrantSoldSink(
                args.qdrant_url,
                args.collection,
                args.qdrant_api_key,
                recreate=False,
            )
        except Exception as exc:
            print(f"[worker {worker_id}] Qdrant sink init failed: {exc}", file=sys.stderr, flush=True)
            return {"worker_id": worker_id, "saved": 0, "failed": 0, "error": str(exc)}

    try:
        total_saved, total_failed = _process_bucket_loop(
            args,
            fetcher=None,  # helper will create it
            sink=sink,
            paths=paths,
            seen_urls=seen_urls,
            seen_address_keys=seen_address_keys,
            buckets=chunk_buckets,
            start_bucket_index=0,  # chunks are already aligned to global indices
            checkpoint=None,
            file_lock=file_lock,
        )
        return {"worker_id": worker_id, "saved": total_saved, "failed": total_failed, "error": None}
    except _EarlyExit as exc:
        return {"worker_id": worker_id, "saved": exc.total_saved, "failed": 0, "error": "limit_reached"}
    except Exception as exc:
        print(f"[worker {worker_id}] crashed: {exc.__class__.__name__}: {exc}", file=sys.stderr, flush=True)
        traceback.print_exc()
        return {"worker_id": worker_id, "saved": 0, "failed": 0, "error": f"{exc.__class__.__name__}: {exc}"}


def _collect_parallel(args, buckets, paths, start_bucket_index=0, checkpoint=None) -> int:
    """Run the crawl in parallel with --workers worker processes.

    Partition strategy: contiguous chunked. Worker i gets buckets
    [i*chunk_size, (i+1)*chunk_size). Buckets are disjoint across workers
    so cross-worker URL/address dedup is not needed (Qdrant uuid5 covers the
    rare cross-bucket overlap case). All workers share the same output files
    via a Manager().Lock() to serialise writes.

    Note: --resume currently resumes only bucket-level progress; per-page
    resume within an in-progress bucket is best-effort.
    """
    n_workers = max(1, args.workers)
    total_buckets = len(buckets)
    if total_buckets == 0:
        return 0
    n_workers = min(n_workers, total_buckets)
    if args.bucket_limit and args.bucket_limit <= n_workers:
        # Tiny workload — fall back to sequential to avoid multiprocessing overhead
        print(f"Note: only {args.bucket_limit} bucket(s); using sequential path.", flush=True)
        seen_urls = load_seen_urls(Path(paths["output"]))
        seen_address_keys = load_seen_address_keys(Path(paths["output"]))
        sink = None if args.dry_run else QdrantSoldSink(
            args.qdrant_url, args.collection, args.qdrant_api_key, recreate=False,
        )
        total_saved, total_failed = _process_bucket_loop(
            args, fetcher=None, sink=sink, paths=paths,
            seen_urls=seen_urls, seen_address_keys=seen_address_keys,
            buckets=buckets, start_bucket_index=start_bucket_index, checkpoint=checkpoint,
        )
        print(f"Reported incomplete buckets/pages: {total_failed}")
        return total_saved

    # Convert args to plain dict for serialization (Namespace doesn't pickle cleanly on Windows spawn)
    args_dict = dict(vars(args))

    # Shared file lock for serialising output / audit / failed / overflow / checkpoint writes.
    # multiprocessing.Manager().Lock() works across processes on all platforms.
    manager = multiprocessing.Manager()
    file_lock = manager.Lock()

    chunk_size = (total_buckets + n_workers - 1) // n_workers
    chunks = []
    for i in range(n_workers):
        start = i * chunk_size
        end = min(start + chunk_size, total_buckets)
        if start >= end:
            break
        chunk_buckets = buckets[start:end]
        # chunk_indices is currently unused inside the worker, but kept for future use
        chunk_indices = list(range(start, end))
        chunks.append((i, chunk_buckets, chunk_indices, args_dict, paths, file_lock))

    # On Windows spawn, we need to make sure the module is re-importable
    # (it is — no top-level side effects).
    ctx = multiprocessing.get_context("spawn")
    total_saved = 0
    total_failed = 0
    any_error = None
    try:
        with ProcessPoolExecutor(max_workers=n_workers, mp_context=ctx) as pool:
            futures = {pool.submit(_process_buckets_worker, chunk): chunk[0] for chunk in chunks}
            for future in as_completed(futures):
                worker_id = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    print(f"[worker {worker_id}] raised: {exc}", file=sys.stderr, flush=True)
                    any_error = exc
                    continue
                if result.get("error") and result.get("error") != "limit_reached":
                    print(
                        f"[worker {worker_id}] error: {result['error']}",
                        file=sys.stderr, flush=True,
                    )
                    any_error = result["error"]
                total_saved += result.get("saved", 0)
                total_failed += result.get("failed", 0)
                print(
                    f"[worker {worker_id}] done: saved={result.get('saved', 0)} "
                    f"failed={result.get('failed', 0)}",
                    flush=True,
                )
    finally:
        manager.shutdown()

    if any_error:
        raise RuntimeError(f"One or more workers failed: {any_error}")

    print(f"Reported incomplete buckets/pages: {total_failed}")
    return total_saved


def apply_preset(args, parser: argparse.ArgumentParser) -> None:
    if not args.preset:
        return
    preset = PRESETS.get(args.preset)
    if not preset:
        choices = ", ".join(sorted(PRESETS))
        raise RuntimeError(f"Unknown preset '{args.preset}'. Choose from: {choices}")

    defaults = {
        action.dest: action.default
        for action in parser._actions
        if action.dest and action.dest != argparse.SUPPRESS
    }
    for key, value in preset.items():
        if getattr(args, key) == defaults.get(key):
            setattr(args, key, value)


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect property.com.au SOLD search-result index into JSONL and Qdrant.")
    parser.add_argument("--preset", choices=sorted(PRESETS), default=None, help="Apply a named crawl preset.")
    parser.add_argument(
        "--seed-mode",
        choices=["postcode-csv", "state", "jsonl"],
        default="postcode-csv",
        help="Discovery seed source. Use state for state-wide search or jsonl to expand from previously collected property URLs.",
    )
    parser.add_argument("--postcodes-csv", default="australian_postcodes.csv", help="Input CSV from australianpostcodes for --seed-mode postcode-csv.")
    parser.add_argument("--seed-jsonl", default=DEFAULT_OUTPUT, help="Existing JSONL of property URLs for --seed-mode jsonl.")
    parser.add_argument("--states", nargs="+", default=["all"], help="all or state slugs/codes from the configured states.")
    parser.add_argument(
        "--include-non-delivery-areas",
        action="store_true",
        help="Include non-residential postcode rows such as LVR. Default keeps Delivery Area plus typed-empty rows with SA2 data.",
    )
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="Qdrant collection name.")
    parser.add_argument("--qdrant-url", default="http://localhost:6333", help="Qdrant URL.")
    parser.add_argument("--qdrant-api-key", default=None, help="Qdrant API key, if required.")
    parser.add_argument("--recreate-collection", action="store_true", help="Delete and recreate the Qdrant collection.")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="Collected property records JSONL output path.")
    parser.add_argument("--checkpoint", default=DEFAULT_CHECKPOINT, help="Checkpoint JSON path.")
    parser.add_argument("--overflow-output", default=DEFAULT_OVERFLOW, help="CSV for buckets that exceed the configured threshold.")
    parser.add_argument("--audit-output", default=DEFAULT_AUDIT, help="JSONL crawl audit events for coverage reporting.")
    parser.add_argument("--failed-output", default=DEFAULT_FAILED, help="CSV of buckets/pages that were skipped or incomplete.")
    parser.add_argument("--resume", action="store_true", help="Continue after the last completed page in the checkpoint file.")
    parser.add_argument("--best-effort", action="store_true", help="Continue through challenges/fetch errors and report incomplete pages.")
    parser.add_argument("--dry-run", action="store_true", help="Write JSONL only; do not write to Qdrant.")
    parser.add_argument("--no-address-dedupe", dest="address_dedupe", action="store_false", help="Allow records with duplicate address/suburb/postcode keys.")
    parser.set_defaults(address_dedupe=True)
    parser.add_argument("--headed", action="store_true", help="Show browser window.")
    parser.add_argument("--no-graphql", action="store_true", help="Disable GraphQL extraction and use HTML parsing only.")
    parser.add_argument("--no-uc", action="store_true", help="Disable SeleniumBase UC mode.")
    parser.add_argument("--proxy", default=None, help="Optional authorised proxy for SeleniumBase.")
    parser.add_argument("--max-pages-per-bucket", type=int, default=50, help="Max pages to crawl for each suburb/postcode.")
    parser.add_argument("--overflow-threshold", type=int, default=1000, help="Mark buckets above this total as overflow.")
    parser.add_argument("--bucket-limit", type=int, default=None, help="Only process the first N buckets, useful for tests.")
    parser.add_argument("--limit", type=int, default=None, help="Stop after this many newly saved records.")
    parser.add_argument(
        "--stop-bucket-after-empty-save-pages",
        type=int,
        default=None,
        help="Move to the next bucket after N consecutive pages extract records but save none, useful for incremental refreshes.",
    )
    parser.add_argument("--delay", type=float, default=3.0, help="Delay between pages.")
    parser.add_argument("--page-settle", type=float, default=2.0, help="Extra wait after page load.")
    parser.add_argument(
        "--content-selector",
        default=None,
        help=(
            "Optional CSS selector to wait for instead of a fixed --page-settle sleep. "
            "Falls back to the fixed sleep if the selector is not found within --page-settle seconds."
        ),
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Page load timeout.")
    parser.add_argument("--selenium-retries", type=int, default=2, help="Restart Selenium after browser/session failures.")
    parser.add_argument("--challenge-wait", type=float, default=0.0, help="Seconds to wait for challenge clearing.")
    parser.add_argument("--debug-html-dir", default=None, help="Optional folder for captured search-page HTML.")
    parser.add_argument("--skip-access-challenges", action="store_true", help="Skip challenged pages instead of raising.")
    parser.add_argument("--continue-on-fetch-errors", action="store_true", help="Report Selenium fetch errors and continue with next bucket.")
    parser.add_argument("--max-access-challenges", type=int, default=None, help="Stop after this many skipped challenges.")
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of parallel worker processes (each runs its own browser). 1 = sequential.",
    )
    parser.add_argument(
        "--checkpoint-every",
        type=int,
        default=10,
        help="Write the checkpoint file every N pages instead of every page. Lower = safer, higher = faster.",
    )
    args = parser.parse_args()
    apply_preset(args, parser)

    try:
        total = collect(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    print("-" * 72)
    print(f"Saved {total} unique property.com.au SOLD records")


if __name__ == "__main__":
    main()
