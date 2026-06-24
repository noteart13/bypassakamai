"""Parse URQL_CACHE and find sale-history data."""
import json
import re
from pathlib import Path

data = json.loads(Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\argonaut_parsed.json').read_text(encoding='utf-8'))

mfe = data['property-com-au_pca-property-mfe']
urql_str = mfe['URQL_CACHE']
print(f"URQL_CACHE size: {len(urql_str):,} chars")
urql = json.loads(urql_str)
print(f"URQL_CACHE entries: {len(urql)}")

# Find the entry with property details
print()
print("=" * 78)
print("Looking for property/house/sale/history in each URQL entry")
print("=" * 78)
for query_key, entry in urql.items():
    if not isinstance(entry, dict):
        continue
    data_str = entry.get('data', '')
    if not data_str:
        continue
    try:
        parsed = json.loads(data_str)
    except (json.JSONDecodeError, TypeError):
        continue
    # convert to string for keyword search
    flat = json.dumps(parsed, ensure_ascii=False)
    if any(t in flat for t in ['1,775,000', '105,500', 'Sold', 'soldEvents', 'soldDates', 'saleEvents', 'pastSoldPrices', 'history']):
        # Show structure
        print(f"\n[KEY {query_key}] size={len(flat):,}")
        # Top-level keys
        if isinstance(parsed, dict):
            print(f"  top keys: {list(parsed.keys())[:10]}")
        # Find sub-trees with sold/history
        def show_paths(obj, path="", depth=0, max_depth=5):
            if depth > max_depth:
                return
            if isinstance(obj, dict):
                for k, v in obj.items():
                    p = f"{path}.{k}"
                    kl = k.lower()
                    if any(t in kl for t in ['sold', 'history', 'event', 'sale', 'timeline', 'price']):
                        vt = type(v).__name__
                        if isinstance(v, list):
                            vt = f"list[{len(v)}]"
                        elif isinstance(v, dict):
                            vt = f"dict[{len(v)} keys: {list(v.keys())[:5]}]"
                        print(f"    {p} : {vt}")
                        if isinstance(v, list) and v and isinstance(v[0], dict):
                            print(f"        first item keys: {list(v[0].keys())}")
                    if isinstance(v, (dict, list)) and depth < 3:
                        show_paths(v, p, depth + 1, max_depth)
            elif isinstance(obj, list) and obj:
                for idx, item in enumerate(obj[:3]):
                    show_paths(item, f"{path}[{idx}]", depth + 1, max_depth)
        show_paths(parsed)
        # Save this entry for inspection
        out = Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe') / f"urql_{query_key}.json"
        out.write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding='utf-8')
        print(f"  -> wrote: {out.name}")
