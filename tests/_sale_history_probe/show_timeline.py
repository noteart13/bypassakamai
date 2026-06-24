import json

d = json.load(open(r'C:\Users\lehoa\Downloads\BypassAkamai\tests\_sale_history_probe\urql_-18249353194.json', encoding='utf-8'))
tl = d['propertyPageBySlugV3']['timelineV4']
print('title:', tl['title'])
print('subtitle:', tl['subtitle'])
print('eventGroups count:', len(tl['eventGroups']))
for i, group in enumerate(tl['eventGroups']):
    label = group.get('label', '')
    events = group.get('events', [])
    print(f'  group {i}: label={label!r} events={len(events)}')
    for j, ev in enumerate(events):
        badge = ev.get('badgeV3', {}).get('text', '')
        title = ''
        if ev.get('titleV2'):
            tv = ev['titleV2']
            if isinstance(tv, dict):
                title = tv.get('text', '')
            else:
                title = str(tv)
        details = ev.get('details') or ''
        agency = ''
        if ev.get('agency'):
            agency = ev['agency'].get('name', '')
        print(f'    {j+1}. [{badge:18s}] title={title!r:15s} agency={agency!r:30s} details={details[:70]!r}')
