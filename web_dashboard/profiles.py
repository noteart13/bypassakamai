from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


def _slug_values(values: list[str]) -> list[str]:
    return [value for value in values if value]


@dataclass(frozen=True)
class RunProfile:
    key: str
    name: str
    script: str
    description: str
    site_label: str
    scope_label: str
    output_files: dict[str, str]
    command_defaults: dict[str, object]
    editable_fields: list[str] = field(default_factory=list)

    def workspace_dir(self, profiles_root: Path) -> Path:
        return profiles_root / self.key

    def resolve_output_files(self, profiles_root: Path) -> dict[str, Path]:
        base = self.workspace_dir(profiles_root)
        return {name: base / rel_path for name, rel_path in self.output_files.items()}


PROFILE_DEFINITIONS: list[RunProfile] = [
    RunProfile(
        key="rea-buy-rent-sold-all-states",
        name="REA Buy/Rent/Sold All States",
        script="real_estate_property_addresses_selenium.py",
        description="Collect listing URLs and addresses from realestate.com.au across buy, rent, and sold modes.",
        site_label="realestate.com.au",
        scope_label="Search result listing URLs and addresses",
        output_files={
            "output": "outputs/realestate_property_addresses.jsonl",
            "checkpoint": "outputs/realestate_bucket_checkpoint.json",
            "debug_html_dir": "outputs/realestate_debug_html_buckets",
        },
        command_defaults={
            "states": ["all"],
            "modes": ["buy", "sold", "rent"],
            "collection": "PropertyAddress",
            "delay": 2.0,
            "page_settle": 1.0,
            "timeout": 30.0,
            "wait_timeout": 12.0,
            "challenge_wait": 0.0,
            "selenium_retries": 2,
            "resume": True,
            "skip_access_challenges": False,
            "headed": False,
            "dry_run": False,
        },
        editable_fields=[
            "states",
            "modes",
            "collection",
            "limit",
            "max_pages",
            "delay",
            "page_settle",
            "timeout",
            "wait_timeout",
            "challenge_wait",
            "selenium_retries",
            "resume",
            "skip_access_challenges",
            "headed",
            "dry_run",
            "proxy",
        ],
    ),
    RunProfile(
        key="pca-qld-postcodes-for-sale",
        name="PCA QLD Postcodes For Sale",
        script="real_estate_property_addresses_selenium.py",
        description=(
            "Collect property.com.au FOR_SALE listings for Queensland postcodes. "
            "Saves to JSONL + Qdrant collection PropertyForSaleQld."
        ),
        site_label="property.com.au",
        scope_label="FOR_SALE search index records by suburb/postcode bucket",
        output_files={
            "output": "outputs/property_for_sale_qld_postcodes.jsonl",
            "checkpoint": "outputs/property_for_sale_qld_postcodes_checkpoint.json",
            "audit_output": "outputs/property_for_sale_qld_postcodes_audit.jsonl",
            "failed_output": "outputs/property_for_sale_qld_postcodes_failed.csv",
            "overflow_output": "outputs/property_for_sale_qld_postcodes_overflow.csv",
            "debug_html_dir": "outputs/property_for_sale_qld_debug_html",
        },
        command_defaults={
            "states": ["qld"],
            "collection": "PropertyForSaleQld",
            "delay": 1.0,
            "page_settle": 1.0,
            "timeout": 30.0,
            "selenium_retries": 2,
            "challenge_wait": 0.0,
            "resume": True,
            "include_non_delivery_areas": False,
            "skip_access_challenges": False,
            "continue_on_fetch_errors": False,
            "headed": False,
            "dry_run": False,
            "workers": 1,
            "max_pages_per_bucket": 200,
            "overflow_threshold": 999999,
            "checkpoint_every": 1,
            "stop_bucket_after_empty_save_pages": None,
        },
        editable_fields=[
            "states",
            "collection",
            "limit",
            "bucket_limit",
            "workers",
            "max_pages_per_bucket",
            "delay",
            "page_settle",
            "timeout",
            "challenge_wait",
            "selenium_retries",
            "overflow_threshold",
            "checkpoint_every",
            "stop_bucket_after_empty_save_pages",
            "resume",
            "include_non_delivery_areas",
            "skip_access_challenges",
            "continue_on_fetch_errors",
            "headed",
            "dry_run",
            "proxy",
        ],
    ),
    RunProfile(
        key="pca-qld-postcodes-sold",
        name="PCA QLD Postcodes Sold",
        script="property_com_au_sold_index_selenium.py",
        description="Collect sold-event search index records from property.com.au for Queensland postcodes.",
        site_label="property.com.au",
        scope_label="Sold search index records by postcode bucket",
        output_files={
            "output": "outputs/property_sold_qld_graphql_postcodes.jsonl",
            "checkpoint": "outputs/property_sold_qld_graphql_postcodes_checkpoint.json",
            "audit_output": "outputs/property_sold_qld_graphql_postcodes_audit.jsonl",
            "failed_output": "outputs/property_sold_qld_graphql_postcodes_failed.csv",
            "overflow_output": "outputs/property_sold_qld_graphql_postcodes_overflow.csv",
            "debug_html_dir": "outputs/property_sold_qld_debug_html",
        },
        command_defaults={
            "seed_mode": "postcode-csv",
            "states": ["qld"],
            "collection": "PropertyAddressIndex",
            "delay": 1.0,
            "page_settle": 1.0,
            "timeout": 30.0,
            "selenium_retries": 2,
            "challenge_wait": 0.0,
            "resume": True,
            "best_effort": True,
            "include_non_delivery_areas": False,
            "skip_access_challenges": False,
            "continue_on_fetch_errors": False,
            "headed": False,
            "dry_run": False,
            "max_pages_per_bucket": 200,
            "overflow_threshold": 999999,
            "checkpoint_every": 1,
        },
        editable_fields=[
            "states",
            "collection",
            "limit",
            "bucket_limit",
            "max_pages_per_bucket",
            "delay",
            "page_settle",
            "timeout",
            "challenge_wait",
            "selenium_retries",
            "overflow_threshold",
            "checkpoint_every",
            "resume",
            "best_effort",
            "include_non_delivery_areas",
            "skip_access_challenges",
            "continue_on_fetch_errors",
            "headed",
            "dry_run",
            "proxy",
        ],
    ),
    RunProfile(
        key="pca-qld-sold-html",
        name="PCA QLD Sold HTML",
        script="property_com_au_sold_html_selenium.py",
        description="Fetch raw sold-listing HTML directly from property.com.au and save it to the workspace.",
        site_label="property.com.au",
        scope_label="Raw sold listing HTML files",
        output_files={
            "output_dir": "outputs/qdrant_raw_html_by_address",
            "checkpoint": "outputs/property_sold_html_checkpoint.json",
            "debug_html_dir": "outputs/property_sold_html_debug",
        },
        command_defaults={
            "states": ["qld"],
            "delay": 3.0,
            "detail_delay": 1.0,
            "page_settle": 2.0,
            "timeout": 30.0,
            "selenium_retries": 2,
            "challenge_wait": 0.0,
            "resume": True,
            "skip_access_challenges": False,
            "keep_going": True,
            "headed": False,
            "max_pages_per_bucket": 50,
        },
        editable_fields=[
            "states",
            "limit",
            "bucket_limit",
            "max_pages_per_bucket",
            "delay",
            "detail_delay",
            "page_settle",
            "timeout",
            "challenge_wait",
            "selenium_retries",
            "resume",
            "skip_access_challenges",
            "keep_going",
            "headed",
            "proxy",
        ],
    ),
    RunProfile(
        key="qdrant-download-html",
        name="Qdrant Download HTML",
        script="qdrant_to_raw_html_selenium.py",
        description="Download raw listing HTML from URLs stored in Qdrant into the workspace.",
        site_label="Qdrant URL source",
        scope_label="Raw HTML exported from stored listing URLs",
        output_files={
            "output_dir": "outputs/qdrant_raw_html",
        },
        command_defaults={
            "collection": "PropertyAddress",
            "modes": [],
            "states": [],
            "delay": 1.0,
            "page_settle": 2.0,
            "timeout": 30.0,
            "challenge_wait": 0.0,
            "selenium_retries": 2,
            "restart_every": 100,
            "resume": True,
            "keep_going": True,
            "headed": False,
        },
        editable_fields=[
            "collection",
            "modes",
            "states",
            "limit",
            "delay",
            "page_settle",
            "timeout",
            "challenge_wait",
            "selenium_retries",
            "restart_every",
            "resume",
            "keep_going",
            "headed",
            "proxy",
        ],
    ),
]

PROFILES_BY_KEY = {profile.key: profile for profile in PROFILE_DEFINITIONS}


def all_profile_keys() -> list[str]:
    return [profile.key for profile in PROFILE_DEFINITIONS]
