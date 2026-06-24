"""Check if property.com.au detail page embeds sale-history data in initial HTML (SSR)."""
import re
import json
from pathlib import Path

html = Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\property_com_au_detail.html').read_text(encoding='utf-8')

print(f"HTML size: {len(html):,}")
print()

print("=" * 78)
print("Embedded state/data patterns")
print("=" * 78)
patterns = [
    (r"window\.__[A-Z_]+__\s*=", "window.__XXX__ assignment"),
    (r"window\.__INITIAL_STATE__\s*=", "Initial state"),
    (r"window\.__PRELOADED_STATE__\s*=", "Preloaded state"),
    (r"<script[^>]*>window\.ArgonautExchange", "ArgonautExchange window object"),
    (r'"soldEvents"\s*:', "soldEvents key (JSON)"),
    (r'"saleHistory"\s*:', "saleHistory key (JSON)"),
    (r'"propertyHistory"\s*:', "propertyHistory key (JSON)"),
    (r'"timeline"\s*:\s*\[', "timeline array"),
    (r'"pastSoldPrices"\s*:', "pastSoldPrices (mentioned in visible text)"),
    (r'"pastSoldEvents"\s*:', "pastSoldEvents"),
    (r'"soldPriceHistory"\s*:', "soldPriceHistory"),
    (r'"SoldPrices"\s*:', "SoldPrices"),
    (r'__NEXT_DATA__', "Next.js data"),
    (r'__NUXT__', "Nuxt data"),
    (r'window\.argonaut', "argonaut window object"),
    (r'window\.Argonaut', "Argonaut window object"),
    (r'window\.\$P\$', "P state"),
    (r'window\["\$P\$"\]', "P state bracket"),
]

for pat, label in patterns:
    matches = re.findall(pat, html, re.IGNORECASE)
    if matches:
        print(f"  [HIT {len(matches):3d}] {label}")

print()
print("=" * 78)
print("Searching for known property identifiers in HTML (sanity check)")
print("=" * 78)
identifiers = [
    "1,775,000", "105,500", "Gary Peer", "Property timeline",
    "Listed for sale", "Pearce Street", "Glen Eira",
]
for s in identifiers:
    n = html.count(s)
    print(f"  {s!r:30s} : {n} occurrence(s)")

print()
print("=" * 78)
print("Large <script> tags")
print("=" * 78)
script_tags = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
big_scripts = [(i, len(s)) for i, s in enumerate(script_tags) if len(s) > 5000]
big_scripts.sort(key=lambda x: -x[1])
print(f"Total scripts: {len(script_tags)}, large (>5KB): {len(big_scripts)}")
for idx, size in big_scripts[:5]:
    s = script_tags[idx]
    # Look for any data-like patterns
    has_sold = bool(re.search(r"1,775,000|105,500|Sold", s))
    has_pid = bool(re.search(r"pid.*3817658|3817658", s))
    has_argonaut = "argonaut" in s.lower()
    print(f"  script #{idx} : {size:,} bytes | sold_data={has_sold} pid={has_pid} argonaut={has_argonaut}")
