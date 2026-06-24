import unittest

from dedupe_property_sold_records import Item, duplicate_keys, identity_aliases
from real_estate_property_addresses_selenium import (
    SearchBucket,
    _extract_records_from_graphql,
)


class PropertyForSaleQldFilteringTests(unittest.TestCase):
    def test_extract_records_filters_outside_search_bucket(self):
        bucket = SearchBucket("queensland", "QLD", "augustine-heights", "4300")
        html = (
            '{"address":"17 Oxenham Circuit, Augustine Heights QLD 4300",'
            '"path":"/qld/augustine-heights-4300/oxenham-cct/17-pid-100"}'
            '{"address":"Example, Leichhardt NSW 2040",'
            '"path":"/nsw/leichhardt-2040/example-st/1-pid-200"}'
            '{"address":"Wrong Suburb QLD 4741",'
            '"path":"/qld/hook-island-4741/example-st/2-pid-300"}'
        )

        records = _extract_records_from_graphql(
            html,
            bucket,
            "https://www.property.com.au/search/?locations=Augustine+Heights%2C+QLD+4300&sortOption=NEW_DESC&view=list",
            1,
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].url, "https://www.property.com.au/qld/augustine-heights-4300/oxenham-cct/17-pid-100")
        self.assertEqual(records[0].suburb, "augustine-heights")
        self.assertEqual(records[0].postcode, "4300")

    def test_dedupe_key_requires_url_suburb_postcode_match(self):
        first = {
            "url": "https://www.property.com.au/qld/example-4000/st/1-pid-10",
            "suburb": "example",
            "postcode": "4000",
        }
        second = {
            "url": first["url"],
            "suburb": "other-suburb",
            "postcode": "4001",
        }
        items = [
            Item(1, first, identity_aliases(first), 0),
            Item(2, second, identity_aliases(second), 1),
        ]

        self.assertEqual(duplicate_keys(items), set())


if __name__ == "__main__":
    unittest.main()
