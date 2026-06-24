"""
Test 3: Real extractor + multi-property validation + realestate.com.au comparison.

Goals:
  1. Extract structured sale-history records from property.com.au detail page
     using the data we just found (section[aria-label='Property timeline']).
  2. Verify the structure is stable on 2+ different properties.
  3. Same extraction for realestate.com.au so we can compare.
  4. Print a final comparison table.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from seleniumbase import SB
from bs4 import BeautifulSoup


def extract_property_timeline(html: str) -> list[dict]:
    """Extract sale-history timeline from property.com.au detail page HTML."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    section = soup.find("section", attrs={"aria-label": "Property timeline"})
    if not section:
        return []

    body = section.find("div", attrs={"data-testid": "property-timeline-line"})
    if body is None:
        # Fallback: look for any div that has the timeline-event classes
        candidates = section.find_all("article", class_=re.compile(r"PropertyTimelineEvent__TimelineEventWrapper"))
    else:
        candidates = body.find_all_next("article", class_=re.compile(r"PropertyTimelineEvent__TimelineEventWrapper"))

    events: list[dict] = []
    for article in candidates:
        # Find the year — walk up the tree looking for a <time datetime="YYYY">
        year_node = None
        parent = article
        for _ in range(8):
            parent = parent.parent
            if parent is None:
                break
            time_node = parent.find("time", attrs={"datetime": True})
            if time_node:
                dt = (time_node.get("datetime") or "").strip()
                if re.fullmatch(r"\d{4}", dt):
                    year_node = time_node
                    break

        # Status badge
        status = ""
        badge_span = article.find("span", class_=re.compile(r"BadgeWithStatus|styles__Content"))
        if badge_span:
            status = badge_span.get_text(" ", strip=True)

        # Title (often the price)
        title = ""
        title_node = article.find(class_=re.compile(r"PropertyTimelineEvent__EventTitle"))
        if title_node:
            title = title_node.get_text(" ", strip=True)

        # Details line (date + agent)
        details = ""
        details_node = article.find(class_=re.compile(r"PropertyTimelineEvent__EventDetails"))
        if details_node:
            details = details_node.get_text(" ", strip=True)

        # Date parsing
        date_iso = ""
        date_match = re.search(
            r"(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4})",
            details,
        )
        if date_match:
            try:
                date_iso = datetime.strptime(date_match.group(1), "%d %b %Y").strftime("%Y-%m-%d")
            except Exception:
                pass

        # Agent — text after " by "
        agent = ""
        m = re.search(r"\sby\s+(.+)$", details)
        if m:
            agent = m.group(1).strip()

        # Price parsing
        price_value = None
        price_match = re.search(r"\$([\d,]+)", title or "")
        if price_match:
            try:
                price_value = int(price_match.group(1).replace(",", ""))
            except Exception:
                pass

        events.append(
            {
                "year": (year_node.get("datetime") if year_node else "").strip(),
                "status": status,
                "title": title,
                "details": details,
                "date": date_iso,
                "agent": agent,
                "price_value": price_value,
                "price_display": title if "Sold" in status or price_value else "",
            }
        )
    return events


def fetch_rendered_html(url: str, settle: float = 6.0) -> tuple[str, str, str]:
    """Open URL with SeleniumBase UC, return (html, final_url, visible_text)."""
    with SB(uc=True, headless=True, headless1=False) as sb:
        sb.open(url)
        sb.wait_for_ready_state_complete(timeout=45)
        time.sleep(settle)
        html = sb.execute_script("return document.documentElement.outerHTML;") or ""
        final_url = sb.driver.current_url
        visible_text = sb.execute_script("return document.body.innerText || '';") or ""
    return html, final_url, visible_text


# --- realestate.com.au extractor ---
REA_DATE_PRICE = re.compile(
    r"(Sold|Listed|Withdrawn|Leased|Auction).{0,40}?(\$[\d,]+(?:\s*-\s*\$[\d,]+)?|Contact\s+agent|No\s+price)",
    re.IGNORECASE,
)


def extract_realestate_history(html: str) -> list[dict]:
    """Best-effort extraction of property history on realestate.com.au.

    realestate.com.au does not always expose a clean structured list.
    We return raw signals so the caller can see what's there.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    # Heuristic: scan for "Sold" / "Listed" near a price
    history: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line in ("Sold", "Listed for sale", "Listed for rent", "Withdrawn", "Leased", "Auction"):
            status = line
            # Look ahead for date and price in the next few lines
            window = " | ".join(lines[i + 1 : i + 6])
            date_match = re.search(r"(\d{1,2}\s+\w{3}\s+\d{4})", window)
            price_match = re.search(r"\$([\d,]+)", window)
            history.append(
                {
                    "status": status,
                    "date": date_match.group(1) if date_match else "",
                    "price_display": price_match.group(0) if price_match else "",
                    "window_text": window[:200],
                }
            )
        i += 1
    return history


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--properties",
        nargs="+",
        required=True,
        help="property.com.au URLs to test (alternating with rea URLs in pairs).",
    )
    parser.add_argument("--out-dir", default="tests/_sale_history_probe")
    parser.add_argument("--settle", type=float, default=6.0)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    # Properties are passed as pca URL + rea URL pairs
    pairs: list[tuple[str, str | None]] = []
    i = 0
    while i < len(args.properties):
        pca = args.properties[i]
        rea = args.properties[i + 1] if i + 1 < len(args.properties) and "realestate.com.au" in args.properties[i + 1] else None
        if rea is not None and "realestate.com.au" in pca:
            # swap if user passed REA first
            pca, rea = rea, pca
        pairs.append((pca, rea))
        i += 2 if rea else 1

    for idx, (pca_url, rea_url) in enumerate(pairs, start=1):
        print("=" * 78)
        print(f"[{idx}] pca: {pca_url}")
        print("=" * 78)
        try:
            pca_html, pca_final, pca_text = fetch_rendered_html(pca_url, settle=args.settle)
        except Exception as exc:
            print(f"  -> ERROR fetching pca: {exc}")
            continue
        pca_events = extract_property_timeline(pca_html)
        print(f"  final url   : {pca_final}")
        print(f"  html bytes  : {len(pca_html):,}")
        print(f"  timeline events: {len(pca_events)}")
        for ev in pca_events:
            print(f"    [{ev['year']}] {ev['status']:<20s} {ev['date']:<12s} {ev['title'] or '-':<20s} {ev['details'][:80]}")

        rea_events: list[dict] = []
        rea_text = ""
        if rea_url:
            print(f"  rea: {rea_url}")
            try:
                rea_html, rea_final, rea_text = fetch_rendered_html(rea_url, settle=args.settle)
            except Exception as exc:
                print(f"    -> ERROR fetching rea: {exc}")
            else:
                rea_events = extract_realestate_history(rea_html)
                print(f"    final url   : {rea_final}")
                print(f"    history events: {len(rea_events)}")
                for ev in rea_events:
                    print(f"      [{ev['date']:<12s}] {ev['status']:<18s} {ev['price_display']:<15s} {ev['window_text'][:80]}")

        results.append(
            {
                "pca_url": pca_url,
                "pca_final_url": pca_final,
                "pca_html_bytes": len(pca_html),
                "pca_timeline_events": pca_events,
                "pca_timeline_count": len(pca_events),
                "rea_url": rea_url,
                "rea_history_events": rea_events,
                "rea_history_count": len(rea_events) if rea_url else None,
            }
        )

    out = out_dir / "extract_results.json"
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print()
    print("=" * 78)
    print("Final comparison")
    print("=" * 78)
    print(f"{'#':<3} {'pca events':<12} {'rea events':<12}  pca_url")
    for idx, r in enumerate(results, start=1):
        print(
            f"{idx:<3} {r['pca_timeline_count']:<12} "
            f"{(r['rea_history_count'] if r['rea_history_count'] is not None else '-'):<12}  "
            f"{r['pca_url']}"
        )
    print()
    print(f"wrote: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
