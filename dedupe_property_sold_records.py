"""
Deduplicate property.com.au SOLD records in JSONL and/or Qdrant.

Dry-run is the default. Add --apply to rewrite/delete.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse


BASE_URL = "https://www.property.com.au"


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


def identity_aliases(payload: dict, legacy_url_dedupe: bool = False) -> set[str]:
    aliases = set()
    url = clean_url(payload.get("url"))
    if url:
        suburb = clean_text(payload.get("suburb"))
        postcode = clean_text(payload.get("postcode"))
        if suburb and postcode:
            aliases.add(f"url+suburb+postcode:{url}|{suburb}|{postcode}")
        elif legacy_url_dedupe:
            aliases.add(f"url:{url}")
    return aliases


def payload_score(payload: dict) -> tuple:
    score = 0
    for field, weight in [
        ("url", 16),
        ("address", 8),
        ("suburb", 4),
        ("postcode", 2),
        ("status", 1),
    ]:
        if clean_text(payload.get(field)):
            score += weight
    return (score, clean_text(payload.get("collected_at")))


@dataclass
class Item:
    key: object
    payload: dict
    aliases: set[str]
    order: int
    raw_line: str | None = None


class UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, item: int) -> int:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


def duplicate_keys(items: list[Item]) -> set[object]:
    if not items:
        return set()

    uf = UnionFind(len(items))
    alias_owner: dict[str, int] = {}
    for index, item in enumerate(items):
        for alias in item.aliases:
            owner = alias_owner.get(alias)
            if owner is None:
                alias_owner[alias] = index
            else:
                uf.union(owner, index)

    groups: dict[int, list[int]] = {}
    for index, item in enumerate(items):
        if not item.aliases:
            continue
        groups.setdefault(uf.find(index), []).append(index)

    duplicates = set()
    for group in groups.values():
        if len(group) <= 1:
            continue
        keep = max(group, key=lambda i: (payload_score(items[i].payload), -items[i].order))
        for index in group:
            if index != keep:
                duplicates.add(items[index].key)
    return duplicates


def dedupe_jsonl(path: Path, apply: bool, legacy_url_dedupe: bool = False) -> tuple[int, int]:
    if not path.exists():
        raise FileNotFoundError(path)

    items = []
    with path.open("r", encoding="utf-8") as file:
        for order, line in enumerate(file):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            items.append(
                Item(
                    key=order,
                    payload=payload,
                    aliases=identity_aliases(payload, legacy_url_dedupe),
                    order=order,
                    raw_line=line,
                )
            )

    duplicates = duplicate_keys(items)
    if apply and duplicates:
        backup = path.with_name(f"{path.name}.bak-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}")
        temp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        shutil.copy2(path, backup)
        with temp.open("w", encoding="utf-8", newline="") as file:
            for item in items:
                if item.key not in duplicates and item.raw_line is not None:
                    file.write(item.raw_line)
        temp.replace(path)
        print(f"JSONL backup: {backup}")

    return len(items), len(duplicates)


def dedupe_qdrant(
    url: str,
    collection: str,
    api_key: str | None,
    batch_size: int,
    apply: bool,
    legacy_url_dedupe: bool = False,
) -> tuple[int, int]:
    try:
        from qdrant_client import QdrantClient
        from qdrant_client.http import models
    except ImportError as exc:
        raise RuntimeError("Missing qdrant-client. Install with: python -m pip install qdrant-client") from exc

    client = QdrantClient(url=url, api_key=api_key)
    items = []
    offset = None
    order = 0
    while True:
        points, offset = client.scroll(
            collection_name=collection,
            limit=batch_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            items.append(
                Item(
                    key=point.id,
                    payload=payload,
                    aliases=identity_aliases(payload, legacy_url_dedupe),
                    order=order,
                )
            )
            order += 1
        if offset is None:
            break

    duplicates = duplicate_keys(items)
    duplicate_ids = list(duplicates)
    if apply and duplicate_ids:
        for start in range(0, len(duplicate_ids), batch_size):
            batch = duplicate_ids[start : start + batch_size]
            client.delete(
                collection_name=collection,
                points_selector=models.PointIdsList(points=batch),
            )

    return len(items), len(duplicate_ids)


def main() -> None:
    parser = argparse.ArgumentParser(description="Deduplicate property.com.au SOLD JSONL/Qdrant records.")
    parser.add_argument("--jsonl", default="property_sold_qld_graphql_postcodes.jsonl")
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument("--collection", default="PropertyAddressIndex")
    parser.add_argument("--qdrant-api-key", default=None)
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--jsonl-only", action="store_true")
    parser.add_argument("--qdrant-only", action="store_true")
    parser.add_argument(
        "--legacy-url-dedupe",
        action="store_true",
        help="Also dedupe by URL alone when suburb/postcode are missing.",
    )
    parser.add_argument("--apply", action="store_true", help="Actually rewrite JSONL/delete Qdrant duplicate points.")
    args = parser.parse_args()

    if args.jsonl_only and args.qdrant_only:
        raise SystemExit("--jsonl-only and --qdrant-only cannot be used together.")

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"Mode: {mode}")

    if not args.qdrant_only:
        total, duplicates = dedupe_jsonl(Path(args.jsonl), args.apply, args.legacy_url_dedupe)
        print(f"JSONL: total={total} duplicates={duplicates}")

    if not args.jsonl_only:
        total, duplicates = dedupe_qdrant(
            args.qdrant_url,
            args.collection,
            args.qdrant_api_key,
            args.batch_size,
            args.apply,
            args.legacy_url_dedupe,
        )
        print(f"Qdrant: total={total} duplicates={duplicates}")

    if not args.apply:
        print("Dry-run only. Re-run with --apply to make changes.")


if __name__ == "__main__":
    main()
