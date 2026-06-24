"""Check Qdrant status after accidental deletion."""
from qdrant_client import QdrantClient

c = QdrantClient(url="http://localhost:6333")
count = c.count("PropertyForSaleQld")
print(f"Qdrant records: {count.count}")

# Check how many distinct suburbs remain
points, _ = c.scroll(
    collection_name="PropertyForSaleQld",
    limit=5,
    with_payload=True,
    with_vectors=False,
)
if points:
    print("Còn records. Sample:")
    for p in points[:3]:
        pl = p.payload or {}
        print(f"  url={pl.get('url','?')} suburb={pl.get('suburb','?')} postcode={pl.get('postcode','?')}")
else:
    print("EMPTY — không còn record nào.")
