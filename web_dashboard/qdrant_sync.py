from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .profiles import PROFILE_DEFINITIONS


def _env_int(*names: str, default: int = 0) -> int:
    for name in names:
        value = os.getenv(name)
        if not value:
            continue
        try:
            return int(float(value))
        except ValueError:
            continue
    return default


AU_STATES = [
    ("act", "ACT", "Australian Capital Territory", ["act", "ACT", "australian-capital-territory"]),
    ("nsw", "NSW", "New South Wales", ["nsw", "NSW", "new-south-wales"]),
    ("nt", "NT", "Northern Territory", ["nt", "NT", "northern-territory"]),
    ("qld", "QLD", "Queensland", ["qld", "QLD", "queensland"]),
    ("sa", "SA", "South Australia", ["sa", "SA", "south-australia"]),
    ("tas", "TAS", "Tasmania", ["tas", "TAS", "tasmania"]),
    ("vic", "VIC", "Victoria", ["vic", "VIC", "victoria"]),
    ("wa", "WA", "Western Australia", ["wa", "WA", "western-australia"]),
]

# Dynamic catalog — built at snapshot time from Qdrant collection data
# and scraper profile definitions.  The static dict below is the fallback
# key → metadata mapping only; point counts come from live Qdrant queries.
_COLLECTION_CATALOG: dict[str, dict[str, Any]] = {
    "PropertyForSaleQld": {
        "profile_key": "pca-qld-postcodes-for-sale",
        "source": "property.com.au",
        "state_key": "qld",
        "state_label": "Queensland",
        "category": "For Sale",
        "dataset_group": "PCA analytics",
        "description": "Property.com.au Queensland for-sale search index.",
    },
    "PropertySaleHistoryQld": {
        "profile_key": "pca-qld-sale-history",
        "source": "property.com.au",
        "state_key": "qld",
        "state_label": "Queensland",
        "category": "Sale History",
        "dataset_group": "PCA analytics",
        "description": "Property.com.au Queensland sale-history collection.",
    },
    "PropertyAddressIndex": {
        "profile_key": "pca-qld-postcodes-sold",
        "source": "property.com.au",
        "state_key": "qld",
        "state_label": "Queensland",
        "category": "Sold / Index",
        "dataset_group": "PCA analytics",
        "description": "Property.com.au Queensland index records.",
    },
    "PropertyAddress": {
        "profile_key": "rea-buy-rent-sold-all-states",
        "source": "realestate.com.au",
        "state_key": "all",
        "state_label": "All states",
        "category": "Buy / Rent / Sold",
        "dataset_group": "REA analytics",
        "description": "Realestate.com.au address and listing URL records.",
    },
}

# Derivative lookups
_PROFILE_TO_COLLECTIONS: dict[str, list[str]] = {}
_COLLECTION_NAMES = set(_COLLECTION_CATALOG)
for _cname, _cmeta in _COLLECTION_CATALOG.items():
    _pk = _cmeta.get("profile_key")
    if _pk:
        _PROFILE_TO_COLLECTIONS.setdefault(_pk, []).append(_cname)
for _profile in PROFILE_DEFINITIONS:
    _cname = str(_profile.command_defaults.get("collection") or "")
    if _cname:
        _COLLECTION_NAMES.add(_cname)
        _COLLECTION_CATALOG.setdefault(_cname, {
            "profile_key": _profile.key,
            "source": _profile.site_label,
            "state_key": "unknown",
            "state_label": "Unknown",
            "category": "Unmapped",
            "dataset_group": "Qdrant storage",
            "description": f"Collection `{_cname}` detected at runtime.",
        })

@dataclass
class QdrantMonitor:
    url: str = os.getenv("QDRANT_URL", "http://localhost:6333")
    api_key: str | None = os.getenv("QDRANT_API_KEY") or None
    timeout: float = 2.0
    workspace_root: str | None = None
    _real_targets: dict[str, tuple[int, str]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._real_targets = self._load_real_targets()

    def _load_real_targets(self) -> dict[str, tuple[int, str]]:
        """Read audit files for each collection and compute the sum of
        total_results across unique search buckets.  If the audit file
        is missing, unreadable, or contains no usable totals the
        collection is left with target = 0 ("null" in the dashboard).

        Returns a dict ``{collection_name: (target_count, source_label)}``.
        """
        if not self.workspace_root:
            return {}

        ws = Path(self.workspace_root)
        targets: dict[str, tuple[int, str]] = {}

        # Build a reverse lookup: profile_key -> list of collection names
        profile_to_collections: dict[str, list[str]] = {}
        for col_name, meta in _COLLECTION_CATALOG.items():
            pk = meta.get("profile_key")
            if pk:
                profile_to_collections.setdefault(pk, []).append(col_name)

        for profile in PROFILE_DEFINITIONS:
            if profile.command_defaults.get("seed_mode") == "postcode-csv":
                continue

            audit_rel = profile.output_files.get("audit_output")
            if not audit_rel:
                continue  # this profile has no audit trail
            candidates = [
                ws / profile.key / audit_rel,
                ws / profile.key / Path(audit_rel).name,
                ws / Path(audit_rel).name,
            ]
            if ws.name == "workspace":
                candidates.extend(
                    [
                        ws.parent.parent / profile.key / audit_rel,
                        ws.parent.parent / Path(audit_rel).name,
                    ]
                )
            apath = next((candidate for candidate in candidates if candidate.is_file()), None)
            if not apath:
                continue

            # Read the audit file, group by bucket_index, take the first
            # total_results per bucket.
            buckets: dict[int, int] = {}
            try:
                for line in apath.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    tr = rec.get("total_results")
                    if tr is None:
                        continue
                    bucket = rec.get("bucket_index")
                    if bucket is not None and bucket not in buckets:
                        buckets[bucket] = int(tr)
            except (OSError, json.JSONDecodeError):
                continue

            if not buckets:
                continue

            target = sum(buckets.values())
            source = (
                f"scraped website totals ({len(buckets)} postcode searches)"
            )
            for col_name in profile_to_collections.get(profile.key, []):
                targets[col_name] = (target, source)

        return targets

    def snapshot(self) -> dict[str, Any]:
        captured_at = datetime.now(timezone.utc).isoformat()
        try:
            from qdrant_client import QdrantClient
        except Exception as exc:
            return self._empty_snapshot(captured_at, f"qdrant-client unavailable: {exc}")

        try:
            client = QdrantClient(url=self.url, api_key=self.api_key, timeout=self.timeout)
            collection_names = sorted(collection.name for collection in client.get_collections().collections)
            collections = [self._collection_snapshot(client, name) for name in collection_names]
            expected_names = set(_COLLECTION_CATALOG)
            for profile in PROFILE_DEFINITIONS:
                name = str(profile.command_defaults.get("collection") or "")
                if name:
                    expected_names.add(name)
            for name in sorted(expected_names):
                if name not in collection_names:
                    collections.append(self._missing_collection_snapshot(name))
            state_rows = self._state_rows(client, collections)
            return {
                "available": True,
                "url": self.url,
                "captured_at": captured_at,
                "error": "",
                "collections": collections,
                "collections_by_name": {item["name"]: item for item in collections},
                "total_points": sum(int(item.get("points_count") or 0) for item in collections if item.get("exists")),
                "state_rows": state_rows,
            }
        except Exception as exc:
            return self._empty_snapshot(captured_at, f"Qdrant unavailable at {self.url}: {exc}")

    def _empty_snapshot(self, captured_at: str, error: str) -> dict[str, Any]:
        return {
            "available": False,
            "url": self.url,
            "captured_at": captured_at,
            "error": error,
            "collections": [self._missing_collection_snapshot(name) for name in _COLLECTION_CATALOG],
            "collections_by_name": {},
            "total_points": 0,
            "state_rows": self._fallback_state_rows([]),
        }

    def _collection_snapshot(self, client: Any, name: str) -> dict[str, Any]:
        meta = dict(_COLLECTION_CATALOG.get(name, {}))
        points_count = self._count_collection(client, name)
        if points_count is None:
            points_count = self._collection_info_count(client, name)
        real_target, real_source = self._real_targets.get(name, (0, ""))
        if not real_target:
            real_target = int(meta.get("global_target_count") or 0)
            real_source = str(meta.get("global_target_source") or "")

        # Derive state/category from payload if catalog doesn't have it
        state_key = meta.get("state_key") or "unknown"
        state_label = meta.get("state_label") or "Unknown"
        category = meta.get("category") or "Unmapped"
        if state_key == "unknown" and points_count and points_count > 0:
            try:
                samples, _ = client.scroll(collection_name=name, limit=3, with_payload=True)
                for pt in samples:
                    payload = pt.payload or {}
                    if not payload:
                        continue
                    slug = str(payload.get("state_slug") or payload.get("state_code") or "")
                    if slug:
                        for skey, _code, _label, _aliases in AU_STATES:
                            if skey == slug or slug in _aliases:
                                state_key = skey
                                state_label = _label
                                break
                    status = str(payload.get("status") or payload.get("property_status") or "")
                    if status:
                        category = status.replace("_", " ").title()
                        break
            except Exception:
                pass

        return {
            "name": name,
            "exists": True,
            "points_count": int(points_count or 0),
            "source": meta.get("source") or "Qdrant",
            "state_key": state_key,
            "state_label": state_label,
            "category": category,
            "dataset_group": meta.get("dataset_group") or "Qdrant storage",
            "profile_key": meta.get("profile_key") or self._infer_profile_key(name),
            "description": meta.get("description") or "Qdrant collection detected at runtime.",
            "global_target_count": real_target,
            "global_target_source": real_source or "",
        }

    def _infer_profile_key(self, collection_name: str) -> str:
        for profile in PROFILE_DEFINITIONS:
            if profile.command_defaults.get("collection") == collection_name:
                return profile.key
        return ""

    def _missing_collection_snapshot(self, name: str) -> dict[str, Any]:
        meta = dict(_COLLECTION_CATALOG.get(name, {}))
        real_target, real_source = self._real_targets.get(name, (0, ""))
        if not real_target:
            real_target = int(meta.get("global_target_count") or 0)
            real_source = str(meta.get("global_target_source") or "")
        return {
            "name": name,
            "exists": False,
            "points_count": 0,
            "source": meta.get("source") or "Qdrant",
            "state_key": meta.get("state_key") or "unknown",
            "state_label": meta.get("state_label") or "Unknown",
            "category": meta.get("category") or "Unmapped",
            "dataset_group": meta.get("dataset_group") or "Qdrant storage",
            "profile_key": meta.get("profile_key") or "",
            "description": meta.get("description") or "Configured collection is not present in Qdrant.",
            "global_target_count": real_target,
            "global_target_source": real_source or "",
        }

    def _count_collection(self, client: Any, name: str, count_filter: Any = None) -> int | None:
        try:
            result = client.count(collection_name=name, count_filter=count_filter, exact=True)
            return int(result.count)
        except TypeError:
            try:
                result = client.count(collection_name=name, query_filter=count_filter, exact=True)
                return int(result.count)
            except Exception:
                return None
        except Exception:
            return None

    def _collection_info_count(self, client: Any, name: str) -> int | None:
        try:
            info = client.get_collection(collection_name=name)
        except Exception:
            return None
        for attr in ("points_count", "vectors_count"):
            value = getattr(info, attr, None)
            if value is not None:
                return int(value)
        return None

    def _state_rows(self, client: Any, collections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = self._fallback_state_rows(collections)
        rea_collections = [item for item in collections if item.get("state_key") == "all" and item.get("exists")]
        if not rea_collections:
            return rows
        try:
            from qdrant_client.http import models
        except Exception:
            return rows

        for row in rows:
            state_total = int(row["count"])
            details = list(row["collections"])
            for collection in rea_collections:
                filtered = self._count_state(client, models, collection["name"], row["aliases"])
                if filtered is None:
                    continue
                if filtered:
                    details.append(
                        {
                            "collection": collection["name"],
                            "count": filtered,
                            "source": collection["source"],
                            "category": collection["category"],
                        }
                    )
                state_total += filtered
            row["count"] = state_total
            row["collections"] = details
        return rows

    def _count_state(self, client: Any, models: Any, collection_name: str, aliases: list[str]) -> int | None:
        should = []
        for key in ("state_slug", "state_code", "state"):
            for value in aliases:
                try:
                    should.append(models.FieldCondition(key=key, match=models.MatchValue(value=value)))
                except Exception:
                    continue
        if not should:
            return None
        try:
            state_filter = models.Filter(should=should)
        except Exception:
            return None
        return self._count_collection(client, collection_name, state_filter)

    def _fallback_state_rows(self, collections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for key, code, label, aliases in AU_STATES:
            matched = [
                {
                    "collection": item["name"],
                    "count": int(item.get("points_count") or 0),
                    "source": item.get("source") or "Qdrant",
                    "category": item.get("category") or "Unmapped",
                }
                for item in collections
                if item.get("state_key") == key and item.get("exists")
            ]
            rows.append(
                {
                    "key": key,
                    "code": code,
                    "name": label,
                    "count": sum(item["count"] for item in matched),
                    "collections": matched,
                    "aliases": aliases,
                }
            )
        return rows
