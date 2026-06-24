"""
Scan PropertyForSaleQld, list records where state_slug != URL state
or the URL state does not match the collection's expected state.

Run without args to only count/print.
Add --apply to delete them.
"""

import re
import sys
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

COLLECTION = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "PropertyForSaleQld"
APPLY = "--apply" in sys.argv
EXPECTED_COLLECTION_STATE = "queensland" if COLLECTION.lower() == "propertyforsaleqld" else None

from qdrant_client import QdrantClient

client = QdrantClient("http://localhost:6333")
by_state: dict[str, list[tuple]] = {}
bad_state = []
total = 0
offset = None

while True:
    points, offset = client.scroll(
        COLLECTION, limit=1000, offset=offset,
        with_payload=True, with_vectors=False,
    )
    for pt in points:
        total += 1
        payload = pt.payload or {}
        url = payload.get("url", "")
        if not url:
            continue
        path = urlparse(url).path.strip("/")
        state_code = path.split("/")[0].lower() if path else ""
        expected = STATE_CODE_TO_SLUG.get(state_code, "")
        if not expected:
            continue
        actual = (payload.get("state_slug") or "").lower()
        reasons = []
        if actual != expected:
            reasons.append(f"payload:{actual}->url:{expected}")
        if EXPECTED_COLLECTION_STATE and expected != EXPECTED_COLLECTION_STATE:
            reasons.append(f"collection:{EXPECTED_COLLECTION_STATE}->url:{expected}")
        if reasons:
            reason = "; ".join(reasons)
            bad_state.append((pt.id, actual, expected, reason, url[:100]))
            by_state.setdefault(reason, []).append(pt.id)

    if offset is None:
        break

print(f"Total records: {total}")
if EXPECTED_COLLECTION_STATE:
    print(f"Expected collection state: {EXPECTED_COLLECTION_STATE}")
print(f"Bad state records: {len(bad_state)}")
print()

for transition, ids in sorted(by_state.items()):
    print(f"  {transition}: {len(ids)} records")
    for pid, actual, expected, reason, url in bad_state:
        if pid in ids:
            print(f"    {pid}: {url}")

if APPLY and bad_state:
    ids = [pid for pid, _, _, _, _ in bad_state]
    batch_size = 100
    for start in range(0, len(ids), batch_size):
        batch = ids[start : start + batch_size]
        client.delete(
            COLLECTION,
            points_selector=client.models.PointIdsList(points=batch),
        )
    print(f"\nDeleted {len(ids)} records from {COLLECTION}")
elif bad_state:
    print(f"\nAdd --apply to delete these {len(bad_state)} records")
