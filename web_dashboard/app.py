from __future__ import annotations

import csv
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, abort, flash, redirect, render_template, request, send_file, url_for

from .config import AppPaths
from .profiles import PROFILE_DEFINITIONS, PROFILES_BY_KEY
from .qdrant_sync import _COLLECTION_CATALOG as COLLECTION_CATALOG, QdrantMonitor
from .runtime import DataMigrator, JobRunner, ProfileCommandBuilder, RecordExplorer, StateStore


AU_STATE_LABELS = {
    "act": "ACT",
    "nsw": "NSW",
    "nt": "NT",
    "qld": "QLD",
    "sa": "SA",
    "tas": "TAS",
    "vic": "VIC",
    "wa": "WA",
}

AU_STATE_ALIASES = {
    "australian-capital-territory": "act",
    "act": "act",
    "new-south-wales": "nsw",
    "nsw": "nsw",
    "northern-territory": "nt",
    "nt": "nt",
    "queensland": "qld",
    "qld": "qld",
    "south-australia": "sa",
    "sa": "sa",
    "tasmania": "tas",
    "tas": "tas",
    "victoria": "vic",
    "vic": "vic",
    "western-australia": "wa",
    "wa": "wa",
}

SCRIPT_PROFILE_HINTS = {
    "real_estate_property_addresses_selenium.py": "rea-buy-rent-sold-all-states",
    "property_com_au_sold_index_selenium.py": "pca-qld-postcodes-for-sale",
    "property_com_au_sold_html_selenium.py": "pca-qld-sold-html",
    "qdrant_to_raw_html_selenium.py": "qdrant-download-html",
}

PROFILE_DISPLAY = {
    "pca-qld-postcodes-for-sale": {
        "job_name": "Property.com.au Queensland For Sale Scraper",
        "source": "property.com.au",
        "state": "Queensland",
        "category": "For Sale",
    },
    "pca-qld-postcodes-sold": {
        "job_name": "Property.com.au Queensland Sold Scraper",
        "source": "property.com.au",
        "state": "Queensland",
        "category": "Sold",
    },
    "pca-qld-sold-html": {
        "job_name": "Property.com.au Queensland Sold HTML Fetcher",
        "source": "property.com.au",
        "state": "Queensland",
        "category": "Sold HTML",
    },
    "pca-qld-sale-history": {
        "job_name": "Property.com.au Queensland Sale History Scraper",
        "source": "property.com.au",
        "state": "Queensland",
        "category": "Sale History",
    },
    "qdrant-download-html": {
        "job_name": "Qdrant HTML Downloader",
        "source": "Qdrant URL source",
        "state": "All states",
        "category": "HTML Export",
    },
    "rea-buy-rent-sold-all-states": {
        "job_name": "Realestate.com.au Multi-state Scraper",
        "source": "realestate.com.au",
        "state": "All states",
        "category": "Buy / Rent / Sold",
    },
}


@dataclass(frozen=True)
class ExternalProcess:
    pid: str
    command_line: str
    script_name: str
    started_at: str | None


def _format_dashboard_time(value: object) -> str:
    if not value:
        return "Never"
    if not isinstance(value, str):
        return str(value)
    # Handle .NET JSON /Date(milliseconds)/ format
    m = re.match(r"/Date\((\d+)\)/", value)
    if m:
        try:
            from datetime import timezone
            ms = int(m.group(1))
            parsed = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
            return parsed.strftime("%d %b %Y, %H:%M UTC")
        except (ValueError, OSError):
            return value
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    return parsed.strftime("%d %b %Y, %H:%M")


def _state_key(value: object) -> str:
    normalized = str(value or "unknown").strip().lower().replace("_", "-").replace(" ", "-")
    return AU_STATE_ALIASES.get(normalized, normalized or "unknown")


def _state_distribution(summaries: list[dict[str, object]]) -> list[dict[str, object]]:
    totals: dict[str, int] = {key: 0 for key in AU_STATE_LABELS}
    for summary in summaries:
        record_stats = summary.get("record_stats") or {}
        for state, count in dict(record_stats.get("states") or {}).items():
            key = _state_key(state)
            totals[key] = totals.get(key, 0) + int(count or 0)
    known = [
        {"key": key, "name": AU_STATE_LABELS[key], "count": totals.get(key, 0)}
        for key in AU_STATE_LABELS
    ]
    extras = [
        {"key": key, "name": key.upper(), "count": count}
        for key, count in sorted(totals.items())
        if key not in AU_STATE_LABELS
    ]
    return known + extras


def _safe_int(value: object, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


def _normalize_flag_name(value: str) -> str:
    return value.lstrip("-").replace("-", "_")


def _parse_command_flags(command_line: str) -> dict[str, object]:
    tokens = re.findall(r'"([^"]*)"|(\S+)', command_line)
    parts = [quoted or plain for quoted, plain in tokens]
    flags: dict[str, object] = {}
    index = 0
    while index < len(parts):
        token = parts[index]
        if not token.startswith("--"):
            index += 1
            continue
        name = _normalize_flag_name(token)
        values: list[str] = []
        index += 1
        while index < len(parts) and not parts[index].startswith("--"):
            values.append(parts[index])
            index += 1
        if not values:
            flags[name] = True
        elif len(values) == 1:
            flags[name] = values[0]
        else:
            flags[name] = values
    return flags


def _count_jsonl(path: Path | None) -> int:
    if not path or not path.exists():
        return 0
    try:
        with path.open("r", encoding="utf-8") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return 0


def _count_csv_rows(path: Path | None) -> int:
    if not path or not path.exists():
        return 0
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
    except OSError:
        return 0
    return max(0, len(rows) - 1)


def _read_json_file(path: Path | None) -> dict[str, object] | None:
    if not path or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _safe_path(value: object) -> Path | None:
    if not value or value is True:
        return None
    return Path(str(value))


def _existing_path(*candidates: Path | None) -> Path | None:
    for candidate in candidates:
        if candidate and candidate.exists():
            return candidate
    return next((candidate for candidate in candidates if candidate), None)


def _profile_file(paths: AppPaths, profile_key: str, file_key: str) -> Path | None:
    profile = PROFILES_BY_KEY.get(profile_key)
    if not profile:
        return None
    resolved = profile.resolve_output_files(paths.profiles_root).get(file_key)
    if resolved and resolved.exists():
        return resolved
    rel_path = profile.output_files.get(file_key)
    if rel_path:
        root_candidate = paths.repo_root / Path(rel_path).name
        return _existing_path(root_candidate, resolved)
    return resolved


def _latest_file_line(path: Path | None) -> str | None:
    if not path or not path.exists() or not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return next((line for line in reversed(lines) if line.strip()), None)


def _audit_progress(audit_path: Path | None) -> dict[str, object]:
    line = _latest_file_line(audit_path)
    if not line:
        return {}
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _latest_audit_with_total(audit_path: Path | None, max_lines: int = 500) -> dict[str, object]:
    if not audit_path or not audit_path.exists() or not audit_path.is_file():
        return {}
    try:
        lines = audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for line in reversed(lines[-max_lines:]):
        if "total_results" not in line and "total_saved" not in line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _profile_target_collection(profile_key: str, flags: dict[str, object]) -> str:
    explicit = flags.get("collection")
    if explicit:
        return str(explicit)
    profile = PROFILES_BY_KEY.get(profile_key)
    if profile:
        collection = profile.command_defaults.get("collection")
        if collection:
            return str(collection)
    return "n/a"


def _format_state_label(value: object) -> str:
    key = _state_key(value)
    readable = {
        "qld": "Queensland",
        "nsw": "New South Wales",
        "vic": "Victoria",
        "wa": "Western Australia",
        "sa": "South Australia",
        "tas": "Tasmania",
        "nt": "Northern Territory",
        "act": "Australian Capital Territory",
    }.get(key)
    return readable or str(value or "n/a").replace("-", " ").title()


def _find_external_scraper(paths: AppPaths) -> ExternalProcess | None:
    script_names = tuple(SCRIPT_PROFILE_HINTS)
    commands: list[str] = [
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'python' } | Select-Object ProcessId,CommandLine,CreationDate | ConvertTo-Json -Compress",
        "wmic process where \"name='python.exe'\" get ProcessId,CommandLine,CreationDate /format:csv",
    ]
    rows: list[dict[str, object]] = []
    for command in commands:
        try:
            if command.startswith("Get-CimInstance"):
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", command],
                    cwd=str(paths.repo_root),
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if result.returncode == 0 and result.stdout.strip():
                    payload = json.loads(result.stdout)
                    if isinstance(payload, dict):
                        rows = [payload]
                    elif isinstance(payload, list):
                        rows = [item for item in payload if isinstance(item, dict)]
            else:
                result = subprocess.run(
                    command,
                    cwd=str(paths.repo_root),
                    capture_output=True,
                    shell=True,
                    text=True,
                    timeout=2,
                )
                if result.returncode == 0 and result.stdout.strip():
                    for line in result.stdout.splitlines():
                        command_line = line
                        script_name = next((name for name in script_names if name in command_line), "")
                        if script_name:
                            rows.append({"ProcessId": "external", "CommandLine": command_line, "CreationDate": ""})
            if rows:
                break
        except Exception:
            continue

    for row in rows:
        command_line = str(row.get("CommandLine") or "")
        script_name = next((name for name in script_names if name in command_line), "")
        if not script_name:
            continue
        return ExternalProcess(
            pid=str(row.get("ProcessId") or "external"),
            command_line=command_line,
            script_name=script_name,
            started_at=str(row.get("CreationDate") or "") or None,
        )
    return None


def _infer_profile_key(process: ExternalProcess, flags: dict[str, object]) -> str:
    if process.script_name == "property_com_au_sold_index_selenium.py":
        # The scraper exposes four PCA-QLD preset categories:
        #   * for-sale    (PropertyForSaleQld collection, FOR_SALE status)
        #   * sold events (PropertySoldEventsQld collection, SOLD status)
        #   * address index / sold (PropertyAddressIndex collection, SOLD status)
        #   * sale history (PropertySaleHistoryQld collection, SOLD status)
        # ``--property-status`` and ``--output`` are only present in the
        # process command line when the user passed them explicitly. The
        # ``--preset`` flag is the most reliable signal because every preset
        # embeds its target collection / property-status inside the preset
        # name itself (e.g. ``qld-postcodes-to-propertyforsaleindex``).
        preset = str(flags.get("preset") or "").strip().lower()
        status = str(flags.get("property_status") or "").upper()
        output = str(flags.get("output") or "").lower()
        collection = str(flags.get("collection") or "").lower()

        for_sale_signals = [
            "forsaleindex",
            "for_sale",
        ]
        sold_events_signals = [
            "sold-events",
            "soldevents",
            "property_sold_events",
        ]
        sale_history_signals = [
            "sale-history",
            "salehistory",
            "property_sale_history",
        ]

        haystack_parts = [preset, status, output, collection]
        haystack = " ".join(part for part in haystack_parts if part)
        for_sale_hit = any(signal in haystack for signal in for_sale_signals)
        sold_events_hit = any(signal in haystack for signal in sold_events_signals)
        sale_history_hit = any(signal in haystack for signal in sale_history_signals)

        if sale_history_hit:
            return "pca-qld-sale-history"
        if sold_events_hit and not for_sale_hit:
            # Sold-events presets target PropertySoldEventsQld; if no
            # dedicated profile exists, fall through to the generic sold
            # profile which already references PropertyAddressIndex. The
            # collection override downstream corrects the displayed
            # Qdrant collection to the correct one.
            return "pca-qld-postcodes-sold"
        if for_sale_hit or status == "FOR_SALE" or "for_sale" in output or "for_sale" in collection:
            return "pca-qld-postcodes-for-sale"
        return "pca-qld-postcodes-sold"
    return SCRIPT_PROFILE_HINTS.get(process.script_name, "rea-buy-rent-sold-all-states")


def _display_from_profile(profile_key: str, profile_name: str, params: dict[str, object]) -> dict[str, str]:
    display = dict(PROFILE_DISPLAY.get(profile_key, {}))
    source = display.get("source") or ("property.com.au" if profile_key.startswith("pca") else "realestate.com.au")
    states = params.get("states") or params.get("state") or display.get("state") or "n/a"
    if isinstance(states, list):
        state = ", ".join(_format_state_label(item) for item in states)
    else:
        state = _format_state_label(states)
    category = display.get("category") or str(params.get("property_status") or params.get("modes") or "n/a").replace("_", " ").title()
    collection = _profile_target_collection(profile_key, params)
    return {
        "job_name": display.get("job_name") or profile_name,
        "source": source,
        "state": state,
        "category": category,
        "collection": collection,
    }


def _estimate_eta(started_at: str | None, processed: int, target: int) -> str:
    if not started_at or processed <= 0 or target <= processed:
        return "n/a"
    try:
        parsed = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except ValueError:
        return "n/a"
    elapsed = max(1, (datetime.now(parsed.tzinfo or None) - parsed).total_seconds())
    remaining = max(0, target - processed)
    seconds = int(remaining / max(processed / elapsed, 0.0001))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60}m"


def _target_metadata(collection_name: str) -> dict[str, object]:
    catalog = COLLECTION_CATALOG.get(collection_name, {})
    return {
        "global_target_count": _safe_int(catalog.get("global_target_count")),
        "global_target_source": catalog.get("global_target_source") or "not captured yet",
    }


def _build_external_job(paths: AppPaths, process: ExternalProcess, qdrant_snapshot: dict[str, object] | None = None) -> dict[str, object]:
    flags = _parse_command_flags(process.command_line)
    profile_key = _infer_profile_key(process, flags)
    profile = PROFILES_BY_KEY.get(profile_key)
    profile_name = profile.name if profile else process.script_name
    output_path = _existing_path(_safe_path(flags.get("output")), _profile_file(paths, profile_key, "output"))
    checkpoint_path = _existing_path(_safe_path(flags.get("checkpoint")), _profile_file(paths, profile_key, "checkpoint"))
    failed_path = _existing_path(_safe_path(flags.get("failed_output")), _profile_file(paths, profile_key, "failed_output"))
    audit_path = _existing_path(_safe_path(flags.get("audit_output")), _profile_file(paths, profile_key, "audit_output"))
    checkpoint = _read_json_file(checkpoint_path) or {}
    audit = _latest_audit_with_total(audit_path) or _audit_progress(audit_path)
    explicit_target = _safe_int(flags.get("target") or flags.get("target_count"))
    current_bucket_target = _safe_int(audit.get("total_results") or checkpoint.get("total_results"))
    processed = _count_jsonl(output_path)
    if audit.get("total_saved"):
        processed = max(processed, _safe_int(audit.get("total_saved")))
    failed = _count_csv_rows(failed_path)
    display = _display_from_profile(profile_key, profile_name, flags)
    target_meta = _target_metadata(display["collection"])
    global_target = explicit_target or _safe_int(flags.get("expected_total") or flags.get("grand_total")) or _safe_int(target_meta.get("global_target_count"))
    target_source = "Explicit run target" if explicit_target else str(target_meta.get("global_target_source") or "not captured yet")
    collections_by_name = (qdrant_snapshot or {}).get("collections_by_name") or {}
    collection_row = dict(collections_by_name.get(display["collection"]) or {})
    qdrant_collection_count = _safe_int(collection_row.get("points_count"))
    qdrant_authoritative = bool((qdrant_snapshot or {}).get("available") and collection_row)
    records_stored = qdrant_collection_count if qdrant_authoritative else processed
    qdrant_inserted = qdrant_collection_count if qdrant_authoritative else _safe_int(audit.get("qdrant") or audit.get("qdrant_inserted") or processed)
    completion = round((records_stored / global_target * 100), 2) if global_target else 0
    remaining = max(0, global_target - records_stored) if global_target else 0
    started_at = None
    if process.started_at:
        started_at = process.started_at
    return {
        "job_id": f"external-{process.pid}",
        "profile_key": profile_key,
        "profile_name": profile_name,
        "display_name": display["job_name"],
        "command": process.command_line.split(),
        "params": {
            **flags,
            "source_website": display["source"],
            "state_label": display["state"],
            "category_label": display["category"],
            "target_collection": display["collection"],
            "crawl_target_label": "Global website target",
            "target_source": target_source,
            "global_target_count": global_target,
            "target_count": global_target,
            "current_bucket_target_count": current_bucket_target,
            "processed_count": records_stored,
            "local_saved_count": processed,
            "remaining_count": remaining,
            "completion_percent": completion,
            "records_stored": records_stored,
            "qdrant_collection_count": qdrant_collection_count,
            "qdrant_inserted": qdrant_inserted,
            "current_state": audit.get("state_slug") or audit.get("state") or checkpoint.get("state_slug"),
            "current_suburb_postcode": "-".join(str(part) for part in [audit.get("suburb") or checkpoint.get("suburb"), audit.get("postcode") or checkpoint.get("postcode")] if part),
            "current_page": audit.get("page") or checkpoint.get("page"),
            "eta": _estimate_eta(started_at, records_stored, global_target),
            "resolved_outputs": {
                "output": str(output_path) if output_path else "",
                "checkpoint": str(checkpoint_path) if checkpoint_path else "",
                "failed_output": str(failed_path) if failed_path else "",
                "audit_output": str(audit_path) if audit_path else "",
            },
        },
        "status": "running",
        "created_at": started_at,
        "started_at": started_at,
        "finished_at": None,
        "exit_code": None,
        "log_path": "",
        "note": "Detected external scraper process.",
        "stop_requested": False,
    }


def _with_active_job_first(jobs: list[dict[str, object]], active_job: dict[str, object] | None) -> list[dict[str, object]]:
    if not active_job:
        return jobs
    active_id = active_job.get("job_id")
    if any(job.get("job_id") == active_id for job in jobs):
        return jobs
    return [active_job, *jobs]


def _active_job_snapshot(runner: JobRunner, include_external: bool = True, qdrant_snapshot: dict[str, object] | None = None) -> dict[str, object] | None:
    active_job = runner.active_job()
    if active_job or not include_external:
        return active_job
    external = _find_external_scraper(runner.paths)
    return _build_external_job(runner.paths, external, qdrant_snapshot) if external else None


def _qdrant_collection_for_profile(qdrant_snapshot: dict[str, object], profile_key: str) -> dict[str, object] | None:
    for collection in qdrant_snapshot.get("collections", []):
        if collection.get("profile_key") == profile_key:
            return collection
    profile = PROFILES_BY_KEY.get(profile_key)
    if not profile:
        return None
    collection_name = str(profile.command_defaults.get("collection") or "")
    if not collection_name:
        return None
    return (qdrant_snapshot.get("collections_by_name") or {}).get(collection_name)


def _enhance_summaries_with_qdrant(summaries: list[dict[str, object]], qdrant_snapshot: dict[str, object]) -> list[dict[str, object]]:
    enhanced = []
    for summary in summaries:
        profile = summary.get("profile")
        profile_key = getattr(profile, "key", "")
        collection = _qdrant_collection_for_profile(qdrant_snapshot, profile_key) or {}
        next_summary = dict(summary)
        next_summary["qdrant_collection"] = collection
        next_summary["qdrant_synced"] = bool(qdrant_snapshot.get("available") and collection)
        next_summary["qdrant_record_count"] = _safe_int(collection.get("points_count"))
        next_summary["qdrant_collection_name"] = collection.get("name") or getattr(profile, "command_defaults", {}).get("collection") or "n/a"
        enhanced.append(next_summary)
    return enhanced


def _dashboard_view_model(
    summaries: list[dict[str, object]],
    jobs: list[dict[str, object]],
    active_job: dict[str, object] | None,
    qdrant_snapshot: dict[str, object],
) -> dict[str, object]:
    total_records = _safe_int(qdrant_snapshot.get("total_points")) or sum(int(summary.get("record_count") or 0) for summary in summaries)
    total_failed = sum(int(summary.get("failed_count") or 0) for summary in summaries)
    total_audit = sum(int(summary.get("audit_count") or 0) for summary in summaries)
    quality_score = 100 if total_records == 0 else max(70, 100 - ((total_failed / max(total_records, 1)) * 100))
    states = qdrant_snapshot.get("state_rows") or _state_distribution(summaries)
    return {
        "total_records": total_records,
        "total_failed": total_failed,
        "total_audit": total_audit,
        "quality_score": quality_score,
        "active_count": 1 if active_job else 0,
        "queue_depth": len([job for job in jobs if job.get("status") in {"running", "stopping"}]),
        "states": states,
        "max_state_count": max([int(item["count"]) for item in states], default=0),
        "qdrant_available": bool(qdrant_snapshot.get("available")),
        "qdrant_error": qdrant_snapshot.get("error") or "",
    }


def _process_panel_payload(runner: JobRunner, store: StateStore, explorer: RecordExplorer, qdrant_monitor: QdrantMonitor | None = None) -> dict[str, object]:
    qdrant_snapshot = qdrant_monitor.snapshot() if qdrant_monitor else {"available": False, "collections_by_name": {}, "collections": []}
    active_job = _active_job_snapshot(runner, qdrant_snapshot=qdrant_snapshot)
    progress = explorer.structured_progress(active_job)
    params = active_job.get("params", {}) if active_job else {}
    if active_job:
        profile_key = str(active_job.get("profile_key") or "")
        display = _display_from_profile(profile_key, str(active_job.get("profile_name") or "Active scraper"), params)
        params = {
            **params,
            "source_website": display["source"] or params.get("source_website"),
            "state_label": display["state"] or params.get("state_label"),
            "category_label": display["category"] or params.get("category_label"),
            "target_collection": display["collection"] or params.get("target_collection"),
        }
    target_collection = str(params.get("target_collection") or params.get("collection") or "n/a")
    collection_row = (qdrant_snapshot.get("collections_by_name") or {}).get(target_collection) or {}
    catalog_target = _target_metadata(target_collection)
    qdrant_collection_count = _safe_int(collection_row.get("points_count"))
    qdrant_authoritative = bool(qdrant_snapshot.get("available") and collection_row)
    global_target = _safe_int(params.get("global_target_count") or params.get("target_count") or catalog_target.get("global_target_count"))
    current_bucket_target = _safe_int(params.get("current_bucket_target_count") or progress.get("total_results"))
    local_saved_count = _safe_int(params.get("local_saved_count") or progress.get("total_saved"))
    processed_count = qdrant_collection_count if qdrant_authoritative else (_safe_int(params.get("processed_count")) or local_saved_count)
    records_stored = qdrant_collection_count if qdrant_authoritative else (_safe_int(params.get("records_stored")) or processed_count)
    remaining_count = max(0, global_target - records_stored) if global_target else 0
    completion_percent = round((records_stored / global_target * 100), 2) if global_target else 0
    progress.update(
        {
            "global_target_count": global_target,
            "target_count": global_target,
            "current_bucket_target_count": current_bucket_target,
            "processed_count": records_stored,
            "local_saved_count": local_saved_count,
            "remaining_count": remaining_count,
            "completion_percent": completion_percent,
            "records_stored": records_stored,
            "qdrant_collection_count": qdrant_collection_count,
            "qdrant_inserted": qdrant_collection_count if qdrant_authoritative else _safe_int(params.get("qdrant_inserted") or params.get("records_stored") or processed_count),
            "source_website": params.get("source_website") or "n/a",
            "state_label": params.get("state_label") or params.get("current_state") or progress.get("current_state") or "n/a",
            "category_label": params.get("category_label") or "n/a",
            "target_collection": target_collection,
            "crawl_target_label": "Global website target" if global_target else "Global website target not captured",
            "target_source": params.get("target_source") or catalog_target.get("global_target_source") or "not captured yet",
            "qdrant_sync_status": "Connected" if qdrant_snapshot.get("available") else "Unavailable",
            "qdrant_error": qdrant_snapshot.get("error") or "",
            "current_state": progress.get("current_state") or params.get("current_state"),
            "current_suburb_postcode": progress.get("current_suburb_postcode") or params.get("current_suburb_postcode"),
            "current_page": progress.get("current_page") or params.get("current_page"),
            "eta": params.get("eta") or _estimate_eta(active_job.get("started_at") if active_job else None, records_stored, global_target),
        }
    )
    log_lines = explorer.read_log_tail(active_job.get("log_path", ""), max_lines=40) if active_job else []
    if active_job and not log_lines:
        log_lines = [
            f"Active Job: {active_job.get('display_name') or active_job.get('profile_name')}",
            f"Source Website: {progress['source_website']}",
            f"State: {progress.get('state_label') or 'n/a'}",
            f"Category: {progress.get('category_label') or 'n/a'}",
            f"Target Collection: {progress.get('target_collection') or 'n/a'}",
            f"Current State: {progress.get('current_state') or progress.get('state_label') or 'n/a'}",
            f"Location: {progress.get('current_suburb_postcode') or 'processing...'}",
            f"Page: {progress.get('current_page') or 'n/a'}",
            f"Records Saved: {records_stored:,} / {global_target:,} ({progress['completion_percent']}%)" if global_target else f"Records Saved: {records_stored:,}",
            f"ETA: {progress.get('eta') or 'calculating...'}",
            f"Qdrant Stored: {progress.get('qdrant_collection_count', 0):,}",
            f"Current Bucket Target: {current_bucket_target:,}" if current_bucket_target else "Current Bucket Target: not detected yet",
            f"Failures: {progress.get('failed_count', 0)}",
            f"Qdrant: {progress.get('qdrant_sync_status', 'n/a')}",
        ]
    recent_jobs = _with_active_job_first(store.list_jobs(), active_job)[:5]
    return {
        "active_job": active_job,
        "active_progress": progress,
        "active_log_lines": log_lines,
        "recent_jobs": recent_jobs,
        "status": "Running" if active_job else "Idle",
        "active_count": 1 if active_job else 0,
        "queue_depth": len([job for job in recent_jobs if job.get("status") in {"running", "stopping"}]),
    }


def _launch_defaults() -> dict[str, object]:
    return {
        "site": "realestate",
        "mode": "buy",
        "state": "qld",
        "limit": "",
        "max_pages": "",
        "delay": "",
        "proxy": "",
        "page_settle": "1",
        "timeout": "30",
        "wait_timeout": "12",
        "challenge_wait": "",
        "selenium_retries": "2",
        "resume": True,
        "headed": False,
        "dry_run": False,
        "skip_access_challenges": False,
    }


def _build_quick_launch_payload(form) -> tuple[str, dict[str, str]]:
    site = (form.get("site") or "realestate").strip().lower()
    mode = (form.get("mode") or "buy").strip().lower()
    state = (form.get("state") or "qld").strip().lower()
    limit = (form.get("limit") or "").strip()
    max_pages = (form.get("max_pages") or "").strip()
    delay = (form.get("delay") or "").strip()
    proxy = (form.get("proxy") or "").strip()

    shared = {
        "states": state,
        "limit": limit,
        "resume": "on" if form.get("resume") == "on" else "",
        "headed": "on" if form.get("headed") == "on" else "",
        "dry_run": "on" if form.get("dry_run") == "on" else "",
        "skip_access_challenges": "on" if form.get("skip_access_challenges") == "on" else "",
    }
    for field_name in ("delay", "proxy", "page_settle", "timeout", "wait_timeout", "challenge_wait", "selenium_retries"):
        value = proxy if field_name == "proxy" else (form.get(field_name) or "").strip()
        if value:
            shared[field_name] = value

    if site == "realestate":
        payload = {
            **shared,
            "modes": mode,
        }
        if max_pages:
            payload["max_pages"] = max_pages
        return "rea-buy-rent-sold-all-states", payload

    if site == "property":
        if mode == "rent":
            raise ValueError("The current property.com.au flow in this repo supports only buy and sold. Rent is not implemented yet.")
        profile_key = "pca-qld-postcodes-for-sale" if mode == "buy" else "pca-qld-postcodes-sold"
        payload = {
            **shared,
            "best_effort": "on",
        }
        if max_pages:
            payload["max_pages_per_bucket"] = max_pages
        if mode == "buy":
            payload["property_status"] = "FOR_SALE"
        return profile_key, payload

    raise ValueError("Invalid site selection. Choose realestate or property.")


def _dashboard_payload(runner: JobRunner, store: StateStore, explorer: RecordExplorer, qdrant_monitor: QdrantMonitor) -> dict[str, object]:
    qdrant_snapshot = qdrant_monitor.snapshot()
    summaries = _enhance_summaries_with_qdrant(explorer.profile_summaries(), qdrant_snapshot)
    active_job = _active_job_snapshot(runner, qdrant_snapshot=qdrant_snapshot)
    jobs = _with_active_job_first(store.list_jobs(), active_job)[:12]
    active_progress = explorer.structured_progress(active_job)
    active_log_lines = explorer.read_log_tail(active_job.get("log_path", ""), max_lines=30) if active_job else []
    view_model = _dashboard_view_model(summaries, jobs, active_job, qdrant_snapshot)
    return {
        "system": {
            "status": "Collecting" if active_job else "Operational",
            "active_jobs": 1 if active_job else 0,
            "total_records": view_model["total_records"],
            "quality_score": round(float(view_model["quality_score"]), 1),
        "queue_depth": len([job for job in jobs if job.get("status") in {"running", "stopping"}]),
        },
        "active_job": active_job,
        "active_progress": active_progress,
        "active_log_lines": active_log_lines,
        "jobs": jobs,
        "summaries": [
            {
                "profile_key": summary["profile"].key,
                "profile_name": summary["profile"].name,
                "site_label": summary["profile"].site_label,
                "record_count": summary["record_count"],
                "audit_count": summary["audit_count"],
                "failed_count": summary["failed_count"],
                "overflow_count": summary["overflow_count"],
                "html_file_count": summary["html_file_count"],
                "updated_at": summary["updated_at"],
                "qdrant_collection_name": summary.get("qdrant_collection_name"),
                "qdrant_record_count": summary.get("qdrant_record_count"),
                "qdrant_synced": summary.get("qdrant_synced"),
                "top_states": summary["record_stats"].get("top_states", []),
                "states": summary["record_stats"].get("states", {}),
                "top_modes": summary["record_stats"].get("top_modes", []),
                "top_suburbs": summary["record_stats"].get("top_suburbs", []),
            }
            for summary in summaries
        ],
        "state_distribution": view_model["states"],
        "qdrant": qdrant_snapshot,
    }


def create_app() -> Flask:
    repo_root = Path(__file__).resolve().parent.parent
    paths = AppPaths(repo_root=repo_root)
    store = StateStore(paths)
    migrator = DataMigrator(paths, store)
    builder = ProfileCommandBuilder(paths)
    runner = JobRunner(paths, store)
    explorer = RecordExplorer(paths)
    qdrant_monitor = QdrantMonitor(workspace_root=str(paths.workspace_root))

    app = Flask(__name__)
    app.config["SECRET_KEY"] = "local-dashboard-secret"
    app.config["paths"] = paths
    app.config["store"] = store
    app.config["runner"] = runner
    app.config["builder"] = builder
    app.config["explorer"] = explorer
    app.config["qdrant_monitor"] = qdrant_monitor
    app.config["profiles"] = PROFILE_DEFINITIONS

    migrator.migrate_if_needed()

    @app.context_processor
    def inject_globals():
        process_panel = _process_panel_payload(runner, store, explorer, qdrant_monitor)
        return {
            "all_profiles": PROFILE_DEFINITIONS,
            "active_job": process_panel["active_job"],
            "process_panel": process_panel,
            "format_dashboard_time": _format_dashboard_time,
        }

    @app.get("/")
    def dashboard():
        qdrant_snapshot = qdrant_monitor.snapshot()
        summaries = _enhance_summaries_with_qdrant(explorer.profile_summaries(), qdrant_snapshot)
        active_job = _active_job_snapshot(runner, qdrant_snapshot=qdrant_snapshot)
        jobs = _with_active_job_first(store.list_jobs(), active_job)[:12]
        active_log_lines = explorer.read_log_tail(active_job.get("log_path", ""), max_lines=30) if active_job else []
        active_progress = explorer.structured_progress(active_job)
        page_model = _dashboard_view_model(summaries, jobs, active_job, qdrant_snapshot)
        return render_template(
            "dashboard.html",
            summaries=summaries,
            jobs=jobs,
            launch_defaults=_launch_defaults(),
            active_log_lines=active_log_lines,
            active_progress=active_progress,
            page_model=page_model,
            qdrant_snapshot=qdrant_snapshot,
        )

    @app.get("/api/dashboard")
    def dashboard_state():
        return _dashboard_payload(runner, store, explorer, qdrant_monitor)

    @app.get("/api/process-panel")
    def process_panel_state():
        return _process_panel_payload(runner, store, explorer, qdrant_monitor)

    @app.post("/launch")
    def quick_launch():
        try:
            profile_key, payload = _build_quick_launch_payload(request.form)
            profile = PROFILES_BY_KEY[profile_key]
            command, params = builder.build(profile, payload)
            job = runner.start_job(profile_key, command, params)
        except Exception as exc:
            flash(str(exc), "error")
            return redirect(url_for("dashboard"))
        flash(f"Started job {job.job_id} for {profile.name}.", "success")
        return redirect(url_for("job_detail", job_id=job.job_id))

    @app.get("/profiles/<profile_key>")
    def profile_detail(profile_key: str):
        profile = PROFILES_BY_KEY.get(profile_key)
        if not profile:
            abort(404)
        records = explorer.list_records(profile_key, request.args.to_dict())
        dataset_detail = explorer.profile_dataset_detail(profile_key)
        active_progress = explorer.structured_progress(runner.active_job())
        return render_template(
            "profile_detail.html",
            profile=profile,
            records=records,
            dataset_detail=dataset_detail,
            filters=request.args.to_dict(),
            active_progress=active_progress,
        )

    @app.post("/profiles/<profile_key>/run")
    def run_profile(profile_key: str):
        profile = PROFILES_BY_KEY.get(profile_key)
        if not profile:
            abort(404)
        try:
            command, params = builder.build(profile, request.form.to_dict())
            job = runner.start_job(profile_key, command, params)
        except Exception as exc:
            flash(str(exc), "error")
            return redirect(url_for("profile_detail", profile_key=profile_key))
        flash(f"Started job {job.job_id} for {profile.name}.", "success")
        return redirect(url_for("job_detail", job_id=job.job_id))

    @app.post("/jobs/stop")
    def stop_job():
        if runner.request_stop():
            flash("Graceful stop requested for the active job.", "success")
        else:
            flash("No active job to stop.", "error")
        return redirect(url_for("dashboard"))

    @app.get("/jobs/<job_id>")
    def job_detail(job_id: str):
        job = store.get_job(job_id)
        if not job:
            abort(404)
        log_lines = explorer.read_log_tail(job.get("log_path", ""))
        progress = explorer.structured_progress(job)
        return render_template("job_detail.html", job=job, log_lines=log_lines, progress=progress)

    @app.get("/jobs/<job_id>/status")
    def job_status(job_id: str):
        job = store.get_job(job_id)
        if not job:
            abort(404)
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "exit_code": job.get("exit_code"),
        }

    @app.get("/jobs/<job_id>/tail")
    def job_tail(job_id: str):
        job = store.get_job(job_id)
        if not job:
            abort(404)
        return {
            "job_id": job["job_id"],
            "lines": explorer.read_log_tail(job.get("log_path", ""), max_lines=30),
        }

    @app.get("/jobs/<job_id>/progress")
    def job_progress(job_id: str):
        job = store.get_job(job_id)
        if not job:
            abort(404)
        return explorer.structured_progress(job)

    @app.get("/jobs")
    def job_history():
        jobs = store.list_jobs()
        return render_template("job_history.html", jobs=jobs)

    @app.get("/explorer")
    def explorer_index():
        selected = request.args.get("profile") or PROFILE_DEFINITIONS[0].key
        profile = PROFILES_BY_KEY.get(selected, PROFILE_DEFINITIONS[0])
        records = explorer.list_records(profile.key, request.args.to_dict())
        return render_template(
            "explorer.html",
            profile=profile,
            records=records,
            filters=request.args.to_dict(),
        )

    @app.get("/open-file")
    def open_file():
        target = request.args.get("path", "")
        if not target:
            abort(404)
        path = Path(target).resolve()
        workspace_root = paths.data_root.resolve()
        if workspace_root not in path.parents and path != workspace_root:
            abort(403)
        if not path.exists() or path.is_dir():
            abort(404)
        return send_file(path, as_attachment=False)

    return app
