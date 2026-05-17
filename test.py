import requests


url = "https://www.domain.com.au/18-spoonbill-avenue-woronora-heights-nsw-2233-2020616144"

r = requests.get(url, timeout=120)
print(r.text)
