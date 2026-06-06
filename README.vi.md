# 🏠 Australian Real Estate Data Collection Pipeline

> 🌐 **Ngôn ngữ / Language:** **Tiếng Việt** | [English](./README.md)

Thu thập địa chỉ và URL bất động sản từ **realestate.com.au** và **domain.com.au**, vượt qua các cơ chế bảo vệ Akamai bằng **SeleniumBase UC mode**, và lưu trữ dữ liệu vào **Qdrant** (vector database) cùng file JSONL cục bộ.

---

## Mục lục

- [Tổng quan kiến trúc](#tổng-quan-kiến-trúc)
- [Thành phần chính](#thành-phần-chính)
- [Yêu cầu cài đặt](#yêu-cầu-cài-đặt)
- [Cài đặt nhanh](#cài-đặt-nhanh)
- [Hướng dẫn sử dụng](#hướng-dẫn-sử-dụng)
  - [Bước 1 – Thu thập địa chỉ bất động sản (realestate.com.au)](#bước-1--thu-thập-địa-chỉ-bất-động-sản-realestatecomar)
  - [Bước 2 – Tải HTML thô từ danh sách Qdrant](#bước-2--tải-html-thô-từ-danh-sách-qdrant)
  - [Bước 3 – Thu thập dữ liệu domain.com.au](#bước-3--thu-thập-dữ-liệu-domaincomau)
- [Cấu trúc thư mục đầu ra](#cấu-trúc-thư-mục-đầu-ra)
- [Tham số dòng lệnh](#tham-số-dòng-lệnh)
- [Các tính năng nổi bật](#các-tính-năng-nổi-bật)
- [Lưu ý quan trọng](#lưu-ý-quan-trọng)

---

## Tổng quan kiến trúc

Hệ thống gồm **hai pipeline độc lập**, mỗi pipeline có luồng xử lý riêng:

### Pipeline 1 – Thu thập địa chỉ bất động sản (`real_estate_property_addresses_selenium.py`)

```mermaid
flowchart TD
    A((Bắt đầu)) --> B{"--resume ?"}
    B -->|Không| C1["Phân tích trạng thái + chế độ\nXây dựng danh sách mục tiêu"]
    B -->|Có| C2["Tải checkpoint\n+ tập URL đã thu thập"]
    C1 & C2 --> D["Khởi tạo QdrantSink"]
    D --> G

    subgraph MODES ["🔁 Lặp qua từng chế độ"]
        subgraph TARGETS ["🔁 Lặp qua từng mục tiêu"]
            G{"Checkpoint:\nbỏ qua mục tiêu này?"}
            H["Tạo URL & Tải trang 1\nSeleniumBase UC"]
            I{"Phát hiện chặn truy cập?\n— trang 1 —"}
            K{"Xử lý chặn truy cập\nhandle_access_challenge()"}
            L["Trích xuất tổng số trang\n+ tổng số kết quả"]
            M{"Trang bắt đầu > tổng trang?"}

            G -->|Không| H
            G -->|Có| G
            H --> I
            I -->|Không| L
            I -->|Có| K
            K -->|Bỏ qua mục tiêu| G
            L --> M
            M -->|Có| G

            subgraph PAGES ["🔁 Lặp từ trang bắt đầu đến trang cuối"]
                O["Tải trang tiếp theo\n(nếu trang > 1)"]
                P{"Phát hiện chặn truy cập?\n— trang N —"}
                Q{"Xử lý chặn truy cập\nhandle_access_challenge()"}
                R["Trích xuất danh sách bất động sản"]
                S["Lưu bất động sản\nJSONL + Qdrant"]
                T["Lưu checkpoint"]
                U{"Đạt giới hạn\nbản ghi?"}
                V["Nghỉ giữa trang"]

                O --> P
                P -->|Không| R
                P -->|Có| Q
                R --> S --> T --> U
                U -->|Không| V --> O
            end

            M -->|Không| O
            Q -->|Ngắt vòng lặp trang| G
        end
    end

    K -->|Vượt ngưỡng| ZA((Dừng))
    Q -->|Vượt ngưỡng| ZA
    U -->|Có| ZF((Hoàn thành))
    MODES -.->​|Hết chế độ| ZF

    style A fill:#90EE90
    style ZA fill:#FF9999
    style ZF fill:#FF9999
```

### Pipeline 2 – Tải HTML thô từ Qdrant (`qdrant_to_raw_html_selenium.py`)

```mermaid
flowchart TD
    A((Bắt đầu))
    A --> B["Phân tích tham số + Khởi động Selenium"]
    B --> C["Cuộn qua danh sách URL trong Qdrant"]
    
    C --> D{"Còn URL\ncần xử lý?"}
    D -->|Không| Z["In tóm tắt\nĐã lưu / Bỏ qua / Thất bại"]
    D -->|Có| E["Lấy URL tiếp theo"]
    
    E --> F{"Resume + File\nđã tồn tại?"}
    F -->|Có| G["Bỏ qua"]
    F -->|Không| H["Chuẩn bị đường dẫn đầu ra"]
    
    H --> I["Tải HTML\nSeleniumBase"]
    I --> J{"Phát hiện\nchặn truy cập?"}
    J -->|Có| K["Chờ tự giải phóng"]
    J -->|Không| L["Lưu file HTML"]
    
    K --> L
    L --> M["Ghi manifest.csv"]
    M --> N{"Có lỗi?"}
    N -->|Có| O{"--keep-going?"}
    O -->|Không| Z
    O -->|Có| P["Tiếp tục"]
    N -->|Không| P
    
    P --> Q["Nghỉ giữa yêu cầu"]
    Q --> R{"Khởi động lại\nsau mỗi N URL?"}
    R -->|Có| S["Khởi động lại trình duyệt"]
    R -->|Không| C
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

## Thành phần chính

| File | Mô tả |
|------|-------|
| [`real_estate_property_addresses_selenium.py`](./real_estate_property_addresses_selenium.py) | Pipeline chính: thu thập URL + địa chỉ bất động sản từ realestate.com.au và lưu vào JSONL + Qdrant |
| [`qdrant_to_raw_html_selenium.py`](./qdrant_to_raw_html_selenium.py) | Đọc danh sách URL từ Qdrant, tải từng trang listing và lưu HTML thô kèm `manifest.csv` |
| [`property_scrapers/realestate_addresses.py`](./property_scrapers/realestate_addresses.py) | Thư viện cốt lõi: trích xuất địa chỉ, phát hiện chặn truy cập, `QdrantSink`, xử lý checkpoint |
| [`property_scrapers/domain_batch_selenium.py`](./property_scrapers/domain_batch_selenium.py) | Thu thập listing từ domain.com.au theo danh sách URL |
| [`property_scrapers/domain_collect_urls.py`](./property_scrapers/domain_collect_urls.py) | Thu thập URL listing từ trang tìm kiếm domain.com.au |
| [`real_estate_property_addresses_scraperapi_selenium.py`](./real_estate_property_addresses_scraperapi_selenium.py) | Phiên bản thay thế dùng Scrape.do API thay vì chạy Selenium trực tiếp |

---

## Yêu cầu cài đặt

- Python **3.10+**
- Google Chrome (được SeleniumBase tự quản lý)
- Qdrant đang chạy (cục bộ hoặc qua Docker)

### Các thư viện Python

```bash
pip install seleniumbase qdrant-client beautifulsoup4 requests
```

### Khởi động Qdrant bằng Docker

```bash
docker run -d -p 6333:6333 -p 6334:6334 qdrant/qdrant
```

---

## Cài đặt nhanh

```bash
git clone <repo-url>
cd BypassAkamai
pip install seleniumbase qdrant-client beautifulsoup4 requests
docker run -d -p 6333:6333 qdrant/qdrant
```

---

## Hướng dẫn sử dụng

### Bước 1 – Thu thập địa chỉ bất động sản (realestate.com.au)

Script sẽ duyệt qua các trang tìm kiếm của realestate.com.au, trích xuất URL + địa chỉ từng bất động sản, và lưu vào file JSONL cùng collection Qdrant.

**Chạy thử (không ghi Qdrant):**
```bash
python real_estate_property_addresses_selenium.py \
  --states queensland \
  --modes buy \
  --max-pages 2 \
  --dry-run \
  --headed
```

**Chạy toàn bộ tất cả bang, tất cả chế độ:**
```bash
python real_estate_property_addresses_selenium.py \
  --states all \
  --modes buy sold rent \
  --collection PropertyAddress \
  --delay 3
```

**Chế độ chạy đầy đủ (shortcut):**
```bash
python real_estate_property_addresses_selenium.py --full
```

**Tiếp tục từ checkpoint:**
```bash
python real_estate_property_addresses_selenium.py \
  --resume \
  --states all \
  --modes buy sold rent
```

**Thu thập theo vùng/ngoại ô cụ thể:**
```bash
python real_estate_property_addresses_selenium.py \
  --locations-file suburbs.csv \
  --modes buy sold
```

> `suburbs.csv` có thể có dạng: `Surry Hills, NSW 2010` hoặc `surry+hills,+nsw+2010`

---

### Bước 2 – Tải HTML thô từ danh sách Qdrant

Sau khi Bước 1 hoàn thành, script này đọc các URL đã lưu trong Qdrant và tải HTML thô của từng trang listing.

```bash
python qdrant_to_raw_html_selenium.py \
  --qdrant-url http://localhost:6333 \
  --collection PropertyAddress \
  --output-dir qdrant_raw_html_by_address \
  --headed
```

**Chỉ xử lý một bang, một chế độ:**
```bash
python qdrant_to_raw_html_selenium.py \
  --modes sold \
  --states queensland \
  --limit 500
```

**Tiếp tục (bỏ qua file đã có):**
```bash
python qdrant_to_raw_html_selenium.py \
  --resume \
  --keep-going
```

Kết quả lưu tại `qdrant_raw_html_by_address/<mode>/<state>/<address-slug>-<id>.html` kèm file `manifest.csv`.

---

### Bước 3 – Thu thập dữ liệu domain.com.au

**Thu thập URL từ trang tìm kiếm:**
```bash
python -m property_scrapers.domain_collect_urls \
  --state queensland \
  --output queensland_urls.txt
```

**Tải HTML từng listing:**
```bash
python batch_sb_bypass_domain.py \
  --input queensland_urls.txt \
  --output domain_listings_qld \
  --headed \
  --skip-existing
```

---

## Cấu trúc thư mục đầu ra

```
BypassAkamai/
├── realestate_property_addresses.jsonl          # Dữ liệu thu thập (JSONL)
├── realestate_property_addresses_selenium_checkpoint.json
├── realestate_debug_html/                       # HTML debug (tuỳ chọn)
│   └── buy/new-south-wales/list-1.html
├── qdrant_raw_html_by_address/                  # HTML thô từng listing
│   ├── manifest.csv
│   └── sold/queensland/<address>-<id>.html
└── domain_listings_qld/                         # HTML listing domain.com.au
    ├── index.json
    └── <slug>/
        ├── domain_listing.json
        └── domain_listing_raw.html
```

**Schema bản ghi JSONL (realestate.com.au):**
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

## Tham số dòng lệnh

### `real_estate_property_addresses_selenium.py`

| Tham số | Mặc định | Mô tả |
|---------|----------|-------|
| `--states` | `all` | Danh sách bang: `queensland`, `victoria`, `new-south-wales`... hoặc `all` |
| `--modes` | `buy sold rent` | Chế độ tìm kiếm: `buy`, `sold`, `rent` |
| `--collection` | `PropertyAddress` | Tên collection trong Qdrant |
| `--qdrant-url` | `http://localhost:6333` | Địa chỉ Qdrant |
| `--output` | `realestate_property_addresses.jsonl` | File JSONL đầu ra |
| `--dry-run` | `false` | Chỉ ghi JSONL, không ghi Qdrant |
| `--resume` | `false` | Tiếp tục từ checkpoint |
| `--checkpoint` | `*_checkpoint.json` | Đường dẫn file checkpoint |
| `--max-pages` | không giới hạn | Giới hạn số trang mỗi mục tiêu |
| `--limit` | không giới hạn | Dừng sau N bản ghi duy nhất |
| `--delay` | `2.0` | Nghỉ giữa các trang (giây) |
| `--headed` | `false` | Hiển thị cửa sổ trình duyệt |
| `--skip-access-challenges` | `false` | Bỏ qua trang bị chặn thay vì dừng |
| `--max-access-challenges` | không giới hạn | Số lần chặn tối đa trước khi dừng |
| `--challenge-wait` | `0` | Chờ (giây) để trang tự giải phóng chặn |
| `--debug-html-dir` | không lưu | Thư mục lưu HTML debug |
| `--full` | `false` | Shortcut: chạy toàn bộ với cấu hình khuyến nghị |

### `qdrant_to_raw_html_selenium.py`

| Tham số | Mặc định | Mô tả |
|---------|----------|-------|
| `--collection` | `PropertyAddress` | Tên collection Qdrant cần đọc |
| `--output-dir` | `qdrant_raw_html` | Thư mục lưu HTML thô |
| `--modes` | tất cả | Lọc theo chế độ: `buy`, `sold`, `rent` |
| `--states` | tất cả | Lọc theo state slug |
| `--limit` | không giới hạn | Số URL tối đa cần xử lý |
| `--resume` | `false` | Bỏ qua file HTML đã tồn tại |
| `--keep-going` | `false` | Tiếp tục khi gặp lỗi |
| `--restart-every` | `100` | Khởi động lại trình duyệt sau N URL |
| `--delay` | `1.0` | Nghỉ giữa các yêu cầu (giây) |
| `--challenge-wait` | `0` | Chờ giải phóng chặn (giây) |

---

## Các tính năng nổi bật

### Vượt qua bảo vệ Akamai
SeleniumBase chạy ở chế độ **Undetected Chrome (UC mode)**, mô phỏng hành vi trình duyệt thật để vượt qua lớp bảo vệ Akamai Bot Manager của realestate.com.au và domain.com.au.

### Trích xuất địa chỉ đa tầng
Script sử dụng ba chiến lược trích xuất theo thứ tự độ tin cậy:
1. **ArgonautExchange** – dữ liệu nhúng nội bộ của trang (độ tin cậy cao nhất)
2. **JSON-LD Schema.org** – dữ liệu chuẩn hoá từ thẻ `<script type="application/ld+json">`
3. **CSS selectors trực tiếp** – phân tích HTML card listing

### Checkpoint & Resume
Mỗi trang đã xử lý được lưu checkpoint. Có thể dừng và chạy lại bất cứ lúc nào với `--resume` mà không mất dữ liệu.

### Deduplication
URL được chuẩn hoá và loại trùng (dedup) qua UUID v5, đảm bảo không lưu hai bản ghi cho cùng một listing.

### Phát hiện chặn truy cập
Script tự động nhận diện các dấu hiệu chặn từ Akamai (`window.kpsdk`, `kp_uid`, `access denied`, `pardon our interruption`) và xử lý theo cấu hình: bỏ qua, chờ giải phóng, hoặc dừng hoàn toàn.

---

## Lưu ý quan trọng

> [!WARNING]
> Script này chỉ dành cho mục đích **nghiên cứu và thu thập dữ liệu nội bộ**. Việc thu thập dữ liệu từ realestate.com.au và domain.com.au phải tuân thủ [Điều khoản dịch vụ](https://www.realestate.com.au/terms-of-use/) của từng nền tảng. Không sử dụng để phục vụ mục đích thương mại trái phép.

> [!NOTE]
> Hiệu quả vượt qua Akamai phụ thuộc vào phiên bản Chrome, cấu hình máy, và mức độ áp lực crawl. Nên sử dụng `--delay` đủ lớn (≥ 2 giây) và `--skip-access-challenges` để ổn định quá trình thu thập dài hạn.

> [!TIP]
> Để thu thập quy mô lớn, hãy chia nhỏ mục tiêu theo ngoại ô/postcode bằng `--locations-file` thay vì thu thập theo toàn bang. Điều này giúp tránh vượt quá giới hạn phân trang của trang tìm kiếm (thường là 25 kết quả/trang × tối đa N trang).
