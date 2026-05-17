from types import SimpleNamespace

from seleniumbase import SB


url = "https://www.domain.com.au/14-gillivers-place-lidcombe-nsw-2141-2020804829"

with SB(uc=True, headless=True) as sb:
    sb.open(url)
    sb.wait_for_ready_state_complete(timeout=30)
    r = SimpleNamespace(text=sb.driver.page_source)
    print(r.text)
