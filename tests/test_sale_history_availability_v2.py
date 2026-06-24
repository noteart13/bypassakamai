"""
Test 2: Wait for React to render, inspect actual visible DOM, capture GraphQL traffic.

Adds to test_sale_history_availability.py:
  - explicit wait for sale-history text or section to appear
  - capture all XHR/fetch calls during load
  - look for `soldEvents`, `propertyHistory`, `saleEvents` keys in any response
  - check for /api/graphql-style property detail queries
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


HUMAN_TEXT_PATTERNS = [
    r"sale history",
    r"sales history",
    r"property history",
    r"previously sold",
    r"past sales?",
    r"price history",
    r"sold prices?",
]
GRAPHQL_KEY_PATTERNS = [
    r'"soldEvents"\s*:',
    r'"saleEvents"\s*:',
    r'"saleHistory"\s*:',
    r'"salesHistory"\s*:',
    r'"pastSales"\s*:',
    r'"previousSales"\s*:',
    r'"propertyHistory"\s*:',
    r'"soldPrices"\s*:',
    r'"SoldPriceHistory"',
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--property-url", required=True)
    parser.add_argument("--out-dir", default="tests/_sale_history_probe")
    parser.add_argument("--settle", type=float, default=8.0)
    parser.add_argument("--max-wait", type=float, default=20.0, help="extra wait for sale-history text to appear")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict = {
        "property_url": args.property_url,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    captured: dict = {"graphql_responses": [], "xhr": []}

    with SB(uc=True, headless=not args.headed, headless1=False) as sb:
        # intercept fetches
        sb.execute_script(
            """
            window.__captured = {graphql_responses: [], xhr: []};
            const origFetch = window.fetch.bind(window);
            window.fetch = async function(...args) {
                const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                const init = args[1] || {};
                const method = (init.method || 'GET').toUpperCase();
                let body = null;
                try { body = init.body ? (typeof init.body === 'string' ? init.body : null) : null; } catch(e){}
                try {
                    const resp = await origFetch(...args);
                    const clone = resp.clone();
                    const text = await clone.text();
                    let parsed = null;
                    try { parsed = JSON.parse(text); } catch(e){}
                    if (url.includes('/api/graphql') || url.includes('graphql')) {
                        window.__captured.graphql_responses.push({url, method, body, status: resp.status, text, parsed});
                    } else {
                        window.__captured.xhr.push({url, method, status: resp.status, len: text.length});
                    }
                    return resp;
                } catch (err) {
                    window.__captured.xhr.push({url, method, error: String(err)});
                    throw err;
                }
            };
            const origOpen = XMLHttpRequest.prototype.open;
            const origSend = XMLHttpRequest.prototype.send;
            XMLHttpRequest.prototype.open = function(method, url, ...rest) {
                this.__url = url; this.__method = method; return origOpen.call(this, method, url, ...rest);
            };
            XMLHttpRequest.prototype.send = function(body) {
                const url = this.__url || '';
                this.addEventListener('loadend', () => {
                    try {
                        const text = this.responseText || '';
                        if (url.includes('graphql')) {
                            let parsed = null; try { parsed = JSON.parse(text); } catch(e){}
                            window.__captured.graphql_responses.push({url, method: this.__method, body, status: this.status, text, parsed});
                        } else {
                            window.__captured.xhr.push({url, method: this.__method, status: this.status, len: text.length});
                        }
                    } catch(e){}
                });
                return origSend.call(this, body);
            };
            """
        )

        print(f"Opening: {args.property_url}")
        sb.open(args.property_url)
        sb.wait_for_ready_state_complete(timeout=45)
        time.sleep(args.settle)

        # wait for sale-history text to appear (or timeout)
        print(f"Waiting up to {args.max_wait}s for sale-history text to appear in DOM...")
        deadline = time.time() + args.max_wait
        found_text: str | None = None
        while time.time() < deadline:
            try:
                txt = sb.execute_script(
                    "return document.body && document.body.innerText ? document.body.innerText : '';"
                )
            except Exception:
                txt = ""
            if txt:
                for pat in HUMAN_TEXT_PATTERNS:
                    m = re.search(pat, txt, re.IGNORECASE)
                    if m:
                        found_text = m.group(0)
                        break
            if found_text:
                break
            time.sleep(1.0)

        if found_text:
            print(f"  -> found visible text: {found_text!r}")
        else:
            print("  -> no sale-history text found in visible DOM within timeout")

        # collect final state
        final_url = sb.driver.current_url
        rendered_html = sb.execute_script("return document.documentElement.outerHTML;")
        visible_text = sb.execute_script("return document.body.innerText || '';")
        captured_raw = sb.execute_script("return window.__captured;")
        if not isinstance(captured_raw, dict):
            captured = {"graphql_responses": [], "xhr": []}
        else:
            captured = captured_raw

        # search for any sale-history key in any captured response
        all_response_text = ""
        for entry in (captured.get("graphql_responses") or []):
            all_response_text += "\n" + (entry.get("text") or "")
        for entry in (captured.get("xhr") or []):
            text = entry.get("text")
            if isinstance(text, str):
                all_response_text += "\n" + text

        key_hits: dict[str, int] = {}
        for pat in GRAPHQL_KEY_PATTERNS:
            key_hits[pat] = len(re.findall(pat, all_response_text, re.IGNORECASE))

        # find any URL that mentions property detail (i.e. with -pid-)
        graphql_urls = sorted({(e.get("url") or "")[:200] for e in (captured.get("graphql_responses") or [])})
        xhr_urls = sorted({(e.get("url") or "")[:200] for e in (captured.get("xhr") or [])})

    # write artifacts
    (out_dir / "pca_rendered.html").write_text(rendered_html or "", encoding="utf-8")
    (out_dir / "pca_visible_text.txt").write_text(visible_text or "", encoding="utf-8")
    (out_dir / "pca_captured.json").write_text(json.dumps(captured, indent=2, ensure_ascii=False), encoding="utf-8")
    summary.update(
        {
            "final_url": final_url,
            "rendered_html_bytes": len(rendered_html or ""),
            "visible_text_bytes": len(visible_text or ""),
            "visible_sale_history_text": bool(found_text),
            "matched_pattern": found_text,
            "graphql_calls": len(captured.get("graphql_responses", [])),
            "xhr_calls": len(captured.get("xhr", [])),
            "graphql_key_hits": key_hits,
            "graphql_urls": graphql_urls[:25],
            "xhr_urls": xhr_urls[:25],
        }
    )
    (out_dir / "summary2.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print()
    print("=" * 78)
    print("Summary")
    print("=" * 78)
    for k, v in summary.items():
        if k in ("graphql_urls", "xhr_urls", "graphql_key_hits"):
            print(f"  {k}:")
            if isinstance(v, dict):
                for kk, vv in v.items():
                    print(f"    {kk:30s} = {vv}")
            else:
                for u in v:
                    print(f"    {u}")
        else:
            print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
