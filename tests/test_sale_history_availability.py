"""
Test whether property.com.au exposes "Sale history" (multiple past sales) for a property.

Approach:
  1. Pick a known SOLD listing URL from property.com.au.
  2. Open the detail page with SeleniumBase UC mode (same as the rest of the project).
  3. Save raw HTML and look for sale-history patterns:
     - "Sale history" / "Sales history" / "Previously sold" / "Past sales" headings
     - Date+price rows indicating a transaction
     - GraphQL / embedded JSON containing historical sale fields
  4. Do the same on realestate.com.au for the same property.
  5. Print a verdict per site.

Usage:
  python tests/test_sale_history_availability.py \
      --property-url "https://www.property.com.au/qld/.../adelaide-st/3303-501-pid-10891087" \
      --rea-url      "https://www.realestate.com.au/sold/property-apartment-qld-brisbane+city-149955404" \
      --out-dir      tests/_sale_history_probe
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


PcaHistorySignals = {
    "heading_sale_history": re.compile(
        r"\b(sale|sales)\s+history\b", re.IGNORECASE
    ),
    "heading_previously_sold": re.compile(
        r"\bpreviously\s+sold\b", re.IGNORECASE
    ),
    "heading_past_sales": re.compile(
        r"\b(past|prior)\s+sales?\b", re.IGNORECASE
    ),
    "heading_property_history": re.compile(
        r"\bproperty\s+history\b", re.IGNORECASE
    ),
    "json_soldEvents": re.compile(r'"soldEvents"\s*:', re.IGNORECASE),
    "json_saleHistory": re.compile(r'"saleHistory"\s*:', re.IGNORECASE),
    "json_salesHistory": re.compile(r'"salesHistory"\s*:', re.IGNORECASE),
    "json_pastSales": re.compile(r'"pastSales"\s*:', re.IGNORECASE),
    "json_previousSales": re.compile(r'"previousSales"\s*:', re.IGNORECASE),
    "json_history": re.compile(r'"history"\s*:', re.IGNORECASE),
}

ReaHistorySignals = {
    "heading_sale_history": PcaHistorySignals["heading_sale_history"],
    "heading_property_history": PcaHistorySignals["heading_property_history"],
    "json_saleHistory": PcaHistorySignals["json_saleHistory"],
    "json_salesHistory": PcaHistorySignals["json_salesHistory"],
    "json_pastSales": PcaHistorySignals["json_pastSales"],
    "json_previousSales": PcaHistorySignals["json_previousSales"],
    "json_propertyHistory": re.compile(r'"propertyHistory"\s*:', re.IGNORECASE),
    "json_saleEvents": re.compile(r'"saleEvents"\s*:', re.IGNORECASE),
}

DATE_PRICE_ROW = re.compile(
    r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b.{0,200}?(\$[\d,]+|\d{2,3}\s?[\d,]{3,})",
    re.IGNORECASE | re.DOTALL,
)


def fetch_page(url: str, headed: bool, settle: float) -> tuple[str, str]:
    """Open `url` with SeleniumBase UC mode, return (html, final_url)."""
    with SB(uc=True, headless=not headed, headless1=False) as sb:
        sb.open(url)
        sb.wait_for_ready_state_complete(timeout=30)
        if settle > 0:
            time.sleep(settle)
        html = sb.driver.page_source
        final_url = sb.driver.current_url
    return html, final_url


def score_signals(html: str, signals: dict[str, re.Pattern]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, pat in signals.items():
        counts[name] = len(pat.findall(html))
    return counts


def detect_date_price_rows(html: str) -> int:
    return len(DATE_PRICE_ROW.findall(html))


def html_has_challenge(html: str) -> bool:
    lower = html.lower()
    markers = [
        "access denied",
        "pardon our interruption",
        "please verify you are a human",
        "unusual traffic",
        "window.kpsdk",
        "kp_uid",
    ]
    return any(m in lower for m in markers)


def html_has_property_signals(html: str) -> bool:
    return any(
        marker in html.lower()
        for marker in ["-pid-", "propertycard", "property.com.au", "realestate.com.au"]
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--property-url", required=True, help="property.com.au detail URL")
    parser.add_argument("--rea-url", default=None, help="realestate.com.au URL for the same property")
    parser.add_argument("--out-dir", default="tests/_sale_history_probe")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--settle", type=float, default=3.0)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {
        "property_url": args.property_url,
        "rea_url": args.rea_url,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    print("=" * 78)
    print("Phase 1: property.com.au detail page")
    print("=" * 78)
    pca_html, pca_final = fetch_page(args.property_url, headed=args.headed, settle=args.settle)
    (out_dir / "property_com_au_detail.html").write_text(pca_html, encoding="utf-8")
    summary["pca_final_url"] = pca_final
    summary["pca_html_length"] = len(pca_html)
    summary["pca_challenge"] = html_has_challenge(pca_html)
    summary["pca_property_signals"] = html_has_property_signals(pca_html)
    summary["pca_signals"] = score_signals(pca_html, PcaHistorySignals)
    summary["pca_date_price_rows"] = detect_date_price_rows(pca_html)

    print(f"final url   : {pca_final}")
    print(f"html bytes  : {len(pca_html):,}")
    print(f"challenge   : {summary['pca_challenge']}")
    print(f"property ok : {summary['pca_property_signals']}")
    print(f"signals     :")
    for k, v in summary["pca_signals"].items():
        print(f"  {k:30s} = {v}")
    print(f"date+price rows: {summary['pca_date_price_rows']}")

    if args.rea_url:
        print()
        print("=" * 78)
        print("Phase 2: realestate.com.au page (compare)")
        print("=" * 78)
        rea_html, rea_final = fetch_page(args.rea_url, headed=args.headed, settle=args.settle)
        (out_dir / "realestate_com_au_detail.html").write_text(rea_html, encoding="utf-8")
        summary["rea_final_url"] = rea_final
        summary["rea_html_length"] = len(rea_html)
        summary["rea_challenge"] = html_has_challenge(rea_html)
        summary["rea_property_signals"] = html_has_property_signals(rea_html)
        summary["rea_signals"] = score_signals(rea_html, ReaHistorySignals)
        summary["rea_date_price_rows"] = detect_date_price_rows(rea_html)

        print(f"final url   : {rea_final}")
        print(f"html bytes  : {len(rea_html):,}")
        print(f"challenge   : {summary['rea_challenge']}")
        print(f"property ok : {summary['rea_property_signals']}")
        print(f"signals     :")
        for k, v in summary["rea_signals"].items():
            print(f"  {k:30s} = {v}")
        print(f"date+price rows: {summary['rea_date_price_rows']}")

    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print()
    print("=" * 78)
    print("Summary")
    print("=" * 78)
    print(f"wrote: {summary_path}")
    print()
    print("Verdict heuristics:")
    pca_history = (
        any(v > 0 for v in summary["pca_signals"].values())
        or summary["pca_date_price_rows"] >= 3
    )
    print(f"  property.com.au exposes sale history: {pca_history}")
    if args.rea_url:
        rea_history = (
            any(v > 0 for v in summary["rea_signals"].values())
            or summary["rea_date_price_rows"] >= 3
        )
        print(f"  realestate.com.au exposes sale history: {rea_history}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
