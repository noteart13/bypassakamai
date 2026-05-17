import json
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup


API_KEY = "d00b6f6fa8c6b37475b5a7721ba4d707"
TARGET_URL = "https://www.domain.com.au/3-24-bennett-street-mortlake-nsw-2137-2020658903"

RAW_HTML_PATH = "domain_listing_raw.html"
JSON_OUTPUT_PATH = "domain_listing.json"


def clean_text(value):
    if not value:
        return None
    return re.sub(r"\s+", " ", value).strip()


def parse_json_scripts(soup):
    data = []

    for script in soup.find_all("script", type="application/ld+json"):
        text = clean_text(script.string or script.get_text())
        if not text:
            continue

        try:
            data.append(json.loads(text))
        except json.JSONDecodeError:
            data.append({"parse_error": "Invalid JSON-LD", "raw": text[:1000]})

    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data:
        text = clean_text(next_data.string or next_data.get_text())
        if text:
            try:
                data.append({"__NEXT_DATA__": json.loads(text)})
            except json.JSONDecodeError:
                data.append({"parse_error": "Invalid __NEXT_DATA__", "raw": text[:1000]})

    return data


def first_value(*values):
    for value in values:
        if value:
            return value
    return None


def find_schema_item(data, item_type):
    items = data if isinstance(data, list) else [data]

    for item in items:
        if isinstance(item, list):
            found = find_schema_item(item, item_type)
            if found:
                return found
        elif isinstance(item, dict):
            schema_type = item.get("@type")
            if schema_type == item_type or (
                isinstance(schema_type, list) and item_type in schema_type
            ):
                return item

    return None


def build_property_summary(parsed):
    structured_data = parsed["structured_data"]
    residence = find_schema_item(structured_data, "Residence") or {}
    address = residence.get("address") if isinstance(residence.get("address"), dict) else {}
    meta = parsed["meta"]

    return {
        "address": first_value(
            parsed["h1"],
            ", ".join(
                part for part in [
                    address.get("streetAddress"),
                    address.get("addressLocality"),
                    address.get("addressRegion"),
                    address.get("postalCode"),
                ] if part
            ),
        ),
        "street_address": address.get("streetAddress"),
        "suburb": address.get("addressLocality"),
        "state": address.get("addressRegion"),
        "postcode": address.get("postalCode"),
        "title": parsed["title"],
        "description": first_value(meta.get("description"), meta.get("og:description")),
        "canonical_url": parsed["canonical_url"],
        "image": first_value(meta.get("og:image"), meta.get("twitter:image0")),
        "listing_id": re.search(r"(\d+)$", TARGET_URL).group(1) if re.search(r"(\d+)$", TARGET_URL) else None,
    }


def parse_listing_html(html, response):
    soup = BeautifulSoup(html, "html.parser")

    title = clean_text(soup.title.get_text()) if soup.title else None
    h1 = clean_text(soup.find("h1").get_text()) if soup.find("h1") else None
    body_text = clean_text(soup.get_text(" "))

    meta = {}
    for tag in soup.find_all("meta"):
        key = tag.get("property") or tag.get("name")
        content = clean_text(tag.get("content"))
        if key and content:
            meta[key] = content

    canonical = soup.find("link", rel="canonical")
    canonical_url = urljoin(TARGET_URL, canonical["href"]) if canonical and canonical.get("href") else None

    is_access_denied = "access denied" in (title or "").lower() or "access denied" in (h1 or "").lower()

    parsed = {
        "source_url": TARGET_URL,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "http_status": response.status_code,
        "final_url": response.url,
        "content_type": response.headers.get("content-type"),
        "access_denied": is_access_denied,
        "title": title,
        "h1": h1,
        "canonical_url": canonical_url,
        "meta": meta,
        "structured_data": parse_json_scripts(soup),
        "text_preview": body_text[:1000] if body_text else None,
    }
    parsed["property_summary"] = build_property_summary(parsed)

    return parsed


def main():
    payload = {
        "api_key": API_KEY,
        "url": TARGET_URL,
    }

    response = requests.get(
        "https://api.scraperapi.com/",
        params=payload,
        timeout=120,
    )
    with open(RAW_HTML_PATH, "w", encoding="utf-8") as file:
        file.write(response.text)

    listing_data = parse_listing_html(response.text, response)

    with open(JSON_OUTPUT_PATH, "w", encoding="utf-8") as file:
        json.dump(listing_data, file, ensure_ascii=False, indent=2)

    print(f"Saved raw HTML: {RAW_HTML_PATH}")
    print(f"Saved parsed JSON: {JSON_OUTPUT_PATH}")
    print(json.dumps({
        "http_status": listing_data["http_status"],
        "access_denied": listing_data["access_denied"],
        "title": listing_data["title"],
        "h1": listing_data["h1"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
