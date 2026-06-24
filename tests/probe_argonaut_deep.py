"""Deep search for timeline data in argonaut blob."""
import json
from pathlib import Path

data = json.loads(Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\argonaut_parsed.json').read_text(encoding='utf-8'))

# Show top level structure
mfe = data.get('property-com-au_pca-property-mfe', {})
print(f"MFE top keys: {list(mfe.keys()) if isinstance(mfe, dict) else type(mfe).__name__}")
print()

# Show first 200 chars of each top-level value
for k, v in mfe.items():
    if isinstance(v, str):
        print(f"  {k} : string len={len(v)}, preview={v[:100]!r}")
    elif isinstance(v, dict):
        print(f"  {k} : dict with {len(v)} keys: {list(v.keys())[:10]}")
    elif isinstance(v, list):
        print(f"  {k} : list len={len(v)}")
    else:
        print(f"  {k} : {v!r}")
