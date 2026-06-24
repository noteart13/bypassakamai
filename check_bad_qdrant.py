"""Scan Qdrant PropertyForSaleQld for records with wrong state_slug vs URL."""
import re
from urllib.parse import urlparse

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


def slug_from_url(url: str) -> str:
    try:
        return STATE_CODE_TO_SLUG.get(urlparse(url).path.strip("/").split("/")[0].lower(), "")
    except Exception:
        return ""


from qdrant_client import QdrantClient

client = QdrantClient("http://localhost:6333")

bad_state: list[tuple] = []
no_source: list = []
empty_url: list = []
total = 0
offset = None

while True:
    points, offset = client.scroll(
        "PropertyForSaleQld",
        limit=1000,
        offset=offset,
        with_payload=True,
        with_vectors=False,
    )
    for point in points:
        total += 1
        payload = point.payload or {}
        url = payload.get("url", "")
        if not url:
            empty_url.append(point.id)
            continue
        expected = slug_from_url(url)
        if expected and payload.get("state_slug") != expected:
            bad_state.append((point.id, payload.get("state_slug"), expected, url[:100]))
        if not payload.get("source"):
            no_source.append(point.id)

    if offset is None:
        break

print(f"Total records: {total}")
print(f"Wrong state_slug: {len(bad_state)}")
for pid, got, exp, url in bad_state[:15]:
    print(f"  {pid}: state_slug={got!r} expected={exp!r} | {url}")
print(f"Missing source: {len(no_source)}")
print(f"Empty url: {len(empty_url)}")

# Delete if --apply flag passed
import sys

if "--apply" in sys.argv and bad_state:
    ids = [pid for pid, _, _, _ in bad_state]
    for start in range(0, len(ids), 100):
        batch = ids[start : start + 100]
        client.delete(
            "PropertyForSaleQld",
            points_selector=client.models.PointIdsList(points=batch),
        )
    print(f"Deleted {len(ids)} records")
