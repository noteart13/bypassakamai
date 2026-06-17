"""
Collect realestate.com.au property URLs and addresses with SeleniumBase.

Examples:
    python real_estate_property_addresses_selenium.py --states queensland --modes buy --max-pages 2 --headed --dry-run
    python real_estate_property_addresses_selenium.py --states all --modes buy sold rent --collection PropertyAddress

The Qdrant payload includes crawl state metadata:
    {"url": "...", "address": "...", "mode": "buy", "state_slug": "victoria"}
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from selenium.common.exceptions import WebDriverException
from seleniumbase import SB
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from property_scrapers.realestate_addresses import (
    DEFAULT_COLLECTION,
    DEFAULT_OUTPUT,
    PROPERTY_URL_RE,
    PropertyAddress,
    QdrantSink,
    STATE_SLUGS,
    access_challenge_error,
    address_from_postal_schema,
    build_search_targets,
    build_target_search_url,
    clean_url,
    debug_bucket_for_target,
    dedupe_properties,
    extract_properties,
    extract_total_pages,
    extract_total_results,
    listing_id_from_url,
    load_json_ld_scripts,
    looks_like_access_challenge,
    parse_modes,
    parse_states,
    point_id_for_url,
    save_debug_html,
    save_properties,
    wait_for_access_challenge_to_clear,
    wait_for_search_results,
)
from bs4 import BeautifulSoup


DEFAULT_CHECKPOINT = "realestate_bucket_checkpoint.json"
STATE_CODE_TO_SLUG = {code: slug for slug, code in STATE_SLUGS.items()}


class SeleniumBaseFetcher:
    def __init__(
        self,
        headed: bool,
        timeout: float,
        wait_timeout: float,
        page_settle: float,
        challenge_wait: float,
        selenium_retries: int,
        proxy: str | None = None,
        uc: bool = True,
    ) -> None:
        self.headed = headed
        self.timeout = timeout
        self.wait_timeout = wait_timeout
        self.page_settle = page_settle
        self.challenge_wait = challenge_wait
        self.selenium_retries = selenium_retries
        self.proxy = proxy
        self.uc = uc
        self._context = None
        self._sb = None

    def __enter__(self) -> SeleniumBaseFetcher:
        self._start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop()
        return None

    def _start(self) -> None:
        self._context = SB(uc=self.uc, headless=not self.headed, proxy=self.proxy)
        self._sb = self._context.__enter__()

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

    def fetch(self, url: str) -> str:
        last_error = None
        for attempt in range(1, self.selenium_retries + 2):
            if not self._sb:
                raise RuntimeError("SeleniumBase fetcher was used before entering its context.")

            try:
                self._sb.open(url)
                self._sb.wait_for_ready_state_complete(timeout=self.timeout)
                wait_for_search_results(self._sb, timeout=self.wait_timeout)
                if self.page_settle > 0:
                    time.sleep(self.page_settle)

                html = self._sb.driver.page_source
                if looks_like_access_challenge(html) and self.challenge_wait > 0:
                    print(f"  -> Access challenge detected; waiting up to {self.challenge_wait}s")
                    html = wait_for_access_challenge_to_clear(self._sb, self.challenge_wait)
                return html
            except (WebDriverException, Urllib3HTTPError, TimeoutError) as exc:
                last_error = exc
                if attempt > self.selenium_retries:
                    break
                print(
                    f"  -> Selenium fetch failed on attempt {attempt}/"
                    f"{self.selenium_retries + 1}: {exc.__class__.__name__}",
                    flush=True,
                )
                self.restart()

        raise RuntimeError(f"Selenium failed after {self.selenium_retries + 1} attempts for {url}: {last_error}")


class MetadataQdrantSink(QdrantSink):
    def upsert(self, properties) -> int:
        batch = []
        count = 0

        for prop in properties:
            payload = {
                "url": prop.url,
                "address": prop.address,
                "mode": prop.listing_type,
                "state_slug": prop.state_slug,
            }
            batch.append(
                self.models.PointStruct(
                    id=point_id_for_url(prop.url),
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


def load_seen_urls(output_path: Path) -> set[str]:
    seen_urls: set[str] = set()
    if not output_path.exists():
        return seen_urls

    with output_path.open("r", encoding="utf-8") as file:
        for line in file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            url = record.get("url")
            if url:
                seen_urls.add(url)

    return seen_urls


def load_checkpoint(path: Path) -> dict | None:
    if not path.exists():
        return None

    with path.open("r", encoding="utf-8") as file:
        checkpoint = json.load(file)
    if not isinstance(checkpoint, dict):
        raise RuntimeError(f"Invalid checkpoint file: {path}")

    return checkpoint


def save_checkpoint(
    path: Path,
    mode: str,
    state_slug: str,
    page: int,
    total_pages: int,
    target_label: str | None = None,
    search_slug: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = {
        "mode": mode,
        "state_slug": state_slug,
        "target_label": target_label or state_slug,
        "search_slug": search_slug or state_slug,
        "page": page,
        "total_pages": total_pages,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(checkpoint, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(path)


def title_from_slug(value: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_\s]+", value) if part)


def infer_direct_address(url: str, state_slug: str | None = None) -> tuple[str, str, str]:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    inferred_state_slug = state_slug or "unknown"
    state_code = STATE_SLUGS.get(inferred_state_slug, "")
    address = ""

    if parsed.netloc.lower().endswith("property.com.au") and len(parts) >= 4:
        url_state_code = parts[0].upper()
        inferred_state_slug = state_slug or STATE_CODE_TO_SLUG.get(url_state_code, "unknown")
        state_code = STATE_SLUGS.get(inferred_state_slug, url_state_code)

        suburb_match = re.match(r"(.+)-(\d{4})$", parts[1])
        suburb = title_from_slug(suburb_match.group(1) if suburb_match else parts[1])
        postcode = suburb_match.group(2) if suburb_match else ""
        street = title_from_slug(parts[2])
        number_match = re.match(r"(.+?)-pid-\d+$", parts[3], re.IGNORECASE)
        number = title_from_slug(number_match.group(1) if number_match else parts[3])

        address = f"{number} {street}, {suburb}"
        if state_code and postcode:
            address = f"{address}, {state_code} {postcode}"
        elif state_code:
            address = f"{address}, {state_code}"

    return address, inferred_state_slug, state_code


def collect_direct_url(args) -> int:
    output_path = Path(args.output)
    direct_url = clean_url(args.direct_url)
    address, state_slug, state_code = infer_direct_address(direct_url, args.direct_state)
    address = args.direct_address or address or direct_url
    property_record = PropertyAddress(
        url=direct_url,
        address=address,
        listing_id=listing_id_from_url(direct_url),
        listing_type=args.direct_mode,
        state_slug=state_slug,
        state_code=state_code,
        search_url=direct_url,
        page=0,
        source=urlparse(direct_url).netloc or "direct",
        collected_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    seen_urls = load_seen_urls(output_path) if args.resume else set()
    sink = (
        None
        if args.dry_run
        else MetadataQdrantSink(
            args.qdrant_url,
            args.collection,
            args.qdrant_api_key,
            recreate=args.recreate_collection,
        )
    )

    extracted_count, saved_count, qdrant_count = save_properties(
        [property_record],
        seen_urls,
        output_path,
        sink,
    )
    print(f"Direct URL : {direct_url}")
    print(f"Address    : {address}")
    print(f"Mode       : {args.direct_mode}")
    print(f"State      : {state_slug}")
    print(f"Output     : {output_path}")
    print(f"Qdrant     : {'disabled (dry-run)' if args.dry_run else args.qdrant_url}")
    print(f"Collection : {args.collection}")
    print("-" * 72)
    print(f"extracted={extracted_count} saved={saved_count} qdrant={qdrant_count}")
    return saved_count


def pair_index(pairs: list[tuple[str, str]], mode: str | None, state_slug: str | None) -> int | None:
    if not mode or not state_slug:
        return None
    try:
        return pairs.index((mode, state_slug))
    except ValueError:
        return None


def listing_urls_from_html(html: str) -> list[str]:
    urls = []
    seen = set()
    decoded_html = html.replace("\\u002F", "/").replace('\\"', '"')
    patterns: list[tuple[str, int | None]] = [
        (r'href="(/sold/property-[^"]+)"[^>]*class="[^"]*details-link', 1),
        (r'"canonical":\{"href":"(https://www\.realestate\.com\.au/sold/property-[^"]+)', 1),
        (r"https://www\.realestate\.com\.au/(?:sold/)?property-[^\"\\< ]+", None),
        (r"/(?:sold/)?property-[^\"\\< ]+", None),
    ]

    for pattern_index, (pattern, group_index) in enumerate(patterns):
        for match in re.finditer(pattern, decoded_html, flags=re.IGNORECASE):
            url = match.group(group_index) if group_index else match.group(0)
            if url.startswith("/"):
                url = f"https://www.realestate.com.au{url}"
            url = clean_url(url)
            if url in seen or not PROPERTY_URL_RE.match(url):
                continue
            seen.add(url)
            urls.append(url)
        if urls and pattern_index <= 1:
            return urls

    return urls


def address_schemas_from_json_ld(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    addresses = []

    for data in load_json_ld_scripts(soup):
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            address = item.get("address")
            if isinstance(address, dict):
                addresses.append(address)

    return addresses


def extract_sold_properties_from_embedded_data(
    html: str,
    mode: str,
    state_slug: str,
    search_url: str,
    page: int,
) -> list[PropertyAddress]:
    if mode != "sold":
        return []

    urls = [url for url in listing_urls_from_html(html) if "/sold/property-" in url]
    address_schemas = address_schemas_from_json_ld(html)
    collected_at = datetime.now(timezone.utc).isoformat()
    properties = []

    for url, address_schema in zip(urls, address_schemas):
        address = address_from_postal_schema(address_schema)
        if not address:
            continue
        properties.append(
            PropertyAddress(
                url=url,
                address=address,
                listing_id=listing_id_from_url(url),
                listing_type=mode,
                state_slug=state_slug,
                state_code=address_schema.get("addressRegion") or "",
                search_url=search_url,
                page=page,
                source="realestate.com.au",
                collected_at=collected_at,
            )
        )

    return dedupe_properties(properties)


def handle_access_challenge(
    args,
    page_url: str,
    debug_path: Path | None,
    access_challenge_count: int,
    message_prefix: str,
) -> tuple[bool, int]:
    error = access_challenge_error(page_url, debug_path)
    if not args.skip_access_challenges:
        raise error

    access_challenge_count += 1
    print(f"  -> {message_prefix}: {error}")
    if (
        args.max_access_challenges is not None
        and access_challenge_count >= args.max_access_challenges
    ):
        raise RuntimeError(
            f"Stopped after {access_challenge_count} access challenges. "
            "The SeleniumBase session is not receiving listing pages."
        )
    return True, access_challenge_count


def collect(args) -> int:
    if args.resume and args.recreate_collection:
        raise RuntimeError("--resume cannot be used with --recreate-collection.")
    if args.direct_url:
        return collect_direct_url(args)

    states = parse_states(args.states)
    modes = parse_modes(args.modes)
    targets = build_search_targets(states, args.locations_file, args.locations_from_output)
    output_path = Path(args.output)
    checkpoint_path = Path(args.checkpoint)
    checkpoint = load_checkpoint(checkpoint_path) if args.resume else None
    crawl_pairs = [(mode, target.label) for mode in modes for target in targets]
    checkpoint_index = (
        pair_index(
            crawl_pairs,
            checkpoint.get("mode"),
            checkpoint.get("target_label") or checkpoint.get("state_slug"),
        )
        if checkpoint
        else None
    )
    sink = (
        None
        if args.dry_run
        else MetadataQdrantSink(
            args.qdrant_url,
            args.collection,
            args.qdrant_api_key,
            recreate=args.recreate_collection,
        )
    )

    print(f"States    : {', '.join(states)}")
    if any(target.search_slug != target.state_slug for target in targets):
        print(f"Targets   : {len(targets)} location buckets")
    print(f"Modes     : {', '.join(modes)}")
    print(f"Output    : {output_path}")
    print(f"Qdrant    : {'disabled (dry-run)' if args.dry_run else args.qdrant_url}")
    print(f"Collection: {args.collection}")
    print("Fetcher   : selenium")
    print(f"Resume    : {'enabled' if args.resume else 'disabled'}")
    if checkpoint:
        print(
            "Checkpoint: "
            f"{checkpoint.get('mode')}/{checkpoint.get('state_slug')} "
            f"page={checkpoint.get('page', 0)}"
        )
    print("-" * 72)

    total_saved = 0
    seen_urls = load_seen_urls(output_path) if args.resume else set()
    if args.resume and seen_urls:
        print(f"Loaded {len(seen_urls)} existing URLs from {output_path}")
    access_challenge_count = 0

    with SeleniumBaseFetcher(
        headed=args.headed,
        timeout=args.timeout,
        wait_timeout=args.wait_timeout,
        page_settle=args.page_settle,
        challenge_wait=args.challenge_wait,
        selenium_retries=args.selenium_retries,
        proxy=args.proxy,
        uc=not args.no_uc,
    ) as fetcher:
        for mode in modes:
            for target in targets:
                current_index = crawl_pairs.index((mode, target.label))
                if checkpoint_index is not None and current_index < checkpoint_index:
                    print(f"[{mode}/{target.label}] Skip completed target from checkpoint")
                    continue

                start_page = 1
                if checkpoint_index is not None and current_index == checkpoint_index:
                    start_page = int(checkpoint.get("page") or 0) + 1

                first_url = build_target_search_url(mode, target, 1)
                debug_bucket = debug_bucket_for_target(target)
                print(f"[{mode}/{target.label}] Fetch pages: {first_url}")

                current_html = fetcher.fetch(first_url)
                debug_path = save_debug_html(
                    args.debug_html_dir,
                    mode,
                    target.state_slug,
                    1,
                    current_html,
                    debug_bucket,
                )
                if looks_like_access_challenge(current_html):
                    should_continue, access_challenge_count = handle_access_challenge(
                        args,
                        first_url,
                        debug_path,
                        access_challenge_count,
                        "Skip",
                    )
                    if should_continue:
                        continue

                access_challenge_count = 0
                total_pages = extract_total_pages(current_html)
                total_results = extract_total_results(current_html)
                if args.max_pages:
                    total_pages = min(total_pages, args.max_pages)
                print(f"  -> Pages: {total_pages}" + (f" total_results={total_results}" if total_results else ""))
                if total_results and total_results > total_pages * 25:
                    print(
                        "  -> Bucket still exceeds exposed pagination; split it further "
                        "by suburb/postcode, price, property type, or date window."
                    )
                if start_page > 1:
                    print(f"  -> Resume from page {start_page}")
                if start_page > total_pages:
                    print(f"  -> Already completed through page {total_pages}, skipping.")
                    continue

                for page in range(start_page, total_pages + 1):
                    page_url = build_target_search_url(mode, target, page)
                    if page > 1:
                        current_html = fetcher.fetch(page_url)

                    debug_path = save_debug_html(
                        args.debug_html_dir,
                        mode,
                        target.state_slug,
                        page,
                        current_html,
                        debug_bucket,
                    )
                    if looks_like_access_challenge(current_html):
                        should_break, access_challenge_count = handle_access_challenge(
                            args,
                            page_url,
                            debug_path,
                            access_challenge_count,
                            f"Skip remaining pages for {mode}/{target.label}",
                        )
                        if should_break:
                            break

                    access_challenge_count = 0
                    properties = extract_properties(
                        html=current_html,
                        mode=mode,
                        state_slug=target.state_slug,
                        search_url=page_url,
                        page=page,
                    )
                    if mode == "sold" and not properties:
                        properties = extract_sold_properties_from_embedded_data(
                            html=current_html,
                            mode=mode,
                            state_slug=target.state_slug,
                            search_url=page_url,
                            page=page,
                        )
                    extracted_count, saved_count, qdrant_count = save_properties(
                        properties,
                        seen_urls,
                        output_path,
                        sink,
                    )
                    total_saved += saved_count
                    save_checkpoint(
                        checkpoint_path,
                        mode,
                        target.state_slug,
                        page,
                        total_pages,
                        target.label,
                        target.search_slug,
                    )

                    print(
                        f"  [{page}/{total_pages}] extracted={extracted_count} "
                        f"saved={saved_count} qdrant={qdrant_count} total={total_saved}"
                    )

                    if args.limit and total_saved >= args.limit:
                        print(f"Limit reached: {args.limit}")
                        return total_saved

                    if args.delay > 0:
                        time.sleep(args.delay)

    return total_saved


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect realestate.com.au URL/address records via SeleniumBase."
    )
    parser.add_argument(
        "--full",
        "--run-all",
        dest="full_run",
        action="store_true",
        help="Shortcut: all default states, buy/sold/rent, delay 3, debug HTML, skip up to 3 challenges",
    )
    parser.add_argument("--states", nargs="+", default=["all"], help="all = default states; all-with-act includes ACT")
    parser.add_argument(
        "--locations-file",
        default=None,
        help=(
            "Optional CSV/newline file of suburb/postcode buckets, e.g. "
            "'Taree, NSW 2430' or 'taree,+nsw+2430'."
        ),
    )
    parser.add_argument(
        "--locations-from-output",
        default=None,
        help="Derive suburb/postcode buckets from an existing JSONL output file's addresses.",
    )
    parser.add_argument("--modes", nargs="+", default=["buy", "sold", "rent"], help="buy, sold, rent, or all")
    parser.add_argument("--direct-url", default=None, help="Insert one listing URL directly into JSONL/Qdrant.")
    parser.add_argument(
        "--direct-address",
        default=None,
        help="Address for --direct-url. Inferred for property.com.au URLs when omitted.",
    )
    parser.add_argument("--direct-state", default=None, help="State slug for --direct-url, e.g. queensland.")
    parser.add_argument(
        "--direct-mode",
        choices=["unknown", "buy", "sold", "rent"],
        default="unknown",
        help="Listing mode for --direct-url.",
    )
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="Qdrant collection name")
    parser.add_argument("--qdrant-url", default="http://localhost:6333", help="Qdrant URL")
    parser.add_argument("--qdrant-api-key", default=None, help="Qdrant API key, if required")
    parser.add_argument("--recreate-collection", action="store_true", help="Delete and recreate the Qdrant collection")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="Audit JSONL output path")
    parser.add_argument("--dry-run", action="store_true", help="Write JSONL only; do not write to Qdrant")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue after the last completed page in the checkpoint file",
    )
    parser.add_argument(
        "--checkpoint",
        default=DEFAULT_CHECKPOINT,
        help="Checkpoint JSON path for resume state",
    )
    parser.add_argument("--headed", action="store_true", help="Show browser window")
    parser.add_argument("--no-uc", action="store_true", help="Disable SeleniumBase UC mode")
    parser.add_argument("--proxy", default=None, help="Optional authorised proxy for SeleniumBase.")
    parser.add_argument("--max-pages", type=int, default=None, help="Maximum pages per state/mode")
    parser.add_argument("--limit", type=int, default=None, help="Stop after this many unique properties")
    parser.add_argument("--delay", type=float, default=2.0, help="Delay between search pages")
    parser.add_argument("--page-settle", type=float, default=1.0, help="Extra wait after page load")
    parser.add_argument("--timeout", type=float, default=30.0, help="Page load timeout")
    parser.add_argument("--wait-timeout", type=float, default=12.0, help="Listing wait timeout")
    parser.add_argument(
        "--selenium-retries",
        type=int,
        default=2,
        help="Restart Selenium and retry a page after browser/session failures",
    )
    parser.add_argument("--challenge-wait", type=float, default=0.0, help="Seconds to wait for challenge clearing")
    parser.add_argument("--debug-html-dir", default=None, help="Optional folder for captured search-page HTML")
    parser.add_argument("--skip-access-challenges", action="store_true", help="Skip pages with access challenges")
    parser.add_argument("--max-access-challenges", type=int, default=None, help="Stop after this many skipped challenges")
    args = parser.parse_args()

    if args.full_run:
        args.delay = 3.0
        args.debug_html_dir = args.debug_html_dir or "realestate_debug_html"
        args.skip_access_challenges = True
        if args.max_access_challenges is None:
            args.max_access_challenges = 3

    try:
        total = collect(args)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    print("-" * 72)
    print(f"Saved {total} unique property address records")


if __name__ == "__main__":
    main()
