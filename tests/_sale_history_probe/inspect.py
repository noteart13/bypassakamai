import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\dry_run.jsonl'
with open(path, 'r', encoding='utf-8') as f:
    for i, line in enumerate(f, 1):
        r = json.loads(line)
        print(f"== Record {i}: pid={r['pid']} address={r['address']}")
        print(f"   suburb={r['suburb']} postcode={r['postcode']}")
        print(f"   events={r['events_count']} sales={r['sales_count']} has_history={r['has_history']}")
        for j, e in enumerate(r['events'], 1):
            year = e['year'] or '-'
            date = e['date'] or '-'
            price = f"${e['price_value']:,}" if e['price_value'] else '-'
            print(f"   {j:2d}. [{year}] {e['status']:<18s} {date:<12s} {price:<12s} {e['details'][:60]}")
        print()
