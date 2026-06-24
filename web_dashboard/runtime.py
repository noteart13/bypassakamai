from __future__ import annotations

import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import AppPaths
from .profiles import PROFILES_BY_KEY, PROFILE_DEFINITIONS, RunProfile


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def dump_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


@dataclass
class JobRecord:
    job_id: str
    profile_key: str
    profile_name: str
    command: list[str]
    params: dict[str, Any]
    status: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    exit_code: int | None = None
    log_path: str = ""
    note: str = ""
    stop_requested: bool = False


class StateStore:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self._lock = threading.Lock()
        self.paths.ensure()
        if not self.paths.state_file.exists():
            dump_json(self.paths.state_file, {"active_job_id": None, "migrated_at": None})
        if not self.paths.history_file.exists():
            dump_json(self.paths.history_file, [])

    def read_state(self) -> dict[str, Any]:
        with self._lock:
            return load_json(self.paths.state_file, {"active_job_id": None, "migrated_at": None})

    def write_state(self, payload: dict[str, Any]) -> None:
        with self._lock:
            dump_json(self.paths.state_file, payload)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return load_json(self.paths.history_file, [])

    def save_jobs(self, jobs: list[dict[str, Any]]) -> None:
        with self._lock:
            dump_json(self.paths.history_file, jobs)

    def upsert_job(self, record: JobRecord) -> None:
        jobs = self.list_jobs()
        payload = asdict(record)
        for index, existing in enumerate(jobs):
            if existing.get("job_id") == record.job_id:
                jobs[index] = payload
                self.save_jobs(jobs)
                return
        jobs.insert(0, payload)
        self.save_jobs(jobs)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        for job in self.list_jobs():
            if job.get("job_id") == job_id:
                return job
        return None


class DataMigrator:
    def __init__(self, paths: AppPaths, store: StateStore) -> None:
        self.paths = paths
        self.store = store

    def migrate_if_needed(self) -> None:
        state = self.store.read_state()
        if state.get("migrated_at"):
            return
        for profile in PROFILE_DEFINITIONS:
            self._migrate_profile(profile)
        state["migrated_at"] = utc_now()
        self.store.write_state(state)

    def _migrate_profile(self, profile: RunProfile) -> None:
        destination_files = profile.resolve_output_files(self.paths.profiles_root)
        for dest in destination_files.values():
            if dest.suffix:
                dest.parent.mkdir(parents=True, exist_ok=True)
            else:
                dest.mkdir(parents=True, exist_ok=True)
        for _, rel_path in profile.output_files.items():
            source = self.paths.repo_root / Path(rel_path).name
            destination = profile.workspace_dir(self.paths.profiles_root) / rel_path
            if source.exists() and not destination.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)


class ProfileCommandBuilder:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    def build(self, profile: RunProfile, form_data: dict[str, str]) -> tuple[list[str], dict[str, Any]]:
        params = dict(profile.command_defaults)
        params.update(self._parse_form(profile, form_data))
        resolved_outputs = profile.resolve_output_files(self.paths.profiles_root)
        command = [sys.executable, str(self.paths.repo_root / profile.script)]

        for key, value in resolved_outputs.items():
            if key.endswith("_dir") or key == "output_dir":
                Path(value).mkdir(parents=True, exist_ok=True)
                command.extend([f"--{key.replace('_', '-')}", str(value)])
            else:
                value.parent.mkdir(parents=True, exist_ok=True)
                command.extend([f"--{key.replace('_', '-')}", str(value)])

        self._apply_params_to_command(command, profile, params)
        params["resolved_outputs"] = {key: str(path) for key, path in resolved_outputs.items()}
        return command, params

    def _parse_form(self, profile: RunProfile, form_data: dict[str, str]) -> dict[str, Any]:
        parsed: dict[str, Any] = {}
        bool_fields = {
            "resume",
            "dry_run",
            "headed",
            "best_effort",
            "include_non_delivery_areas",
            "skip_access_challenges",
            "continue_on_fetch_errors",
            "keep_going",
        }
        int_fields = {
            "limit",
            "max_pages",
            "bucket_limit",
            "max_pages_per_bucket",
            "selenium_retries",
            "overflow_threshold",
            "restart_every",
            "checkpoint_every",
            "wait_timeout",
            "timeout",
        }
        float_fields = {"delay", "page_settle", "challenge_wait", "detail_delay"}
        list_fields = {"states", "modes"}

        for field_name in profile.editable_fields:
            raw_value = form_data.get(field_name, "").strip()
            if field_name in bool_fields:
                parsed[field_name] = form_data.get(field_name) == "on"
                continue
            if field_name in list_fields:
                if raw_value:
                    parsed[field_name] = [part.strip() for part in raw_value.split(",") if part.strip()]
                continue
            if not raw_value:
                continue
            if field_name in int_fields:
                parsed[field_name] = int(float(raw_value))
            elif field_name in float_fields:
                parsed[field_name] = float(raw_value)
            else:
                parsed[field_name] = raw_value
        return parsed

    def _apply_params_to_command(self, command: list[str], profile: RunProfile, params: dict[str, Any]) -> None:
        if profile.script == "real_estate_property_addresses_selenium.py":
            self._apply_realestate(command, params)
        elif profile.script == "property_com_au_sold_index_selenium.py":
            self._apply_pca_index(command, params)
        elif profile.script == "property_com_au_sold_html_selenium.py":
            self._apply_pca_html(command, params)
        elif profile.script == "qdrant_to_raw_html_selenium.py":
            self._apply_qdrant_html(command, params)

    def _add_list(self, command: list[str], flag: str, values: list[str]) -> None:
        if values:
            command.append(flag)
            command.extend(values)

    def _add_flag(self, command: list[str], flag: str, enabled: bool) -> None:
        if enabled:
            command.append(flag)

    def _add_value(self, command: list[str], flag: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str) and value == "":
            return
        command.extend([flag, str(value)])

    def _apply_realestate(self, command: list[str], params: dict[str, Any]) -> None:
        self._add_list(command, "--states", params.get("states", []))
        self._add_list(command, "--modes", params.get("modes", []))
        self._add_value(command, "--collection", params.get("collection"))
        self._add_value(command, "--limit", params.get("limit"))
        self._add_value(command, "--max-pages", params.get("max_pages"))
        self._add_value(command, "--delay", params.get("delay"))
        self._add_value(command, "--page-settle", params.get("page_settle"))
        self._add_value(command, "--timeout", params.get("timeout"))
        self._add_value(command, "--wait-timeout", params.get("wait_timeout"))
        self._add_value(command, "--challenge-wait", params.get("challenge_wait"))
        self._add_value(command, "--selenium-retries", params.get("selenium_retries"))
        self._add_value(command, "--proxy", params.get("proxy"))
        self._add_flag(command, "--resume", bool(params.get("resume")))
        self._add_flag(command, "--skip-access-challenges", bool(params.get("skip_access_challenges")))
        self._add_flag(command, "--headed", bool(params.get("headed")))
        self._add_flag(command, "--dry-run", bool(params.get("dry_run")))

    def _apply_pca_index(self, command: list[str], params: dict[str, Any]) -> None:
        self._add_value(command, "--seed-mode", params.get("seed_mode"))
        self._add_list(command, "--states", params.get("states", []))
        self._add_value(command, "--collection", params.get("collection"))
        self._add_value(command, "--property-status", params.get("property_status"))
        self._add_value(command, "--limit", params.get("limit"))
        self._add_value(command, "--bucket-limit", params.get("bucket_limit"))
        self._add_value(command, "--max-pages-per-bucket", params.get("max_pages_per_bucket"))
        self._add_value(command, "--delay", params.get("delay"))
        self._add_value(command, "--page-settle", params.get("page_settle"))
        self._add_value(command, "--timeout", params.get("timeout"))
        self._add_value(command, "--challenge-wait", params.get("challenge_wait"))
        self._add_value(command, "--selenium-retries", params.get("selenium_retries"))
        self._add_value(command, "--overflow-threshold", params.get("overflow_threshold"))
        self._add_value(command, "--checkpoint-every", params.get("checkpoint_every"))
        self._add_value(command, "--proxy", params.get("proxy"))
        self._add_flag(command, "--resume", bool(params.get("resume")))
        self._add_flag(command, "--best-effort", bool(params.get("best_effort")))
        self._add_flag(command, "--include-non-delivery-areas", bool(params.get("include_non_delivery_areas")))
        self._add_flag(command, "--skip-access-challenges", bool(params.get("skip_access_challenges")))
        self._add_flag(command, "--continue-on-fetch-errors", bool(params.get("continue_on_fetch_errors")))
        self._add_flag(command, "--headed", bool(params.get("headed")))
        self._add_flag(command, "--dry-run", bool(params.get("dry_run")))

    def _apply_pca_html(self, command: list[str], params: dict[str, Any]) -> None:
        self._add_list(command, "--states", params.get("states", []))
        self._add_value(command, "--limit", params.get("limit"))
        self._add_value(command, "--bucket-limit", params.get("bucket_limit"))
        self._add_value(command, "--max-pages-per-bucket", params.get("max_pages_per_bucket"))
        self._add_value(command, "--delay", params.get("delay"))
        self._add_value(command, "--detail-delay", params.get("detail_delay"))
        self._add_value(command, "--page-settle", params.get("page_settle"))
        self._add_value(command, "--timeout", params.get("timeout"))
        self._add_value(command, "--challenge-wait", params.get("challenge_wait"))
        self._add_value(command, "--selenium-retries", params.get("selenium_retries"))
        self._add_value(command, "--proxy", params.get("proxy"))
        self._add_flag(command, "--resume", bool(params.get("resume")))
        self._add_flag(command, "--skip-access-challenges", bool(params.get("skip_access_challenges")))
        self._add_flag(command, "--keep-going", bool(params.get("keep_going")))
        self._add_flag(command, "--headed", bool(params.get("headed")))

    def _apply_qdrant_html(self, command: list[str], params: dict[str, Any]) -> None:
        self._add_value(command, "--collection", params.get("collection"))
        self._add_list(command, "--modes", params.get("modes", []))
        self._add_list(command, "--states", params.get("states", []))
        self._add_value(command, "--limit", params.get("limit"))
        self._add_value(command, "--delay", params.get("delay"))
        self._add_value(command, "--page-settle", params.get("page_settle"))
        self._add_value(command, "--timeout", params.get("timeout"))
        self._add_value(command, "--challenge-wait", params.get("challenge_wait"))
        self._add_value(command, "--selenium-retries", params.get("selenium_retries"))
        self._add_value(command, "--restart-every", params.get("restart_every"))
        self._add_value(command, "--proxy", params.get("proxy"))
        self._add_flag(command, "--resume", bool(params.get("resume")))
        self._add_flag(command, "--keep-going", bool(params.get("keep_going")))
        self._add_flag(command, "--headed", bool(params.get("headed")))


class JobRunner:
    def __init__(self, paths: AppPaths, store: StateStore) -> None:
        self.paths = paths
        self.store = store
        self._lock = threading.Lock()
        self._active_process: subprocess.Popen[str] | None = None
        self._active_job_id: str | None = None

    def active_job(self) -> dict[str, Any] | None:
        state = self.store.read_state()
        job_id = state.get("active_job_id")
        if not job_id:
            return None
        return self.store.get_job(job_id)

    def start_job(self, profile_key: str, command: list[str], params: dict[str, Any]) -> JobRecord:
        with self._lock:
            if self._active_process and self._active_process.poll() is None:
                raise RuntimeError("Another job is already running.")
            active_job = self.active_job()
            if active_job and active_job.get("status") in {"running", "stopping"}:
                raise RuntimeError("Another job is already running.")

            profile = PROFILES_BY_KEY[profile_key]
            job_id = uuid.uuid4().hex[:12]
            log_path = self.paths.logs_root / f"{job_id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            job = JobRecord(
                job_id=job_id,
                profile_key=profile_key,
                profile_name=profile.name,
                command=command,
                params=params,
                status="running",
                created_at=utc_now(),
                started_at=utc_now(),
                log_path=str(log_path),
            )
            self.store.upsert_job(job)
            state = self.store.read_state()
            state["active_job_id"] = job_id
            self.store.write_state(state)

            log_handle = log_path.open("w", encoding="utf-8")
            creationflags = 0
            if os.name == "nt":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
            process = subprocess.Popen(
                command,
                cwd=str(self.paths.repo_root),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=creationflags,
            )
            self._active_process = process
            self._active_job_id = job_id
            watcher = threading.Thread(
                target=self._watch_process,
                args=(job_id, process, log_handle),
                daemon=True,
            )
            watcher.start()
            return job

    def request_stop(self) -> bool:
        with self._lock:
            if not self._active_process or self._active_process.poll() is not None or not self._active_job_id:
                return False
            job = self.store.get_job(self._active_job_id)
            if not job:
                return False
            if os.name == "nt":
                self._active_process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                self._active_process.terminate()
            job["status"] = "stopping"
            job["stop_requested"] = True
            job["note"] = "Graceful stop requested."
            self.store.save_jobs(self._replace_job(job))
            return True

    def _replace_job(self, updated: dict[str, Any]) -> list[dict[str, Any]]:
        jobs = self.store.list_jobs()
        for index, job in enumerate(jobs):
            if job.get("job_id") == updated.get("job_id"):
                jobs[index] = updated
                break
        return jobs

    def _watch_process(
        self,
        job_id: str,
        process: subprocess.Popen[str],
        log_handle,
    ) -> None:
        exit_code = process.wait()
        log_handle.close()
        with self._lock:
            job = self.store.get_job(job_id)
            if job:
                job["exit_code"] = exit_code
                job["finished_at"] = utc_now()
                if job.get("status") == "stopping":
                    job["status"] = "stopped"
                else:
                    job["status"] = "succeeded" if exit_code == 0 else "failed"
                self.store.save_jobs(self._replace_job(job))
            state = self.store.read_state()
            if state.get("active_job_id") == job_id:
                state["active_job_id"] = None
                self.store.write_state(state)
            self._active_process = None
            self._active_job_id = None


class RecordExplorer:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    def profile_summaries(self) -> list[dict[str, Any]]:
        summaries = []
        for profile in PROFILE_DEFINITIONS:
            files = profile.resolve_output_files(self.paths.profiles_root)
            record_file = files.get("output")
            audit_file = files.get("audit_output")
            checkpoint_file = files.get("checkpoint")
            failed_file = files.get("failed_output")
            overflow_file = files.get("overflow_output")
            output_dir = files.get("output_dir")
            record_stats = self._record_stats(record_file)
            summaries.append(
                {
                    "profile": profile,
                    "record_count": record_stats["record_count"],
                    "audit_count": self._count_jsonl_rows(audit_file) if audit_file else 0,
                    "failed_count": self._count_csv_rows(failed_file) if failed_file else 0,
                    "overflow_count": self._count_csv_rows(overflow_file) if overflow_file else 0,
                    "html_file_count": self._count_html_files(output_dir) if output_dir else 0,
                    "checkpoint": self._read_checkpoint(checkpoint_file) if checkpoint_file else None,
                    "record_stats": record_stats,
                    "sample_records": self._sample_records(record_file, 3) if record_file else [],
                    "updated_at": self._latest_timestamp(files.values()),
                }
            )
        return summaries

    def list_records(self, profile_key: str, filters: dict[str, str], limit: int = 200) -> list[dict[str, Any]]:
        profile = PROFILES_BY_KEY[profile_key]
        output_path = profile.resolve_output_files(self.paths.profiles_root).get("output")
        if not output_path or not output_path.exists():
            return []
        results: list[dict[str, Any]] = []
        query = filters.get("q", "").strip().lower()
        state_filter = filters.get("state", "").strip().lower()
        mode_filter = filters.get("mode", "").strip().lower()
        suburb_filter = filters.get("suburb", "").strip().lower()
        postcode_filter = filters.get("postcode", "").strip().lower()
        with output_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if state_filter and state_filter not in str(record.get("state_slug", "")).lower():
                    continue
                mode_value = str(record.get("mode") or record.get("status") or record.get("listing_type") or "").lower()
                if mode_filter and mode_filter not in mode_value:
                    continue
                if suburb_filter and suburb_filter not in str(record.get("suburb", "")).lower():
                    continue
                if postcode_filter and postcode_filter not in str(record.get("postcode", "")).lower():
                    continue
                haystack = " ".join(
                    [
                        str(record.get("address", "")),
                        str(record.get("url", "")),
                        str(record.get("listing_key", "")),
                        str(record.get("listing_id", "")),
                    ]
                ).lower()
                if query and query not in haystack:
                    continue
                record["_profile_key"] = profile.key
                record["_html_path"] = self._find_html_path(profile, record)
                results.append(record)
                if len(results) >= limit:
                    break
        return results

    def read_log_tail(self, log_path: str, max_lines: int = 120) -> list[str]:
        path = Path(log_path)
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        return lines[-max_lines:]

    def structured_progress(self, job: dict[str, Any] | None) -> dict[str, Any]:
        if not job:
            return {
                "current_state": None,
                "current_suburb_postcode": None,
                "current_page": None,
                "total_saved": 0,
                "total_results": None,
                "qdrant_inserted": None,
                "failed_count": 0,
                "last_checkpoint": None,
                "latest_log_line": None,
            }

        params = job.get("params", {})
        outputs = params.get("resolved_outputs", {})
        checkpoint = self._read_checkpoint(Path(outputs["checkpoint"])) if outputs.get("checkpoint") else None
        failed_count = self._count_csv_rows(Path(outputs["failed_output"])) if outputs.get("failed_output") else 0
        record_count = self._count_jsonl_rows(Path(outputs["output"])) if outputs.get("output") else 0
        log_lines = self.read_log_tail(job.get("log_path", ""), max_lines=80)
        parsed = self._parse_progress_from_logs(log_lines)

        checkpoint_state = None
        checkpoint_location = None
        checkpoint_page = None
        if checkpoint:
            checkpoint_state = checkpoint.get("state_slug")
            suburb = checkpoint.get("suburb")
            postcode = checkpoint.get("postcode")
            if suburb or postcode:
                checkpoint_location = f"{suburb or ''}-{postcode or ''}".strip("-") or None
            checkpoint_page = checkpoint.get("page")

        return {
            "current_state": parsed.get("current_state") or checkpoint_state,
            "current_suburb_postcode": parsed.get("current_suburb_postcode") or checkpoint_location,
            "current_page": parsed.get("current_page") or checkpoint_page,
            "total_saved": parsed.get("total_saved") if parsed.get("total_saved") is not None else record_count,
            "total_results": parsed.get("total_results") or (checkpoint.get("total_results") if checkpoint else None),
            "qdrant_inserted": parsed.get("qdrant_inserted"),
            "failed_count": failed_count,
            "last_checkpoint": checkpoint,
            "latest_log_line": log_lines[-1] if log_lines else None,
        }

    def profile_dataset_detail(self, profile_key: str) -> dict[str, Any]:
        profile = PROFILES_BY_KEY[profile_key]
        files = profile.resolve_output_files(self.paths.profiles_root)
        record_file = files.get("output")
        audit_file = files.get("audit_output")
        failed_file = files.get("failed_output")
        overflow_file = files.get("overflow_output")
        output_dir = files.get("output_dir")
        return {
            "profile": profile,
            "record_stats": self._record_stats(record_file),
            "audit_count": self._count_jsonl_rows(audit_file) if audit_file else 0,
            "failed_count": self._count_csv_rows(failed_file) if failed_file else 0,
            "overflow_count": self._count_csv_rows(overflow_file) if overflow_file else 0,
            "html_file_count": self._count_html_files(output_dir) if output_dir else 0,
            "checkpoint": self._read_checkpoint(files.get("checkpoint")),
            "sample_records": self._sample_records(record_file, 10) if record_file else [],
            "files": {name: str(path) for name, path in files.items()},
        }

    def _count_jsonl_rows(self, path: Path | None) -> int:
        if not path or not path.exists():
            return 0
        count = 0
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    count += 1
        return count

    def _count_csv_rows(self, path: Path | None) -> int:
        if not path or not path.exists():
            return 0
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            rows = list(reader)
        if not rows:
            return 0
        return max(0, len(rows) - 1)

    def _count_html_files(self, path: Path | None) -> int:
        if not path or not path.exists():
            return 0
        return sum(1 for _ in path.rglob("*.html"))

    def _read_checkpoint(self, path: Path | None) -> dict[str, Any] | None:
        if not path or not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None

    def _latest_timestamp(self, paths: Any) -> str | None:
        existing = [path.stat().st_mtime for path in paths if Path(path).exists()]
        if not existing:
            return None
        latest = max(existing)
        return datetime.fromtimestamp(latest, timezone.utc).isoformat()

    def _record_stats(self, path: Path | None) -> dict[str, Any]:
        stats = {
            "record_count": 0,
            "states": {},
            "modes": {},
            "suburbs": {},
            "postcodes": {},
            "latest_record_at": None,
            "top_states": [],
            "top_modes": [],
            "top_suburbs": [],
            "top_postcodes": [],
        }
        if not path or not path.exists():
            return stats
        latest_value = None
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                stats["record_count"] += 1
                state_value = str(record.get("state_slug") or record.get("state_code") or "unknown").strip() or "unknown"
                mode_value = str(record.get("status") or record.get("mode") or record.get("listing_type") or "unknown").strip() or "unknown"
                suburb_value = str(record.get("suburb") or "").strip()
                postcode_value = str(record.get("postcode") or "").strip()
                stats["states"][state_value] = stats["states"].get(state_value, 0) + 1
                stats["modes"][mode_value] = stats["modes"].get(mode_value, 0) + 1
                if suburb_value:
                    stats["suburbs"][suburb_value] = stats["suburbs"].get(suburb_value, 0) + 1
                if postcode_value:
                    stats["postcodes"][postcode_value] = stats["postcodes"].get(postcode_value, 0) + 1
                collected_at = record.get("collected_at")
                if isinstance(collected_at, str) and collected_at:
                    if latest_value is None or collected_at > latest_value:
                        latest_value = collected_at
        stats["latest_record_at"] = latest_value
        stats["top_states"] = self._top_items(stats["states"], 5)
        stats["top_modes"] = self._top_items(stats["modes"], 5)
        stats["top_suburbs"] = self._top_items(stats["suburbs"], 5)
        stats["top_postcodes"] = self._top_items(stats["postcodes"], 5)
        return stats

    def _sample_records(self, path: Path | None, limit: int) -> list[dict[str, Any]]:
        if not path or not path.exists():
            return []
        samples: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                samples.append(record)
                if len(samples) >= limit:
                    break
        return samples

    def _top_items(self, values: dict[str, int], limit: int) -> list[tuple[str, int]]:
        return sorted(values.items(), key=lambda item: (-item[1], item[0]))[:limit]

    def _parse_progress_from_logs(self, lines: list[str]) -> dict[str, Any]:
        progress = {
            "current_state": None,
            "current_suburb_postcode": None,
            "current_page": None,
            "total_saved": None,
            "total_results": None,
            "qdrant_inserted": None,
        }
        page_patterns = [
            re.compile(r"^\[(?P<index>\d+)/(?P<total>\d+)\]\s+(?P<state>[a-z\-]+)/(?P<location>[a-z0-9\-]+)\s+page=(?P<page>\d+)", re.IGNORECASE),
            re.compile(r"^\[(?P<mode>[a-z_]+)/(?P<label>[^\]]+)\]\s+Fetch pages:", re.IGNORECASE),
            re.compile(r"^\[(?P<mode>[a-z_]+)/(?P<label>[^\]]+)\]\s+Skip completed target", re.IGNORECASE),
            re.compile(r"^\[(?P<mode>[a-z_]+)/(?P<state>[a-z\-]+)\]\s+(?P<page>\d+)\s", re.IGNORECASE),
        ]
        total_patterns = [
            re.compile(r"total=(?P<total>\d+)", re.IGNORECASE),
            re.compile(r"total_saved=(?P<total>\d+)", re.IGNORECASE),
            re.compile(r"Saved (?P<total>\d+)\s", re.IGNORECASE),
            re.compile(r"Saved=(?P<total>\d+)", re.IGNORECASE),
            re.compile(r"saved=(?P<total>\d+)", re.IGNORECASE),
        ]
        target_patterns = [
            re.compile(r"total_results=(?P<target>\d+)", re.IGNORECASE),
        ]
        qdrant_patterns = [
            re.compile(r"qdrant=(?P<qdrant>\d+)", re.IGNORECASE),
        ]

        for line in reversed(lines):
            if progress["current_state"] is None or progress["current_page"] is None:
                for pattern in page_patterns:
                    match = pattern.search(line)
                    if not match:
                        continue
                    if match.groupdict().get("state"):
                        progress["current_state"] = match.group("state")
                    if match.groupdict().get("location"):
                        progress["current_suburb_postcode"] = match.group("location")
                    if match.groupdict().get("label") and progress["current_suburb_postcode"] is None:
                        progress["current_suburb_postcode"] = match.group("label")
                    if match.groupdict().get("page"):
                        progress["current_page"] = int(match.group("page"))
                    break
            if progress["total_saved"] is None:
                for pattern in total_patterns:
                    match = pattern.search(line)
                    if match:
                        progress["total_saved"] = int(match.group("total"))
                        break
            if progress["total_results"] is None:
                for pattern in target_patterns:
                    match = pattern.search(line)
                    if match:
                        progress["total_results"] = int(match.group("target"))
                        break
            if progress["qdrant_inserted"] is None:
                for pattern in qdrant_patterns:
                    match = pattern.search(line)
                    if match:
                        progress["qdrant_inserted"] = int(match.group("qdrant"))
                        break
            if all(value is not None for value in [progress["current_state"], progress["current_page"], progress["total_saved"]]):
                break
        return progress

    def _find_html_path(self, profile: RunProfile, record: dict[str, Any]) -> str | None:
        files = profile.resolve_output_files(self.paths.profiles_root)
        output_dir = files.get("output_dir")
        if not output_dir or not output_dir.exists():
            return None
        listing_id = str(record.get("listing_id") or record.get("listing_key") or "").strip()
        if not listing_id:
            url = str(record.get("url", ""))
            listing_id = url.rstrip("/").split("-")[-1] if url else ""
        if not listing_id:
            return None
        matches = list(output_dir.rglob(f"*{listing_id}*.html"))
        if not matches:
            return None
        return str(matches[0])
