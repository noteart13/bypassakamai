from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse, urlunparse


BASE_URL = "https://www.property.com.au"
STATE_CODE_TO_SLUG = {
    "qld": "queensland",
    "nsw": "new-south-wales",
    "vic": "victoria",
    "sa": "south-australia",
    "wa": "western-australia",
    "tas": "tasmania",
    "nt": "northern-territory",
    "act": "australian-capital-territory",
}
PID_RE = re.compile(r"-pid-(\d+)", re.IGNORECASE)
URL_LOCATION_RE = re.compile(r"^/[a-z]{2,3}/(?P<suburb>.+)-(?P<postcode>\d{4})(?:/|$)", re.IGNORECASE)


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip().lower()


def clean_url(url: object) -> str:
    text = clean_text(url)
    if not text:
        return ""
    parsed = urlparse(urljoin(BASE_URL, text))
    path = re.sub(r"/+", "/", parsed.path)
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", "")).rstrip("/")


def url_state(url: str) -> str:
    path = urlparse(url).path.strip("/")
    code = path.split("/")[0].lower() if path else ""
    return STATE_CODE_TO_SLUG.get(code, "")


def url_location(url: str) -> tuple[str, str]:
    match = URL_LOCATION_RE.search(urlparse(url).path)
    if not match:
        return "", ""
    return match.group("suburb").lower().strip("-"), match.group("postcode")


def listing_pid(url: str) -> str:
    match = PID_RE.search(url)
    return match.group(1) if match else ""


def alias_key(payload: dict) -> str:
    url = clean_url(payload.get("url"))
    suburb = clean_text(payload.get("suburb"))
    postcode = clean_text(payload.get("postcode"))
    if not url or not suburb or not postcode:
        return ""
    return f"{url}|{suburb}|{postcode}"


def canonical_property_key(payload: dict) -> str:
    url = clean_url(payload.get("url"))
    pid = listing_pid(url)
    if pid:
        return f"pid:{pid}"
    address = clean_text(payload.get("address"))
    postcode = clean_text(payload.get("postcode"))
    if address and postcode:
        return f"address:{address}|{postcode}"
    return f"url:{url}" if url else ""


@dataclass
class Row:
    point_id: str
    payload: dict
    alias: str
    canonical: str


def sample_group(rows: list[Row], limit: int = 5) -> list[dict]:
    out = []
    for row in rows[:limit]:
        payload = row.payload
        out.append(
            {
                "id": row.point_id,
                "url": payload.get("url", ""),
                "address": payload.get("address", ""),
                "status": payload.get("status", ""),
                "state_slug": payload.get("state_slug", ""),
                "suburb": payload.get("suburb", ""),
                "postcode": payload.get("postcode", ""),
                "search_url": payload.get("search_url", ""),
            }
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument("--collection", default="PropertyForSaleQld")
    parser.add_argument("--expected-state", default="queensland")
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--sample-limit", type=int, default=10)
    args = parser.parse_args()

    from qdrant_client import QdrantClient

    client = QdrantClient(url=args.qdrant_url)
    rows: list[Row] = []
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=args.collection,
            limit=args.batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = dict(point.payload or {})
            rows.append(
                Row(
                    point_id=str(point.id),
                    payload=payload,
                    alias=alias_key(payload),
                    canonical=canonical_property_key(payload),
                )
            )
        if offset is None:
            break

    by_alias: dict[str, list[Row]] = defaultdict(list)
    by_canonical: dict[str, list[Row]] = defaultdict(list)
    by_url: dict[str, list[Row]] = defaultdict(list)
    by_address: dict[str, list[Row]] = defaultdict(list)
    statuses = Counter()
    states = Counter()
    url_states = Counter()
    source_counter = Counter()
    bad_collection_state: list[Row] = []
    payload_url_state_mismatch: list[Row] = []
    url_payload_location_mismatch: list[Row] = []
    missing_alias: list[Row] = []

    for row in rows:
        payload = row.payload
        status = clean_text(payload.get("status")) or "<missing>"
        state = clean_text(payload.get("state_slug")) or "<missing>"
        source = clean_text(payload.get("source")) or "<missing>"
        url = clean_url(payload.get("url"))
        address = clean_text(payload.get("address"))
        postcode = clean_text(payload.get("postcode"))
        suburb = clean_text(payload.get("suburb"))
        u_state = url_state(url)
        u_suburb, u_postcode = url_location(url)

        statuses[status] += 1
        states[state] += 1
        source_counter[source] += 1
        url_states[u_state or "<missing>"] += 1

        if row.alias:
            by_alias[row.alias].append(row)
        else:
            missing_alias.append(row)
        if row.canonical:
            by_canonical[row.canonical].append(row)
        if url:
            by_url[url].append(row)
        if address and postcode:
            by_address[f"{address}|{postcode}"].append(row)

        if u_state and u_state != args.expected_state:
            bad_collection_state.append(row)
        if u_state and state and state != u_state:
            payload_url_state_mismatch.append(row)
        if u_suburb and u_postcode and (u_suburb != suburb or u_postcode != postcode):
            url_payload_location_mismatch.append(row)

    alias_dupe_groups = {key: value for key, value in by_alias.items() if len(value) > 1}
    canonical_dupe_groups = {key: value for key, value in by_canonical.items() if len(value) > 1}
    url_dupe_groups = {key: value for key, value in by_url.items() if len(value) > 1}
    address_dupe_groups = {key: value for key, value in by_address.items() if len(value) > 1}

    def duplicate_excess(groups: dict[str, list[Row]]) -> int:
        return sum(len(value) - 1 for value in groups.values())

    print(json.dumps({
        "collection": args.collection,
        "total_records": len(rows),
        "status_counts": statuses,
        "payload_state_counts": states,
        "url_state_counts": url_states,
        "source_counts": source_counter,
        "missing_alias_records": len(missing_alias),
        "bad_collection_state_records": len(bad_collection_state),
        "payload_url_state_mismatch_records": len(payload_url_state_mismatch),
        "url_payload_location_mismatch_records": len(url_payload_location_mismatch),
        "alias_duplicate_groups": len(alias_dupe_groups),
        "alias_duplicate_excess": duplicate_excess(alias_dupe_groups),
        "canonical_duplicate_groups": len(canonical_dupe_groups),
        "canonical_duplicate_excess": duplicate_excess(canonical_dupe_groups),
        "url_duplicate_groups": len(url_dupe_groups),
        "url_duplicate_excess": duplicate_excess(url_dupe_groups),
        "address_duplicate_groups": len(address_dupe_groups),
        "address_duplicate_excess": duplicate_excess(address_dupe_groups),
    }, indent=2, default=dict))

    sections = [
        ("alias_duplicates", alias_dupe_groups),
        ("canonical_duplicates", canonical_dupe_groups),
        ("url_duplicates", url_dupe_groups),
        ("address_duplicates", address_dupe_groups),
    ]
    for title, groups in sections:
        print(f"\n## {title}")
        for key, group in sorted(groups.items(), key=lambda item: len(item[1]), reverse=True)[: args.sample_limit]:
            print(json.dumps({"key": key, "count": len(group), "sample": sample_group(group)}, indent=2))

    problem_sets = [
        ("missing_alias", missing_alias),
        ("bad_collection_state", bad_collection_state),
        ("payload_url_state_mismatch", payload_url_state_mismatch),
        ("url_payload_location_mismatch", url_payload_location_mismatch),
    ]
    for title, group in problem_sets:
        print(f"\n## {title}")
        print(json.dumps(sample_group(group, args.sample_limit), indent=2))


if __name__ == "__main__":
    main()
