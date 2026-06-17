# 🏠 Australian Real Estate Data Collection Pipeline

> 🌐 **Language / Ngôn ngữ:** [Tiếng Việt](./README.vi.md) | **English**

Collect property addresses and URLs from **realestate.com.au**, using **SeleniumBase UC mode**, and storing results in **Qdrant** (vector database) and local JSONL files.

---

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [Key Components](#key-components)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Usage Guide](#usage-guide)
  - [Step 1 – Collect Property Addresses (realestate.com.au)](#step-1--collect-property-addresses-realestatecomar)
  - [Step 2 – Download Raw HTML from Qdrant](#step-2--download-raw-html-from-qdrant)
- [Output Structure](#output-structure)
- [CLI Reference](#cli-reference)
- [Features](#features)
- [Important Notes](#important-notes)

---

## Architecture Overview

The system consists of **two independent pipelines**, each with its own processing flow:

### Pipeline 1 – Property Address Collection (`real_estate_property_addresses_selenium.py`)

```mermaid
flowchart TD
    A((Start)) --> B{"Resume mode ?"}
    B -->|No| C1["Build crawl targets\n from states & modes"]
    B -->|Yes| C2["Load checkpoint\n+ seen URLs"]
    C1 & C2 --> D["Initialize storage JSONL stamp & Qdrant"]
    D --> E["Build mode/target pairs"]
    E --> F{"More modes?"}
    F -->|No| ZF((Finish))
    F -->|Yes| G{"More targets\nfor this mode?"}
    G -->|No| F

    G -->|Yes| H{"Target completed\nby checkpoint?"}
    H -->|Yes| G
    H -->|No| I["Build & Fetch Page 1\nSeleniumBase UC"]
    I --> J{"Access challenge?"}
    J -->|Yes| K{"Handle challenge?"}
    J -->|No| L["Extract total_pages\n+ total_results"]
    K -->|Skip target| G
    K -->|Max reached| ZA((Abort))
    L --> M{"start_page > total_pages?"}
    M -->|Yes| G
    M -->|No| N{"More pages?"}

    N -->|No| G
    N -->|Yes| O["Build & Fetch page\nSeleniumBase UC"]
    O --> P{"Access challenge?"}
    P -->|Yes| Q{"Handle challenge?"}
    P -->|No| R["Extract properties"]
    Q -->|Break pages| G
    Q -->|Max reached| ZA
    R --> S["Save properties\nJSONL + Qdrant"]
    S --> T["Save checkpoint"]
    T --> U{"Limit reached?"}
    U -->|Yes| ZF((Finish))
    U -->|No| V["Delay"]
    V --> N

    style A fill:#90EE90
    style ZA fill:#FF9999
    style ZF fill:#FF9999
```

### Pipeline 2 – Raw HTML Downloader (`qdrant_to_raw_html_selenium.py`)

```mermaid
flowchart TD
    A((Start))
    A --> B["Parse args + Init Selenium"]
    B --> C["Scroll Qdrant for listing URLs"]
    
    C --> D{"More URLs\nto process?"}
    D -->|No| Z["Print summary\nSaved / Skipped / Failed"]
    D -->|Yes| E["Get next URL"]
    
    E --> F{"Resume + File\nalready exists?"}
    F -->|Yes| G["Skip"]
    F -->|No| H["Prepare output path"]
    
    H --> I["Fetch HTML\nSeleniumBase"]
    I --> J{"Access\nchallenge?"}
    J -->|Yes| K["Wait for challenge to clear"]
    J -->|No| L["Save HTML file"]
    
    K --> L
    L --> M["Write manifest.csv row"]
    M --> N{"Error?"}
    N -->|Yes| O{"--keep-going?"}
    O -->|No| Z
    O -->|Yes| P["Continue"]
    N -->|No| P
    
    P --> Q["Delay between requests"]
    Q --> R{"Restart browser\nevery N URLs?"}
    R -->|Yes| S["Restart browser session"]
    R -->|No| C
    S --> C
    G -.-> C

    style A fill:#90EE90
    style Z fill:#FF9999
    style D fill:#FFD700
    style F fill:#FFD700
    style J fill:#FFD700
    style N fill:#FFD700
    style R fill:#FFD700
```

---

## Key Components

| File | Description |
|------|-------------|
| [`real_estate_property_addresses_selenium.py`](./real_estate_property_addresses_selenium.py) | Main pipeline: crawls realestate.com.au search pages and writes property URL + address records to JSONL and Qdrant |
| [`qdrant_to_raw_html_selenium.py`](./qdrant_to_raw_html_selenium.py) | Reads listing URLs from Qdrant, fetches each page with Selenium, and saves raw HTML alongside a `manifest.csv` |
| [`property_scrapers/realestate_addresses.py`](./property_scrapers/realestate_addresses.py) | Core library: address extraction, access-challenge detection, `QdrantSink`, checkpoint I/O |

---

## Requirements

- Python **3.10+**
- Google Chrome (managed automatically by SeleniumBase)
- A running Qdrant instance (local or via Docker)

### Python packages

```bash
pip install seleniumbase qdrant-client beautifulsoup4 requests
```

### Start Qdrant with Docker

```bash
docker run -d -p 6333:6333 -p 6334:6334 qdrant/qdrant
```

---

## Quick Start

```bash
git clone <repo-url>
cd BypassAkamai
pip install seleniumbase qdrant-client beautifulsoup4 requests
docker run -d -p 6333:6333 qdrant/qdrant
```

### Docker Compose

Docker Compose packages Python, Google Chrome, SeleniumBase, and Qdrant. Set `HOST_DATA_DIR` to choose where output is stored on the host; it is mounted as `/data` inside the app container.

**Linux/macOS:**
```bash
HOST_DATA_DIR=/path/to/realestate-data docker compose run --rm app collect --modes buy sold --states queensland --resume
```

**Windows PowerShell:**
```powershell
$env:HOST_DATA_DIR="C:\realestate-data"
docker compose run --rm app collect --modes buy sold --states queensland --resume
```

Main commands:

```bash
# Collect URL/address records into JSONL + Qdrant
docker compose run --rm app collect --modes buy rent sold --states new-south-wales victoria --resume

# Collect property.com.au SOLD index into JSONL + Qdrant
docker compose run --rm app collect-property-sold --resume --skip-access-challenges

# Download raw HTML from Qdrant
docker compose run --rm app download-html --modes buy --states new-south-wales --resume --keep-going

# Export a Qdrant snapshot into /data
docker compose run --rm app qdrant-snapshot

# Restore a snapshot from /data into Qdrant
docker compose run --rm app qdrant-restore /data/PropertyAddress.snapshot
```

The Docker wrapper automatically adds the internal Qdrant URL, collection, and `/data` output paths.

To run Chrome in headed mode inside a virtual display, set `BROWSER_DISPLAY=xvfb` and pass `--headed`:

```bash
BROWSER_DISPLAY=xvfb docker compose run --rm app collect --headed --modes buy --states queensland --max-pages 2 --limit 50
```

Windows PowerShell:

```powershell
$env:BROWSER_DISPLAY="xvfb"
docker compose run --rm app collect --headed --modes buy --states queensland --max-pages 2 --limit 50
```

If you have an authorised proxy, pass it explicitly:

```bash
docker compose run --rm app collect --proxy http://user:pass@host:port --modes buy --states queensland
```

---

## Usage Guide

### Step 1 – Collect Property Addresses (realestate.com.au)

The script paginates through realestate.com.au search results, extracts property URLs and addresses, and writes them to a JSONL file and a Qdrant collection.

**Dry run (no Qdrant writes):**
```bash
python real_estate_property_addresses_selenium.py \
  --states queensland \
  --modes buy \
  --max-pages 2 \
  --dry-run \
  --headed
```

**All states, all listing modes:**
```bash
python real_estate_property_addresses_selenium.py \
  --states all \
  --modes buy sold rent \
  --collection PropertyAddress \
  --delay 3
```

**Full-run shortcut (recommended defaults):**
```bash
python real_estate_property_addresses_selenium.py --full
```

**Resume from last checkpoint:**
```bash
python real_estate_property_addresses_selenium.py \
  --resume \
  --states all \
  --modes buy sold rent
```

**Target specific suburbs / postcodes:**
```bash
python real_estate_property_addresses_selenium.py \
  --locations-file suburbs.csv \
  --modes buy sold
```

> `suburbs.csv` accepts rows like `Surry Hills, NSW 2010` or `surry+hills,+nsw+2010`.

---

### Step 2 – Collect property.com.au SOLD Index

This script reads `australian_postcodes.csv`, keeps the configured 7 states, skips `Post Office Boxes`, `LVR`, removed rows, and other non-delivery rows by default, deduplicates by `state + locality + postcode`, crawls property.com.au SOLD search pages per suburb/postcode bucket, and writes URL/address records to JSONL and Qdrant. Use `--include-non-delivery-areas` only if you explicitly want noisy postcode rows back.

Default states:

```text
new-south-wales victoria queensland south-australia western-australia tasmania northern-territory
```

Default Qdrant collection:

```text
PropertySoldIndex
```

Main payload fields:

```json
{
  "url": "https://www.property.com.au/qld/the-gap-4061/canterbury-pl/26-pid-8391988/",
  "address": "26 Canterbury Place, The Gap, QLD 4061",
  "status": "sold",
  "state_slug": "queensland"
}
```

Local run:

```bash
python property_com_au_sold_index_selenium.py \
  --postcodes-csv australian_postcodes.csv \
  --qdrant-url http://localhost:6333 \
  --collection PropertySoldIndex \
  --resume \
  --skip-access-challenges
```

Small test:

```bash
python property_com_au_sold_index_selenium.py \
  --bucket-limit 3 \
  --max-pages-per-bucket 2 \
  --limit 50 \
  --headed \
  --dry-run
```

Docker:

```bash
docker compose run --rm app collect-property-sold --resume --skip-access-challenges
```

Large buckets are written to `property_sold_overflow.csv` when `total_results > 1000`. Both the page cap and overflow threshold are configurable:

```bash
python property_com_au_sold_index_selenium.py \
  --max-pages-per-bucket 50 \
  --overflow-threshold 1000
```

### Step 2b – Crawl property.com.au SOLD and Save Raw HTML Directly

Use this when you do not want to go through Qdrant. The script reads `australian_postcodes.csv`, crawls SOLD search results, opens each property detail URL, and saves raw HTML directly into `qdrant_raw_html_by_address/sold/<state>/`.

Small local test:

```bash
python property_com_au_sold_html_selenium.py \
  --bucket-limit 1 \
  --max-pages-per-bucket 1 \
  --limit 5 \
  --output-dir qdrant_raw_html_by_address \
  --headed \
  --keep-going
```

Full local run with resume:

```bash
python property_com_au_sold_html_selenium.py \
  --postcodes-csv australian_postcodes.csv \
  --output-dir qdrant_raw_html_by_address \
  --resume \
  --skip-access-challenges \
  --keep-going
```

Docker:

```bash
docker compose run --rm app collect-property-sold-html --resume --skip-access-challenges --keep-going
```

---

### Step 3 – Download Raw HTML from Qdrant

After Step 1, this script reads the collected URLs from Qdrant and downloads the raw HTML of each individual listing page.

```bash
python qdrant_to_raw_html_selenium.py \
  --qdrant-url http://localhost:6333 \
  --collection PropertyAddress \
  --output-dir qdrant_raw_html_by_address \
  --headed
```

**Filter by state and listing mode:**
```bash
python qdrant_to_raw_html_selenium.py \
  --modes sold \
  --states queensland \
  --limit 500
```

**Resume (skip already-downloaded files):**
```bash
python qdrant_to_raw_html_selenium.py \
  --resume \
  --keep-going
```

Output is saved at `qdrant_raw_html_by_address/<mode>/<state>/<address-slug>-<id>.html` alongside a `manifest.csv`.

---

## Output Structure

```
BypassAkamai/
├── realestate_property_addresses.jsonl          # Collected records (JSONL)
├── realestate_bucket_checkpoint.json
├── realestate_debug_html_buckets/               # Debug HTML snapshots (optional)
│   └── buy/new-south-wales/list-1.html
├── qdrant_raw_html_by_address/                  # Raw listing HTML
│   ├── manifest.csv
│   └── sold/queensland/<address>-<id>.html
```

**JSONL record schema (realestate.com.au):**
```json
{
  "url": "https://www.realestate.com.au/property-house-qld-brisbane-12345678",
  "address": "12 Example Street, Brisbane, QLD 4000",
  "listing_id": "12345678",
  "listing_type": "sold",
  "state_slug": "queensland",
  "state_code": "QLD",
  "search_url": "https://www.realestate.com.au/sold/in-queensland/list-1",
  "page": 1,
  "source": "realestate.com.au",
  "collected_at": "2024-01-01T00:00:00+00:00"
}
```

---

## CLI Reference

### `real_estate_property_addresses_selenium.py`

| Flag | Default | Description |
|------|---------|-------------|
| `--states` | `all` | State slugs: `queensland`, `victoria`, `new-south-wales` … or `all` |
| `--modes` | `buy sold rent` | Listing modes: `buy`, `sold`, `rent` |
| `--collection` | `PropertyAddress` | Qdrant collection name |
| `--qdrant-url` | `http://localhost:6333` | Qdrant endpoint |
| `--output` | `realestate_property_addresses.jsonl` | JSONL output path |
| `--dry-run` | `false` | Write JSONL only; skip Qdrant |
| `--resume` | `false` | Continue from last checkpoint |
| `--checkpoint` | `*_checkpoint.json` | Checkpoint file path |
| `--max-pages` | unlimited | Max pages per target |
| `--limit` | unlimited | Stop after N unique records |
| `--delay` | `2.0` | Seconds between search pages |
| `--headed` | `false` | Show browser window |
| `--skip-access-challenges` | `false` | Skip blocked pages instead of raising |
| `--max-access-challenges` | unlimited | Abort after this many blocked pages |
| `--challenge-wait` | `0` | Seconds to wait for a challenge to clear |
| `--debug-html-dir` | disabled | Directory for captured search-page HTML |
| `--full` | `false` | Shortcut: all states + all modes + recommended settings |

### `qdrant_to_raw_html_selenium.py`

| Flag | Default | Description |
|------|---------|-------------|
| `--collection` | `PropertyAddress` | Qdrant collection to read from |
| `--output-dir` | `qdrant_raw_html` | Directory for raw HTML files |
| `--modes` | all | Filter by listing mode: `buy`, `sold`, `rent` |
| `--states` | all | Filter by state slug |
| `--limit` | unlimited | Maximum URLs to process |
| `--resume` | `false` | Skip files that already exist |
| `--keep-going` | `false` | Continue on fetch errors |
| `--restart-every` | `100` | Restart browser after every N URLs |
| `--delay` | `1.0` | Seconds between requests |
| `--challenge-wait` | `0` | Seconds to wait for challenge to clear |

---

## Troubleshooting

### Docker runs, but `Saved 0 unique property address records`

Example log:

```text
Access challenge detected; waiting up to 60.0s
Skip: realestate.com.au returned an access challenge instead of listings...
Saved 0 unique property address records
```

Meaning:

- Docker, Chrome, and Qdrant are running.
- The target site returned an access-challenge page instead of listing HTML.
- `--headed`, `--challenge-wait`, and `--skip-access-challenges` can wait/skip, but they do not guarantee access.
- The Qdrant version warning is non-fatal; it is not the reason records are `0`.

Try a slower headed run with Xvfb:

```powershell
$env:BROWSER_DISPLAY="xvfb"
docker compose run --rm app collect --headed --modes buy --states queensland --max-pages 2 --limit 50 --resume --challenge-wait 60 --skip-access-challenges --delay 8
```

If it still saves `0`, the current Docker/browser/network environment is being challenged. Use an authorised data source, run from a network/browser session that is allowed, or reduce crawl pressure further.

---

## Features

### Access Challenge Handling
SeleniumBase runs in **Undetected Chrome (UC) mode** and can wait for or skip access challenges. This does not guarantee access when the site blocks the current browser, IP, or crawl pattern.

### Three-tier Address Extraction
Addresses are resolved using three strategies in order of confidence:
1. **ArgonautExchange** – internal page-embedded data blob (highest confidence)
2. **JSON-LD Schema.org** – structured data from `<script type="application/ld+json">` tags
3. **CSS selector fallback** – direct HTML parsing of listing card elements

### Checkpoint & Resume
Every processed page is checkpointed. You can interrupt the crawler at any time and resume with `--resume` without losing previously collected data.

### Deduplication
URLs are normalised and deduplicated using UUID v5, ensuring no duplicate records for the same listing.

### Access Challenge Handling
The scraper automatically detects Akamai challenge fingerprints (`window.kpsdk`, `kp_uid`, `access denied`, `pardon our interruption`) and handles them based on configuration: skip the target, wait for the challenge to clear, or abort.

---

## Important Notes

> [!WARNING]
> This tooling is intended for **internal research and data collection only**. Crawling realestate.com.au must comply with the platform's [Terms of Service](https://www.realestate.com.au/terms-of-use/). Do not use for unauthorised commercial purposes.

> [!NOTE]
> Akamai bypass effectiveness depends on Chrome version, machine configuration, and crawl pressure. Use a generous `--delay` (≥ 2 s) and `--skip-access-challenges` for stable long-running collection jobs.

> [!TIP]
> For large-scale collection, split targets by suburb/postcode using `--locations-file` rather than crawling an entire state. This avoids hitting the search pagination cap (typically 25 results/page × a maximum page limit per query).
