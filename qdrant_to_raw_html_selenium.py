"""
Fetch listing URLs stored in Qdrant and save raw Selenium page_source HTML.

Example:
    python qdrant_to_raw_html_selenium.py --qdrant-url http://localhost:6333 --collection PropertyAddress --limit 10 --headed
"""

from __future__ import annotations

import argparse
import csv
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from selenium.common.exceptions import TimeoutException, WebDriverException
from seleniumbase import SB
from urllib3.exceptions import HTTPError as Urllib3HTTPError


STATE_CODES = {
    "NSW": "new-south-wales",
    "VIC": "victoria",
    "QLD": "queensland",
    "SA": "south-australia",
    "WA": "western-australia",
    "TAS": "tasmania",
    "NT": "northern-territory",
    "ACT": "australian-capital-territory",
}

MODES = {"buy", "sold", "rent"}


@dataclass(frozen=True)
class ListingTarget:
    url: str
    address: str
    mode: str
    state_slug: str
    listing_id: str


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_url_for_match(url: str) -> str:
    return clean_text(url).rstrip("/")


def listing_id_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    match = re.search(r"-(\d+)$", path)
    if match:
        return match.group(1)
    return re.sub(r"[^a-zA-Z0-9]+", "-", path).strip("-") or "unknown"


def filename_slug(value: str, max_length: int = 150) -> str:
    text = clean_text(value).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    if not text:
        return "no-address"
    return text[:max_length].rstrip("-")


def infer_mode(payload: dict) -> str:
    mode = clean_text(payload.get("mode") or payload.get("listing_type") or payload.get("status")).lower()
    if mode in MODES:
        return mode
    url = clean_text(payload.get("url")).lower()
    if "/sold/" in url:
        return "sold"
    return "unknown"


def infer_state_slug(payload: dict) -> str:
    state_slug = clean_text(payload.get("state_slug")).lower()
    if state_slug:
        return state_slug

    state_code = clean_text(payload.get("state_code")).upper()
    if state_code in STATE_CODES:
        return STATE_CODES[state_code]

    address = clean_text(payload.get("address"))
    match = re.search(r"\b(NSW|VIC|QLD|SA|WA|TAS|NT|ACT)\b\s*\d{4}\b", address, re.IGNORECASE)
    if match:
        return STATE_CODES.get(match.group(1).upper(), "unknown")

    return "unknown"


def target_from_payload(payload: dict) -> ListingTarget | None:
    url = clean_text(payload.get("url"))
    if not url:
        return None

    return ListingTarget(
        url=url,
        address=clean_text(payload.get("address")),
        mode=infer_mode(payload),
        state_slug=infer_state_slug(payload),
        listing_id=listing_id_from_url(url),
    )


def iter_qdrant_targets(args):
    try:
        from qdrant_client import QdrantClient
    except ImportError as exc:
        raise RuntimeError("Missing qdrant-client. Install with: python -m pip install qdrant-client") from exc

    client = QdrantClient(url=args.qdrant_url, api_key=args.qdrant_api_key)
    offset = None
    emitted = 0
    seen_urls = set()
    modes = set(args.modes) if args.modes else None
    states = set(args.states) if args.states else None
    urls = {normalize_url_for_match(url) for url in args.urls} if args.urls else None

    while True:
        points, offset = client.scroll(
            collection_name=args.collection,
            limit=args.batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )

        for point in points:
            target = target_from_payload(point.payload or {})
            if not target:
                continue
            if target.url in seen_urls:
                continue
            if urls and normalize_url_for_match(target.url) not in urls:
                continue
            if modes and target.mode not in modes:
                continue
            if states and target.state_slug not in states:
                continue
            if args.skip_unknown and (target.mode == "unknown" or target.state_slug == "unknown"):
                continue

            seen_urls.add(target.url)
            yield target
            emitted += 1
            if args.limit and emitted >= args.limit:
                return

        if offset is None:
            break


def output_path_for_target(output_dir: Path, target: ListingTarget) -> Path:
    address_slug = filename_slug(target.address)
    return output_dir / target.mode / target.state_slug / f"{address_slug}-{target.listing_id}.html"


def looks_like_access_challenge(html: str) -> bool:
    lower_html = html.lower()
    hard_challenge_markers = [
        "access denied",
        "pardon our interruption",
        "please verify you are a human",
        "unusual traffic",
    ]
    if any(marker in lower_html for marker in hard_challenge_markers):
        return True

    property_page_markers = [
        "property data for",
        "__typename\\\":\\\"propertypage",
        "__typename\":\"propertypage",
        "property-detail-page",
        "property.com.au",
    ]
    if any(marker in lower_html for marker in property_page_markers):
        return False

    return any(marker in lower_html for marker in ["window.kpsdk", "kp_uid"])


class SeleniumRawFetcher:
    def __init__(
        self,
        headed: bool,
        timeout: float,
        page_settle: float,
        challenge_wait: float,
        retries: int,
        proxy: str | None,
        uc: bool,
    ) -> None:
        self.headed = headed
        self.timeout = timeout
        self.page_settle = page_settle
        self.challenge_wait = challenge_wait
        self.retries = retries
        self.proxy = proxy
        self.uc = uc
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

    def fetch(self, url: str) -> str:
        last_error = None
        for attempt in range(1, self.retries + 2):
            try:
                self._sb.driver.set_page_load_timeout(self.timeout)
                self._sb.open(url)
                self._sb.wait_for_ready_state_complete(timeout=self.timeout)
                if self.page_settle > 0:
                    time.sleep(self.page_settle)

                html = self._sb.driver.page_source
                if looks_like_access_challenge(html) and self.challenge_wait > 0:
                    print(f"  -> Access challenge detected; waiting up to {self.challenge_wait}s", flush=True)
                    deadline = time.time() + self.challenge_wait
                    while time.time() < deadline and looks_like_access_challenge(html):
                        time.sleep(2)
                        html = self._sb.driver.page_source
                return html
            except (TimeoutException, WebDriverException, Urllib3HTTPError, TimeoutError) as exc:
                last_error = exc
                if attempt > self.retries:
                    break
                print(f"  -> Selenium fetch failed attempt {attempt}/{self.retries + 1}: {exc.__class__.__name__}")
                self.restart()

        raise RuntimeError(f"Selenium failed after {self.retries + 1} attempts for {url}: {last_error}")


def write_manifest_row(manifest_path: Path, row: dict, include_header: bool) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with manifest_path.open("a", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=[
                "saved_at",
                "mode",
                "state_slug",
                "listing_id",
                "address",
                "url",
                "html_path",
                "status",
            ],
        )
        if include_header:
            writer.writeheader()
        writer.writerow(row)


def export(args) -> int:
    output_dir = Path(args.output_dir)
    manifest_path = output_dir / "manifest.csv"
    manifest_needs_header = not manifest_path.exists() or not args.resume

    if not args.resume and manifest_path.exists():
        manifest_path.unlink()

    saved = 0
    skipped = 0
    failed = 0

    with SeleniumRawFetcher(
        headed=args.headed,
        timeout=args.timeout,
        page_settle=args.page_settle,
        challenge_wait=args.challenge_wait,
        retries=args.selenium_retries,
        proxy=args.proxy,
        uc=not args.no_uc,
    ) as fetcher:
        for target in iter_qdrant_targets(args):
            html_path = output_path_for_target(output_dir, target)
            if args.resume and html_path.exists():
                skipped += 1
                continue

            print(f"[{target.mode}/{target.state_slug}] {target.listing_id} {target.url}", flush=True)
            status = "saved"
            try:
                html_text = fetcher.fetch(target.url)
                html_path.parent.mkdir(parents=True, exist_ok=True)
                html_path.write_text(html_text, encoding="utf-8")
                saved += 1
                if looks_like_access_challenge(html_text):
                    status = "challenge"
            except Exception as exc:
                failed += 1
                status = f"failed: {exc.__class__.__name__}"
                print(f"  -> {status}: {exc}", flush=True)
                if not args.keep_going:
                    raise

            write_manifest_row(
                manifest_path,
                {
                    "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "mode": target.mode,
                    "state_slug": target.state_slug,
                    "listing_id": target.listing_id,
                    "address": target.address,
                    "url": target.url,
                    "html_path": str(html_path),
                    "status": status,
                },
                manifest_needs_header,
            )
            manifest_needs_header = False

            if args.delay > 0:
                time.sleep(args.delay)

            if args.restart_every and (saved + failed) % args.restart_every == 0:
                fetcher.restart()

    print(f"Saved={saved} skipped={skipped} failed={failed} output={output_dir.resolve()}")
    return saved


def main() -> None:
    parser = argparse.ArgumentParser(description="Save raw listing HTML from Qdrant URLs using SeleniumBase.")
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument("--collection", default="PropertyAddress")
    parser.add_argument("--qdrant-api-key", default=None)
    parser.add_argument("--output-dir", default="qdrant_raw_html")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--urls", nargs="+", default=None, help="Only export these exact listing URLs from Qdrant.")
    parser.add_argument("--modes", nargs="+", choices=["buy", "sold", "rent"], default=None)
    parser.add_argument("--states", nargs="+", default=None, help="State slugs, e.g. new-south-wales queensland")
    parser.add_argument("--skip-unknown", action="store_true")
    parser.add_argument("--resume", action="store_true", help="Skip files that already exist.")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--no-uc", action="store_true", help="Disable SeleniumBase UC mode.")
    parser.add_argument("--proxy", default=None, help="Optional authorised proxy for SeleniumBase.")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--page-settle", type=float, default=2.0)
    parser.add_argument("--challenge-wait", type=float, default=0.0)
    parser.add_argument("--selenium-retries", type=int, default=2)
    parser.add_argument("--restart-every", type=int, default=100, help="Restart browser after this many processed URLs.")
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--keep-going", action="store_true", help="Continue after failed URLs.")
    args = parser.parse_args()

    export(args)


if __name__ == "__main__":
    main()
