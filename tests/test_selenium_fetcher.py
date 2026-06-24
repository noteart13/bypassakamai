import unittest
from pathlib import Path

from selenium.common.exceptions import WebDriverException

from property_com_au_sold_index_selenium import (
    SearchBucket,
    SeleniumFetcher,
    SoldIndexRecord,
    build_search_url,
    extract_records_from_graphql,
    extract_records,
    has_more_expected_results,
    is_state_level_bucket,
    record_identity_key,
    save_records,
    retry_checkpoint_page,
)


class FakeDriver:
    page_source = "<html><body>ok</body></html>"

    def __init__(self):
        self.page_load_timeout = None

    def set_page_load_timeout(self, timeout):
        self.page_load_timeout = timeout


class FakeSeleniumBase:
    def __init__(self):
        self.driver = FakeDriver()
        self.opened_urls = []

    def open(self, url):
        self.opened_urls.append(url)

    def wait_for_ready_state_complete(self, timeout):
        self.ready_timeout = timeout


class SeleniumFetcherSessionTests(unittest.TestCase):
    def make_fetcher(self, retries=1):
        return SeleniumFetcher(
            headed=False,
            timeout=5,
            page_settle=0,
            challenge_wait=0,
            retries=retries,
            proxy=None,
            uc=True,
        )

    def test_missing_driver_error_is_recoverable(self):
        self.assertTrue(
            SeleniumFetcher._is_recoverable_session_error(
                AttributeError("'NoneType' object has no attribute 'driver'")
            )
        )
        self.assertTrue(
            SeleniumFetcher._is_recoverable_session_error(
                WebDriverException("SeleniumBase driver is not available.")
            )
        )
        self.assertFalse(
            SeleniumFetcher._is_recoverable_session_error(
                AttributeError("'Example' object has no attribute 'driver'")
            )
        )

    def test_fetch_restarts_and_retries_when_session_is_missing(self):
        fetcher = self.make_fetcher(retries=1)
        restarts = []

        def restart():
            restarts.append(True)
            fetcher._sb = FakeSeleniumBase()

        fetcher.restart = restart

        html = fetcher.fetch("https://example.test/search", settle=False)

        self.assertEqual(html, FakeDriver.page_source)
        self.assertEqual(len(restarts), 1)
        self.assertEqual(fetcher._sb.opened_urls, ["https://example.test/search"])


class CheckpointTests(unittest.TestCase):
    def test_retry_checkpoint_page_keeps_incomplete_page_for_resume(self):
        self.assertEqual(retry_checkpoint_page(4), 3)
        self.assertEqual(retry_checkpoint_page(1), 0)

    def test_has_more_expected_results_detects_mid_crawl_empty_page(self):
        self.assertTrue(has_more_expected_results(50426, 101))
        self.assertFalse(has_more_expected_results(50426, 2522))

    def test_is_state_level_bucket(self):
        self.assertTrue(is_state_level_bucket(SearchBucket("queensland", "QLD", "", "")))
        self.assertFalse(is_state_level_bucket(SearchBucket("queensland", "QLD", "cairns", "4870")))


class SoldEventTests(unittest.TestCase):
    def test_record_identity_prefers_listing_key_over_property_url(self):
        first = SoldIndexRecord(
            url="https://www.property.com.au/qld/example-4000/st/1-pid-1",
            address="1 St, Example, QLD 4000",
            status="sold",
            state_slug="queensland",
            source="property.com.au",
            suburb="example",
            postcode="4000",
            search_url="https://www.property.com.au/search/?locations=QLD&propertyStatus=SOLD",
            page=1,
            collected_at="2026-06-17T00:00:00+00:00",
            listing_key="listing-a",
        )
        second = SoldIndexRecord(
            url=first.url,
            address=first.address,
            status=first.status,
            state_slug=first.state_slug,
            source=first.source,
            suburb=first.suburb,
            postcode=first.postcode,
            search_url=first.search_url,
            page=1,
            collected_at=first.collected_at,
            listing_key="listing-b",
        )

        self.assertNotEqual(record_identity_key(first), record_identity_key(second))

    def test_save_records_dedupes_against_any_existing_identity_alias(self):
        record = SoldIndexRecord(
            url="https://www.property.com.au/qld/example-4000/st/1-pid-1",
            address="1 St, Example, QLD 4000",
            status="sold",
            state_slug="queensland",
            source="property.com.au",
            suburb="example",
            postcode="4000",
            search_url="https://www.property.com.au/search/?locations=QLD&propertyStatus=SOLD",
            page=1,
            collected_at="2026-06-17T00:00:00+00:00",
            listing_key="listing-a",
        )
        seen_record_keys = {"url:https://www.property.com.au/qld/example-4000/st/1-pid-1"}

        extracted, saved, qdrant = save_records(
            [record],
            seen_record_keys,
            set(),
            output_path=Path("NUL"),
            sink=None,
            dedupe_addresses=False,
        )

        self.assertEqual((extracted, saved, qdrant), (1, 0, 0))

    def test_extract_records_filters_results_outside_search_state(self):
        bucket = SearchBucket("queensland", "QLD", "", "")
        html = (
            '<a href="/qld/cairns-4870/main-st/1-pid-10">QLD</a>'
            '<a href="/nsw/sydney-2000/main-st/2-pid-20">NSW</a>'
        )

        records = extract_records(
            html,
            bucket,
            "https://www.property.com.au/search/?locations=QLD&propertyStatus=SOLD",
            1,
        )

        self.assertEqual([record.state_slug for record in records], ["queensland"])

    def test_extract_records_falls_back_to_any_property_pid_url(self):
        bucket = SearchBucket("queensland", "QLD", "brisbane-city", "4000")
        html = (
            '{"deeplyNested":{"canonicalUrl":'
            '"https:\\u002F\\u002Fwww.property.com.au\\u002Fqld\\u002Fbrisbane-city-4000\\u002Fqueen-st\\u002F7-pid-77"}}'
        )

        records = extract_records(
            html,
            bucket,
            "https://www.property.com.au/search/?locations=Brisbane+City%2C+QLD+4000&sortOption=NEW_DESC&view=list",
            2,
            "FOR_SALE",
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].url, "https://www.property.com.au/qld/brisbane-city-4000/queen-st/7-pid-77")
        self.assertEqual(records[0].status, "for_sale")

    def test_extract_records_from_graphql_falls_back_to_nested_listing_shape(self):
        bucket = SearchBucket("queensland", "QLD", "brisbane-city", "4000")
        payload = {
            "data": {
                "searchPageBySlug": {
                    "__typename": "SearchPage",
                    "tracking": {
                        "searchResultsContextV2": {
                            "data": {"results_total": 815, "page_number": 3}
                        }
                    },
                    "splitView": {"listView": {"content": {"itemsV3": []}}},
                    "otherContainer": {
                        "cards": [
                            {
                                "__typename": "ListingCard",
                                "canonicalUrl": "/qld/brisbane-city-4000/george-st/12-pid-120",
                                "displayPrice": "$640,000",
                                "listingKey": "listing-120",
                                "address": "12 George St, Brisbane City, QLD 4000",
                            }
                        ]
                    },
                }
            }
        }

        records = extract_records_from_graphql(
            payload,
            bucket,
            "https://www.property.com.au/search/?locations=Brisbane+City%2C+QLD+4000&sortOption=NEW_DESC&pageNumber=3&view=list",
            3,
            "FOR_SALE",
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].listing_key, "listing-120")
        self.assertEqual(records[0].price, "$640,000")
        self.assertEqual(records[0].status, "for_sale")

    def test_build_search_url_uses_list_view(self):
        bucket = SearchBucket("queensland", "QLD", "", "")

        self.assertEqual(
            build_search_url(bucket, 100),
            "https://www.property.com.au/search/?locations=QLD&propertyStatus=SOLD&pageNumber=100&view=list",
        )

    def test_build_search_url_for_sale_uses_newest_sort(self):
        bucket = SearchBucket("queensland", "QLD", "", "")

        self.assertEqual(
            build_search_url(bucket, 1, "FOR_SALE"),
            "https://www.property.com.au/search/?locations=QLD&sortOption=NEW_DESC&view=list",
        )


if __name__ == "__main__":
    unittest.main()
