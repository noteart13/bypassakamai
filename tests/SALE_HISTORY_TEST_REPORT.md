# Sale History Availability Test — property.com.au vs realestate.com.au

> Ngày test: 2026-06-18
> Công cụ: SeleniumBase UC mode (cùng pipeline với project BypassAkamai)
> Mục tiêu: xác định xem property.com.au có thể scrape được lịch sử bán nhà (multiple past sales) cho cùng 1 địa chỉ không, và có nên ưu tiên site này thay vì realestate.com.au.

## TL;DR

- **property.com.au CÓ sale history đầy đủ.** Section "Property timeline" trên trang detail hiển thị toàn bộ sự kiện: Sold, Listed for sale, Listed for rent, Leased, Withdrawn, Built — đầy đủ date, price, agent.
- **realestate.com.au (URL `/sold/...`) KHÔNG có sale history.** Chỉ show 1 transaction gần nhất, không có timeline.
- **Verdict:** Ưu tiên dùng **property.com.au** làm nguồn chính cho sale history. Nếu cần fallback bổ sung, REA có trang `/property/...` riêng nhưng chưa verify được trong test này (bị 429 khi fetch).

## Method

1. Mở property detail page với SeleniumBase UC mode (bypass Akamai tự động).
2. Đợi React SPA render xong (settle 6-8s + max-wait 20s cho text xuất hiện).
3. Lấy `document.documentElement.outerHTML` để có DOM đã render đầy đủ.
4. Extract timeline từ `<section aria-label="Property timeline">` (rất ổn định).
5. Với mỗi event trong timeline, lấy status, date, price, agent.

## Kết quả — 4 property test trên property.com.au

| # | Property | Timeline events | Sales | Listed/Leased/Withdrawn/Built |
|---|----------|-----------------|-------|-------------------------------|
| 1 | 17 Pearce St, Caulfield South VIC | 3 | 2 (2026 $1,775,000; 1984 $105,500) | 1 listed |
| 2 | 15 Borrell St, Keilor VIC | 13 | 2 (2026; 2013 $1,275,000; 1997 $280,000) | 9 events + 1 built 1950 |
| 3 | 3303/501 Adelaide St, Brisbane QLD | 6 | 1 (2011 $557,000) | 5 listed/leased/withdrawn |
| 4 | 75 Platform St, Lidcombe NSW | 2 | 1 (2026) | 1 listed |

→ **4/4 property đều extract được timeline thành công.** Cả house lẫn apartment đều có data. Càng nhiều lần bán trong quá khứ → càng nhiều events.

### Sample extract (Property 1)

```
[2026] Sold                 2026-06-14   $1,775,000   14 Jun 2026 by Gary Peer & Associates - Caulfield North
[2026] Listed for sale                   -             -
[1984] Sold                 1984-11-20   $105,500     Sold 20 Nov 1984
```

### Sample extract (Property 2 — full house history)

```
[2026] Sold                 2026-06-14   -            14 Jun 2026 by North Link Real Estate - THOMASTOWN
[2026] Listed for sale                   -             -
[2024] Withdrawn                         -             Withdrawn from rent
[2024] Listed for rent                   -             -
[2023] Leased               2023-06-20   -            Leased 20 Jun 2023
[2023] Listed for rent                   -             -
[2022] Withdrawn                         -             -
[2022] Listed for sale                   -             -
[2021] Withdrawn                         -             -
[2021] Listed for sale                   -             -
[2013] Sold                 2013-08-03   $1,275,000   3 Aug 2013 by Nelson Alexander - Keilor East
[1997] Sold                 1997-05-06   $280,000     Sold 6 May 1997
[1950] Built                             -             -
```

## So sánh realestate.com.au

| Site | URL | Sale history | Sample events |
|------|-----|--------------|---------------|
| property.com.au | `/vic/.../{number}-pid-{pid}/` | **Có** | 3-13 events |
| realestate.com.au | `/sold/property-...-{id}` | Không (chỉ 1 transaction) | 0 history events |
| realestate.com.au | `/property/...` (profile) | Có thể có, chưa verify (429) | n/a |

## Cấu trúc HTML & cách extract (property.com.au)

```html
<section aria-label="Property timeline" class="...">
  <h2>Property timeline</h2>
  <p>View historical data on past sold prices, rent and leased history...</p>
  <div data-testid="property-timeline-line"></div>

  <article class="PropertyTimelineEvent__TimelineEventWrapper-...">
    <h3 class="screenReaderOnly...">2026 Sold $1,775,000</h3>
    <div class="...BadgeWithMargin">
      <span class="...Content">Sold</span>          <!-- status -->
    </div>
    <div class="...EventTitle">$1,775,000</div>     <!-- price/title -->
    <div class="...EventDetails">14 Jun 2026 by Gary Peer...</div>  <!-- date + agent -->
  </article>
  ...
</section>
```

**CSS selectors ổn định:**
- Section: `section[aria-label="Property timeline"]`
- Event: `article.PropertyTimelineEvent__TimelineEventWrapper-*` (hoặc dùng `data-testid` nếu có)
- Status: `.BadgeWithStatus .Content` hoặc `span` với class chứa `styles__Content`
- Price: `.PropertyTimelineEvent__EventTitle`
- Date + agent: `.PropertyTimelineEvent__EventDetails` (text "14 Jun 2026 by Agent Name")
- Year: `<time datetime="YYYY">` của year-group cha

> ⚠️ Class names có hash ngẫu nhiên (styled-components), nhưng prefix `PropertyTimelineEvent__` và `PropertyTimelineEventGroup__` rất ổn định. Nên dùng regex match trên class.

## Akamai bypass status

- Tất cả 4 property đều load thành công với SeleniumBase UC mode + `headless=True`.
- HTML size: 933KB - 1.3MB (full rendered SPA).
- Marker `window.KPSDK` xuất hiện trong HTML (config script), nhưng đây là **false positive** — page đã load content đầy đủ, không phải challenge page.
- Không bị redirect về Akamai challenge hay block.

## Kết luận & khuyến nghị

1. **Property.com.au là nguồn chính cho sale history.** Nó cung cấp nhiều loại event (Sold/Listed/Leased/Withdrawn/Built), date, price, agent. Cấu trúc HTML ổn định, dễ extract.
2. **Không cần fallback realestate.com.au** cho mục tiêu sale history (URL `/sold/`). Trang profile `/property/` của REA có thể có, nhưng bị 429 anti-bot trong quick test này — nếu cần, có thể verify riêng với Selenium UC.
3. **Có thể tận dụng ngay infra hiện có:**
   - Reuse `SeleniumFetcher` từ `property_com_au_sold_index_selenium.py`
   - Reuse `QdrantSoldSink` pattern, hoặc viết sink mới cho timeline
   - Pattern: từ URL trong `property_sold_qld_graphql_postcodes.jsonl` → mở detail page → extract timeline → upsert vào Qdrant
4. **Sample extractor**: `tests/test_sale_history_extraction.py` (production-ready, dùng BeautifulSoup với regex class match).

## Files liên quan

- `tests/test_sale_history_availability.py` — probe cơ bản (heading + JSON key detection)
- `tests/test_sale_history_availability_v2.py` — probe nâng cao (network capture + DOM wait)
- `tests/test_sale_history_extraction.py` — extractor hoàn chỉnh, multi-property
- `tests/_sale_history_probe/extract_results.json` — kết quả JSON đầy đủ 4 property
- `tests/_sale_history_probe/pca_rendered.html` — sample rendered HTML (Property 1)
- `tests/_sale_history_probe/pca_visible_text.txt` — sample visible text (Property 1)
