# Qdrant Schema Standardization Plan

## Problems
1. QdrantSink.upsert() writes only 9/14 ForSaleRecord fields — missing source, search_url, sold_date, rea_url, page
2. state_slug hardcoded from bucket ("queensland") instead of derived from property URL
3. postcode always from bucket, not from individual property address
4. listing_key from fragile HTML listingId scrape, not from URL pid-XXXXX
5. No schema validation before Qdrant upsert
6. No migration path for existing records in Qdrant

## Changes in `real_estate_property_addresses_selenium.py`

### 1. New constants (after STATE_SLUGS, ~line 115)
- STATE_CODE_TO_SLUG: reverse mapping "qld" → "queensland"
- _PID_PATTERN: regex for pid-(\d+) in URLs
- _ADDRESS_POSTCODE_PATTERN: regex for "QLD 4207" pattern
- CANONICAL_PAYLOAD_FIELDS: ["url", "address", "status", "state_slug", "source", "suburb", "postcode", "search_url", "page", "collected_at", "sold_date", "price", "listing_key", "rea_url"]
- CANONICAL_PAYLOAD_TEMPLATE: dict with all fields as empty strings (page=0)

### 2. New helper functions (after _build_search_url, ~line 282)
- _normalize_value(val) → lowercased.strip() or ""
- _extract_state_slug_from_url(url) → parse path, map via STATE_CODE_TO_SLUG
- _extract_postcode_from_address(address) → regex for state_code + 4 digits
- _extract_listing_key_from_url(url) → pid-XXXXX extraction
- build_canonical_payload(rec) → template-based payload builder
- validate_payload(payload) → field presence/type checks

### 3. Modify _extract_records_from_graphql() (~lines 942-1117)
- Derive state_slug from URL path, fallback to bucket
- Derive postcode from address string, fallback to bucket
- Derive listing_key from URL pid, fallback to listingId scrape

### 4. Modify QdrantSink.upsert() (~lines 757-794)
- Use build_canonical_payload() instead of hardcoded dict
- Call validate_payload() before upsert (warnings, not blocking)
- Include all canonical fields in PointStruct

### 5. CLI: --migrate / --migrate-dry-run
- migrate_qdrant_records(): scroll all points, transform to canonical schema, batch upsert
- Normalize string fields, derive missing values from URL/address
- Dry-run: count only, no writes

## Files NOT changing
- qdrant_to_raw_html_selenium.py — already has fallback chains
- web_dashboard/qdrant_sync.py — reads state_slug which will always be present
