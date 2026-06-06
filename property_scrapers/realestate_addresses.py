"""
Collect realestate.com.au listing URLs and addresses, then upsert them to Qdrant.

Examples:
    python realestate_property_addresses.py --dry-run --states queensland --modes buy --max-pages 2 --headed
    python realestate_property_addresses.py --qdrant-url http://localhost:6333 --states queensland --modes buy
    python realestate_property_addresses.py --states all --modes buy sold rent --collection PropertyAddress

The script stores payloads shaped like:
    {"url": "...", "address": "..."}
Additional source fields are included for auditing and deduplication.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from seleniumbase import SB


BASE_URL = "https://www.realestate.com.au"
SCRAPE_DO_API_URL = "https://api.scrape.do/"
DEFAULT_COLLECTION = "PropertyAddress"
DEFAULT_OUTPUT = "realestate_property_addresses.jsonl"

STATE_SLUGS = {
    "new-south-wales": "NSW",
    "victoria": "VIC",
    "queensland": "QLD",
    "south-australia": "SA",
    "western-australia": "WA",
    "tasmania": "TAS",
    "northern-territory": "NT",
    "australian-capital-territory": "ACT",
}
DEFAULT_STATE_SLUGS = [
    "new-south-wales",
    "victoria",
    "queensland",
    "south-australia",
    "western-australia",
    "tasmania",
    "northern-territory",
    "australian-capital-territory",
]

MODE_SLUGS = {
    "buy": "buy",
    "sold": "sold",
    "rent": "rent",
}

PROPERTY_URL_RE = re.compile(
    r"^https://www\.realestate\.com\.au/(?:(?:sold/)?property-|project/)[^/?#]+-\d+/?$",
    re.IGNORECASE,
)
LIST_PAGE_RE = re.compile(r"/list-(\d+)(?:[/?#]|$)", re.IGNORECASE)
TOTAL_RESULTS_RE = re.compile(r"of\s+([\d,]+)\s+propert", re.IGNORECASE)
STATE_POSTCODE_RE = re.compile(r"\b(?:NSW|VIC|QLD|SA|WA|TAS|NT|ACT)\b\s*\d{4}\b", re.IGNORECASE)
STREET_TYPE_RE = re.compile(
    r"\b(?:"
    r"street|st|road|rd|avenue|ave|drive|dr|court|ct|close|cl|crescent|cres|"
    r"place|pl|parade|pde|terrace|tce|lane|ln|way|circuit|cct|boulevard|blvd|"
    r"highway|hwy|esplanade|esp|track|trail|walk|mews|square|sq|grove|gr|"
    r"rise|view|loop|quay|promenade|prom|row|circle|circ|link|approach|"
    r"retreat|rtt|gardens|gdn|heights|hghts"
    r")\b",
    re.IGNORECASE,
)
AU_STREET_ADDRESS_RE = re.compile(
    r"\b(?:"
    r"(?:unit|u|apt|apartment|suite|shop|villa|townhouse|lot|level|lvl)\s*[\w/-]+\s+|"
    r"[\w/-]+/"
    r")?"
    r"\d+[a-z]?(?:-\d+[a-z]?)?\s+"
    r"[a-z0-9'&.\- ]+?\s+"
    r"(?:street|st|road|rd|avenue|ave|drive|dr|court|ct|close|cl|crescent|cres|"
    r"place|pl|parade|pde|terrace|tce|lane|ln|way|circuit|cct|boulevard|blvd|"
    r"highway|hwy|esplanade|esp|track|trail|walk|mews|square|sq|grove|gr|"
    r"rise|view|loop|quay|promenade|prom|row|circle|circ|link|approach|"
    r"retreat|rtt|gardens|gdn|heights|hghts)"
    r"\b(?:,\s*[a-z][a-z .'-]+)?(?:,\s*(?:NSW|VIC|QLD|SA|WA|TAS|NT|ACT)\s*\d{4})?",
    re.IGNORECASE,
)
NON_ADDRESS_RE = re.compile(
    r"\b(?:"
    r"indicative price|price guide|contact agent|auction|inspection|inspections|"
    r"bed|bath|car|garage|residence|residences|showcase|featured|from \$|"
    r"offers?|under offer|sold|for sale"
    r")\b|[$]",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PropertyAddress:
    url: str
    address: str
    listing_id: str | None
    listing_type: str
    state_slug: str
    state_code: str
    search_url: str
    page: int
    source: str
    collected_at: str


@dataclass(frozen=True)
class SearchTarget:
    state_slug: str
    search_slug: str
    label: str


class AccessChallengeError(RuntimeError):
    pass


class ScrapeDoClient:
    def __init__(
        self,
        token: str | None,
        timeout: float,
        render: bool = False,
        geo_code: str | None = None,
    ):
        if not token:
            raise RuntimeError(
                "Missing Scrape.do token. Set SCRAPE_DO_TOKEN or pass --scrape-do-token."
            )

        self.token = token
        self.timeout = timeout
        self.render = render
        self.geo_code = geo_code

    def fetch(self, url: str) -> str:
        params: dict[str, str] = {
            "token": self.token,
            "url": url,
        }
        if self.render:
            params["render"] = "true"
        if self.geo_code:
            params["geoCode"] = self.geo_code

        response = requests.get(SCRAPE_DO_API_URL, params=params, timeout=self.timeout)
        response.raise_for_status()
        return response.text


def clean_text(value: str | None) -> str | None:
    if not value:
        return None
    text = re.sub(r"\s+", " ", value).strip()
    return text or None


def clean_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def looks_like_au_street_address(value: str | None) -> bool:
    text = clean_text(value)
    if not text or NON_ADDRESS_RE.search(text):
        return False

    return bool(AU_STREET_ADDRESS_RE.search(text) and STREET_TYPE_RE.search(text))


def normalize_address(value: str | None) -> str | None:
    text = clean_text(value)
    if not text or NON_ADDRESS_RE.search(text):
        return None

    match = AU_STREET_ADDRESS_RE.search(text)
    if not match:
        return None

    address = clean_text(match.group(0))
    if not address:
        return None

    address = re.sub(r"\s+,", ",", address)
    return address


def address_from_url(url: str) -> str | None:
    path = urlparse(url).path.strip("/")
    slug = re.sub(r"^(?:sold/)?property-[^-]+-", "", path, flags=re.IGNORECASE)
    slug = re.sub(r"-\d+$", "", slug)
    text = slug.replace("+", " ").replace("-", " ")
    text = re.sub(r"\b(nsw|vic|qld|sa|wa|tas|nt|act)\s+(\d{4})\b", r", \1 \2", text, flags=re.IGNORECASE)
    return normalize_address(text)


def build_address(street: str | None, locality: str | None, region: str | None, postcode: str | None) -> str | None:
    street_text = clean_text(street)
    if not street_text or NON_ADDRESS_RE.search(street_text) or not STREET_TYPE_RE.search(street_text):
        return None

    state_postcode = " ".join(part for part in [clean_text(region), clean_text(postcode)] if part)
    parts = [
        street_text,
        clean_text(locality),
        state_postcode,
    ]
    address = ", ".join(part for part in parts if part)
    if not STATE_POSTCODE_RE.search(address):
        return normalize_address(address)
    return address


def build_search_url(mode: str, state_slug: str, page: int) -> str:
    return f"{BASE_URL}/{MODE_SLUGS[mode]}/in-{state_slug}/list-{page}"


def build_target_search_url(mode: str, target: SearchTarget, page: int) -> str:
    return build_search_url(mode, target.search_slug, page)


def listing_id_from_url(url: str) -> str | None:
    match = re.search(r"-(\d+)$", url.rstrip("/"))
    return match.group(1) if match else None


def point_id_for_url(url: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, clean_url(url)))


def wait_for_search_results(sb, timeout: float) -> None:
    selectors = [
        "[data-testid='listing-card']",
        "[data-testid='residential-card']",
        "article",
        "a[href*='/property-']",
        "a[href*='/sold/property-']",
    ]
    for selector in selectors:
        try:
            sb.wait_for_element_present(selector, timeout=timeout)
            return
        except Exception:
            continue


def wait_for_access_challenge_to_clear(sb, timeout: float, poll_interval: float = 2.0) -> str:
    deadline = time.time() + timeout
    html = sb.driver.page_source

    while timeout > 0 and looks_like_access_challenge(html) and time.time() < deadline:
        time.sleep(poll_interval)
        html = sb.driver.page_source

    return html


def extract_total_pages(html: str, default_page_size: int = 25) -> int:
    soup = BeautifulSoup(html, "html.parser")
    page_numbers = []

    for link in soup.find_all("a", href=True):
        match = LIST_PAGE_RE.search(link["href"])
        if match:
            page_numbers.append(int(match.group(1)))

    if page_numbers:
        return max(page_numbers)

    text = clean_text(soup.get_text(" "))
    match = TOTAL_RESULTS_RE.search(text or "")
    if match:
        total = int(match.group(1).replace(",", ""))
        return max(1, math.ceil(total / default_page_size))

    return 1


def extract_total_results(html: str) -> int | None:
    soup = BeautifulSoup(html, "html.parser")
    text = clean_text(soup.get_text(" "))
    match = TOTAL_RESULTS_RE.search(text or "")
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def looks_like_access_challenge(html: str) -> bool:
    lower_html = html.lower()
    challenge_markers = [
        "window.kpsdk",
        "kp_uid",
        "access denied",
        "pardon our interruption",
    ]
    return any(marker in lower_html for marker in challenge_markers) and not PROPERTY_URL_RE.search(html)


def candidate_cards(soup: BeautifulSoup) -> Iterable:
    seen = set()
    for link in soup.find_all("a", href=True):
        href = clean_url(urljoin(BASE_URL, link["href"]))
        if not PROPERTY_URL_RE.match(href) or href in seen:
            continue
        seen.add(href)

        card = link
        for parent in link.parents:
            if not getattr(parent, "name", None):
                continue
            if parent.name == "article":
                card = parent
                break
            testid = " ".join(parent.get("data-testid", "").lower().split())
            class_name = " ".join(parent.get("class", [])).lower()
            if "listing-card" in testid or "residential-card" in testid or "card" in class_name:
                card = parent
                break

        yield href, link, card


def elements_with_address_testid(card) -> list:
    elements = []
    for element in card.find_all(attrs={"data-testid": True}):
        testid = " ".join(element.get("data-testid", "").lower().split())
        if "address" in testid:
            elements.append(element)
    return elements


def address_candidates_from_card(link, card) -> Iterable[str | None]:
    # Highest confidence: explicit address nodes from realestate.com.au cards.
    for selector in [
        "[data-testid='residential-card-address']",
        "[data-testid='listing-card-address']",
        "[data-testid='property-card-address']",
    ]:
        found = card.select_one(selector)
        if found:
            yield found.get_text(" ")
            yield found.get("aria-label")
            yield found.get("title")

    for found in elements_with_address_testid(card):
        yield found.get_text(" ")
        yield found.get("aria-label")
        yield found.get("title")

    # Medium confidence: title nodes can be addresses, but only accept street-shaped text.
    for selector in [
        "[data-testid='listing-card-title']",
        "[data-testid='property-card-title']",
        "h1",
        "h2",
        "h3",
    ]:
        found = card.select_one(selector)
        if found:
            yield found.get_text(" ")
            yield found.get("aria-label")
            yield found.get("title")

    # Lowest confidence: link attributes. Never use arbitrary link text unless it matches address pattern.
    yield link.get("aria-label")
    yield link.get("title")


def address_from_card(link, card, url: str | None = None) -> str | None:
    for value in address_candidates_from_card(link, card):
        address = normalize_address(value)
        if address:
            return address

    if url:
        return address_from_url(url)

    return None


def iter_json_values(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from iter_json_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_json_values(child)


def load_json_ld_scripts(soup: BeautifulSoup) -> Iterable:
    for script in soup.find_all("script", type="application/ld+json"):
        text = script.string or script.get_text()
        if not clean_text(text):
            continue
        try:
            yield json.loads(text)
        except json.JSONDecodeError:
            continue


def schema_type_matches(value, expected: set[str]) -> bool:
    schema_type = value.get("@type")
    if isinstance(schema_type, str):
        return schema_type in expected
    if isinstance(schema_type, list):
        return any(item in expected for item in schema_type)
    return False


def postal_address_from_schema(value: dict) -> dict | None:
    address = value.get("address")
    if isinstance(address, dict):
        return address

    location = value.get("location")
    if isinstance(location, dict) and isinstance(location.get("address"), dict):
        return location["address"]

    return None


def address_from_postal_schema(address: dict) -> str | None:
    return build_address(
        address.get("streetAddress"),
        address.get("addressLocality"),
        address.get("addressRegion"),
        address.get("postalCode"),
    )


def load_argonaut_exchange_scripts(soup: BeautifulSoup) -> Iterable[dict]:
    for script in soup.find_all("script"):
        text = script.string or script.get_text()
        marker = "window.ArgonautExchange="
        if marker not in text:
            continue

        raw = text.split(marker, 1)[1].strip()
        if raw.endswith(";"):
            raw = raw[:-1]

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if isinstance(data, dict):
            yield data


def iter_argonaut_cache_data(argonaut_exchange: dict) -> Iterable[dict]:
    for app_data in argonaut_exchange.values():
        if not isinstance(app_data, dict):
            continue

        raw_cache = app_data.get("urqlClientCache")
        if not isinstance(raw_cache, str):
            continue

        try:
            cache = json.loads(raw_cache)
        except json.JSONDecodeError:
            continue

        for entry in cache.values():
            if not isinstance(entry, dict) or not isinstance(entry.get("data"), str):
                continue

            try:
                data = json.loads(entry["data"])
            except json.JSONDecodeError:
                continue

            if isinstance(data, dict):
                yield data


def iter_search_result_listings(value) -> Iterable[dict]:
    if isinstance(value, dict):
        typename = value.get("__typename")
        listing = value.get("listing")
        if (
            isinstance(typename, str)
            and typename.endswith("SearchResultsItem")
            and isinstance(listing, dict)
        ):
            yield listing

        for child in value.values():
            yield from iter_search_result_listings(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_search_result_listings(child)


def link_from_listing(listing: dict) -> str | None:
    links = listing.get("_links")
    if not isinstance(links, dict):
        return None

    for key in ["canonical", "trackedCanonical"]:
        link = links.get(key)
        if not isinstance(link, dict):
            continue

        href = clean_text(link.get("href"))
        if href:
            return clean_url(urljoin(BASE_URL, href))

        path = clean_text(link.get("path"))
        if path:
            return clean_url(urljoin(BASE_URL, path))

    return None


def address_from_listing_payload(listing: dict) -> str | None:
    address = listing.get("address")
    if not isinstance(address, dict):
        return None

    display = address.get("display")
    if isinstance(display, dict):
        full_address = clean_text(display.get("fullAddress"))
        if full_address and STATE_POSTCODE_RE.search(full_address) and not NON_ADDRESS_RE.search(full_address):
            return full_address

        full_address = normalize_address(full_address)
        if full_address:
            return full_address

        short_address = display.get("shortAddress")
    else:
        short_address = None

    return build_address(
        short_address or address.get("streetAddress"),
        address.get("suburb") or address.get("addressLocality"),
        address.get("state") or address.get("addressRegion"),
        address.get("postcode") or address.get("postalCode"),
    )


def extract_properties_from_argonaut_exchange(
    soup: BeautifulSoup,
    mode: str,
    state_slug: str,
    search_url: str,
    page: int,
    collected_at: str,
) -> list[PropertyAddress]:
    properties = []

    for argonaut_exchange in load_argonaut_exchange_scripts(soup):
        for data in iter_argonaut_cache_data(argonaut_exchange):
            for listing in iter_search_result_listings(data):
                url = link_from_listing(listing)
                if not url or not PROPERTY_URL_RE.match(url):
                    continue

                address = address_from_listing_payload(listing)
                if not address:
                    continue

                properties.append(
                    PropertyAddress(
                        url=url,
                        address=address,
                        listing_id=listing_id_from_url(url),
                        listing_type=mode,
                        state_slug=state_slug,
                        state_code=STATE_SLUGS[state_slug],
                        search_url=search_url,
                        page=page,
                        source="realestate.com.au",
                        collected_at=collected_at,
                    )
                )

    return properties


def extract_properties_from_json_ld(
    soup: BeautifulSoup,
    mode: str,
    state_slug: str,
    search_url: str,
    page: int,
    collected_at: str,
) -> list[PropertyAddress]:
    properties = []

    for data in load_json_ld_scripts(soup):
        for item in iter_json_values(data):
            if not isinstance(item, dict):
                continue
            if not schema_type_matches(item, {"Residence", "Event", "SaleEvent"}):
                continue

            url = clean_text(item.get("url"))
            if not url or not PROPERTY_URL_RE.match(clean_url(url)):
                continue

            postal_address = postal_address_from_schema(item)
            if not postal_address:
                continue

            address = address_from_postal_schema(postal_address)
            if not address:
                continue

            properties.append(
                PropertyAddress(
                    url=clean_url(url),
                    address=address,
                    listing_id=listing_id_from_url(url),
                    listing_type=mode,
                    state_slug=state_slug,
                    state_code=STATE_SLUGS[state_slug],
                    search_url=search_url,
                    page=page,
                    source="realestate.com.au",
                    collected_at=collected_at,
                )
            )

    return properties


def extract_properties(html: str, mode: str, state_slug: str, search_url: str, page: int) -> list[PropertyAddress]:
    soup = BeautifulSoup(html, "html.parser")
    collected_at = datetime.now(timezone.utc).isoformat()
    properties = extract_properties_from_argonaut_exchange(
        soup,
        mode,
        state_slug,
        search_url,
        page,
        collected_at,
    )
    if properties:
        return dedupe_properties(properties)

    properties = []
    properties.extend(extract_properties_from_json_ld(soup, mode, state_slug, search_url, page, collected_at))

    for href, link, card in candidate_cards(soup):
        address = address_from_card(link, card, href)
        if not address:
            continue

        properties.append(
            PropertyAddress(
                url=href,
                address=address,
                listing_id=listing_id_from_url(href),
                listing_type=mode,
                state_slug=state_slug,
                state_code=STATE_SLUGS[state_slug],
                search_url=search_url,
                page=page,
                source="realestate.com.au",
                collected_at=collected_at,
            )
        )

    return dedupe_properties(properties)


def dedupe_properties(properties: Iterable[PropertyAddress]) -> list[PropertyAddress]:
    seen = set()
    unique = []
    for prop in properties:
        key = clean_url(prop.url)
        if key in seen:
            continue
        seen.add(key)
        unique.append(prop)
    return unique


def state_slug_from_code(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip().lower()
    aliases = {slug: slug for slug in STATE_SLUGS}
    aliases.update({code.lower(): slug for slug, code in STATE_SLUGS.items()})
    aliases["qld"] = "queensland"
    return aliases.get(normalized)


def infer_state_slug_from_location(value: str) -> str | None:
    match = re.search(r"(?:,|\+)(nsw|vic|qld|sa|wa|tas|nt|act)(?:\+|\s|$)", value, re.IGNORECASE)
    if not match:
        return None
    return state_slug_from_code(match.group(1))


def normalize_location_slug(value: str) -> str:
    text = clean_text(value) or ""
    text = text.strip().strip("/")
    text = re.sub(r"^https?://(?:www\.)?realestate\.com\.au/[^/]+/in-", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^in-", "", text, flags=re.IGNORECASE)
    text = re.sub(r"/list-\d+.*$", "", text, flags=re.IGNORECASE)
    if "+" in text or "," in text:
        return text.lower().replace(" ", "+")
    return quote(text.lower().replace(" ", "+"), safe="+,")


def search_target_from_location(value: str, state_hint: str | None = None) -> SearchTarget:
    search_slug = normalize_location_slug(value)
    state_slug = state_slug_from_code(state_hint) or infer_state_slug_from_location(search_slug)
    if not state_slug:
        raise ValueError(
            f"Cannot infer state for location '{value}'. Use a CSV with columns: location,state_slug"
        )
    label = re.sub(r"[^a-z0-9]+", "-", search_slug.lower()).strip("-")
    return SearchTarget(state_slug=state_slug, search_slug=search_slug, label=label)


def location_target_from_address(address: str) -> SearchTarget | None:
    match = re.search(
        r",\s*([^,]+),\s*(NSW|VIC|QLD|SA|WA|TAS|NT|ACT|Qld)\s*(\d{4})\s*$",
        address,
        re.IGNORECASE,
    )
    if not match:
        return None
    suburb, state_code, postcode = match.groups()
    return search_target_from_location(f"{suburb}, {state_code.upper()} {postcode}", state_code)


def load_location_targets(path: str | None) -> list[SearchTarget]:
    if not path:
        return []

    rows = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as file:
        sample = file.read(2048)
        file.seek(0)
        has_header = csv.Sniffer().has_header(sample) if sample.strip() else False
        reader = csv.DictReader(file) if has_header else csv.reader(file)
        for row in reader:
            if isinstance(row, dict):
                location = row.get("location") or row.get("slug") or row.get("search_slug")
                state_hint = row.get("state_slug") or row.get("state") or row.get("state_code")
            else:
                if not row or not row[0].strip() or row[0].lstrip().startswith("#"):
                    continue
                location = row[0]
                state_hint = row[1] if len(row) > 1 else None
            if location:
                rows.append(search_target_from_location(location, state_hint))

    return list({target.search_slug: target for target in rows}.values())


def location_targets_from_output(path: str | None) -> list[SearchTarget]:
    if not path or not Path(path).exists():
        return []

    targets = {}
    with Path(path).open("r", encoding="utf-8") as file:
        for line in file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            target = location_target_from_address(record.get("address") or "")
            if target:
                targets[target.search_slug] = target
    return list(targets.values())


def build_search_targets(
    states: list[str],
    locations_file: str | None = None,
    locations_from_output: str | None = None,
) -> list[SearchTarget]:
    targets = load_location_targets(locations_file)
    targets.extend(location_targets_from_output(locations_from_output))
    if targets:
        return list({target.search_slug: target for target in targets}.values())
    return [SearchTarget(state_slug=state_slug, search_slug=state_slug, label=state_slug) for state_slug in states]


def debug_bucket_for_target(target: SearchTarget) -> str | None:
    if target.search_slug == target.state_slug:
        return None
    return target.label


def append_jsonl(path: Path, properties: Iterable[PropertyAddress]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        for prop in properties:
            file.write(json.dumps(asdict(prop), ensure_ascii=False) + "\n")


def save_debug_html(
    debug_dir: str | None,
    mode: str,
    state_slug: str,
    page: int,
    html: str,
    bucket: str | None = None,
) -> Path | None:
    if not debug_dir:
        return None

    path = Path(debug_dir) / mode / state_slug
    if bucket:
        path = path / bucket
    path = path / f"list-{page}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def access_challenge_error(page_url: str, debug_path: Path | None = None) -> AccessChallengeError:
    debug_hint = f" Debug HTML: {debug_path}" if debug_path else " Re-run with --debug-html-dir realestate_debug_html to save the response."
    return AccessChallengeError(
        "realestate.com.au returned an access challenge instead of listings "
        f"for {page_url}.{debug_hint} "
        "This script does not bypass site protections; use an authorised data source/session "
        "or try again later with lower crawl pressure. You can also add --challenge-wait 60 "
        "to wait in the headed browser, or --skip-access-challenges to continue past blocked pages."
    )


class QdrantSink:
    def __init__(
        self,
        url: str,
        collection: str,
        api_key: str | None = None,
        batch_size: int = 100,
        recreate: bool = False,
    ):
        try:
            from qdrant_client import QdrantClient
            from qdrant_client.http import models
        except ImportError as exc:
            raise RuntimeError(
                "qdrant-client is required for Qdrant writes. Install it with: "
                "python -m pip install qdrant-client"
            ) from exc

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
                f"Cannot connect to Qdrant at {self.url}. "
                "Start Qdrant first, check --qdrant-url, or run with --dry-run "
                "to write JSONL without Qdrant. Docker example: "
                "docker run -p 6333:6333 -p 6334:6334 qdrant/qdrant"
            ) from exc

    def upsert(self, properties: Iterable[PropertyAddress]) -> int:
        batch = []
        count = 0

        for prop in properties:
            payload = {
                "url": prop.url,
                "address": prop.address,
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


def parse_states(values: list[str]) -> list[str]:
    if values == ["all"]:
        return list(DEFAULT_STATE_SLUGS)
    if values == ["all-with-act"]:
        return list(STATE_SLUGS)

    states = []
    aliases = {code.lower(): slug for slug, code in STATE_SLUGS.items()}
    aliases.update({slug: slug for slug in STATE_SLUGS})

    for value in values:
        key = value.strip().lower()
        if key not in aliases:
            choices = ", ".join(["all", *STATE_SLUGS])
            raise ValueError(f"Unknown state '{value}'. Choose from: {choices}")
        states.append(aliases[key])

    return list(dict.fromkeys(states))


def parse_modes(values: list[str]) -> list[str]:
    if values == ["all"]:
        return list(MODE_SLUGS)

    modes = []
    for value in values:
        key = value.strip().lower()
        if key not in MODE_SLUGS:
            raise ValueError(f"Unknown mode '{value}'. Choose from: all, buy, sold, rent")
        modes.append(key)

    return list(dict.fromkeys(modes))


def save_properties(
    properties: list[PropertyAddress],
    seen_urls: set[str],
    output_path: Path,
    sink: QdrantSink | None,
) -> tuple[int, int, int]:
    new_properties = [prop for prop in properties if prop.url not in seen_urls]
    for prop in new_properties:
        seen_urls.add(prop.url)

    append_jsonl(output_path, new_properties)
    qdrant_count = sink.upsert(new_properties) if sink and new_properties else 0
    return len(properties), len(new_properties), qdrant_count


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
            "The current fetcher is not receiving listing pages."
        )
    return True, access_challenge_count


def collect_with_scrape_do(args, states: list[str], modes: list[str], output_path: Path, sink) -> int:
    client = ScrapeDoClient(
        token=args.scrape_do_token or os.getenv("SCRAPE_DO_TOKEN"),
        timeout=args.timeout,
        render=args.scrape_do_render,
        geo_code=args.scrape_do_geo_code,
    )
    total_saved = 0
    access_challenge_count = 0
    seen_urls: set[str] = set()
    targets = build_search_targets(states, args.locations_file, args.locations_from_output)

    for mode in modes:
        for target in targets:
            first_url = build_target_search_url(mode, target, 1)
            debug_bucket = debug_bucket_for_target(target)
            print(f"[{mode}/{target.label}] Fetch pages: {first_url}")

            current_html = client.fetch(first_url)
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

            for page in range(1, total_pages + 1):
                page_url = build_target_search_url(mode, target, page)
                if page > 1:
                    current_html = client.fetch(page_url)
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
                else:
                    debug_path = save_debug_html(
                        args.debug_html_dir,
                        mode,
                        target.state_slug,
                        page,
                        current_html,
                        debug_bucket,
                    )

                access_challenge_count = 0
                properties = extract_properties(
                    html=current_html,
                    mode=mode,
                    state_slug=target.state_slug,
                    search_url=page_url,
                    page=page,
                )
                extracted_count, saved_count, qdrant_count = save_properties(properties, seen_urls, output_path, sink)
                total_saved += saved_count

                print(
                    f"  [{page}/{total_pages}] extracted={extracted_count} saved={saved_count} "
                    f"qdrant={qdrant_count} total={total_saved}"
                )

                if args.limit and total_saved >= args.limit:
                    print(f"Limit reached: {args.limit}")
                    return total_saved

                if args.delay > 0:
                    time.sleep(args.delay)

    return total_saved


def collect(args) -> int:
    states = parse_states(args.states)
    modes = parse_modes(args.modes)
    targets = build_search_targets(states, args.locations_file, args.locations_from_output)
    output_path = Path(args.output)
    sink = (
        None
        if args.dry_run
        else QdrantSink(
            args.qdrant_url,
            args.collection,
            args.qdrant_api_key,
            recreate=args.recreate_collection,
        )
    )

    total_saved = 0
    access_challenge_count = 0
    seen_urls = set()

    print(f"States    : {', '.join(states)}")
    if targets and any(target.search_slug != target.state_slug for target in targets):
        print(f"Targets   : {len(targets)} location buckets")
    print(f"Modes     : {', '.join(modes)}")
    print(f"Output    : {output_path}")
    print(f"Qdrant    : {'disabled (dry-run)' if args.dry_run else args.qdrant_url}")
    print(f"Collection: {args.collection}")
    print(f"Fetcher   : {args.fetcher}")
    print("-" * 72)

    if args.fetcher == "scrape-do":
        return collect_with_scrape_do(args, states, modes, output_path, sink)

    with SB(headless=not args.headed) as sb:
        for mode in modes:
            for target in targets:
                first_url = build_target_search_url(mode, target, 1)
                debug_bucket = debug_bucket_for_target(target)
                print(f"[{mode}/{target.label}] Discover pages: {first_url}")

                sb.open(first_url)
                sb.wait_for_ready_state_complete(timeout=args.timeout)
                wait_for_search_results(sb, timeout=args.wait_timeout)
                time.sleep(args.page_settle)

                current_html = sb.driver.page_source
                if looks_like_access_challenge(current_html) and args.challenge_wait > 0:
                    print(f"  -> Access challenge detected; waiting up to {args.challenge_wait}s")
                    current_html = wait_for_access_challenge_to_clear(sb, args.challenge_wait)

                debug_path = save_debug_html(
                    args.debug_html_dir,
                    mode,
                    target.state_slug,
                    1,
                    current_html,
                    debug_bucket,
                )
                if looks_like_access_challenge(current_html):
                    error = access_challenge_error(first_url, debug_path)
                    if args.skip_access_challenges:
                        access_challenge_count += 1
                        print(f"  -> Skip: {error}")
                        if (
                            args.max_access_challenges is not None
                            and access_challenge_count >= args.max_access_challenges
                        ):
                            raise RuntimeError(
                                f"Stopped after {access_challenge_count} access challenges. "
                                "The current browser session is not receiving listing pages."
                            )
                        continue
                    raise error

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

                for page in range(1, total_pages + 1):
                    page_url = build_target_search_url(mode, target, page)
                    if page > 1:
                        sb.open(page_url)
                        sb.wait_for_ready_state_complete(timeout=args.timeout)
                        wait_for_search_results(sb, timeout=args.wait_timeout)
                        time.sleep(args.page_settle)
                        current_html = sb.driver.page_source
                        if looks_like_access_challenge(current_html) and args.challenge_wait > 0:
                            print(f"  -> Access challenge detected; waiting up to {args.challenge_wait}s")
                            current_html = wait_for_access_challenge_to_clear(sb, args.challenge_wait)

                    debug_path = save_debug_html(
                        args.debug_html_dir,
                        mode,
                        target.state_slug,
                        page,
                        current_html,
                        debug_bucket,
                    )
                    if looks_like_access_challenge(current_html):
                        error = access_challenge_error(page_url, debug_path)
                        if args.skip_access_challenges:
                            access_challenge_count += 1
                            print(f"  -> Skip remaining pages for {mode}/{target.label}: {error}")
                            if (
                                args.max_access_challenges is not None
                                and access_challenge_count >= args.max_access_challenges
                            ):
                                raise RuntimeError(
                                    f"Stopped after {access_challenge_count} access challenges. "
                                    "The current browser session is not receiving listing pages."
                                )
                            break
                        raise error

                    access_challenge_count = 0
                    properties = extract_properties(
                        html=current_html,
                        mode=mode,
                        state_slug=target.state_slug,
                        search_url=page_url,
                        page=page,
                    )
                    extracted_count, saved_count, qdrant_count = save_properties(properties, seen_urls, output_path, sink)
                    total_saved += saved_count

                    print(
                        f"  [{page}/{total_pages}] extracted={extracted_count} saved={saved_count} "
                        f"qdrant={qdrant_count} total={total_saved}"
                    )

                    if args.limit and total_saved >= args.limit:
                        print(f"Limit reached: {args.limit}")
                        return total_saved

                    if args.delay > 0:
                        time.sleep(args.delay)

    return total_saved


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect realestate.com.au sale, sold, and rental property URL/address payloads."
    )
    parser.add_argument(
        "--full",
        "--run-all",
        dest="full_run",
        action="store_true",
        help=(
            "Shortcut for the normal full Qdrant crawl with Scrape.do: "
            "--fetcher scrape-do --delay 3 --debug-html-dir realestate_debug_html "
            "--skip-access-challenges --max-access-challenges 3"
        ),
    )
    parser.add_argument(
        "--states",
        nargs="+",
        default=["all"],
        help="State slugs/codes. all = 7 Australian states/territories from guide; all-with-act includes ACT",
    )
    parser.add_argument(
        "--locations-file",
        default=None,
        help=(
            "Optional CSV/newline file of suburb/postcode buckets. "
            "Use column 'location' with values like 'Taree, NSW 2430' or 'taree,+nsw+2430'. "
            "Add 'state_slug' if the state cannot be inferred."
        ),
    )
    parser.add_argument(
        "--locations-from-output",
        default=None,
        help="Derive suburb/postcode buckets from an existing JSONL output file's addresses.",
    )
    parser.add_argument("--modes", nargs="+", default=["buy", "sold", "rent"], help="buy, sold, rent, or all")
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="Qdrant collection name")
    parser.add_argument("--qdrant-url", default="http://localhost:6333", help="Qdrant URL")
    parser.add_argument("--qdrant-api-key", default=None, help="Qdrant API key, if required")
    parser.add_argument(
        "--recreate-collection",
        action="store_true",
        help="Delete and recreate the Qdrant collection before inserting new points",
    )
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="Audit JSONL output path")
    parser.add_argument(
        "--fetcher",
        choices=["scrape-do", "selenium"],
        default="scrape-do",
        help="Fetcher adapter to use",
    )
    parser.add_argument(
        "--scrape-do-token",
        default=None,
        help="Scrape.do token. Prefer SCRAPE_DO_TOKEN instead of putting secrets in shell history.",
    )
    parser.add_argument(
        "--scrape-do-render",
        action="store_true",
        help="Pass render=true to Scrape.do",
    )
    parser.add_argument(
        "--scrape-do-geo-code",
        default="AU",
        help="Scrape.do geoCode parameter; use empty string to omit",
    )
    parser.add_argument("--dry-run", action="store_true", help="Write JSONL only; do not write to Qdrant")
    parser.add_argument("--headed", action="store_true", help="Show Chrome window")
    parser.add_argument("--max-pages", type=int, default=None, help="Maximum pages per state/mode")
    parser.add_argument("--limit", type=int, default=None, help="Stop after this many unique properties")
    parser.add_argument("--delay", type=float, default=2.0, help="Delay between search pages")
    parser.add_argument("--page-settle", type=float, default=1.0, help="Extra wait after page load")
    parser.add_argument("--timeout", type=float, default=30.0, help="Page load timeout")
    parser.add_argument("--wait-timeout", type=float, default=12.0, help="Listing wait timeout")
    parser.add_argument(
        "--challenge-wait",
        type=float,
        default=0.0,
        help="Seconds to wait for a headed browser session to clear an access challenge",
    )
    parser.add_argument("--debug-html-dir", default=None, help="Optional folder for captured search-page HTML")
    parser.add_argument(
        "--skip-access-challenges",
        action="store_true",
        help="Skip a state/mode page when realestate.com.au returns an access challenge",
    )
    parser.add_argument(
        "--max-access-challenges",
        type=int,
        default=None,
        help="Stop after this many skipped access challenges; default is unlimited",
    )
    args = parser.parse_args()

    if args.full_run:
        args.fetcher = "scrape-do"
        args.delay = 3.0
        args.debug_html_dir = args.debug_html_dir or "realestate_debug_html"
        args.skip_access_challenges = True
        if args.max_access_challenges is None:
            args.max_access_challenges = 3
    if args.scrape_do_geo_code == "":
        args.scrape_do_geo_code = None

    try:
        total = collect(args)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    print("-" * 72)
    print(f"Saved {total} unique property address records")


if __name__ == "__main__":
    main()
