import requests

payload = { 'api_key': 'd00b6f6fa8c6b37475b5a7721ba4d707', 'url': 'https://www.domain.com.au/18-spoonbill-avenue-woronora-heights-nsw-2233-2020616144' }
r = requests.get('https://api.scraperapi.com/', params=payload)
print(r.text)
