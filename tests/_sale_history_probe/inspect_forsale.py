import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\forsale_test.jsonl'
with open(path, 'r', encoding='utf-8') as f:
    for i, line in enumerate(f, 1):
        r = json.loads(line)
        print(f"== Record {i}")
        print(f"   url      : {r['url']}")
        print(f"   address  : {r['address']}")
        print(f"   status   : {r['status']}")
        print(f"   suburb   : {r['suburb']} | postcode: {r['postcode']}")
        print(f"   price    : {r['price']!r}")
        print(f"   soldDate : {r.get('sold_date')!r}")
        print(f"   listing_key: {r.get('listing_key')!r}")
        print(f"   rea_url  : {r.get('rea_url')!r}")
        print()
