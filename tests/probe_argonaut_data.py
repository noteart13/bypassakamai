"""Extract window.ArgonautExchange and explore its structure for sale-history data."""
import re
import json
from pathlib import Path

html = Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\property_com_au_detail.html').read_text(encoding='utf-8')

# Find the big script #66 (294KB)
scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
big = max(scripts, key=len)
print(f"Largest script: {len(big):,} bytes")
print()

# Find window.ArgonautExchange assignment
m = re.search(r"window\.ArgonautExchange\s*=\s*", big)
if not m:
    print("ArgonautExchange assignment not found in big script")
    raise SystemExit(1)

start = m.end()
# Balanced brace matching
i = start
depth = 0
in_str = None
escape = False
while i < len(big):
    c = big[i]
    if escape:
        escape = False
        i += 1
        continue
    if c == '\\' and in_str:
        escape = True
        i += 1
        continue
    if in_str:
        if c == in_str:
            in_str = None
        i += 1
        continue
    if c in ('"', "'", '`'):
        in_str = c
        i += 1
        continue
    if c == '{':
        depth += 1
    elif c == '}':
        depth -= 1
        if depth == 0:
            i += 1
            break
    i += 1

end = i
argonaut_text = big[start:end]
print(f"ArgonautExchange JSON: {len(argonaut_text):,} chars")

# Try parsing as JSON
try:
    # may have trailing ; or be wrapped
    cleaned = argonaut_text.rstrip(';\n ')
    data = json.loads(cleaned)
    print(f"Parsed OK. Top-level keys: {list(data.keys()) if isinstance(data, dict) else 'not a dict'}")
except json.JSONDecodeError as exc:
    print(f"Parse error: {exc}")
    # Try to save what we have
    Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\argonaut_raw.txt').write_text(argonaut_text, encoding='utf-8')
    raise

# Save parsed
out = Path(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\argonaut_parsed.json')
out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
print(f"Wrote: {out}")

print()
print("=" * 78)
print("Looking for timeline / history / sold events keys")
print("=" * 78)

def walk(obj, path="root", depth=0, max_depth=6):
    if depth > max_depth:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_path = f"{path}.{k}"
            kl = k.lower()
            interesting = any(t in kl for t in ["sold", "history", "event", "timeline", "sale", "price"])
            marker = "[*]" if interesting else "   "
            if interesting:
                vtype = type(v).__name__
                if isinstance(v, list):
                    vtype = f"list[{len(v)}]"
                elif isinstance(v, dict):
                    vtype = f"dict[{len(v)} keys]"
                print(f"  {marker} {key_path} : {vtype}")
                if isinstance(v, list) and v:
                    sample = v[0]
                    if isinstance(sample, dict):
                        print(f"        first item keys: {list(sample.keys())[:15]}")
            if isinstance(v, (dict, list)) and (interesting or depth < 2):
                walk(v, key_path, depth + 1, max_depth)
    elif isinstance(obj, list) and obj:
        for idx, item in enumerate(obj[:3]):
            walk(item, f"{path}[{idx}]", depth + 1, max_depth)

walk(data)
