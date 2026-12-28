"""Admin routes for user management and invitation handling."""

from functools import wraps

from datetime import UTC, date, datetime
import json
import logging
import os
import re
import sqlite3

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from utils.admin_policy import is_valid_email, parse_affiliations
from utils.audit_logging import audit_event
from utils.budget_profile_binding import (
    build_profile_execution_plan, configured_registry, current_actor, has_budget_binding,
    selection_fingerprint, require_budget_pipeline_capability,
)
from utils.budget_registry import RegistryError
from utils.encrypted_sqlite import EncryptedDatabaseError
from utils.execution_profiles import (
    ExecutionProfileStore,
    load_execution_profiles,
    normalize_profile,
    normalize_trigger_definition,
)
from utils.gitlab_pipeline import (
    GitLabPipelinePlan,
    configured_gitlab_targets,
    configured_gitlab_trigger_token,
    profile_scope_csv,
    submit_pipeline_plan,
)
from utils.benchpark import parse_benchpark_profile_form, benchpark_manual_errors
from utils.rate_limit import rate_limited
from utils.execution_history import (
    can_lookup_execution_results, execution_result_links, list_execution_history, summarize_execution_history,
)
from utils.user_store import get_user_store

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")
profile_requests_bp = Blueprint(
    "profile_requests",
    __name__,
    url_prefix="/execution-profile-requests",
)


def _add_no_store_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


def _render_users_page(invitation_url=None):
    store = get_user_store()
    all_users = store.list_users()
    for user in all_users:
        user["has_totp"] = store.has_totp_secret(user["email"])
    return render_template("admin_users.html", users=all_users, invitation_url=invitation_url)


def _admin_rate_key(_request):
    """Return the session-scoped admin rate-limit key."""
    return f"admin:{session.get('user_email', 'anon')}"


def _allowed_affiliations():
    """Return the configured affiliation allowlist, if one is enforced."""
    return current_app.config.get("ALLOWED_AFFILIATIONS")


def _parse_requested_affiliations():
    """Parse submitted affiliations and flash an error for invalid values."""
    affiliations_raw = request.form.get("affiliations", "").strip()
    affiliations, invalid = parse_affiliations(affiliations_raw, _allowed_affiliations())
    if invalid:
        audit_event(
            "admin_affiliation_rejected",
            actor=session.get("user_email"),
            result="failure",
            level=logging.WARNING,
            details={"invalid_affiliation_count": len(invalid)},
        )
        flash(f"Invalid affiliations: {', '.join(sorted(invalid))}.")
        return None
    return affiliations


def _split_form_list(value):
    """Parse a comma/newline separated form value into a list of strings."""
    items = []
    for chunk in value.replace("\n", ",").split(","):
        text = chunk.strip()
        if text:
            items.append(text)
    return items


def _parse_execution_profile_form():
    """Return a raw execution profile object from the submitted admin form."""
    errors = []
    metadata = parse_benchpark_profile_form(request.form)
    code = _split_form_list(request.form.get("code", ""))
    system = _split_form_list(request.form.get("system", ""))
    allocation_project_id = request.form.get("allocation_project_id", "").strip()
    if allocation_project_id and current_app.config.get("BUDGET_REGISTRY_DB_PATH"):
        errors.append("Select a Budget instead of entering an allocation")
    if current_app.config.get("BUDGET_REGISTRY_DB_PATH") and not metadata.get("pipeline", {}).get("backend") == "benchpark":
        metadata["execution_mode"] = "budget"
    if allocation_project_id and len(system) != 1:
        system_label = ", ".join(system) if system else "none"
        errors.append(
            "allocation_project_id requires exactly one system; "
            f"got {len(system)} ({system_label}). "
            "Split the profile per system or keep only one system in this profile."
        )
    actor = session.get("user_email", "")
    raw_profile = {
        "id": request.form.get("id", "").strip(),
        "display_name": request.form.get("id", "").strip(),
        "enabled": True,
        "status": request.form.get("status", "").strip(),
        "owner": "",
        "purpose": "",
        "activity": request.form.get("activity", "").strip(),
        "code": code,
        "system": system,
        "exp": _split_form_list(request.form.get("exp", "")),
        "allocation_project_id": allocation_project_id,
        "scheduler_extra_args": "",
        "visibility": "",
        "valid_from": request.form.get("valid_from", "").strip(),
        "valid_until": request.form.get("valid_until", "").strip(),
        "created_by": request.form.get("created_by", "").strip() or actor,
        "metadata_json": metadata,
    }
    return raw_profile, errors


def _profile_request_slug(*parts):
    text = "-".join(part for part in (str(item).strip() for item in parts) if part)
    text = re.sub(r"[^A-Za-z0-9_.:-]+", "-", text).strip("-")
    return text[:128] or "execution-profile-request"


def _parse_execution_profile_request_form():
    """Return applicant-owned request data as a draft profile payload."""
    errors = []
    code = _split_form_list(request.form.get("code", ""))
    system = _split_form_list(request.form.get("system", ""))
    if not code:
        errors.append("code is required")
    if not system:
        errors.append("system is required")

    activity = request.form.get("activity", "").strip()
    profile_id = request.form.get("profile_id", "").strip() or _profile_request_slug(
        activity,
        code[0] if code else "",
        system[0] if system else "",
    )
    actor = session.get("user_email", "")
    metadata = {
        "note": request.form.get("note", "").strip(),
        "desired_schedule": request.form.get("desired_schedule", "").strip(),
        "desired_watch_target": request.form.get("desired_watch_target", "").strip(),
    }
    raw_profile = {
        "id": profile_id,
        "display_name": profile_id,
        "enabled": True,
        "status": "draft",
        "owner": "",
        "purpose": metadata["note"],
        "activity": activity,
        "code": code,
        "system": system,
        "exp": _split_form_list(request.form.get("exp", "")),
        "allocation_project_id": "",
        "scheduler_extra_args": "",
        "visibility": "",
        "valid_from": "",
        "valid_until": "",
        "created_by": actor,
        "metadata_json": metadata,
    }
    return raw_profile, errors


def _profile_request_note_metadata(
    note: str,
    *,
    desired_schedule: str = "",
    desired_watch_target: str = "",
) -> dict:
    return {
        "note": note.strip(),
        "desired_schedule": desired_schedule.strip(),
        "desired_watch_target": desired_watch_target.strip(),
    }


def _profile_request_followup_metadata(
    source_profile: dict,
    *,
    note: str,
    desired_schedule: str = "",
    desired_watch_target: str = "",
    preserve_profile_metadata: bool = False,
) -> dict:
    source_metadata = source_profile.get("metadata_json") or {}
    metadata = (
        dict(source_metadata)
        if preserve_profile_metadata and isinstance(source_metadata, dict)
        else {}
    )
    metadata.pop("request_note", None)
    desired_schedule = desired_schedule.strip()
    desired_watch_target = desired_watch_target.strip()
    if desired_schedule:
        metadata["desired_schedule"] = desired_schedule
    if desired_watch_target:
        metadata["desired_watch_target"] = desired_watch_target
    request_note = note.strip()
    if request_note:
        metadata["request_note"] = request_note
    return metadata


def _parse_trigger_definition_form():
    """Return a raw trigger definition object from the submitted admin form."""
    actor = session.get("user_email", "")
    return {
        "id": request.form.get("id", "").strip(),
        "name": request.form.get("id", "").strip(),
        "trigger_type": request.form.get("trigger_type", "").strip(),
        "profile_id": request.form.get("profile_id", "").strip(),
        "enabled": request.form.get("enabled", "on") == "on",
        "gitlab_target": request.form.get("gitlab_target", "").strip(),
        "target_ref": request.form.get("target_ref", "").strip(),
        "cron_expr": request.form.get("cron_expr", "").strip(),
        "timezone": request.form.get("timezone", "").strip(),
        "watch_kind": request.form.get("watch_kind", "").strip(),
        "watch_targets": _split_form_list(request.form.get("watch_targets", "")),
        "match_mode": request.form.get("match_mode", "").strip(),
        "created_by": actor,
    }


def _parse_bool_form(name):
    return request.form.get(name) == "on"


def _profile_request_status_filter():
    selected = request.args.get("status", "open").strip()
    options = {
        "open": ("submitted", "changes_requested"),
        "submitted": ("submitted",),
        "changes_requested": ("changes_requested",),
        "approved": ("approved",),
        "rejected": ("rejected",),
        "cancelled": ("cancelled",),
        "all": None,
    }
    if selected not in options:
        selected = "open"
    return selected, options[selected]


def _default_trigger_ref():
    path = request.path or ""
    return "develop" if path.startswith(("/dev/", "/dev2/")) else "main"


def _portal_result_server_url():
    configured = os.environ.get("RESULT_SERVER_PUBLIC_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    path = request.path or ""
    prefix = path.split("/admin/", 1)[0] if "/admin/" in path else ""
    if prefix.endswith("/console"):
        prefix = prefix[: -len("/console")]
    if prefix == "/admin":
        prefix = ""
    return f"{request.url_root.rstrip('/')}{prefix}"


def _profile_filter_options():
    return [
        ("all", "All"),
        ("approved", "Approved"),
        ("draft", "Draft"),
        ("paused", "Paused"),
        ("retired", "Retired"),
        ("inactive", "Inactive"),
        ("expired", "Expired"),
    ]


def _profile_is_expired(profile):
    valid_until = profile.get("valid_until", "")
    return bool(valid_until and valid_until < datetime.now(UTC).date().isoformat())


def _profile_matches_filter(profile, selected_filter):
    if selected_filter == "all":
        return True
    if selected_filter == "inactive":
        return (
            not profile.get("enabled", True)
            or profile.get("status") in {"paused", "retired"}
        )
    if selected_filter == "expired":
        return _profile_is_expired(profile)
    return profile.get("status") == selected_filter


def _list_trigger_definitions(db_path):
    try:
        return ExecutionProfileStore(db_path).list_trigger_definitions()
    except sqlite3.Error as exc:
        flash(f"Trigger definitions could not be loaded: {exc}")
        return []


def _history_filters():
    filters = {
        key: request.args.get("history_" + key, "").strip() if request.method == "GET" else ""
        for key in ("profile_id", "trigger_id", "status", "since", "until")
    }
    if any(len(value) > 128 for value in filters.values()):
        abort(400, "History filter is too long")
    for key in ("since", "until"):
        value = filters[key]
        if value:
            try:
                valid = date.fromisoformat(value).isoformat() == value
            except ValueError:
                valid = False
            if not valid:
                abort(400, "History dates must use YYYY-MM-DD")
    if filters["since"] and filters["until"] and filters["since"] > filters["until"]:
        abort(400, "History start date must not follow end date")
    return filters


def _history_result_summaries(runs, pipeline_projects=None, *, resolve_results=True):
    links, available = {}, True
    if resolve_results:
        try:
            links = execution_result_links(
                current_app.config.get("RECEIVED_DIR", ""), runs,
                pipeline_projects=pipeline_projects,
            )
        except OSError:
            available = False
    summaries = []
    for run in runs:
        summary = summarize_execution_history(run)
        summary["result_links"] = links.get(run["id"], [])
        summary["result_count"] = len(summary["result_links"])
        if run["dry_run"]:
            summary["receipt_label"] = "Preview only"
        elif run["status"] != "submitted":
            summary["receipt_label"] = "Not submitted"
        elif not available:
            summary["receipt_label"] = "Result lookup unavailable"
        elif summary["pipeline_id"] == "-":
            summary["receipt_label"] = "Result association unknown"
        elif not resolve_results:
            summary["receipt_label"] = "Results not checked"
        elif summary["result_count"]:
            noun = "Result" if summary["result_count"] == 1 else "Results"
            summary["receipt_label"] = f"{summary['result_count']} matching {noun}"
        else:
            summary["receipt_label"] = "No matching Result"
        summary["results_url"] = url_for(
            "admin.execution_history_results", source=summary["source"],
            record_id=summary["record_id"],
        )
        summaries.append(summary)
    _attach_execution_evidence(summaries)
    return summaries


def _attach_execution_evidence(summaries):
    from utils.execution_evidence import ExecutionEvidenceStore, presentation
    from utils.encrypted_sqlite import EncryptedDatabaseError
    persistence = current_app.extensions.get('cx_persistence')
    values = {}
    tracking = {}
    available = persistence is not None
    if available and os.path.abspath(current_app.config['EXECUTION_PROFILE_DB_PATH']) != str(persistence.path):
        available = False
    if available and summaries:
        try:
            values = ExecutionEvidenceStore(persistence).current(summaries)
            from utils.execution_tracking import TrackingStore
            tracking = TrackingStore(persistence).statuses(summaries)
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, EncryptedDatabaseError):
            available = False
    for summary in summaries:
        envelope = values.get(f"{summary['source']}:{summary['record_id']}") if available else None
        summary['evidence'] = presentation(envelope) if envelope else None
        summary['tracking'] = tracking.get(f"{summary['source']}:{summary['record_id']}")
        summary['evidence_label'] = 'No execution evidence imported' if available else 'Execution evidence unavailable'
        summary['evidence_url'] = url_for('admin.execution_history_evidence',
            source=summary['source'], record_id=summary['record_id'])


def _execution_history_context(db_path, *, resolve_results=False, load_records=True):
    filters = _history_filters()
    raw_page = request.args.get("history_page", "1") if request.method == "GET" else "1"
    if not raw_page.isascii() or not raw_page.isdecimal() or len(raw_page) > 6:
        abort(400, "Invalid history page")
    page = int(raw_page)
    if page < 1:
        abort(400, "Invalid history page")
    page_size = 40
    pipeline_projects = {}
    try:
        store = ExecutionProfileStore(db_path)
        runs = list_execution_history(
            store, limit=page_size + 1,
            offset=(page - 1) * page_size, **filters,
        ) if load_records else []
        if resolve_results and any(map(can_lookup_execution_results, runs[:page_size])):
            pipeline_projects = store.execution_pipeline_projects()
    except sqlite3.Error as exc:
        if resolve_results:
            abort(503, "Execution history is unavailable")
        flash(f"Trigger run history could not be loaded: {exc}")
        runs = []
    query = {"history_" + key: value for key, value in filters.items() if value}
    def page_url(number):
        return url_for("admin.execution_profiles", **query, history_page=number,
                       _anchor="execution-history")
    summaries = _history_result_summaries(runs[:page_size], pipeline_projects, resolve_results=resolve_results)
    lookup_args = dict(query, history_page=page)
    return {
        "trigger_runs": summaries,
        "history_lookup_pending": any(run["receipt_label"] == "Results not checked" for run in summaries),
        "history_lookup_unavailable": any(run["receipt_label"] == "Result lookup unavailable" for run in summaries),
        "history_lookup_url": url_for("admin.execution_history_receipts", **lookup_args),
        "history_full_lookup_url": url_for(
            "admin.execution_profiles", tab="runs", history_results="1", **lookup_args,
            _anchor="execution-history",
        ),
        "history_filters": filters,
        "history_page": page,
        "history_previous_url": page_url(page - 1) if page > 1 else "",
        "history_next_url": page_url(page + 1) if len(runs) > page_size else "",
    }


def _list_trigger_observations(db_path):
    try:
        return ExecutionProfileStore(db_path).list_trigger_observations()
    except sqlite3.Error as exc:
        flash(f"Trigger observations could not be loaded: {exc}")
        return []


def _find_trigger_definition(triggers, trigger_id):
    if not trigger_id:
        return None
    return next(
        (trigger for trigger in triggers if trigger.get("id") == trigger_id),
        None,
    )


def _build_profile_request_links(store, requests):
    """Attach approved/source profile and trigger state for request views."""
    profiles_by_id = {profile["id"]: profile for profile in store.list_profiles()}
    triggers_by_profile = _group_trigger_definitions_by_profile(
        store.list_trigger_definitions()
    )

    links = {}
    for item in requests:
        linked_profile_id = item.get("created_profile_id") or item.get("source_profile_id") or ""
        profile = profiles_by_id.get(linked_profile_id)
        triggers = triggers_by_profile.get(linked_profile_id, [])
        links[item["id"]] = {
            "profile_id": linked_profile_id,
            "profile": profile,
            "triggers": triggers,
            "trigger_count": len(triggers),
            "enabled_trigger_count": sum(1 for trigger in triggers if trigger.get("enabled")),
            "requested_changes": _profile_request_change_rows(item, profile),
            "request_events": _compact_event_rows(
                store.list_profile_request_events(item["id"])
            ),
        }
    return links


def _group_trigger_definitions_by_profile(trigger_definitions):
    """Return trigger definitions grouped by their owning profile ID."""
    triggers_by_profile: dict[str, list[dict]] = {}
    for trigger in trigger_definitions:
        profile_id = str(trigger.get("profile_id") or "").strip()
        if profile_id:
            triggers_by_profile.setdefault(profile_id, []).append(trigger)
    return triggers_by_profile


def _profile_request_change_rows(profile_request, source_profile):
    """Return display-ready field changes requested against a source profile."""
    if profile_request.get("request_type") != "change_profile" or not source_profile:
        return []
    requested_profile = profile_request.get("requested_profile") or {}
    rows = []
    field_specs = [
        ("Application Code", "code"),
        ("System", "system"),
        ("Exp Scope", "exp"),
        ("Activity", "activity"),
        ("Allocation Project ID", "allocation_project_id"),
        ("Valid From", "valid_from"),
        ("Valid Until", "valid_until"),
    ]
    for label, key in field_specs:
        current = source_profile.get(key)
        requested = requested_profile.get(key)
        if _profile_request_diff_key(current) != _profile_request_diff_key(requested):
            rows.append({
                "label": label,
                "current": _profile_request_diff_display(current),
                "requested": _profile_request_diff_display(requested),
            })

    current_metadata = source_profile.get("metadata_json")
    current_metadata = current_metadata if isinstance(current_metadata, dict) else {}
    requested_metadata = requested_profile.get("metadata_json")
    requested_metadata = requested_metadata if isinstance(requested_metadata, dict) else {}
    metadata_specs = [
        ("Desired Schedule", "desired_schedule"),
        ("Desired Watch Target", "desired_watch_target"),
    ]
    for label, key in metadata_specs:
        current = current_metadata.get(key)
        requested = requested_metadata.get(key)
        if _profile_request_diff_key(current) != _profile_request_diff_key(requested):
            rows.append({
                "label": label,
                "current": _profile_request_diff_display(current),
                "requested": _profile_request_diff_display(requested),
            })
    return rows


def _profile_request_has_effective_changes(requested_profile, source_profile):
    return bool(
        _profile_request_change_rows(
            {
                "request_type": "change_profile",
                "requested_profile": requested_profile,
            },
            source_profile,
        )
    )


def _profile_request_diff_key(value):
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return str(value or "").strip()


def _profile_request_diff_display(value):
    if isinstance(value, (list, tuple)):
        text = ", ".join(str(item).strip() for item in value if str(item).strip())
    else:
        text = str(value or "").strip()
    return text or "-"


def _compact_event_rows(events):
    return [
        {
            "created_at": event.get("created_at") or "-",
            "actor": event.get("actor") or "-",
            "event_label": str(event.get("event_type") or "-").replace("_", " "),
            "detail": _compact_event_detail(event.get("payload") or {}),
        }
        for event in events
    ]


def _compact_event_detail(payload):
    if not isinstance(payload, dict):
        return "-"
    parts = []

    def add(text):
        text = str(text or "").strip()
        if text and text not in parts:
            parts.append(text)

    request_id = payload.get("request_id")
    if request_id not in (None, ""):
        add(f"request #{request_id}")
    add(payload.get("request_type"))
    profile_id = payload.get("created_profile_id") or payload.get("profile_id")
    if profile_id:
        add(f"profile {profile_id}")
    trigger_id = payload.get("trigger_id")
    if trigger_id:
        add(f"trigger {trigger_id}")
    add(payload.get("trigger_type"))
    status = payload.get("status")
    if status:
        add(f"status {status}")
    previous_status = payload.get("previous_status")
    if previous_status:
        add(f"from {previous_status}")

    trigger_states = payload.get("trigger_states")
    if isinstance(trigger_states, list):
        add(f"{len(trigger_states)} trigger states recorded")
    trigger_restore = payload.get("trigger_restore")
    if isinstance(trigger_restore, dict):
        restored = trigger_restore.get("enabled_trigger_ids")
        restored_count = len(restored) if isinstance(restored, list) else 0
        add(f"restored {restored_count} triggers")

    return "; ".join(parts) or "-"


def _build_owned_profile_rows(profile_links, requests):
    """Return current profiles represented by the user's request history."""
    rows = {}
    for item in requests:
        link = profile_links.get(item["id"], {}) if profile_links else {}
        profile = link.get("profile")
        if not profile:
            continue
        profile_id = profile.get("id", "")
        if not profile_id:
            continue
        if profile_id not in rows:
            rows[profile_id] = {
                "profile": profile,
                "triggers": list(link.get("triggers", [])),
                "trigger_count": link.get("trigger_count", 0),
                "enabled_trigger_count": link.get("enabled_trigger_count", 0),
                "latest_request_id": item.get("id"),
                "latest_request_status": item.get("status", ""),
                "request_count": 0,
            }
        rows[profile_id]["request_count"] += 1
    return list(rows.values())


def _profile_management_match_reasons(profile, affiliations):
    """Return why the current authenticated user can see this managed profile."""
    if _session_is_admin():
        return ["admin"]
    affiliation_set = {
        str(item).strip()
        for item in (affiliations or [])
        if str(item).strip()
    }
    activity = str(profile.get("activity") or "").strip()
    if activity and f"activity-manager:{activity}" in affiliation_set:
        return ["activity manager"]
    return []


def _build_managed_profile_rows(profiles, trigger_definitions):
    """Return read-only execution profile rows visible to the current user."""
    affiliations = session.get("user_affiliations", [])
    triggers_by_profile = _group_trigger_definitions_by_profile(trigger_definitions)
    rows = []
    for profile in profiles:
        match_reasons = _profile_management_match_reasons(
            profile,
            affiliations,
        )
        if not match_reasons:
            continue
        triggers = triggers_by_profile.get(profile["id"], [])
        rows.append(
            {
                "profile": profile,
                "triggers": triggers,
                "trigger_count": len(triggers),
                "enabled_trigger_count": sum(
                    1 for trigger in triggers if trigger.get("enabled")
                ),
                "events": [],
                "match_reasons": match_reasons,
            }
        )
    return rows


def _attach_profile_events(store, rows):
    for row in rows:
        profile_id = row["profile"]["id"]
        row["events"] = _compact_event_rows(
            store.list_profile_events(profile_id, limit=6)
        )
    return rows


def _requester_can_follow_profile(store, requester_email, source_profile_id):
    if _session_is_admin():
        return True
    for item in store.list_profile_requests(requester_email=requester_email, limit=500):
        if item.get("created_profile_id") == source_profile_id:
            return True
        if item.get("source_profile_id") == source_profile_id:
            return True
    return False


def _split_requested_schedule(value):
    value = str(value or "").strip()
    if not value:
        return "", "Asia/Tokyo"
    if " / " not in value:
        return value, "Asia/Tokyo"
    cron_expr, timezone = value.rsplit(" / ", 1)
    return cron_expr.strip(), timezone.strip() or "Asia/Tokyo"


def _create_review_requested_triggers(store, profile_request, profile_id, actor):
    """Create approved trigger definitions requested by the applicant."""
    requested_profile = profile_request.get("requested_profile") or {}
    metadata = requested_profile.get("metadata_json") or {}
    created = []
    errors = []
    gitlab_target = request.form.get("gitlab_target", "").strip()
    target_ref = request.form.get("target_ref", "").strip() or _default_trigger_ref()
    request_type = profile_request.get("request_type", "")
    if request_type in {"pause_profile", "retire_profile"}:
        return created, errors

    if metadata.get("desired_schedule", ""):
        cron_expr, timezone = _split_requested_schedule(metadata.get("desired_schedule", ""))
        raw_trigger = {
            "id": _profile_request_slug(profile_id, "scheduled"),
            "name": _profile_request_slug(profile_id, "scheduled"),
            "trigger_type": "scheduled",
            "profile_id": profile_id,
            "enabled": True,
            "gitlab_target": gitlab_target,
            "target_ref": target_ref,
            "cron_expr": cron_expr,
            "timezone": timezone,
            "created_by": actor,
        }
        trigger, trigger_errors = normalize_trigger_definition(raw_trigger)
        if trigger_errors or trigger is None:
            errors.extend(trigger_errors)
        else:
            store.upsert_trigger_definition(trigger, actor=actor)
            created.append(trigger["id"])

    if metadata.get("desired_watch_target", ""):
        raw_trigger = {
            "id": _profile_request_slug(profile_id, "watch"),
            "name": _profile_request_slug(profile_id, "watch"),
            "trigger_type": "watch_event",
            "profile_id": profile_id,
            "enabled": True,
            "gitlab_target": gitlab_target,
            "target_ref": target_ref,
            "watch_kind": "repo_ref",
            "watch_targets": _split_form_list(metadata.get("desired_watch_target", "")),
            "match_mode": "any",
            "created_by": actor,
        }
        trigger, trigger_errors = normalize_trigger_definition(raw_trigger)
        if trigger_errors or trigger is None:
            errors.extend(trigger_errors)
        else:
            store.upsert_trigger_definition(trigger, actor=actor)
            created.append(trigger["id"])

    return created, errors


def _build_execution_pipeline_plan(store):
    """Resolve the submitted target and build a GitLab pipeline plan."""
    target_ref = request.form.get("target_ref", "").strip() or _default_trigger_ref()
    profile_id = request.form.get("profile_id", "").strip()
    gitlab_target_id = request.form.get("gitlab_target", "").strip()
    code = request.form.get("code", "").strip()
    system = request.form.get("system", "").strip()
    exp = request.form.get("exp", "").strip()

    resolve_result = store.resolve_profile(
        profile_id=profile_id,
        code=code,
        system=system,
        exp=exp,
    )
    profile = resolve_result.profile
    effective_code = code or profile_scope_csv(profile, "code")
    effective_system = system or profile_scope_csv(profile, "system")
    effective_exp = exp or profile_scope_csv(profile, "exp")
    try:
        users = get_user_store() if has_budget_binding(profile) else None
        result = build_profile_execution_plan(profile, target_ref=target_ref,
            result_server_url=_portal_result_server_url(), target_id=gitlab_target_id,
            registry=configured_registry(current_app.config) if has_budget_binding(profile) else None,
            users=users, actor=current_actor(session.get("user_email", ""), users) if users else None,
            code=code, system=system)
        plan, gitlab_target, target_errors = result.plan, result.target, []
        effective_system = plan.payload["variables"].get("system", effective_system)
    except (RegistryError, EncryptedDatabaseError):
        gitlab_target, target_errors = None, []
        plan = GitLabPipelinePlan("", {"ref": target_ref, "variables": {}},
                                  ["Budget selection is unavailable or requires review"], [])
    variables = plan.payload.setdefault("variables", {})
    manual_trigger_id = profile["id"] if profile else profile_id
    variables["BK_TRIGGER_ID"] = manual_trigger_id
    variables["BK_TRIGGER_TYPE"] = "manual_button"
    variables["BK_TRIGGER_REASON"] = f"manual_button:{manual_trigger_id}"
    request_errors = []
    if not profile_id:
        request_errors.append("profile_id is required")
    request_errors.extend(benchpark_manual_errors(profile, request.form))
    if effective_exp:
        plan.warnings.append(
            "Profile Exp is used for Portal profile matching and is not sent to GitLab CI."
        )
    return {
        "target_ref": target_ref,
        "profile_id": profile_id,
        "gitlab_target": gitlab_target,
        "gitlab_target_id": gitlab_target.id if gitlab_target else gitlab_target_id,
        "code": effective_code,
        "system": effective_system,
        "exp": effective_exp,
        "profile": profile,
        "plan": plan,
        "errors": request_errors + target_errors + resolve_result.errors + plan.errors,
    }


def _user_affiliations(store, email):
    """Return the affiliations for a user, handling missing records uniformly."""
    if hasattr(store, "get_user"):
        user = store.get_user(email)
    else:
        user = next(
            (item for item in store.list_users() if item.get("email") == email),
            None,
        )
    if not user:
        return None
    return list(user.get("affiliations", []))


def _admin_user_count(store):
    """Return the number of stored users with the admin affiliation."""
    return sum(1 for user in store.list_users() if "admin" in user.get("affiliations", []))


def admin_required(f):
    """Allow access only to authenticated users with the admin affiliation."""

    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            return _add_no_store_headers(make_response(redirect(url_for("auth.login"))))
        from utils.session_authorization import current_session_user
        affiliations = current_session_user()['affiliations']
        if "admin" not in affiliations:
            abort(403)
        return _add_no_store_headers(make_response(f(*args, **kwargs)))

    return decorated


def authenticated_required(f):
    """Allow access only to authenticated portal users."""

    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            return _add_no_store_headers(make_response(redirect(url_for("auth.login"))))
        from utils.session_authorization import current_session_user
        current_session_user()
        return _add_no_store_headers(make_response(f(*args, **kwargs)))

    return decorated


def _session_is_admin():
    from utils.session_authorization import current_session_user
    user = current_session_user()
    return user is not None and 'admin' in user['affiliations']


@admin_bp.route("/users", methods=["GET"])
@admin_required
def users():
    """Render the user administration page."""
    return _render_users_page()


@admin_bp.route("/execution-profiles", methods=["GET"])
@admin_required
def execution_profiles():
    """Render site-local execution profiles for admin review."""
    db_path = current_app.config.get("EXECUTION_PROFILE_DB_PATH")
    edit_profile_id = request.args.get("edit", "").strip()
    edit_trigger_id = request.args.get("edit_trigger", "").strip()
    tab = request.args.get('tab', 'runs')
    if tab not in ('runs', 'profiles', 'triggers', 'diagnostics'):
        tab = 'runs'
    if edit_profile_id or request.args.get('edit'):
        tab = 'profiles'
    elif edit_trigger_id or request.args.get('edit_trigger'):
        tab = 'triggers'
    profile_result = load_execution_profiles(db_path) if tab != 'runs' else None
    registered_profiles = profile_result.profiles if profile_result else []
    trigger_definitions = _list_trigger_definitions(db_path) if tab == 'triggers' else []
    edit_profile = None
    if edit_profile_id:
        edit_profile = next(
            (
                profile
                for profile in profile_result.profiles
                if profile.get("id") == edit_profile_id
            ),
            None,
        )
    edit_trigger = _find_trigger_definition(trigger_definitions, edit_trigger_id)
    return render_template(
        "admin_execution_profiles.html",
        profile_result=profile_result,
        registered_profiles=registered_profiles,
        profile_budget_summaries=_profile_budget_summaries(registered_profiles) if tab == 'profiles' else {},
        trigger_definitions=trigger_definitions,
        **_execution_history_context(
            db_path, resolve_results=request.args.get("history_results") == "1" and tab == 'runs',
            load_records=tab == 'runs',
        ),
        trigger_observations=_list_trigger_observations(db_path) if tab == 'diagnostics' else [],
        profile_filter="all",
        profile_filter_options=_profile_filter_options(),
        today=datetime.now(UTC).date().isoformat(),
        edit_profile=edit_profile,
        edit_trigger=edit_trigger,
        default_target_ref=_default_trigger_ref(),
        dry_run_result=None,
        submit_result=None,
        gitlab_targets=configured_gitlab_targets()[0],
        budget_editor=_budget_editor(edit_profile) if tab == 'profiles' else None,
    )


def _profile_budget_summaries(profiles):
    summaries, saved = {}, {}
    for profile in profiles:
        if not has_budget_binding(profile):
            continue
        metadata = profile.get("metadata_json")
        binding = metadata.get("budget_binding") if isinstance(metadata, dict) else None
        snapshot = binding.get("snapshot") if isinstance(binding, dict) else None
        profile_id = profile["id"]
        if isinstance(metadata, dict) and metadata.get("execution_mode") == "budget" and "budget_binding" not in metadata:
            summaries[profile_id] = {"status": "Budget selection required"}
            continue
        items = []
        if isinstance(snapshot, dict) and type(snapshot.get("version")) is int:
            if snapshot["version"] == 1:
                items = [snapshot]
            elif snapshot["version"] == 2:
                items = snapshot.get("selections")
        ids = ([item.get("destination_id") if isinstance(item, dict) else None for item in items]
               if isinstance(items, list) and 0 < len(items) <= 64 else [])
        if not ids or not all(isinstance(value, str) and value.strip() for value in ids) or len(set(ids)) != len(ids):
            summaries[profile_id] = {"status": "Saved Budget selection needs review"}
            continue
        saved[profile_id] = ids
    if not saved:
        return summaries

    try:
        actor = current_actor(session.get("user_email", ""), get_user_store())
        catalog = configured_registry(current_app.config).list_destinations(actor)
    except (RegistryError, EncryptedDatabaseError, sqlite3.Error):
        summaries.update({profile_id: {"status": "Budget catalog unavailable"} for profile_id in saved})
        return summaries

    destinations = {row["id"]: row for row in catalog["destinations"]}
    today = datetime.now(UTC).date().isoformat()
    for profile_id, ids in saved.items():
        targets = []
        for destination_id in ids:
            row = destinations.get(destination_id)
            if row is None:
                targets.append({"label": "Saved target unavailable", "status": ""})
                continue
            label = f"{row['budget_label']} @ {row['managed_system']}"
            if row["system"] != row["managed_system"]:
                label += f" / {row['system']}"
            status = ""
            if not row["enabled"]:
                status = "Disabled"
            elif row["valid_until"] and row["valid_until"] < today:
                status = "Expired"
            elif row["valid_from"] and row["valid_from"] > today:
                status = "Not yet active"
            targets.append({"label": label, "status": status})
        summaries[profile_id] = {"targets": targets}
    return summaries


def _budget_editor(profile):
    profile = profile or {}
    metadata = profile.get("metadata_json") or {}
    binding = metadata.get("budget_binding") if isinstance(metadata, dict) else None
    snapshot = binding.get("snapshot") if isinstance(binding, dict) else None
    selected = snapshot.get("destination_id", "") if isinstance(snapshot, dict) else ""
    selected_ids = ([item["destination_id"] for item in snapshot.get("selections", [])]
                    if isinstance(snapshot, dict) and snapshot.get("version") == 2 else ([selected] if selected else []))
    editor = dict(selected=selected, selected_ids=selected_ids, fingerprint=selection_fingerprint(profile), choices=[], error="", revision=None)
    editor["submission_paused"] = not os.environ.get("RESULT_SERVER_BUDGET_PIPELINE_TARGET_REFS")
    if not current_app.config.get("BUDGET_REGISTRY_DB_PATH") and not has_budget_binding(profile):
        return None
    try:
        actor = current_actor(session.get("user_email", ""), get_user_store())
        catalog = configured_registry(current_app.config).list_destinations(actor)
        editor["revision"] = catalog["revision"]
        today = datetime.now(UTC).date().isoformat()
        editor["choices"] = [row for row in catalog["destinations"]
                             if (not profile.get("system") or row["system"] in profile["system"]) and row["enabled"]
                             and (not row["valid_from"] or row["valid_from"] <= today)
                             and (not row["valid_until"] or row["valid_until"] >= today)]
        if actor.is_admin:
            registry = configured_registry(current_app.config)
            for choice in editor["choices"]:
                choice["allocation_project_id"] = registry.resolve(actor, choice["id"])["route"]["allocation_project_id"]
        if not editor["choices"]:
            editor["error"] = "No active Budget matches this profile's systems."
    except (RegistryError, EncryptedDatabaseError):
        editor["error"] = "Budget selection is unavailable."
    return editor


@admin_bp.route("/execution-profiles/history/receipts", methods=["GET"])
@admin_required
def execution_history_receipts():
    context = _execution_history_context(current_app.config["EXECUTION_PROFILE_DB_PATH"], resolve_results=True)
    return render_template("_execution_management_runs.html", **context)


@admin_bp.route("/execution-profiles/history/<source>/<int:record_id>/results", methods=["GET"])
@admin_required
def execution_history_results(source, record_id):
    if source not in {"manual", "runner"} or not 1 <= record_id <= 2**63 - 1:
        abort(404)
    store = ExecutionProfileStore(current_app.config["EXECUTION_PROFILE_DB_PATH"])
    runs = list_execution_history(store, source=source, record_id=record_id, limit=1)
    if not runs:
        abort(404)
    projects = store.execution_pipeline_projects() if can_lookup_execution_results(runs[0]) else None
    summary = _history_result_summaries(runs, projects)[0]
    return render_template("execution_history_results.html", run=summary)


@admin_bp.route('/execution-profiles/history/<source>/<int:record_id>/evidence', methods=['GET'])
@admin_required
def execution_history_evidence(source, record_id):
    if source not in {'manual', 'runner'} or not 1 <= record_id < 2**63:
        abort(404)
    store = ExecutionProfileStore(current_app.config['EXECUTION_PROFILE_DB_PATH'])
    runs = list_execution_history(store, source=source, record_id=record_id, limit=1)
    if not runs:
        abort(404)
    # No Result scan and no remote request on this page.
    summary = _history_result_summaries(runs, resolve_results=False)[0]
    observations = []
    if summary['evidence']:
        from utils.execution_evidence import ExecutionEvidenceStore
        from utils.encrypted_sqlite import EncryptedDatabaseError
        try:
            observations = ExecutionEvidenceStore(current_app.extensions['cx_persistence']).observations(summary)
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, EncryptedDatabaseError):
            abort(503, 'Execution evidence is unavailable')
    return render_template('execution_history_evidence.html', run=summary, observations=observations)


@admin_bp.route("/execution-profiles/<profile_id>/budget", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def save_execution_profile_budget(profile_id):
    try:
        actor = current_actor(session.get("user_email", ""), get_user_store())
        if not actor.is_admin:
            abort(403)
        store = ExecutionProfileStore(current_app.config["EXECUTION_PROFILE_DB_PATH"])
        profile = next((item for item in store.list_profiles() if item["id"] == profile_id), None)
        if profile is None:
            abort(404)
        store.save_profile_budget(profile, configured_registry(current_app.config), actor,
                                  request.form.getlist("destination_id"), int(request.form.get("registry_revision", "")),
                                  expected_fingerprint=request.form.get("profile_fingerprint", ""))
        flash("Budget selection saved.")
    except (ValueError, EncryptedDatabaseError, sqlite3.Error):
        flash("Budget selection was not saved. Reload and review the profile and Budget settings.")
    return redirect(url_for("admin.execution_profiles", edit=profile_id))


@admin_bp.route("/execution-profile-requests", methods=["GET"])
@admin_required
def execution_profile_requests():
    """Render execution-profile request review queue for admins."""
    db_path = current_app.config.get("EXECUTION_PROFILE_DB_PATH")
    store = ExecutionProfileStore(db_path)
    selected_status, statuses = _profile_request_status_filter()
    requests = store.list_profile_requests(statuses=statuses)
    profile_links = _build_profile_request_links(store, requests)
    return render_template(
        "admin_execution_profile_requests.html",
        profile_requests=requests,
        profile_links=profile_links,
        owned_profiles=[],
        selected_status=selected_status,
        status_options=[
            ("open", "Open"),
            ("submitted", "Submitted"),
            ("changes_requested", "Changes Requested"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("cancelled", "Cancelled"),
            ("all", "All"),
        ],
        today=datetime.now(UTC).date().isoformat(),
        default_target_ref=_default_trigger_ref(),
        gitlab_targets=configured_gitlab_targets()[0],
        review_mode=True,
        budget_editor=_budget_editor(None),
        create_endpoint="admin.create_execution_profile_request",
    )


@profile_requests_bp.route("/", methods=["GET"])
@authenticated_required
def profile_requests():
    """Render the authenticated user's execution-profile requests."""
    db_path = current_app.config.get("EXECUTION_PROFILE_DB_PATH")
    store = ExecutionProfileStore(db_path)
    requester_email = session.get("user_email", "")
    requests = store.list_profile_requests(requester_email=requester_email)
    profile_links = _build_profile_request_links(store, requests)
    owned_profiles = _build_owned_profile_rows(profile_links, requests)
    return render_template(
        "admin_execution_profile_requests.html",
        profile_requests=requests,
        profile_links=profile_links,
        owned_profiles=owned_profiles,
        selected_status="mine",
        status_options=[],
        today=datetime.now(UTC).date().isoformat(),
        default_target_ref=_default_trigger_ref(),
        gitlab_targets=[],
        review_mode=False,
        create_endpoint="profile_requests.submit_execution_profile_request",
        current_requester_email=requester_email,
    )


@profile_requests_bp.route("/managed-profiles/", methods=["GET"])
@authenticated_required
def managed_profiles():
    """Render read-only execution profiles visible to the authenticated user."""
    db_path = current_app.config.get("EXECUTION_PROFILE_DB_PATH")
    store = ExecutionProfileStore(db_path)
    profile_result = load_execution_profiles(db_path)
    trigger_definitions = _list_trigger_definitions(db_path)
    managed_profile_rows = _build_managed_profile_rows(
        profile_result.profiles,
        trigger_definitions,
    )
    try:
        _attach_profile_events(store, managed_profile_rows)
    except sqlite3.Error as exc:
        flash(f"Profile event history could not be loaded: {exc}")
    return render_template(
        "managed_execution_profiles.html",
        gitlab_targets=configured_gitlab_targets()[0],
        profile_result=profile_result,
        managed_profiles=managed_profile_rows,
        is_admin=_session_is_admin(),
        current_user_affiliations=session.get("user_affiliations", []),
        default_target_ref=_default_trigger_ref(),
    )


def _create_execution_profile_request_response(redirect_endpoint):
    """Create a submitted execution-profile request from the review queue."""
    raw_profile, errors = _parse_execution_profile_request_form()
    if not errors:
        _profile, errors = normalize_profile(raw_profile)
    if errors:
        audit_event(
            "admin_execution_profile_request_rejected",
            actor=session.get("user_email"),
            target=raw_profile.get("id", "")[:128],
            result="failure",
            level=logging.WARNING,
            details={"errors": errors},
        )
        flash("Execution profile request was not created: " + "; ".join(errors))
        return redirect(url_for(redirect_endpoint))

    requester_email = session.get("user_email", "")
    try:
        store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
        request_id = store.create_profile_request(
            requested_profile=raw_profile,
            requester_email=requester_email,
            requester_affiliation="",
            status="submitted",
            actor=session.get("user_email", ""),
        )
    except (ValueError, sqlite3.Error) as exc:
        audit_event(
            "admin_execution_profile_request_create_failed",
            actor=session.get("user_email"),
            target=raw_profile.get("id", "")[:128],
            result="failure",
            level=logging.ERROR,
            details={"error": str(exc)},
        )
        flash(f"Execution profile request was not created: {exc}")
        return redirect(url_for(redirect_endpoint))

    audit_event(
        "admin_execution_profile_request_created",
        actor=session.get("user_email"),
        target=raw_profile.get("id", "")[:128],
        result="success",
        details={"request_id": request_id, "requester_email": requester_email},
    )
    flash(f"Execution profile request #{request_id} submitted.")
    return redirect(url_for(redirect_endpoint))


@profile_requests_bp.route("/", methods=["POST"])
@authenticated_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="profile_request_write")
def submit_execution_profile_request():
    """Create a submitted execution-profile request for the logged-in user."""
    return _create_execution_profile_request_response("profile_requests.profile_requests")


@profile_requests_bp.route("/follow-up", methods=["POST"])
@authenticated_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="profile_request_write")
def submit_execution_profile_followup_request():
    """Create a change, pause, or retirement request for an approved profile."""
    requester_email = session.get("user_email", "")
    source_profile_id = request.form.get("source_profile_id", "").strip()
    request_type = request.form.get("request_type", "").strip()
    note = request.form.get("note", "").strip()
    desired_schedule = request.form.get("desired_schedule", "").strip()
    desired_watch_target = request.form.get("desired_watch_target", "").strip()
    if request_type not in {"change_profile", "pause_profile", "resume_profile", "retire_profile"}:
        flash("Execution profile follow-up request was not created: invalid request type")
        return redirect(url_for("profile_requests.profile_requests"))
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    profiles = {profile["id"]: profile for profile in store.list_profiles()}
    source_profile = profiles.get(source_profile_id)
    if not source_profile:
        flash(f"Execution profile follow-up request was not created: profile not found: {source_profile_id}")
        return redirect(url_for("profile_requests.profile_requests"))
    if request_type == "change_profile" and source_profile.get("status") == "retired":
        flash("Execution profile follow-up request was not created: retired profile cannot be changed")
        return redirect(url_for("profile_requests.profile_requests"))
    if request_type == "change_profile" and (
        not source_profile.get("enabled", True)
        or source_profile.get("status") == "paused"
    ):
        flash(
            "Execution profile follow-up request was not created: "
            "paused or disabled profile changes should be submitted as a resume request"
        )
        return redirect(url_for("profile_requests.profile_requests"))
    if request_type == "pause_profile" and (
        not source_profile.get("enabled", True)
        or source_profile.get("status") == "paused"
    ):
        flash("Execution profile follow-up request was not created: profile is already paused or disabled")
        return redirect(url_for("profile_requests.profile_requests"))
    if request_type == "resume_profile":
        if source_profile.get("status") == "retired":
            flash("Execution profile follow-up request was not created: retired profile cannot be resumed")
            return redirect(url_for("profile_requests.profile_requests"))
        if source_profile.get("enabled", True) and source_profile.get("status") != "paused":
            flash("Execution profile follow-up request was not created: profile is already active")
            return redirect(url_for("profile_requests.profile_requests"))
    if request_type == "retire_profile" and source_profile.get("status") == "retired":
        flash("Execution profile follow-up request was not created: profile is already retired")
        return redirect(url_for("profile_requests.profile_requests"))
    if not _requester_can_follow_profile(store, requester_email, source_profile_id):
        abort(403)

    requested_profile = dict(source_profile)
    requested_profile["status"] = "draft"
    requested_profile["metadata_json"] = _profile_request_followup_metadata(
        source_profile,
        note=note,
        desired_schedule=desired_schedule,
        desired_watch_target=desired_watch_target,
        preserve_profile_metadata=request_type == "change_profile",
    )
    if request_type == "change_profile" and not _profile_request_has_effective_changes(
        requested_profile,
        source_profile,
    ):
        flash(
            "Execution profile follow-up request was not created: "
            "change request needs a schedule, watch target, or profile field change; "
            "note-only changes are not actionable"
        )
        return redirect(url_for("profile_requests.profile_requests"))
    try:
        request_id = store.create_profile_request(
            requested_profile=requested_profile,
            requester_email=requester_email,
            requester_affiliation="",
            request_type=request_type,
            status="submitted",
            source_profile_id=source_profile_id,
            actor=requester_email,
        )
    except (ValueError, sqlite3.Error) as exc:
        flash(f"Execution profile follow-up request was not created: {exc}")
        return redirect(url_for("profile_requests.profile_requests"))

    audit_event(
        "execution_profile_followup_request_created",
        actor=requester_email,
        target=source_profile_id,
        result="success",
        details={"request_id": request_id, "request_type": request_type},
    )
    flash(f"Execution profile follow-up request #{request_id} submitted.")
    return redirect(url_for("profile_requests.profile_requests"))


def _get_own_profile_request_or_abort(store, request_id, requester_email):
    profile_request = store.get_profile_request(request_id)
    if not profile_request:
        return None
    if profile_request.get("requester_email") != requester_email:
        abort(403)
    return profile_request


@profile_requests_bp.route("/<int:request_id>/resubmit", methods=["POST"])
@authenticated_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="profile_request_write")
def resubmit_execution_profile_request(request_id):
    """Update an own changes-requested profile request and submit it again."""
    requester_email = session.get("user_email", "")
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    profile_request = _get_own_profile_request_or_abort(store, request_id, requester_email)
    if not profile_request:
        flash(f"Execution profile request #{request_id} was not found.")
        return redirect(url_for("profile_requests.profile_requests"))

    raw_profile, errors = _parse_execution_profile_request_form()
    source_profile = None
    source_profile_id = profile_request.get("source_profile_id") or ""
    if source_profile_id:
        source_profile = next(
            (
                profile
                for profile in store.list_profiles()
                if profile["id"] == source_profile_id
            ),
            None,
        )
    if not errors and source_profile and profile_request.get("request_type") in {
        "change_profile",
        "pause_profile",
        "resume_profile",
        "retire_profile",
    }:
        submitted_metadata = raw_profile.get("metadata_json")
        submitted_metadata = submitted_metadata if isinstance(submitted_metadata, dict) else {}
        raw_profile["metadata_json"] = _profile_request_followup_metadata(
            source_profile,
            note=str(
                submitted_metadata.get("note")
                or submitted_metadata.get("request_note")
                or ""
            ),
            desired_schedule=str(submitted_metadata.get("desired_schedule") or ""),
            desired_watch_target=str(submitted_metadata.get("desired_watch_target") or ""),
            preserve_profile_metadata=profile_request.get("request_type") == "change_profile",
        )
    if not errors and profile_request.get("request_type") == "change_profile":
        if not source_profile:
            errors.append("source profile was not found")
        elif not _profile_request_has_effective_changes(raw_profile, source_profile):
            errors.append(
                "change request needs a schedule, watch target, or profile field change; "
                "note-only changes are not actionable"
            )
    if errors:
        ok = False
    else:
        ok, errors = store.resubmit_profile_request(
            request_id,
            requested_profile=raw_profile,
            actor=requester_email,
        )
    audit_event(
        "execution_profile_request_resubmitted",
        actor=requester_email,
        target=str(request_id),
        result="success" if ok else "failure",
        details={"errors": errors},
    )
    if ok:
        flash(f"Execution profile request #{request_id} resubmitted.")
    else:
        flash("Execution profile request was not resubmitted: " + "; ".join(errors))
    return redirect(url_for("profile_requests.profile_requests"))


@profile_requests_bp.route("/<int:request_id>/cancel", methods=["POST"])
@authenticated_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="profile_request_write")
def cancel_execution_profile_request(request_id):
    """Cancel an own changes-requested profile request."""
    requester_email = session.get("user_email", "")
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    profile_request = _get_own_profile_request_or_abort(store, request_id, requester_email)
    if not profile_request:
        flash(f"Execution profile request #{request_id} was not found.")
        return redirect(url_for("profile_requests.profile_requests"))

    ok, errors = store.cancel_profile_request(
        request_id,
        actor=requester_email,
        allowed_statuses={"changes_requested"},
    )
    audit_event(
        "execution_profile_request_cancelled",
        actor=requester_email,
        target=str(request_id),
        result="success" if ok else "failure",
        details={"errors": errors},
    )
    if ok:
        flash(f"Execution profile request #{request_id} cancelled.")
    else:
        flash("Execution profile request was not cancelled: " + "; ".join(errors))
    return redirect(url_for("profile_requests.profile_requests"))


@profile_requests_bp.route("/<int:request_id>/remove", methods=["POST"])
@authenticated_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="profile_request_write")
def remove_execution_profile_request_history(request_id):
    """Hide an own terminal request history row from My Requests."""
    requester_email = session.get("user_email", "")
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    profile_request = _get_own_profile_request_or_abort(store, request_id, requester_email)
    if not profile_request:
        flash(f"Execution profile request #{request_id} was not found.")
        return redirect(url_for("profile_requests.profile_requests"))

    linked_profile_id = (
        profile_request.get("created_profile_id")
        or profile_request.get("source_profile_id")
        or ""
    )
    status = profile_request.get("status")
    profiles = {profile["id"] for profile in store.list_profiles()}
    missing_linked_profile = bool(linked_profile_id) and linked_profile_id not in profiles
    terminal_unlinked_request = not linked_profile_id and status in {"rejected", "cancelled"}
    if not (missing_linked_profile or terminal_unlinked_request):
        flash(
            "Execution profile request was not removed: "
            "only unavailable, rejected, or cancelled history rows can be removed."
        )
        return redirect(url_for("profile_requests.profile_requests"))

    if store.hide_profile_request_for_requester(request_id, actor=requester_email):
        audit_event(
            "execution_profile_request_hidden",
            actor=requester_email,
            target=str(request_id),
            result="success",
            details={"linked_profile_id": linked_profile_id, "status": status},
        )
        flash(f"Execution profile request #{request_id} removed from My Requests.")
    else:
        flash(f"Execution profile request #{request_id} was not found.")
    return redirect(url_for("profile_requests.profile_requests"))


@admin_bp.route("/execution-profile-requests/create", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def create_execution_profile_request():
    """Create a submitted execution-profile request from the review queue."""
    return _create_execution_profile_request_response("admin.execution_profile_requests")


@admin_bp.route("/execution-profile-requests/<int:request_id>/review", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def review_execution_profile_request(request_id):
    """Review an execution-profile request."""
    action = request.form.get("action", "").strip()
    comment = request.form.get("review_comment", "").strip()
    actor = session.get("user_email", "")
    profile_overrides = {}
    if action == "approve":
        if request.form.get("allocation_project_id", "").strip() and current_app.config.get("BUDGET_REGISTRY_DB_PATH"):
            flash("Select a Budget on the approved profile instead of entering an allocation.")
            return redirect(url_for("admin.execution_profile_requests"))
        profile_overrides = {
            "id": request.form.get("approved_profile_id", "").strip(),
            "allocation_project_id": request.form.get("allocation_project_id", "").strip(),
            "valid_from": request.form.get("valid_from", "").strip(),
            "valid_until": request.form.get("valid_until", "").strip(),
        }
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    budget_selection = None
    if action == "approve" and request.form.getlist("destination_id"):
        try:
            budget_selection = (configured_registry(current_app.config), current_actor(actor, get_user_store()),
                                request.form.getlist("destination_id"), int(request.form.get("registry_revision", "")))
        except (ValueError, EncryptedDatabaseError):
            flash("Budget selection was not saved. Reload and review the settings.")
            return redirect(url_for("admin.execution_profile_requests"))
    ok, errors = store.review_profile_request(
        request_id,
        action=action,
        actor=actor,
        comment=comment,
        profile_overrides=profile_overrides,
        budget_selection=budget_selection,
        budget_required=bool(current_app.config.get("BUDGET_REGISTRY_DB_PATH")),
    )
    created_triggers = []
    trigger_errors = []
    if ok and action == "approve":
        reviewed_request = store.get_profile_request(request_id)
        profile_id = (reviewed_request or {}).get("created_profile_id", "")
        created_triggers, trigger_errors = _create_review_requested_triggers(
            store,
            reviewed_request or {},
            profile_id,
            actor,
        )
    audit_event(
        "admin_execution_profile_request_reviewed",
        actor=actor,
        target=str(request_id),
        result="success" if ok and not trigger_errors else "failure",
        details={
            "action": action,
            "errors": errors,
            "trigger_errors": trigger_errors,
            "created_triggers": created_triggers,
        },
    )
    if ok:
        trigger_note = f" Created triggers: {', '.join(created_triggers)}." if created_triggers else ""
        if trigger_errors:
            trigger_note += " Requested triggers were not fully created: " + "; ".join(trigger_errors)
        flash(f"Execution profile request #{request_id} {action.replace('_', ' ')}.{trigger_note}")
    else:
        flash("Execution profile request was not reviewed: " + "; ".join(errors))
    return redirect(url_for("admin.execution_profile_requests"))


@admin_bp.route("/execution-profiles/triggers/upsert", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def upsert_execution_profile_trigger():
    """Create or update a site-local trigger definition."""
    raw_trigger = _parse_trigger_definition_form()
    trigger, errors = normalize_trigger_definition(raw_trigger)

    if errors or trigger is None:
        audit_event(
            "admin_execution_profile_trigger_rejected",
            actor=session.get("user_email"),
            target=raw_trigger.get("id", "")[:128],
            result="failure",
            level=logging.WARNING,
            details={"errors": errors},
        )
        flash("Trigger definition was not saved: " + "; ".join(errors))
        return redirect(url_for("admin.execution_profiles", tab="triggers"))

    try:
        store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
        store.upsert_trigger_definition(trigger, actor=session.get("user_email", ""))
    except sqlite3.Error as exc:
        audit_event(
            "admin_execution_profile_trigger_save_failed",
            actor=session.get("user_email"),
            target=trigger["id"],
            result="failure",
            level=logging.ERROR,
            details={"error": str(exc)},
        )
        flash(f"Trigger definition was not saved: {exc}")
        return redirect(url_for("admin.execution_profiles", tab="triggers"))

    audit_event(
        "admin_execution_profile_trigger_saved",
        actor=session.get("user_email"),
        target=trigger["id"],
        result="success",
        details={
            "trigger_type": trigger["trigger_type"],
            "profile_id": trigger["profile_id"],
            "enabled": trigger["enabled"],
        },
    )
    flash(f"Trigger definition {trigger['id']} saved.")
    return redirect(url_for("admin.execution_profiles", tab="triggers"))


@admin_bp.route("/execution-profiles/triggers/<trigger_id>/pause", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def pause_execution_profile_trigger(trigger_id):
    """Pause a site-local trigger definition."""
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    if not store.set_trigger_definition_enabled(
        trigger_id,
        False,
        actor=session.get("user_email", ""),
    ):
        flash(f"Trigger definition {trigger_id} was not found.")
    else:
        audit_event(
            "admin_execution_profile_trigger_paused",
            actor=session.get("user_email"),
            target=trigger_id,
            result="success",
        )
        flash(f"Trigger definition {trigger_id} paused.")
    return redirect(url_for("admin.execution_profiles", tab="triggers"))


@admin_bp.route("/execution-profiles/triggers/<trigger_id>/resume", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def resume_execution_profile_trigger(trigger_id):
    """Resume a site-local trigger definition."""
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    if not store.set_trigger_definition_enabled(
        trigger_id,
        True,
        actor=session.get("user_email", ""),
    ):
        flash(f"Trigger definition {trigger_id} was not found.")
    else:
        audit_event(
            "admin_execution_profile_trigger_resumed",
            actor=session.get("user_email"),
            target=trigger_id,
            result="success",
        )
        flash(f"Trigger definition {trigger_id} resumed.")
    return redirect(url_for("admin.execution_profiles", tab="triggers"))


@admin_bp.route("/execution-profiles/triggers/<trigger_id>/delete", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def delete_execution_profile_trigger(trigger_id):
    """Delete a site-local trigger definition."""
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    if not store.delete_trigger_definition(trigger_id, actor=session.get("user_email", "")):
        flash(f"Trigger definition {trigger_id} was not found.")
    else:
        audit_event(
            "admin_execution_profile_trigger_deleted",
            actor=session.get("user_email"),
            target=trigger_id,
            result="success",
        )
        flash(f"Trigger definition {trigger_id} deleted.")
    return redirect(url_for("admin.execution_profiles", tab="triggers"))


@admin_bp.route("/execution-profiles/upsert", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def upsert_execution_profile():
    """Create or update a site-local execution profile."""
    raw_profile, errors = _parse_execution_profile_form()
    profile = None
    if not errors:
        profile, errors = normalize_profile(raw_profile)

    if errors or profile is None:
        audit_event(
            "admin_execution_profile_rejected",
            actor=session.get("user_email"),
            target=raw_profile.get("id", "")[:128],
            result="failure",
            level=logging.WARNING,
            details={"errors": errors},
        )
        flash("Execution profile was not saved: " + "; ".join(errors))
        edit_profile_id = raw_profile.get("id", "").strip()
        if edit_profile_id:
            return redirect(url_for("admin.execution_profiles", edit=edit_profile_id))
        return redirect(url_for("admin.execution_profiles", tab="profiles"))

    try:
        store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
        ids = request.form.getlist("destination_id")
        if ids:
            users = get_user_store()
            actor = current_actor(session.get("user_email", ""), users)
            store.save_profile_budget(profile, configured_registry(current_app.config), actor, ids,
                int(request.form.get("registry_revision", "")),
                expected_fingerprint=request.form.get("profile_fingerprint"))
        else:
            previous = next((p for p in store.list_profiles() if p["id"] == profile["id"]), None)
            if previous and not has_budget_binding(previous):
                profile["metadata_json"].pop("execution_mode", None)
            if previous and previous.get("allocation_project_id"):
                profile["allocation_project_id"] = previous["allocation_project_id"]
            store.upsert_profile(profile, actor=session.get("user_email", ""))
    except (sqlite3.Error, RegistryError) as exc:
        audit_event(
            "admin_execution_profile_save_failed",
            actor=session.get("user_email"),
            target=profile["id"],
            result="failure",
            level=logging.ERROR,
            details={"error": str(exc)},
        )
        flash(f"Execution profile was not saved: {exc}")
        return redirect(url_for("admin.execution_profiles", tab="profiles"))

    audit_event(
        "admin_execution_profile_saved",
        actor=session.get("user_email"),
        target=profile["id"],
        result="success",
        details={
            "enabled": profile["enabled"],
            "status": profile["status"],
            "code": profile["code"],
            "system": profile["system"],
            "exp": profile["exp"],
        },
    )
    flash(f"Execution profile {profile['id']} saved.")
    return redirect(url_for("admin.execution_profiles", tab="profiles"))


@admin_bp.route("/execution-profiles/<profile_id>/delete", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def delete_execution_profile(profile_id):
    """Delete a site-local execution profile."""
    store = ExecutionProfileStore(current_app.config.get("EXECUTION_PROFILE_DB_PATH"))
    if not store.delete_profile(profile_id, actor=session.get("user_email", "")):
        flash(f"Execution profile {profile_id} was not found.")
    else:
        audit_event(
            "admin_execution_profile_deleted",
            actor=session.get("user_email"),
            target=profile_id,
            result="success",
        )
        flash(f"Execution profile {profile_id} deleted.")
    return redirect(url_for("admin.execution_profiles", tab="profiles"))


@admin_bp.route("/execution-profiles/dry-run-submit", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def dry_run_execution_profile_submit():
    """Resolve an execution profile and render a GitLab trigger dry run."""
    db_path = current_app.config.get("EXECUTION_PROFILE_DB_PATH")
    store = ExecutionProfileStore(db_path)
    submit_plan = _build_execution_pipeline_plan(store)
    target_ref = submit_plan["target_ref"]
    profile_id = submit_plan["profile_id"]
    gitlab_target_id = submit_plan["gitlab_target_id"]
    code = submit_plan["code"]
    system = submit_plan["system"]
    exp = submit_plan["exp"]
    profile = submit_plan["profile"]
    plan = submit_plan["plan"]
    errors = submit_plan["errors"]
    status = "dry_run_ready" if not errors else "dry_run_blocked"
    request_id = store.create_execution_request(
        request_type="gitlab_pipeline",
        status=status,
        dry_run=True,
        profile_id=profile["id"] if profile else profile_id,
        target_ref=target_ref,
        code=code,
        system=system,
        exp=exp,
        payload={
            "api_url": plan.api_url,
            "gitlab_target": gitlab_target_id,
            "gitlab_project": submit_plan["gitlab_target"].repo
            if submit_plan["gitlab_target"]
            else "",
            "payload": plan.payload,
        },
        errors=errors,
        actor=session.get("user_email", ""),
    )

    audit_event(
        "admin_execution_profile_submit_dry_run",
        actor=session.get("user_email"),
        target=profile["id"] if profile else profile_id,
        result="success" if not errors else "failure",
        details={
            "request_id": request_id,
            "target_ref": target_ref,
            "gitlab_target": gitlab_target_id,
            "code": code,
            "system": system,
            "exp": exp,
            "errors": errors,
        },
    )

    return render_template(
        "admin_execution_profiles.html",
        profile_result=None,
        registered_profiles=[],
        profile_budget_summaries={},
        trigger_definitions=[],
        **_execution_history_context(db_path),
        trigger_observations=[],
        profile_filter="all",
        profile_filter_options=_profile_filter_options(),
        today=datetime.now(UTC).date().isoformat(),
        edit_profile=None,
        edit_trigger=None,
        default_target_ref=_default_trigger_ref(),
        dry_run_result={
            "request_id": request_id,
            "status": status,
            "profile": profile,
            "api_url": plan.api_url,
            "gitlab_target": gitlab_target_id,
            "gitlab_project": submit_plan["gitlab_target"].repo
            if submit_plan["gitlab_target"]
            else "",
            "payload_json": json.dumps(plan.payload, indent=2, sort_keys=True),
            "errors": errors,
            "warnings": plan.warnings,
        },
        submit_result=None,
        gitlab_targets=configured_gitlab_targets()[0],
    )


@admin_bp.route("/execution-profiles/submit", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=5, key_fn=_admin_rate_key, scope="admin_write")
def submit_execution_profile_pipeline():
    """Resolve an execution profile and submit a GitLab pipeline."""
    db_path = current_app.config.get("EXECUTION_PROFILE_DB_PATH")
    store = ExecutionProfileStore(db_path)
    submit_plan = _build_execution_pipeline_plan(store)
    target_ref = submit_plan["target_ref"]
    profile_id = submit_plan["profile_id"]
    gitlab_target = submit_plan["gitlab_target"]
    gitlab_target_id = submit_plan["gitlab_target_id"]
    code = submit_plan["code"]
    system = submit_plan["system"]
    exp = submit_plan["exp"]
    profile = submit_plan["profile"]
    plan = submit_plan["plan"]
    errors = list(submit_plan["errors"])
    submit_result = None

    if request.form.get("confirm_submit") != "on":
        errors.append("confirm_submit is required")

    if not errors and has_budget_binding(profile):
        try:
            require_budget_pipeline_capability(gitlab_target, plan.payload["ref"])
        except RegistryError as exc:
            errors.append(str(exc))

    if not errors:
        submit_result = submit_pipeline_plan(
            plan,
            token=configured_gitlab_trigger_token(gitlab_target),
        )
        errors.extend(submit_result.errors)

    if submit_result and submit_result.ok:
        status = "submitted"
    elif submit_result:
        status = "submit_failed"
    else:
        status = "submit_blocked"
    payload = {"api_url": plan.api_url, "payload": plan.payload}
    if gitlab_target_id:
        payload["gitlab_target"] = gitlab_target_id
    if gitlab_target:
        payload["gitlab_project"] = gitlab_target.repo
    if submit_result is not None:
        payload["submit"] = {
            "status_code": submit_result.status_code,
            "response": submit_result.response,
        }
    request_id = store.create_execution_request(
        request_type="gitlab_pipeline",
        status=status,
        dry_run=False,
        profile_id=profile["id"] if profile else profile_id,
        target_ref=target_ref,
        code=code,
        system=system,
        exp=exp,
        payload=payload,
        errors=errors,
        actor=session.get("user_email", ""),
    )

    audit_event(
        "admin_execution_profile_submit",
        actor=session.get("user_email"),
        target=profile["id"] if profile else profile_id,
        result="success" if status == "submitted" else "failure",
        details={
            "request_id": request_id,
            "target_ref": target_ref,
            "gitlab_target": gitlab_target_id,
            "code": code,
            "system": system,
            "exp": exp,
            "status": status,
            "http_status": submit_result.status_code if submit_result else 0,
            "errors": errors,
        },
    )

    return render_template(
        "admin_execution_profiles.html",
        profile_result=None,
        registered_profiles=[],
        profile_budget_summaries={},
        trigger_definitions=[],
        **_execution_history_context(db_path),
        trigger_observations=[],
        profile_filter="all",
        profile_filter_options=_profile_filter_options(),
        today=datetime.now(UTC).date().isoformat(),
        edit_profile=None,
        edit_trigger=None,
        default_target_ref=_default_trigger_ref(),
        dry_run_result=None,
        submit_result={
            "request_id": request_id,
            "status": status,
            "profile": profile,
            "api_url": plan.api_url,
            "gitlab_target": gitlab_target_id,
            "gitlab_project": gitlab_target.repo if gitlab_target else "",
            "payload_json": json.dumps(plan.payload, indent=2, sort_keys=True),
            "errors": errors,
            "warnings": plan.warnings,
            "response": submit_result.response if submit_result else {},
            "status_code": submit_result.status_code if submit_result else 0,
        },
        gitlab_targets=configured_gitlab_targets()[0],
    )


@admin_bp.route("/users/add", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def add_user():
    """Create a user invitation and show the generated invitation URL."""
    store = get_user_store()
    email = request.form.get("email", "").strip()
    affiliations = _parse_requested_affiliations()
    if affiliations is None:
        return redirect(url_for("admin.users"))

    if not email:
        flash("Email is required.")
        return redirect(url_for("admin.users"))
    if not is_valid_email(email):
        audit_event(
            "admin_user_invite_rejected",
            actor=session.get("user_email"),
            target=email[:64],
            result="failure",
            level=logging.WARNING,
            details={"reason": "invalid_email_format"},
        )
        flash("Invalid email address.")
        return redirect(url_for("admin.users"))

    if store.user_exists(email):
        flash(f"User {email} is already registered. Use 'Reinvite' to reset their TOTP.")
        return redirect(url_for("admin.users"))

    token = store.create_invitation(email, affiliations)
    invitation_url = url_for("auth.setup", token=token, _external=True)

    audit_event(
        "admin_user_invited",
        actor=session.get("user_email"),
        target=email,
        result="success",
        details={"affiliations": affiliations},
    )
    flash(f"Invitation created for {email}.")
    return _render_users_page(invitation_url)


@admin_bp.route("/users/<email>/delete", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def delete_user(email):
    """Delete a user unless the current admin targets their own account."""
    if email == session.get("user_email"):
        audit_event(
            "admin_user_delete_blocked",
            actor=session.get("user_email"),
            target=email,
            result="failure",
            level=logging.WARNING,
            details={"reason": "self_delete"},
        )
        flash("You cannot delete your own account.")
        return redirect(url_for("admin.users"))
    store = get_user_store()
    affiliations = _user_affiliations(store, email)
    if affiliations is None:
        flash(f"User {email} not found.")
        return redirect(url_for("admin.users"))
    if "admin" in affiliations and _admin_user_count(store) <= 1:
        audit_event(
            "admin_user_delete_blocked",
            actor=session.get("user_email"),
            target=email,
            result="failure",
            level=logging.WARNING,
            details={"reason": "only_admin"},
        )
        flash("You cannot delete the only admin user.")
        return redirect(url_for("admin.users"))
    store.delete_user(email)
    audit_event(
        "admin_user_deleted",
        actor=session.get("user_email"),
        target=email,
        result="success",
    )
    flash(f"User {email} has been deleted.")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<email>/affiliations", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def update_affiliations(email):
    """Update the affiliations stored for a user."""
    store = get_user_store()
    current_affiliations = _user_affiliations(store, email)
    if current_affiliations is None:
        flash(f"User {email} not found.")
        return redirect(url_for("admin.users"))
    affiliations = _parse_requested_affiliations()
    if affiliations is None:
        return redirect(url_for("admin.users"))
    if (
        "admin" in current_affiliations
        and "admin" not in affiliations
        and _admin_user_count(store) <= 1
    ):
        audit_event(
            "admin_affiliation_change_blocked",
            actor=session.get("user_email"),
            target=email,
            result="failure",
            level=logging.WARNING,
            details={"reason": "only_admin"},
        )
        flash("You cannot remove admin from the only admin user.")
        return redirect(url_for("admin.users"))
    store.update_affiliations(email, affiliations)
    audit_event(
        "admin_affiliation_changed",
        actor=session.get("user_email"),
        target=email,
        result="success",
        details={
            "old_affiliations": current_affiliations,
            "new_affiliations": affiliations,
        },
    )
    flash(f"Affiliations updated for {email}.")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<email>/reinvite", methods=["POST"])
@admin_required
@rate_limited(max_per_minute=20, key_fn=_admin_rate_key, scope="admin_write")
def reinvite_user(email):
    """Generate a new invitation link after clearing the current TOTP secret."""
    store = get_user_store()

    if not store.user_exists(email):
        flash(f"User {email} not found.")
        return redirect(url_for("admin.users"))

    # Invalidate the current secret before issuing a new invitation.
    store.clear_totp_secret(email)
    affiliations = store.get_affiliations(email)
    token = store.create_invitation(email, affiliations)
    invitation_url = url_for("auth.setup", token=token, _external=True)

    audit_event(
        "admin_user_reinvited",
        actor=session.get("user_email"),
        target=email,
        result="success",
        details={"affiliations": affiliations},
    )
    flash(f"Reinvitation created for {email}.")
    return _render_users_page(invitation_url)
