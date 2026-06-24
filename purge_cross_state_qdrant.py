"""
Detect and optionally delete records where suburb/postcode in payload
don't match the suburb/postcode in the URL path.

URL: /vic/geelong-west-3218/...  → path_suburb=geelong-west, path_postcode=3218
Payload: suburb=rose-bay, postcode=4805  → MISMATCH → likely bad data

Usage:
  python purge_cross_state_qdrant.py                     # count only
  python purge_cross_state_qdrant.py --apply              # delete
  python purge_cross_state_qdrant.py TheVicCollection     # custom collection
"""

import re
import sys
from urllib.parse import urlparse

COLLECTION = "PropertyForSaleQld"
APPLY = "--apply" in sys.argv

# Parse collection name from args (skip known flags)
for a in sys.argv[1:]:
    if a.startswith("--"):
        continue
    COLLECTION = a
    break

from qdrant_client import QdrantClient
from qdrant_client.http import models

client = QdrantClient("http://localhost:6333")

# Regex to extract suburb-postcode from URL path: /vic/geelong-west-3218/...
_PATH_PATTERN = re.compile(r"^/[a-z]{2,3}/([^/]+?)-(\d{4})(?:/|$)", re.IGNORECASE)

mismatched: list[tuple] = []
total = 0
offset = None

while True:
    points, offset = client.scroll(
        COLLECTION, limit=1000, offset=offset,
        with_payload=True, with_vectors=False,
    )
    for pt in points:
        total += 1
        url = (pt.payload or {}).get("url", "")
        if not url:
            continue
        m = _PATH_PATTERN.search(urlparse(url).path)
        if not m:
            continue
        path_suburb = m.group(1).lower().replace("-", " ").strip()
        path_postcode = m.group(2)
        pay_suburb = (pt.payload.get("suburb") or "").lower().replace("-", " ").strip()
        pay_postcode = (pt.payload.get("postcode") or "").strip()
        if pay_suburb != path_suburb or pay_postcode != path_postcode:
            mismatched.append(
                (pt.id, pay_suburb, pay_postcode, path_suburb, path_postcode, url[:100])
            )
    if offset is None:
        break

by_key: dict[str, int] = {}
for pid, ps, pp, us, up, url in mismatched:
    key = f"'{ps}'/'{pp}' vs '{us}'/'{up}' (URL)"
    by_key[key] = by_key.get(key, 0) + 1

print(f"Total records      : {total}")
print(f"Mismatched suburb  : {len(mismatched)}")
print(f"Would delete       : {len(mismatched)} records\n")

for pattern, count in sorted(by_key.items(), key=lambda x: -x[1])[:20]:
    print(f"  {pattern}: {count} records")

if mismatched and APPLY:
    ids = [pid for pid, _, _, _, _, _ in mismatched]
    BATCH = 100
    for start in range(0, len(ids), BATCH):
        batch = ids[start : start + BATCH]
        client.delete(
            COLLECTION,
            points_selector=models.PointIdsList(points=batch),
        )
    print(f"\nDeleted {len(ids)} records from {COLLECTION}")
elif mismatched:
    print(f"\nAdd --apply to delete these {len(mismatched)} records")
