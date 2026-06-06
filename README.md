# 🏠 Australian Real Estate Data Collection Pipeline

> 🌐 **Language / Ngôn ngữ:** [Tiếng Việt](./README.vi.md) | **English**

Collect property addresses and URLs from **realestate.com.au** and **domain.com.au**, bypassing Akamai bot protection using **SeleniumBase UC mode**, and storing results in **Qdrant** (vector database) and local JSONL files.

---

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [Key Components](#key-components)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Usage Guide](#usage-guide)
  - [Step 1 – Collect Property Addresses (realestate.com.au)](#step-1--collect-property-addresses-realestatecomar)
  - [Step 2 – Download Raw HTML from Qdrant](#step-2--download-raw-html-from-qdrant)
  - [Step 3 – Collect domain.com.au Listings](#step-3--collect-domaincomau-listings)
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
    A((Start)) --> B{"--resume ?"}
    B -->|No| C1["Parse states + modes\nBuild search targets"]
    B -->|Yes| C2["Load checkpoint\n+ seen URLs"]
    C1 & C2 --> D["Initialise QdrantSink"]
    D --> G

    subgraph MODES ["🔁 For each mode"]
        subgraph TARGETS ["🔁 For each target"]
            G{"Checkpoint:\nskip this target?"}
            H["Build & Fetch Page 1\nSeleniumBase UC"]
            I{"Access challenge?\n— page 1 —"}
            K{"handle_access_challenge()"}
            L["Extract total_pages\n+ total_results"]
            M{"start_page > total_pages?"}

            G -->|No| H
            G -->|Yes| G
            H --> I
            I -->|No| L
            I -->|Yes| K
            K -->|Skip target| G
            L --> M
            M -->|Yes| G

            subgraph PAGES ["🔁 For page = start_page to total_pages"]
                O["Fetch page\n(if page > 1)"]
                P{"Access challenge?\n— page N —"}
                Q{"handle_access_challenge()"}
                R["Extract properties"]
                S["Save properties\nJSONL + Qdrant"]
                T["Save checkpoint"]
                U{"Limit reached?"}
                V["Delay"]

                O --> P
                P -->|No| R
                P -->|Yes| Q
                R --> S --> T --> U
                U -->|No| V --> O
            end

            M -->|No| O
            Q -->|Break pages| G
        end
    end

    K -->|Max reached| ZA((Abort))
    Q -->|Max reached| ZA
    U -->|Yes| ZF((Finish))
    MODES -.->|End modes| ZF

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
| [`property_scrapers/domain_batch_selenium.py`](./property_scrapers/domain_batch_selenium.py) | Batch-fetches domain.com.au listings from a URL list |
| [`property_scrapers/domain_collect_urls.py`](./property_scrapers/domain_collect_urls.py) | Collects listing URLs from domain.com.au search result pages |
| [`real_estate_property_addresses_scraperapi_selenium.py`](./real_estate_property_addresses_scraperapi_selenium.py) | Alternative variant using the Scrape.do proxy API instead of a local Selenium session |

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

### Step 2 – Download Raw HTML from Qdrant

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

### Step 3 – Collect domain.com.au Listings

**Collect listing URLs from search pages:**
```bash
python -m property_scrapers.domain_collect_urls \
  --state queensland \
  --output queensland_urls.txt
```

**Fetch raw HTML for each listing:**
```bash
python batch_sb_bypass_domain.py \
  --input queensland_urls.txt \
  --output domain_listings_qld \
  --headed \
  --skip-existing
```

---

## Output Structure

```
BypassAkamai/
├── realestate_property_addresses.jsonl          # Collected records (JSONL)
├── realestate_property_addresses_selenium_checkpoint.json
├── realestate_debug_html/                       # Debug HTML snapshots (optional)
│   └── buy/new-south-wales/list-1.html
├── qdrant_raw_html_by_address/                  # Raw listing HTML
│   ├── manifest.csv
│   └── sold/queensland/<address>-<id>.html
└── domain_listings_qld/                         # domain.com.au listing HTML
    ├── index.json
    └── <slug>/
        ├── domain_listing.json
        └── domain_listing_raw.html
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

## Features

### Akamai Bot Protection Bypass
SeleniumBase runs in **Undetected Chrome (UC) mode**, emulating real browser fingerprints to pass through Akamai Bot Manager on realestate.com.au and domain.com.au.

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
> This tooling is intended for **internal research and data collection only**. Crawling realestate.com.au and domain.com.au must comply with each platform's [Terms of Service](https://www.realestate.com.au/terms-of-use/). Do not use for unauthorised commercial purposes.

> [!NOTE]
> Akamai bypass effectiveness depends on Chrome version, machine configuration, and crawl pressure. Use a generous `--delay` (≥ 2 s) and `--skip-access-challenges` for stable long-running collection jobs.

> [!TIP]
> For large-scale collection, split targets by suburb/postcode using `--locations-file` rather than crawling an entire state. This avoids hitting the search pagination cap (typically 25 results/page × a maximum page limit per query).
