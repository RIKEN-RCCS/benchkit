"""Flat evidence snapshot rows for operator review and CSV export."""

from __future__ import annotations

import os
from utils.storage_files import list_names
from datetime import datetime, timezone
from typing import Any

from utils.node_hours import extract_timestamp_from_filename
from utils.public_reuse import has_public_input_info, has_public_source_info
from utils.result_file import get_file_confidential_tags
from utils.result_records import (
    format_result_timestamp,
    load_result_json,
    summarize_result_quality,
)


EVIDENCE_SNAPSHOT_CSV_COLUMNS = [
    "snapshot_time",
    "benchkit_commit",
    "code",
    "system",
    "configured",
    "configured_status",
    "latest_result_time",
    "latest_result_exp",
    "latest_result_status",
    "profiled",
    "latest_profile_time",
    "estimated",
    "latest_estimate_time",
    "estimate_applicability",
    "source_status",
    "input_status",
    "build_cache_status",
    "public_result_available",
    "latest_public_packet_file",
    "latest_public_packet_time",
    "reuse_package_status",
    "public_packet_status",
    "public_packet_next_action",
    "next_action",
    "missing_reason",
]


def build_evidence_snapshot(
    received_dir: str,
    estimated_dir: str,
    *,
    benchkit_commit: str = "",
    generated_at: datetime | str | None = None,
    app_support_rows: list[dict[str, Any]] | None = None,
    selection=None,
    record_source=None,
) -> dict[str, Any]:
    """Build release-review evidence rows without exposing site-local values."""
    snapshot_time = _format_snapshot_time(generated_at)
    if selection and app_support_rows is not None:
        app_support_rows = [dict(row, systems={name: value for name, value in row['systems'].items()
            if not selection['system'] or name == selection['system']})
            for row in app_support_rows if not selection['code'] or row['app'] == selection['code']]

    rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    if app_support_rows is not None:
        _merge_configured_rows(rows_by_key, app_support_rows, snapshot_time, benchkit_commit)
    _merge_latest_results(rows_by_key, received_dir, snapshot_time, benchkit_commit, selection=selection, record_source=record_source)
    _merge_latest_estimates(rows_by_key, estimated_dir, snapshot_time, benchkit_commit, selection=selection, record_source=record_source)
    if app_support_rows is None:
        # Keep the CSV fields without interpreting absent configuration as disabled.
        for row in rows_by_key.values():
            row.update(configured="unknown", configured_status="not evaluated")

    rows = [
        _finalize_missing_reason(row)
        for _key, row in sorted(
            rows_by_key.items(),
            key=lambda item: (item[0][0].lower(), item[0][1].lower()),
        )
        if not selection or ((not selection['code'] or _key[0] == selection['code'])
                             and (not selection['system'] or _key[1] == selection['system']))
    ]
    return {
        "generated_at": snapshot_time,
        "benchkit_commit": benchkit_commit,
        "columns": EVIDENCE_SNAPSHOT_CSV_COLUMNS,
        "rows": rows,
        "summary": {
            "row_count": len(rows),
            "configured_count": sum(1 for row in rows if row["configured"] == "yes"),
            "partial_count": sum(1 for row in rows if row["configured"] == "partial"),
            "result_count": sum(1 for row in rows if row["latest_result_status"] != "missing"),
            "profiled_count": sum(1 for row in rows if row["profiled"] == "yes"),
            "estimated_count": sum(1 for row in rows if row["estimated"] == "yes"),
            "public_result_count": sum(1 for row in rows if row["public_result_available"] == "yes"),
            "public_packet_available_count": sum(
                1 for row in rows if row["latest_public_packet_file"]
            ),
            "public_packet_eligible_count": sum(
                1 for row in rows if row["public_packet_status"] == "eligible"
            ),
            "reuse_package_complete_count": sum(
                1 for row in rows if row["reuse_package_status"] == "complete"
            ),
        },
    }


def _merge_configured_rows(
    rows_by_key: dict[tuple[str, str], dict[str, Any]],
    app_support_rows: list[dict[str, Any]],
    snapshot_time: str,
    benchkit_commit: str,
) -> None:
    for app_row in app_support_rows:
        code = _clean(app_row.get("app"))
        if not code:
            continue
        systems = app_row.get("systems")
        if not isinstance(systems, dict):
            continue
        for system, item in systems.items():
            if not isinstance(item, dict):
                continue
            status = _clean(item.get("status"))
            if status == "not_listed":
                continue
            row = _ensure_row(rows_by_key, code, _clean(system), snapshot_time, benchkit_commit)
            if status == "enabled":
                row["configured"] = "yes"
                row["configured_status"] = "enabled and implemented"
            elif status == "enabled_partial":
                row["configured"] = "partial"
                row["configured_status"] = "enabled but script support incomplete"
            elif status == "configured_off":
                row["configured"] = "off"
                row["configured_status"] = "configured off"


def _merge_latest_results(
    rows_by_key: dict[tuple[str, str], dict[str, Any]],
    received_dir: str,
    snapshot_time: str,
    benchkit_commit: str,
    *, selection=None, record_source=None,
) -> None:
    records = _evidence_records(record_source, received_dir, 'result_', selection)
    for record in records:
        data = record["data"]
        if "FOM" not in data or "system" not in data:
            continue
        code = _clean(data.get("code")) or "unknown"
        system = _clean(data.get("system")) or "unknown"
        row = _ensure_row(rows_by_key, code, system, snapshot_time, benchkit_commit)

        evidence = record.get('evidence')
        public_source_available = evidence['public_source'] if evidence else has_public_source_info(data.get('source_info'))
        public_input_available = evidence['public_input'] if evidence else has_public_input_info(
            data.get('input_info'), public_source_available, result=data)
        public_result_available = evidence['public'] if evidence else not get_file_confidential_tags(record['filename'], received_dir)
        if public_result_available and public_source_available and public_input_available:
            packet_sort_key = row.get("_latest_public_packet_sort_key")
            if packet_sort_key is None or packet_sort_key < record["sort_key"]:
                row.update(
                    {
                        "_latest_public_packet_sort_key": record["sort_key"],
                        "latest_public_packet_file": record["filename"],
                        "latest_public_packet_time": record["timestamp"],
                    }
                )

        current_sort_key = row.get("_result_sort_key")
        if current_sort_key is not None and current_sort_key >= record["sort_key"]:
            continue

        quality = summarize_result_quality(data) if evidence is None else None
        has_profile_data = _has_profile_data(data)
        row.update(
            {
                "_result_sort_key": record["sort_key"],
                "_public_source_available": public_source_available,
                "_public_input_available": public_input_available,
                "latest_result_file": record["filename"],
                "latest_result_time": record["timestamp"],
                "latest_result_exp": _clean(data.get("Exp")) or "-",
                "latest_result_status": evidence['level'] if evidence else quality['level'],
                "profiled": "yes" if has_profile_data else "no",
                "latest_profile_time": record["timestamp"] if has_profile_data else "-",
                "source_status": "tracked" if (evidence['source_complete'] if evidence else quality['stats'].get('source_info_complete')) else "incomplete",
                "input_status": (evidence['input_label'] if evidence else quality['stats'].get('input_info_label')) or 'None',
                "build_cache_status": _build_cache_status(data.get("build_cache")),
                "public_result_available": "yes" if public_result_available else "no",
            }
        )


def _merge_latest_estimates(
    rows_by_key: dict[tuple[str, str], dict[str, Any]],
    estimated_dir: str,
    snapshot_time: str,
    benchkit_commit: str,
    *, selection=None, record_source=None,
) -> None:
    for record in _evidence_records(record_source, estimated_dir, 'estimate_', selection):
        data = record["data"]
        code = _clean(data.get("code")) or "unknown"
        exp = _clean(data.get("exp")) or "-"
        estimate_metadata = data.get("estimate_metadata")
        estimate_metadata = estimate_metadata if isinstance(estimate_metadata, dict) else {}
        estimate_time = _clean(estimate_metadata.get("estimation_result_timestamp")) or record["timestamp"]
        applicability = data.get("applicability")
        applicability = applicability if isinstance(applicability, dict) else {}
        applicability_status = _clean(applicability.get("status")) or "unknown"

        for system in _estimate_evidence_systems(data):
            row = rows_by_key.get((code, system))
            if row is None:
                continue
            current_sort_key = row.get("_estimate_sort_key")
            if current_sort_key is not None and current_sort_key >= record["sort_key"]:
                continue
            row.update(
                {
                    "_estimate_sort_key": record["sort_key"],
                    "latest_estimate_file": record["filename"],
                    "latest_estimate_time": estimate_time,
                    "estimated": "yes",
                    "estimate_applicability": applicability_status,
                }
            )
            if row["latest_result_exp"] == "-":
                row["latest_result_exp"] = exp


def _evidence_records(source, directory, prefix, selection):
    if source is None:
        return _load_json_records(directory, prefix=prefix, selection=selection)
    return (dict(record, timestamp=record['timestamp_label'])
            for record in source.records(directory, prefix=prefix, selection=selection))


def _load_json_records(directory: str, *, prefix: str, selection=None) -> list[dict[str, Any]]:
    from utils.report_selection import selected_data, selected_filename
    try:
        filenames = [
            filename
            for filename in list_names(directory)
            if filename.startswith(prefix) and filename.endswith(".json")
        ]
    except OSError:
        filenames = []

    records = []
    for filename in filenames:
        if not selected_filename(filename, selection):
            continue
        data = load_result_json(filename, directory)
        if not isinstance(data, dict):
            continue
        if not selected_data(data, selection):
            continue
        sort_key = extract_timestamp_from_filename(filename) or datetime.min
        records.append(
            {
                "filename": filename,
                "data": data,
                "sort_key": sort_key,
                "timestamp": format_result_timestamp(filename),
            }
        )
    records.sort(key=lambda record: (record["sort_key"], record["filename"]), reverse=True)
    return records


def _ensure_row(
    rows_by_key: dict[tuple[str, str], dict[str, Any]],
    code: str,
    system: str,
    snapshot_time: str,
    benchkit_commit: str,
) -> dict[str, Any]:
    key = (code, system)
    if key not in rows_by_key:
        rows_by_key[key] = {
            "snapshot_time": snapshot_time,
            "benchkit_commit": benchkit_commit or "-",
            "code": code,
            "system": system,
            "configured": "no",
            "configured_status": "not listed",
            "latest_result_file": "",
            "latest_result_time": "-",
            "latest_result_exp": "-",
            "latest_result_status": "missing",
            "profiled": "no",
            "latest_profile_time": "-",
            "latest_estimate_file": "",
            "estimated": "no",
            "latest_estimate_time": "-",
            "estimate_applicability": "-",
            "source_status": "not tracked",
            "input_status": "None",
            "build_cache_status": "not recorded",
            "public_result_available": "no",
            "latest_public_packet_file": "",
            "latest_public_packet_time": "-",
            "reuse_package_status": "not ready",
            "public_packet_status": "not exportable",
            "public_packet_next_action": "Trigger a benchmark run",
            "next_action": "",
            "missing_reason": "",
            "_public_source_available": False,
            "_public_input_available": False,
        }
    return rows_by_key[key]


def _finalize_missing_reason(row: dict[str, Any]) -> dict[str, Any]:
    reasons = []
    if row["configured"] == "no":
        reasons.append("not configured")
    elif row["configured"] == "partial":
        reasons.append("script support incomplete")
    elif row["configured"] == "off":
        reasons.append("configured off")
    if row["latest_result_status"] == "missing":
        reasons.append("no result")
    if row["profiled"] == "no":
        reasons.append("no profile")
    if row["estimated"] == "no":
        reasons.append("no estimate")
    if row["source_status"] != "tracked":
        reasons.append("source incomplete")
    if row["input_status"] == "None":
        reasons.append("input not declared")

    public_packet_status = _public_packet_status(row)
    public_packet_next_action = _public_packet_next_action(row)
    reuse_package_status = _reuse_package_status(row, public_packet_status)

    cleaned = {
        key: value
        for key, value in row.items()
        if not key.startswith("_")
    }
    cleaned["reuse_package_status"] = reuse_package_status
    cleaned["public_packet_status"] = public_packet_status
    cleaned["public_packet_next_action"] = public_packet_next_action
    cleaned["missing_reason"] = "; ".join(reasons) if reasons else "none"
    cleaned["next_action"] = _next_action(cleaned)
    return cleaned


def _next_action(row: dict[str, Any]) -> str:
    if row["configured"] == "no":
        return "Decide whether to add this app/system condition"
    if row["configured"] == "partial":
        return "Complete app adapter scripts"
    if row["configured"] == "off":
        return "Confirm whether this condition should stay disabled"
    if row["latest_result_status"] == "missing":
        return "Trigger a benchmark run"
    if row["source_status"] != "tracked":
        return "Record source provenance"
    if row["input_status"] == "None":
        return "Declare input metadata"
    if row["profiled"] == "no":
        return "Collect profile data if needed"
    if row["estimated"] == "no":
        return "Run estimation if applicable"
    if row["public_result_available"] == "no":
        return "Review publication eligibility"
    return "Ready for review"


def _has_profile_data(data: dict[str, Any]) -> bool:
    profile_data = data.get("profile_data")
    return isinstance(profile_data, dict) and bool(profile_data)


def _reuse_package_status(row: dict[str, Any], public_packet_status: str) -> str:
    if row["configured"] in {"no", "partial", "off"}:
        return "not configured"
    if (
        row["latest_result_status"] == "missing"
        or row["source_status"] != "tracked"
        or row["input_status"] == "None"
    ):
        return "needs evidence"
    if public_packet_status != "eligible":
        return "needs public evidence"
    if row["profiled"] == "yes" and row["estimated"] == "yes":
        return "complete"
    return "public packet eligible"


def _public_packet_status(row: dict[str, Any]) -> str:
    if row["configured"] in {"no", "partial", "off"}:
        return "needs configuration"
    if row["latest_result_status"] == "missing":
        return "not exportable"
    if row["public_result_available"] != "yes":
        return "not exportable"
    if not row.get("_public_source_available"):
        return "needs public source"
    if not row.get("_public_input_available"):
        return "needs public input"
    return "eligible"


def _public_packet_next_action(row: dict[str, Any]) -> str:
    if row["configured"] == "no":
        return "Decide whether to add this app/system condition"
    if row["configured"] == "partial":
        return "Complete app adapter scripts"
    if row["configured"] == "off":
        return "Confirm whether this condition should stay disabled"
    if row["latest_result_status"] == "missing":
        return "Trigger a benchmark run"
    if row["public_result_available"] != "yes":
        return "Review publication eligibility"
    if not row.get("_public_source_available"):
        return "Record public source provenance"
    if row["input_status"] == "None":
        return "Declare public input binding"
    if not row.get("_public_input_available"):
        return "Record public input binding"
    return "Review public reuse packet"


def _build_cache_status(build_cache: Any) -> str:
    if not isinstance(build_cache, dict) or not build_cache:
        return "not recorded"
    status = _clean(build_cache.get("status")) or "unknown"
    if build_cache.get("stored") is True:
        return f"{status} stored"
    return status


def _estimate_evidence_systems(data: dict[str, Any]) -> list[str]:
    """Return systems that can own Evidence Snapshot rows for an estimate."""
    systems = []

    def add_system(value: Any) -> None:
        system = _clean(value)
        if system and system not in systems:
            systems.append(system)

    current = data.get("current_system")
    if isinstance(current, dict):
        add_system(current.get("system"))
        benchmark = current.get("benchmark")
        if isinstance(benchmark, dict):
            add_system(benchmark.get("system"))

    future = data.get("future_system")
    if isinstance(future, dict):
        # future_system.system may be an abstract target, so use its measured baseline.
        benchmark = future.get("benchmark")
        if isinstance(benchmark, dict):
            add_system(benchmark.get("system"))

    return systems


def _format_snapshot_time(value: datetime | str | None) -> str:
    if isinstance(value, str):
        return value
    timestamp = value or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any) -> str:
    return str(value or "").strip()
