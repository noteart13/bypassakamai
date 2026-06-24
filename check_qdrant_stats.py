"""Check PropertyForSaleQld stats after migration."""
import json
from qdrant_client import QdrantClient

c = QdrantClient("http://localhost:6333")

missing_source = 0
missing_state = 0
bad_state = 0
total = 0
offset = None
sample = None

while True:
    pts, offset = c.scroll("PropertyForSaleQld", limit=5000, offset=offset,
                           with_payload=True, with_vectors=False)
    for p in pts:
        total += 1
        if sample is None:
            sample = dict(p.payload or {})
        pay = p.payload or {}
        if not pay.get("source"):
            missing_source += 1
        if not pay.get("state_slug"):
            missing_state += 1
    if offset is None:
        break

print(f"Total records : {total}")
print(f"Missing source : {missing_source}")
print(f"Missing state  : {missing_state}")
print()
print("Sample payload:")
print(json.dumps(sample, indent=2))
