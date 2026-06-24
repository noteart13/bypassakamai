"""Restore Qdrant from JSONL files after accidental deletion."""
from __future__ import annotations

import json
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse, urlunparse


def _clean_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _normalise_url_key(url: str | None) -> str:
    if not url:
        return ""
    return _clean_url(url).lower()


def _point_id(url: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"url:{_normalise_url_key(url)}"))


JSONL_FILES = [
    "property_qld_p1.jsonl",
    "property_qld_p2.jsonl",
    "property_qld_p3.jsonl",
    "property_qld_p4.jsonl",
]

# Load unique records from all JSONL files (dedup by URL)
seen_urls: set[str] = set()
records: list[dict] = []
total_lines = 0

for path_str in JSONL_FILES:
    path = Path(path_str)
    if not path.exists():
        print(f"[SKIP] {path} not found")
        continue
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            total_lines += 1
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            url = rec.get("url") or ""
            norm = _normalise_url_key(url)
            if norm and norm not in seen_urls:
                seen_urls.add(norm)
                records.append(rec)

print(f"Total lines across all JSONL files: {total_lines}")
print(f"Unique records (by URL): {len(records)}")

# Insert into Qdrant
from qdrant_client import QdrantClient
from qdrant_client.http import models

client = QdrantClient(url="http://localhost:6333")
collection = "PropertyForSaleQld"

# Recreate collection
if client.collection_exists(collection):
    client.delete_collection(collection)

client.create_collection(
    collection_name=collection,
    vectors_config=models.VectorParams(size=1, distance=models.Distance.COSINE),
)
print(f"Collection '{collection}' created.")

# Batch upsert
batch_size = 100
inserted = 0
batch: list[models.PointStruct] = []

for rec in records:
    url = rec.get("url") or ""
    pid = _point_id(url)
    payload = {
        "url": url,
        "address": rec.get("address", ""),
        "status": rec.get("status", ""),
        "state_slug": rec.get("state_slug", ""),
        "source": rec.get("source", ""),
        "suburb": rec.get("suburb", ""),
        "postcode": rec.get("postcode", ""),
        "search_url": rec.get("search_url", ""),
    }
    batch.append(models.PointStruct(id=pid, vector=[0.0], payload=payload))
    if len(batch) >= batch_size:
        client.upsert(collection_name=collection, points=batch)
        inserted += len(batch)
        print(f"  Inserted {inserted}/{len(records)}", end="\r")
        batch = []

if batch:
    client.upsert(collection_name=collection, points=batch)
    inserted += len(batch)

print(f"\nDone! Inserted {inserted} records.")

# Verify
count = client.count(collection)
print(f"Qdrant count: {count.count}")

# Also generate seen_urls files from the JSONL so the pipeline can run safely
for path_str in JSONL_FILES:
    path = Path(path_str)
    if not path.exists():
        continue
    seen_path = path.with_name(path.stem + "_seen_urls").with_suffix(".jsonl")
    line_count = 0
    with path.open("r", encoding="utf-8") as src, \
         seen_path.open("w", encoding="utf-8") as dst:
        for line in src:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            entry = {"url": rec.get("url",""), "suburb": rec.get("suburb",""), "postcode": rec.get("postcode",""), "listing_key": rec.get("listing_key","")}
            dst.write(json.dumps(entry, ensure_ascii=False) + "\n")
            line_count += 1
    print(f"Generated seen_urls: {seen_path} ({line_count} lines)")
