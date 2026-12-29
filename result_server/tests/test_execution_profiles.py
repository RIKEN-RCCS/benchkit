"""Tests for the SQLite execution profile registry and admin display."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.parse
from contextlib import contextmanager
from datetime import UTC, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_support import build_portal_route_app, install_portal_test_stubs

install_portal_test_stubs()

from utils.execution_profiles import (  # noqa: E402
    ExecutionProfileStore,
    import_execution_profiles_json,
    load_execution_profiles,
    normalize_profile,
    normalize_trigger_definition,
)
from utils.gitlab_pipeline import (  # noqa: E402
    GitLabPipelineSubmitResult,
    build_pipeline_plan,
    configured_gitlab_target,
    configured_gitlab_targets,
    configured_gitlab_trigger_token,
    submit_pipeline_plan,
)
from routes.admin import _portal_result_server_url  # noqa: E402
from trigger_runner import (  # noqa: E402
    cron_matches,
    _build_trigger_plan,
    _git_ls_remote,
    run_triggers,
)


class _Store:
    def __init__(self):
        self.users = {
            'admin@test.com': dict(email='admin@test.com', totp_secret='synthetic-secret', affiliations=['admin']),
            'applicant@test.com': dict(email='applicant@test.com', totp_secret='synthetic-secret', affiliations=['app']),
        }

    def get_user(self, email):
        return self.users.get(email)

    def list_users(self):
        return []


def _login_admin(client):
    from test_support import authorize_test_session
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["user_email"] = "admin@test.com"
        sess["user_affiliations"] = ["admin"]
        authorize_test_session(client.application, sess)


def _login_user(client, email="applicant@test.com", affiliations=None):
    from test_support import authorize_test_session
    store = client.application.config['USER_STORE']
    if isinstance(store, _Store):
        store.users[email] = dict(email=email, totp_secret='synthetic-secret',
                                 affiliations=affiliations if affiliations is not None else ['app'])
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["user_email"] = email
        sess["user_affiliations"] = affiliations if affiliations is not None else ["app"]
        authorize_test_session(client.application, sess)


def _admin_app(db_path):
    received = tempfile.mkdtemp()
    estimated = tempfile.mkdtemp()
    app = build_portal_route_app(
        templates_dir=os.path.join(os.path.dirname(__file__), "..", "templates"),
        received_dir=received,
        estimated_dir=estimated,
        user_store=_Store(),
    )
    app.config["EXECUTION_PROFILE_DB_PATH"] = str(db_path)
    return app, (received, estimated)


def _cleanup(paths):
    for path in paths:
        shutil.rmtree(path)


def _profile(**overrides):
    profile = {
        "id": "source-system-demoapp-nightly",
        "display_name": "SourceSystem DemoApp nightly",
        "enabled": True,
        "status": "approved",
        "owner": "project-a",
        "activity": "FutureSystem",
        "code": "demoapp",
        "system": ["SourceSystem"],
        "exp": ["case0"],
        "allocation_project_id": "project00010",
        "scheduler_extra_args": "--account=site-local",
        "visibility": "public-results",
        "valid_from": "2026-01-01",
        "valid_until": "2027-03-31",
        "approved_by": "admin@test.com",
        "approved_at": "2026-09-01T00:00:00Z",
        "metadata_json": {"terms_version": "v1"},
    }
    profile.update(overrides)
    normalized, errors = normalize_profile(profile)
    assert errors == []
    assert normalized is not None
    return normalized


def _scheduled_trigger(**overrides):
    trigger = {
        "id": "source-system-demoapp-nightly-trigger",
        "trigger_type": "scheduled",
        "profile_id": "source-system-demoapp-nightly",
        "enabled": True,
        "gitlab_target": "default",
        "target_ref": "develop",
        "cron_expr": "0 2 * * *",
        "timezone": "Asia/Tokyo",
    }
    trigger.update(overrides)
    normalized, errors = normalize_trigger_definition(trigger)
    assert errors == []
    assert normalized is not None
    return normalized


def test_execution_and_trigger_project_names_keep_target_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TARGETS", "kit=gitlab.com/group/benchkit")
    db = tmp_path / "profiles.sqlite"
    store = ExecutionProfileStore(str(db))
    store.upsert_profile(_profile(), actor="admin@test.com")
    store.upsert_trigger_definition(_scheduled_trigger(gitlab_target="kit"), actor="admin@test.com")
    app, dirs = _admin_app(db)
    try:
        with app.test_client() as client:
            _login_admin(client)
            profiles = client.get("/admin/execution-profiles?tab=profiles")
            triggers = client.get("/admin/execution-profiles?tab=triggers")
        assert b'name="gitlab_target" value="kit"' in profiles.data
        assert b'GitLab.com / group/benchkit' in profiles.data
        assert b'value="kit"' in triggers.data
        assert triggers.data.count(b'GitLab.com / group/benchkit') >= 2
    finally:
        _cleanup(dirs)


def test_execution_profile_store_creates_sqlite_registry(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(), actor="admin@test.com")

    result = load_execution_profiles(str(db_path))

    assert result.exists is True
    assert result.errors == []
    assert result.enabled_count == 1
    assert result.disabled_count == 0
    assert result.profiles[0]["id"] == "source-system-demoapp-nightly"
    assert result.profiles[0]["status"] == "approved"
    assert result.profiles[0]["code"] == ["demoapp"]
    assert result.profiles[0]["system"] == ["SourceSystem"]
    assert result.profiles[0]["exp"] == ["case0"]
    assert result.profiles[0]["allocation_project_id"] == "project00010"
    assert result.profiles[0]["scheduler_extra_args"] == "--account=site-local"
    assert result.profiles[0]["metadata_json"] == {"terms_version": "v1"}


def test_normalize_profile_rejects_invalid_allocation_project_id():
    normalized, errors = normalize_profile(
        {
            "id": "source-system-demoapp-nightly",
            "allocation_project_id": "project00010 --qos=debug",
        }
    )

    assert normalized is not None
    assert errors == [
        "profile[0] has invalid allocation_project_id: project00010 --qos=debug"
    ]


def test_execution_profile_store_updates_profile_and_scopes(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["SourceSystem"], exp=["case0"]), actor="admin")
    store.upsert_profile(
        _profile(
            system=["SourceSystem", "PeerSystem"],
            exp=[],
            scheduler_extra_args="--account=updated",
        ),
        actor="admin",
    )

    result = load_execution_profiles(str(db_path))

    assert len(result.profiles) == 1
    assert result.profiles[0]["system"] == ["PeerSystem", "SourceSystem"]
    assert result.profiles[0]["exp"] == []
    assert result.profiles[0]["scheduler_extra_args"] == "--account=updated"


def test_execution_profile_request_approval_creates_profile(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    request_id = store.create_profile_request(
        requested_profile=_profile(id="demoapp-demosystem-request", status="draft"),
        requester_email="applicant@test.com",
        requester_affiliation="project-a",
        status="submitted",
        actor="applicant@test.com",
    )

    request_row = store.get_profile_request(request_id)
    assert request_row is not None
    assert request_row["profile_id"] == "demoapp-demosystem-request"
    assert request_row["status"] == "submitted"
    assert request_row["requested_profile"]["status"] == "draft"

    ok, errors = store.review_profile_request(
        request_id,
        action="approve",
        actor="approver@test.com",
        comment="approved for test",
    )

    assert ok is True
    assert errors == []
    reviewed = store.get_profile_request(request_id)
    assert reviewed["status"] == "approved"
    assert reviewed["reviewer_email"] == "approver@test.com"
    assert reviewed["created_profile_id"] == "demoapp-demosystem-request"
    profile = load_execution_profiles(str(db_path)).profiles[0]
    assert profile["id"] == "demoapp-demosystem-request"
    assert profile["status"] == "approved"
    assert profile["approved_by"] == "approver@test.com"
    assert profile["approved_at"].endswith("Z")
    events = store.list_profile_request_events(request_id)
    assert [event["event_type"] for event in events] == [
        "profile_request_submitted",
        "profile_request_approved",
    ]


def test_execution_profile_request_reject_does_not_create_profile(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    request_id = store.create_profile_request(
        requested_profile=_profile(id="demoapp-rejected", status="draft"),
        requester_email="applicant@test.com",
        status="submitted",
        actor="applicant@test.com",
    )

    ok, errors = store.review_profile_request(
        request_id,
        action="reject",
        actor="approver@test.com",
        comment="not enough information",
    )

    assert ok is True
    assert errors == []
    reviewed = store.get_profile_request(request_id)
    assert reviewed["status"] == "rejected"
    assert reviewed["review_comment"] == "not enough information"
    assert load_execution_profiles(str(db_path)).profiles == []


def test_execution_profile_summary_counts_status_and_expiration(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(id="approved"), actor="admin")
    store.upsert_profile(_profile(id="paused", status="paused"), actor="admin")
    store.upsert_profile(
        _profile(id="expired", valid_until="2000-01-01"),
        actor="admin",
    )

    result = load_execution_profiles(str(db_path))

    assert result.approved_count == 2
    assert result.inactive_count == 1
    assert result.expired_count == 1


def test_execution_profile_store_sets_approval_fields_from_actor(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    profile = _profile(
        approved_by="manual@example.org",
        approved_at="1999-01-01T00:00:00Z",
    )

    store.upsert_profile(profile, actor="admin@test.com")

    result = load_execution_profiles(str(db_path))
    assert result.profiles[0]["approved_by"] == "admin@test.com"
    assert result.profiles[0]["approved_at"].endswith("Z")
    assert result.profiles[0]["approved_at"] != "1999-01-01T00:00:00Z"


def test_execution_profile_store_preserves_existing_approval_on_update(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["SourceSystem"]), actor="approver@test.com")
    first = load_execution_profiles(str(db_path)).profiles[0]

    store.upsert_profile(_profile(system=["SourceSystem", "PeerSystem"]), actor="editor@test.com")

    result = load_execution_profiles(str(db_path))
    assert result.profiles[0]["approved_by"] == "approver@test.com"
    assert result.profiles[0]["approved_at"] == first["approved_at"]


def test_execution_profile_store_creates_scheduled_trigger_definition(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-nightly",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "gitlab_target": "swc",
            "target_ref": "develop",
            "cron_expr": "0 2 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None

    store.upsert_trigger_definition(trigger, actor="admin@test.com")

    triggers = store.list_trigger_definitions()
    assert len(triggers) == 1
    assert triggers[0]["id"] == "source-system-demoapp-nightly"
    assert triggers[0]["trigger_type"] == "scheduled"
    assert triggers[0]["profile_id"] == "source-system-demoapp-nightly"
    assert triggers[0]["cron_expr"] == "0 2 * * *"
    assert triggers[0]["timezone"] == "Asia/Tokyo"
    assert triggers[0]["gitlab_target"] == "swc"
    assert triggers[0]["target_ref"] == "develop"


def test_execution_profile_store_creates_watch_event_trigger_definition(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "target_ref": "develop",
            "watch_kind": "repo_ref",
            "watch_targets": (
                "https://example.test/demoapp.git@master\n"
                "https://example.test/demoapp.git@develop"
            ),
            "match_mode": "any",
        }
    )
    assert errors == []
    assert trigger is not None

    store.upsert_trigger_definition(trigger, actor="admin@test.com")

    triggers = store.list_trigger_definitions()
    assert triggers[0]["trigger_type"] == "watch_event"
    assert triggers[0]["target_ref"] == "develop"
    assert triggers[0]["watch_kind"] == "repo_ref"
    assert triggers[0]["watch_targets"] == [
        "https://example.test/demoapp.git@master",
        "https://example.test/demoapp.git@develop",
    ]
    assert triggers[0]["match_mode"] == "any"


def test_resume_profile_request_restores_only_previously_enabled_triggers(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    profile = _profile(id="demoapp-profile")
    store.upsert_profile(profile, actor="admin@test.com")
    store.upsert_trigger_definition(
        _scheduled_trigger(
            id="demoapp-profile-scheduled",
            profile_id=profile["id"],
            enabled=True,
        ),
        actor="admin@test.com",
    )
    store.upsert_trigger_definition(
        _scheduled_trigger(
            id="demoapp-profile-watch",
            profile_id=profile["id"],
            trigger_type="watch_event",
            enabled=False,
            watch_kind="repo_ref",
            watch_targets=["https://example.test/demoapp.git@main"],
        ),
        actor="admin@test.com",
    )
    pause_request_id = store.create_profile_request(
        requested_profile=profile,
        requester_email="applicant@test.com",
        request_type="pause_profile",
        source_profile_id=profile["id"],
        actor="applicant@test.com",
    )

    ok, errors = store.review_profile_request(
        pause_request_id,
        action="approve",
        actor="approver@test.com",
    )

    assert ok, errors
    assert {
        trigger["id"]: trigger["enabled"]
        for trigger in store.list_trigger_definitions()
    } == {
        "demoapp-profile-scheduled": False,
        "demoapp-profile-watch": False,
    }
    with sqlite3.connect(db_path) as conn:
        pause_payload = conn.execute(
            """
            SELECT payload_json
            FROM execution_profile_events
            WHERE event_type = 'profile_request_paused'
            """
        ).fetchone()[0]
    assert json.loads(pause_payload)["trigger_states"] == [
        {"id": "demoapp-profile-scheduled", "enabled": True},
        {"id": "demoapp-profile-watch", "enabled": False},
    ]

    resume_request_id = store.create_profile_request(
        requested_profile=profile,
        requester_email="applicant@test.com",
        request_type="resume_profile",
        source_profile_id=profile["id"],
        actor="applicant@test.com",
    )
    ok, errors = store.review_profile_request(
        resume_request_id,
        action="approve",
        actor="approver@test.com",
    )

    assert ok, errors
    assert {
        trigger["id"]: trigger["enabled"]
        for trigger in store.list_trigger_definitions()
    } == {
        "demoapp-profile-scheduled": True,
        "demoapp-profile-watch": False,
    }


def test_watch_event_trigger_rejects_repo_ref_git_option_target():
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "watch_kind": "repo_ref",
            "watch_targets": "--upload-pack=/tmp/pwn@master",
            "match_mode": "any",
        }
    )

    assert trigger is not None
    assert errors == [
        "trigger[0] has invalid repo_ref watch target: --upload-pack=/tmp/pwn@master"
    ]


def test_git_ls_remote_uses_option_separator(monkeypatch):
    captured = {}

    class Completed:
        stdout = "abc123\trefs/heads/main\n"

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return Completed()

    monkeypatch.setattr("trigger_runner.subprocess.run", fake_run)

    assert _git_ls_remote("https://example.test/repo.git", "main") == "abc123"
    assert captured["args"] == [
        "git",
        "ls-remote",
        "--",
        "https://example.test/repo.git",
        "main",
    ]
    assert captured["kwargs"]["check"] is True


def test_execution_profile_store_records_trigger_observations_and_runs(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "watch_kind": "repo_ref",
            "watch_targets": "https://example.test/demoapp.git@master",
            "match_mode": "any",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")

    store.upsert_trigger_observation(
        "source-system-demoapp-watch",
        "https://example.test/demoapp.git@master",
        "abc123",
        observed_at="2026-08-06T00:00:00Z",
    )
    run_id = store.create_trigger_run(
        trigger_id="source-system-demoapp-watch",
        trigger_type="watch_event",
        status="would_submit",
        dry_run=True,
        reason="repo_ref:https://example.test/demoapp.git@master",
        payload={"payload": {"variables": {"BK_TRIGGER_ID": "source-system-demoapp-watch"}}},
        errors=[],
        actor="trigger_runner",
    )

    observations = store.list_trigger_observations("source-system-demoapp-watch")
    runs = store.list_trigger_runs("source-system-demoapp-watch")
    assert observations == [
        {
            "trigger_id": "source-system-demoapp-watch",
            "target": "https://example.test/demoapp.git@master",
            "fingerprint": "abc123",
            "observed_at": "2026-08-06T00:00:00Z",
        }
    ]
    assert runs[0]["id"] == run_id
    assert runs[0]["status"] == "would_submit"
    assert runs[0]["payload_json"]["payload"]["variables"]["BK_TRIGGER_ID"] == "source-system-demoapp-watch"


def test_trigger_lock_diagnostics_do_not_expose_driver_text(tmp_path, monkeypatch, capsys):
    from trigger_runner import main
    from utils.encrypted_sqlite import EncryptedDatabaseError

    monkeypatch.setattr(ExecutionProfileStore, "migrate", lambda self: None)

    @contextmanager
    def fail_connect(self):
        raise EncryptedDatabaseError("synthetic-secret", reason=str(tmp_path))
        yield

    monkeypatch.setattr(ExecutionProfileStore, "connect", fail_connect)
    assert main(["--db", str(tmp_path / "profile.db"), "--dry-run"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    event = json.loads(output.err)
    assert event == dict(event="trigger_lock_failed", stage="connect", reason="STORAGE_ERROR",
                         elapsed_ms=event["elapsed_ms"])

    class Reader:
        def execute(self, *args):
            error = sqlite3.OperationalError("synthetic-secret")
            error.sqlite_errorcode = sqlite3.SQLITE_LOCKED | (1 << 8)
            raise error

    @contextmanager
    def connect(self):
        yield Reader()

    monkeypatch.setattr(ExecutionProfileStore, "connect", connect)
    assert main(["--db", str(tmp_path / "profile.db"), "--dry-run"]) == 1
    event = json.loads(capsys.readouterr().err)
    assert event == dict(event="trigger_lock_failed", stage="read", reason="SQLITE_LOCKED",
                         elapsed_ms=event["elapsed_ms"])


def test_execution_profile_store_acquires_and_releases_trigger_runner_lock(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))

    assert store.acquire_trigger_runner_lock(
        "default",
        owner="runner-a",
        ttl_seconds=60,
        now="2026-08-06T00:00:00Z",
    )
    assert not store.acquire_trigger_runner_lock(
        "default",
        owner="runner-b",
        ttl_seconds=60,
        now="2026-08-06T00:00:30Z",
    )
    assert store.acquire_trigger_runner_lock(
        "default",
        owner="runner-b",
        ttl_seconds=60,
        now="2026-08-06T00:01:01Z",
    )
    assert not store.release_trigger_runner_lock(
        "default",
        owner="runner-a",
        now="2026-08-06T00:01:02Z",
    )
    assert store.release_trigger_runner_lock(
        "default",
        owner="runner-b",
        now="2026-08-06T00:01:02Z",
    )
    assert store.acquire_trigger_runner_lock(
        "default",
        owner="runner-a",
        ttl_seconds=60,
        now="2026-08-06T00:01:02Z",
    )


def test_trigger_runner_cron_matches_basic_fields():
    now = datetime(2026, 8, 10, 1, 30, tzinfo=UTC)

    assert cron_matches("30 1 * * 1", now) == (True, [])
    assert cron_matches("*/15 * * * *", now) == (True, [])
    assert cron_matches("0 2 * * *", now) == (False, [])
    assert cron_matches("0 2 *", now) == (False, ["cron expression must have 5 fields"])


def test_trigger_runner_plan_includes_profile_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(activity="ActivityAlpha"), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-1400",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "target_ref": "develop",
            "cron_expr": "0 14 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None

    payload, plan_errors = _build_trigger_plan(
        store,
        trigger,
        result_server_url="https://portal.example.test/dev",
        trigger_reason="cron:0 14 * * *@2026-08-07T14:00+09:00",
        now=datetime(2026, 8, 7, 5, 0, tzinfo=UTC),
    )

    variables = payload["payload"]["variables"]
    assert plan_errors == []
    assert variables["BK_EXECUTION_ACTIVITY"] == "ActivityAlpha"
    assert variables["BK_ALLOCATION_PROJECT_ID"] == "project00010"
    assert variables["RESULT_SERVER"] == "https://portal.example.test/dev"


def test_trigger_runner_blocks_scheduled_trigger_outside_profile_period(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(system=["DemoSystem"], valid_until="2000-01-01"),
        actor="admin@test.com",
    )
    trigger, errors = normalize_trigger_definition(
        {
            "id": "demoapp-demosystem-1400",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "target_ref": "develop",
            "cron_expr": "0 10 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 0, 15, tzinfo=UTC),
        submit_pipeline=lambda plan, *, token: (_ for _ in ()).throw(AssertionError("submitted")),
        use_lock=False,
    )

    assert evaluations[0].should_fire is False
    assert evaluations[0].status == "blocked"
    assert evaluations[0].errors == [
        "execution profile expired on 2000-01-01: source-system-demoapp-nightly"
    ]


def test_trigger_runner_scheduled_submit_is_deduped_per_due_minute(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "trigger-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "demoapp-demosystem-1400",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "target_ref": "develop",
            "cron_expr": "0 10 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    submitted = []

    def fake_submit(plan, *, token):
        submitted.append((plan, token))
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": len(submitted)},
            errors=[],
        )

    first = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 0, 15, tzinfo=UTC),
        submit_pipeline=fake_submit,
        use_lock=False,
    )
    second = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 0, 45, tzinfo=UTC),
        submit_pipeline=fake_submit,
        use_lock=False,
    )

    assert len(submitted) == 1
    assert first[0].status == "submitted"
    assert first[0].reason == "cron:0 10 * * *@2026-08-07T10:00+09:00"
    assert first[0].payload["payload"]["variables"]["BK_TRIGGER_REASON"] == first[0].reason
    assert second[0].status == "already_submitted"
    assert second[0].reason == first[0].reason
    third = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 0, 50, tzinfo=UTC),
        submit_pipeline=fake_submit,
        use_lock=False,
    )
    assert third[0].status == "already_submitted"

    runs = ExecutionProfileStore(str(db_path)).list_trigger_runs("demoapp-demosystem-1400")
    assert [row["status"] for row in runs[:2]] == ["already_submitted", "submitted"]
    assert sum(1 for row in runs if row["status"] == "already_submitted") == 1


def test_trigger_runner_blocks_due_trigger_without_target_ref(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.delenv("RESULT_SERVER_GITLAB_REF", raising=False)
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "demoapp-demosystem-1400",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "cron_expr": "0 10 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 0, 15, tzinfo=UTC),
        submit_pipeline=lambda plan, *, token: (_ for _ in ()).throw(AssertionError("submitted")),
        use_lock=False,
    )

    assert evaluations[0].should_fire is False
    assert evaluations[0].status == "blocked"
    assert "trigger target_ref is required; set target_ref or RESULT_SERVER_GITLAB_REF" in evaluations[0].errors


def test_trigger_runner_scheduled_submit_catches_late_timer_tick(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "trigger-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "demoapp-demosystem-1400",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "target_ref": "develop",
            "cron_expr": "0 10 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    submitted = []

    def fake_submit(plan, *, token):
        submitted.append((plan, token))
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": 123},
            errors=[],
        )

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 3, 0, tzinfo=UTC),
        submit_pipeline=fake_submit,
        use_lock=False,
        schedule_lookback_minutes=5,
    )

    assert len(submitted) == 1
    assert evaluations[0].status == "submitted"
    assert evaluations[0].reason == "cron:0 10 * * *@2026-08-07T10:00+09:00"


def test_trigger_runner_scheduled_dedup_accepts_recent_legacy_reason(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "trigger-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "demoapp-demosystem-1400",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "target_ref": "develop",
            "cron_expr": "0 10 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    store.create_trigger_run(
        trigger_id="demoapp-demosystem-1400",
        trigger_type="scheduled",
        status="submitted",
        dry_run=False,
        reason="cron:0 10 * * *",
    )
    with store.connect() as conn:
        conn.execute(
            """
            UPDATE trigger_runs
            SET created_at = ?, updated_at = ?
            WHERE trigger_id = ? AND status = ?
            """,
            (
                "2026-08-07T01:00:30Z",
                "2026-08-07T01:00:30Z",
                "demoapp-demosystem-1400",
                "submitted",
            ),
        )
    submitted = []

    def fake_submit(plan, *, token):
        submitted.append((plan, token))
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": 123},
            errors=[],
        )

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        submit=True,
        now=datetime(2026, 8, 7, 1, 0, 45, tzinfo=UTC),
        submit_pipeline=fake_submit,
        use_lock=False,
    )

    assert submitted == []
    assert evaluations[0].status == "already_submitted"
    assert evaluations[0].reason == "cron:0 10 * * *@2026-08-07T10:00+09:00"


def test_trigger_runner_dry_run_detects_repo_ref_change_and_records_run(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REF", "develop")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "watch_kind": "repo_ref",
            "watch_targets": (
                "https://example.test/demoapp.git@master\n"
                "https://example.test/demoapp.git@develop"
            ),
            "match_mode": "any",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")

    fingerprint_suffix = "initial"

    def fake_ls_remote(repo, ref):
        return f"{repo}:{ref}:{fingerprint_suffix}"

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=True,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        now=datetime(2026, 8, 7, 1, 0, tzinfo=UTC),
        ls_remote=fake_ls_remote,
    )

    assert len(evaluations) == 1
    evaluation = evaluations[0]
    assert evaluation.should_fire is False
    assert evaluation.status == "would_initialize"
    assert all(item["initialized"] is True for item in evaluation.observations)
    assert all(item["changed"] is False for item in evaluation.observations)
    variables = evaluation.payload["payload"]["variables"]
    assert variables["code"] == "demoapp"
    assert variables["system"] == "DemoSystem"
    assert variables["RESULT_SERVER"] == "https://fncx.r-ccs.riken.jp/dev2"
    assert variables["BK_TRIGGER_ID"] == "source-system-demoapp-watch"
    assert variables["BK_TRIGGER_TYPE"] == "watch_event"
    assert variables["BK_TRIGGER_REASON"].startswith("repo_ref:")

    stored = ExecutionProfileStore(str(db_path))
    observations = stored.list_trigger_observations("source-system-demoapp-watch")
    runs = stored.list_trigger_runs("source-system-demoapp-watch")
    assert observations == []
    assert runs[0]["status"] == "would_initialize"

    initialized = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        now=datetime(2026, 8, 7, 1, 0, 30, tzinfo=UTC),
        ls_remote=fake_ls_remote,
    )
    assert initialized[0].status == "would_initialize"
    stored = ExecutionProfileStore(str(db_path))
    observations = stored.list_trigger_observations("source-system-demoapp-watch")
    assert len(observations) == 2
    observed_at_by_target = {
        observation["target"]: observation["observed_at"]
        for observation in observations
    }

    second = run_triggers(
        db_path=str(db_path),
        dry_run=True,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        now=datetime(2026, 8, 7, 1, 1, tzinfo=UTC),
        ls_remote=fake_ls_remote,
    )
    assert second[0].should_fire is False
    assert second[0].status == "unchanged"
    after_second_store = ExecutionProfileStore(str(db_path))
    second_observations = after_second_store.list_trigger_observations("source-system-demoapp-watch")
    assert {
        observation["target"]: observation["observed_at"]
        for observation in second_observations
    } == observed_at_by_target
    runs_after_second = after_second_store.list_trigger_runs("source-system-demoapp-watch")
    assert sum(1 for row in runs_after_second if row["status"] == "unchanged") == 1

    repeated = run_triggers(
        db_path=str(db_path),
        dry_run=True,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        now=datetime(2026, 8, 7, 1, 2, tzinfo=UTC),
        ls_remote=fake_ls_remote,
    )
    assert repeated[0].should_fire is False
    assert repeated[0].status == "unchanged"
    runs_after_repeated = ExecutionProfileStore(str(db_path)).list_trigger_runs("source-system-demoapp-watch")
    assert sum(1 for row in runs_after_repeated if row["status"] == "unchanged") == 1

    fingerprint_suffix = "changed"
    third = run_triggers(
        db_path=str(db_path),
        dry_run=True,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        now=datetime(2026, 8, 7, 1, 3, tzinfo=UTC),
        ls_remote=fake_ls_remote,
    )
    assert third[0].should_fire is True
    assert third[0].status == "would_submit"
    changed_observations = ExecutionProfileStore(str(db_path)).list_trigger_observations("source-system-demoapp-watch")
    assert {
        observation["target"]: observation["observed_at"]
        for observation in changed_observations
    } == observed_at_by_target


def test_trigger_runner_submit_records_submitted_run(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "trigger-token")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REF", "develop")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "watch_kind": "repo_ref",
            "watch_targets": "https://example.test/demoapp.git@master",
            "match_mode": "any",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    store.upsert_trigger_observation(
        "source-system-demoapp-watch",
        "https://example.test/demoapp.git@master",
        "old-fingerprint",
    )
    submitted = []

    def fake_ls_remote(repo, ref):
        return f"{repo}:{ref}:new-fingerprint"

    def fake_submit(plan, *, token):
        submitted.append((plan, token))
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": 123},
            errors=[],
        )

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        submit=True,
        ls_remote=fake_ls_remote,
        submit_pipeline=fake_submit,
    )

    assert len(submitted) == 1
    plan, token = submitted[0]
    assert token == "trigger-token"
    assert plan.api_url == "https://gitlab.example.org/api/v4/projects/group%2Fbenchkit/trigger/pipeline"
    assert plan.payload["ref"] == "develop"
    assert plan.payload["variables"]["RESULT_SERVER"] == "https://fncx.r-ccs.riken.jp/dev2"
    assert evaluations[0].status == "submitted"
    assert evaluations[0].errors == []

    stored = ExecutionProfileStore(str(db_path))
    runs = stored.list_trigger_runs("source-system-demoapp-watch")
    assert runs[0]["status"] == "submitted"
    assert runs[0]["dry_run"] is False
    assert runs[0]["errors"] == []
    observations = stored.list_trigger_observations("source-system-demoapp-watch")
    assert observations[0]["fingerprint"] == "https://example.test/demoapp.git:master:new-fingerprint"


def test_trigger_runner_submit_failure_keeps_repo_ref_observation(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "trigger-token")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REF", "develop")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "watch_kind": "repo_ref",
            "watch_targets": "https://example.test/demoapp.git@master",
            "match_mode": "any",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    store.upsert_trigger_observation(
        "source-system-demoapp-watch",
        "https://example.test/demoapp.git@master",
        "old-fingerprint",
    )

    def fake_ls_remote(repo, ref):
        return f"{repo}:{ref}:new-fingerprint"

    def fake_submit(plan, *, token):
        return GitLabPipelineSubmitResult(
            status_code=500,
            response={"message": "failed"},
            errors=["submit failed"],
        )

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=False,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        record_observations=True,
        submit=True,
        ls_remote=fake_ls_remote,
        submit_pipeline=fake_submit,
    )

    assert evaluations[0].status == "submit_failed"
    observations = ExecutionProfileStore(str(db_path)).list_trigger_observations("source-system-demoapp-watch")
    assert observations[0]["fingerprint"] == "old-fingerprint"


def test_trigger_runner_skips_when_lock_is_held(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(system=["DemoSystem"]), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-watch",
            "trigger_type": "watch_event",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "watch_kind": "repo_ref",
            "watch_targets": "https://example.test/demoapp.git@master",
            "match_mode": "any",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    assert store.acquire_trigger_runner_lock(
        "default",
        owner="other-runner",
        ttl_seconds=300,
        now="2026-08-06T00:00:00Z",
    )

    def fail_ls_remote(repo, ref):
        raise AssertionError("locked runner must not observe watch targets")

    evaluations = run_triggers(
        db_path=str(db_path),
        dry_run=True,
        result_server_url="https://fncx.r-ccs.riken.jp/dev2",
        now=datetime(2026, 8, 6, 0, 1, tzinfo=UTC),
        ls_remote=fail_ls_remote,
    )

    assert len(evaluations) == 1
    assert evaluations[0].trigger_id == "__runner__"
    assert evaluations[0].status == "runner_locked"
    runs = ExecutionProfileStore(str(db_path)).list_trigger_runs("__runner__")
    assert runs[0]["status"] == "runner_locked"


def test_execution_profile_store_resolves_approved_matching_profile(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(id="generic", code=[], system=[], scheduler_extra_args="--account=generic"),
        actor="admin",
    )
    store.upsert_profile(
        _profile(
            id="source-system-demoapp",
            code=["demoapp"],
            system=["SourceSystem"],
            scheduler_extra_args="--account=source-system-demoapp",
        ),
        actor="admin",
    )

    result = store.resolve_profile(code="demoapp", system="SourceSystem")

    assert result.errors == []
    assert result.profile["id"] == "source-system-demoapp"
    assert result.scheduler_extra_args == "--account=source-system-demoapp"


def test_execution_profile_store_rejects_unapproved_or_disabled_matches(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(id="draft", status="draft"), actor="admin")
    store.upsert_profile(_profile(id="disabled", enabled=False), actor="admin")

    result = store.resolve_profile(code="demoapp", system="SourceSystem")

    assert result.profile is None
    assert result.errors == ["no approved execution profile matches target"]


def test_execution_profile_store_rejects_profiles_outside_valid_period(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(id="expired", valid_until="2000-01-01"),
        actor="admin",
    )
    store.upsert_profile(
        _profile(id="future", valid_from="2999-01-01"),
        actor="admin",
    )

    expired = store.resolve_profile(profile_id="expired", code="demoapp", system="SourceSystem")
    future = store.resolve_profile(profile_id="future", code="demoapp", system="SourceSystem")
    inferred = store.resolve_profile(code="demoapp", system="SourceSystem")

    assert expired.profile is None
    assert expired.errors == ["execution profile expired on 2000-01-01: expired"]
    assert future.profile is None
    assert future.errors == ["execution profile is not active until 2999-01-01: future"]
    assert inferred.profile is None
    assert inferred.errors == ["no approved execution profile matches target"]


def test_execution_profile_store_reports_ambiguous_matching_profiles(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(id="source-system-demoapp-a", code=["demoapp"], system=["SourceSystem"]),
        actor="admin",
    )
    store.upsert_profile(
        _profile(id="source-system-demoapp-b", code=["demoapp"], system=["SourceSystem"]),
        actor="admin",
    )

    result = store.resolve_profile(code="demoapp", system="SourceSystem")

    assert result.profile is None
    assert result.errors == [
        "multiple execution profiles match target: source-system-demoapp-a, source-system-demoapp-b"
    ]


def test_execution_profile_store_validates_requested_profile_scope(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(id="source-system-demoapp", code=["demoapp"], system=["SourceSystem"]),
        actor="admin",
    )

    result = store.resolve_profile(
        profile_id="source-system-demoapp",
        code="auxapp",
        system="SourceSystem",
    )

    assert result.profile is None
    assert result.errors == ["execution profile is not approved for target: source-system-demoapp"]


def test_execution_profile_store_records_dry_run_request(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))

    request_id = store.create_execution_request(
        request_type="gitlab_pipeline",
        status="dry_run_ready",
        dry_run=True,
        profile_id="source-system-demoapp-nightly",
        target_ref="develop",
        code="demoapp",
        system="SourceSystem",
        exp="case0",
        payload={"payload": {"ref": "develop", "variables": []}},
        actor="admin@test.com",
    )

    assert request_id == 1
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, dry_run, profile_id, target_ref FROM execution_requests"
        ).fetchone()
    assert row == ("dry_run_ready", 1, "source-system-demoapp-nightly", "develop")


def test_import_execution_profiles_json_seeds_sqlite_registry(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    seed_path = tmp_path / "execution_profiles.json"
    seed_path.write_text(
        json.dumps({"profiles": [_profile()]}),
        encoding="utf-8",
    )

    errors = import_execution_profiles_json(
        str(seed_path),
        str(db_path),
        actor="seed",
    )

    assert errors == []
    assert load_execution_profiles(str(db_path)).profiles[0]["id"] == "source-system-demoapp-nightly"


def test_import_execution_profiles_json_reports_invalid_seed(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    seed_path = tmp_path / "execution_profiles.json"
    seed_path.write_text(
        json.dumps(
            {
                "profiles": [
                    {"id": "bad id", "enabled": "yes"},
                    {"id": "dup"},
                    {"id": "dup"},
                    "not-a-profile",
                ]
            }
        ),
        encoding="utf-8",
    )

    errors = import_execution_profiles_json(str(seed_path), str(db_path))

    assert errors == [
        "profile[0] has invalid id: bad id",
        "profile[0] enabled must be boolean",
        "profile[2] duplicates id: dup",
        "profile[3] must be an object",
    ]


def test_load_execution_profiles_creates_empty_registry(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    result = load_execution_profiles(str(db_path))

    assert result.exists is True
    assert result.profiles == []
    assert result.errors == []
    assert db_path.exists()


def test_admin_execution_profiles_requires_admin(tmp_path):
    app, temp_dirs = _admin_app(tmp_path / "cx_portal.sqlite3")
    try:
        with app.test_client() as client:
            resp = client.get("/admin/execution-profiles")

        assert resp.status_code == 302
        assert "/auth/login" in resp.headers["Location"]
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profile_requests_create_and_approve(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profile-requests/create",
                data={
                    "code": "demoapp",
                    "system": "DemoSystem",
                    "desired_schedule": "0 14 * * * / Asia/Tokyo",
                    "desired_watch_target": "https://example.test/demoapp.git@master",
                    "note": "routine demoapp validation",
                    "activity": "FutureSystem",
                    "exp": "CASE0",
                },
                follow_redirects=True,
            )

            html = resp.data.decode()
            assert resp.status_code == 200
            assert "Execution profile request #1 submitted." in html
            assert "Create Request" not in html
            assert "Open Applicant Request View" in html
            assert "Open Managed Profiles" in html
            assert "FutureSystem-demoapp-DemoSystem" in html
            assert "Request Events" in html
            assert "profile request submitted" in html
            assert "actor admin@test.com" in html
            assert "admin@test.com" in html
            assert "Watch" in html
            assert "https://example.test/demoapp.git@master" in html

            resp = client.post(
                "/admin/execution-profile-requests/1/review",
                data={
                    "action": "approve",
                    "approved_profile_id": "demoapp-demosystem-request",
                    "allocation_project_id": "project00010",
                    "valid_from": "2026-09-01",
                    "valid_until": "2027-03-31",
                    "review_comment": "approved for operation",
                    "target_ref": "develop",
                },
                follow_redirects=True,
            )
            mine_resp = client.get("/execution-profile-requests/")

        assert resp.status_code == 200
        mine_html = mine_resp.data.decode()
        assert mine_resp.status_code == 200
        assert "My Profiles" in mine_html
        assert "Linked Profile" in mine_html
        assert "demoapp-demosystem-request" in mine_html
        assert "approved" in mine_html
        assert "2 / 2 triggers enabled" in mine_html
        assert "Trigger details" in mine_html
        assert "demoapp-demosystem-request-scheduled" in mine_html
        assert "schedule" in mine_html
        assert "0 14 * * *" in mine_html
        assert "demoapp-demosystem-request-watch" in mine_html
        assert "https://example.test/demoapp.git@master" in mine_html
        assert "target" in mine_html
        assert "develop" in mine_html
        assert "Request Profile Change" in mine_html
        assert "Pause request" in mine_html
        result = load_execution_profiles(str(db_path))
        assert len(result.profiles) == 1
        assert result.profiles[0]["id"] == "demoapp-demosystem-request"
        assert result.profiles[0]["status"] == "approved"
        assert result.profiles[0]["approved_by"] == "admin@test.com"
        assert result.profiles[0]["allocation_project_id"] == "project00010"
        assert result.profiles[0]["valid_from"] == "2026-09-01"
        assert result.profiles[0]["valid_until"] == "2027-03-31"
        assert result.profiles[0]["metadata_json"]["note"] == "routine demoapp validation"
        assert (
            result.profiles[0]["metadata_json"]["desired_watch_target"]
            == "https://example.test/demoapp.git@master"
        )
        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(1)
        assert request_row["status"] == "approved"
        assert request_row["requester_email"] == "admin@test.com"
        assert request_row["requester_affiliation"] == ""
        assert request_row["review_comment"] == "approved for operation"
        triggers = ExecutionProfileStore(str(db_path)).list_trigger_definitions()
        assert [trigger["id"] for trigger in triggers] == [
            "demoapp-demosystem-request-scheduled",
            "demoapp-demosystem-request-watch",
        ]
        assert triggers[0]["profile_id"] == "demoapp-demosystem-request"
        assert triggers[0]["trigger_type"] == "scheduled"
        assert triggers[0]["cron_expr"] == "0 14 * * *"
        assert triggers[0]["timezone"] == "Asia/Tokyo"
        assert triggers[0]["target_ref"] == "develop"
        assert triggers[1]["trigger_type"] == "watch_event"
        assert triggers[1]["watch_kind"] == "repo_ref"
        assert triggers[1]["watch_targets"] == ["https://example.test/demoapp.git@master"]

        with app.test_client() as client:
            _login_admin(client)
            followup_resp = client.post(
                "/execution-profile-requests/follow-up",
                data={
                    "source_profile_id": "demoapp-demosystem-request",
                    "request_type": "pause_profile",
                    "note": "pause during maintenance",
                },
                follow_redirects=True,
            )
            pause_review_page = client.get("/admin/execution-profile-requests")
            pause_review_resp = client.post(
                "/admin/execution-profile-requests/2/review",
                data={"action": "approve", "review_comment": "paused"},
                follow_redirects=True,
            )
            paused_mine_resp = client.get("/execution-profile-requests/")
            paused_result = load_execution_profiles(str(db_path))
            paused_triggers = ExecutionProfileStore(str(db_path)).list_trigger_definitions()
            paused_mine_html = paused_mine_resp.data.decode()
            profile_section = paused_mine_html.split("My Profiles", 1)[1].split("My Requests", 1)[0]
            request_section = paused_mine_html.split("My Requests", 1)[1]
            repeat_pause_resp = client.post(
                "/execution-profile-requests/follow-up",
                data={
                    "source_profile_id": "demoapp-demosystem-request",
                    "request_type": "pause_profile",
                    "note": "pause again",
                },
                follow_redirects=True,
            )
            change_while_paused_resp = client.post(
                "/execution-profile-requests/follow-up",
                data={
                    "source_profile_id": "demoapp-demosystem-request",
                    "request_type": "change_profile",
                    "note": "update while paused",
                },
                follow_redirects=True,
            )
            resume_resp = client.post(
                "/execution-profile-requests/follow-up",
                data={
                    "source_profile_id": "demoapp-demosystem-request",
                    "request_type": "resume_profile",
                    "desired_schedule": "15 14 * * * / Asia/Tokyo",
                    "note": "resume with a schedule update",
                },
                follow_redirects=True,
            )
            resume_review_page = client.get("/admin/execution-profile-requests")
            resume_review_resp = client.post(
                "/admin/execution-profile-requests/3/review",
                data={
                    "action": "approve",
                    "review_comment": "resumed",
                    "target_ref": "develop",
                },
                follow_redirects=True,
            )

        assert followup_resp.status_code == 200
        assert b"Execution profile follow-up request #2 submitted." in followup_resp.data
        assert b"Pause request" in followup_resp.data
        assert b"Approval disables the source profile" in pause_review_page.data
        assert b"Allocation Project ID" not in pause_review_page.data
        assert pause_review_resp.status_code == 200
        assert paused_result.profiles[0]["id"] == "demoapp-demosystem-request"
        assert paused_result.profiles[0]["status"] == "paused"
        assert paused_result.profiles[0]["enabled"] is False
        assert all(not trigger["enabled"] for trigger in paused_triggers)
        assert profile_section.count("Request Profile Change") == 1
        assert "2 related requests" in profile_section
        assert 'value="pause_profile"' not in profile_section
        assert 'value="resume_profile"' in profile_section
        assert 'value="change_profile"' not in profile_section
        assert 'value="retire_profile"' in profile_section
        assert "Desired Schedule" in profile_section
        assert "Desired Watch Target" in profile_section
        assert "Trigger details" in profile_section
        assert "demoapp-demosystem-request-scheduled" in profile_section
        assert "disabled" in profile_section
        assert "Pause request" in request_section
        assert "Request Profile Change" not in request_section
        assert b"profile is already paused or disabled" in repeat_pause_resp.data
        assert b"paused or disabled profile changes should be submitted as a resume request" in change_while_paused_resp.data
        assert b"Execution profile follow-up request #3 submitted." in resume_resp.data
        assert b"Resume request" in resume_review_page.data
        assert b"Approve will create or update a scheduled trigger" in resume_review_page.data
        assert b'create_scheduled_trigger' not in resume_review_page.data
        assert resume_review_resp.status_code == 200
        resumed_result = load_execution_profiles(str(db_path))
        assert resumed_result.profiles[0]["status"] == "approved"
        assert resumed_result.profiles[0]["enabled"] is True
        resumed_triggers = ExecutionProfileStore(str(db_path)).list_trigger_definitions()
        assert all(trigger["enabled"] for trigger in resumed_triggers)
        scheduled_trigger = next(
            trigger
            for trigger in resumed_triggers
            if trigger["trigger_type"] == "scheduled"
        )
        assert scheduled_trigger["cron_expr"] == "15 14 * * *"
        assert scheduled_trigger["timezone"] == "Asia/Tokyo"
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_show_unavailable_linked_profile(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    request_id = store.create_profile_request(
        requested_profile=_profile(id="removed-profile", status="draft"),
        requester_email="applicant@test.com",
        actor="applicant@test.com",
    )
    ok, errors = store.review_profile_request(
        request_id,
        action="approve",
        actor="admin@test.com",
        profile_overrides={"id": "removed-profile"},
    )
    assert ok, errors
    assert store.delete_profile("removed-profile", actor="admin@test.com") is True

    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            resp = client.get("/execution-profile-requests/")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "removed-profile" in html
        assert "Unavailable" in html
        assert "Profile is no longer registered." in html
        assert "Submit a new request" in html
        assert "ask an admin to restore or recreate this profile ID" in html
        assert "Remove from My Requests" in html
        assert "Request Profile Change" not in html
        assert "profile not found or deleted" not in html

        with app.test_client() as client:
            _login_user(client)
            remove_resp = client.post(
                f"/execution-profile-requests/{request_id}/remove",
                follow_redirects=True,
            )

        remove_html = remove_resp.data.decode()
        assert remove_resp.status_code == 200
        assert f"Execution profile request #{request_id} removed from My Requests." in remove_html
        assert "removed-profile" not in remove_html
        stored_request = ExecutionProfileStore(str(db_path)).get_profile_request(request_id)
        assert stored_request is not None
        assert stored_request["requester_hidden_at"]
        assert (
            ExecutionProfileStore(str(db_path)).list_profile_requests(
                requester_email="applicant@test.com"
            )
            == []
        )
        assert (
            ExecutionProfileStore(str(db_path)).list_profile_requests(
                requester_email="applicant@test.com",
                include_requester_hidden=True,
            )[0]["id"]
            == request_id
        )
        hidden_events = ExecutionProfileStore(str(db_path)).list_profile_request_events(request_id)
        assert hidden_events[-1]["event_type"] == "profile_request_hidden_by_requester"

        all_requests = ExecutionProfileStore(str(db_path)).list_profile_requests(
            statuses=["approved"]
        )
        assert [request["id"] for request in all_requests] == [request_id]
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_remove_terminal_unlinked_requests(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    request_ids = []
    for action in ("reject", "cancel"):
        request_id = store.create_profile_request(
            requested_profile=_profile(id=f"{action}-request", status="draft"),
            requester_email="applicant@test.com",
            actor="applicant@test.com",
        )
        ok, errors = store.review_profile_request(
            request_id,
            action=action,
            actor="admin@test.com",
        )
        assert ok, errors
        request_ids.append(request_id)

    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            page_resp = client.get("/execution-profile-requests/")
            first_remove_resp = client.post(
                f"/execution-profile-requests/{request_ids[0]}/remove",
                follow_redirects=True,
            )
            second_remove_resp = client.post(
                f"/execution-profile-requests/{request_ids[1]}/remove",
                follow_redirects=True,
            )

        page_html = page_resp.data.decode()
        assert page_resp.status_code == 200
        assert "Request ended without a linked profile." in page_html
        assert page_html.count("Remove from My Requests") == 2
        assert first_remove_resp.status_code == 200
        assert second_remove_resp.status_code == 200
        assert "reject-request" not in first_remove_resp.data.decode()
        assert "cancel-request" not in second_remove_resp.data.decode()
        assert (
            ExecutionProfileStore(str(db_path)).list_profile_requests(
                requester_email="applicant@test.com"
            )
            == []
        )
        hidden_requests = ExecutionProfileStore(str(db_path)).list_profile_requests(
            requester_email="applicant@test.com",
            include_requester_hidden=True,
        )
        assert [request["id"] for request in hidden_requests] == list(reversed(request_ids))
        for request_id in request_ids:
            assert ExecutionProfileStore(str(db_path)).get_profile_request(request_id) is not None
            events = ExecutionProfileStore(str(db_path)).list_profile_request_events(request_id)
            assert events[-1]["event_type"] == "profile_request_hidden_by_requester"
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_keep_available_linked_profile_history(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    request_id = store.create_profile_request(
        requested_profile=_profile(id="available-profile", status="draft"),
        requester_email="applicant@test.com",
        actor="applicant@test.com",
    )
    ok, errors = store.review_profile_request(
        request_id,
        action="approve",
        actor="admin@test.com",
        profile_overrides={"id": "available-profile"},
    )
    assert ok, errors

    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            resp = client.post(
                f"/execution-profile-requests/{request_id}/remove",
                follow_redirects=True,
            )

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "only unavailable, rejected, or cancelled history rows can be removed" in html
        assert "available-profile" in html
        assert ExecutionProfileStore(str(db_path)).get_profile_request(request_id) is not None
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profile_requests_show_followup_target_and_note(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    source_profile = _profile(metadata_json={"note": "profile note"})
    store.upsert_profile(source_profile, actor="admin@test.com")
    requested_profile = dict(source_profile)
    requested_profile["system"] = ["SourceSystem", "PeerSystem"]
    requested_profile["metadata_json"] = {
        "note": "profile note",
        "request_note": "change requested in note",
    }
    store.create_profile_request(
        requested_profile=requested_profile,
        requester_email="applicant@test.com",
        actor="applicant@test.com",
        request_type="change_profile",
        source_profile_id=source_profile["id"],
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.get("/admin/execution-profile-requests")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Change request" in html
        assert "Source" in html
        assert "source-system-demoapp-nightly" in html
        assert "change requested in note" in html
        assert "Requested Profile Changes" in html
        assert "System" in html
        assert "current SourceSystem" in html
        assert "requested SourceSystem, PeerSystem" in html
        assert "requested change requested in note" not in html
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_change_followup_requires_effective_change(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    source_profile = _profile(
        id="demoapp-demosystem-request",
        metadata_json={"note": "profile note"},
    )
    store.upsert_profile(source_profile, actor="admin@test.com")
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            note_only_resp = client.post(
                "/execution-profile-requests/follow-up",
                data={
                    "source_profile_id": "demoapp-demosystem-request",
                    "request_type": "change_profile",
                    "note": "please change this",
                },
                follow_redirects=True,
            )
            schedule_resp = client.post(
                "/execution-profile-requests/follow-up",
                data={
                    "source_profile_id": "demoapp-demosystem-request",
                    "request_type": "change_profile",
                    "desired_schedule": "15 14 * * * / Asia/Tokyo",
                    "note": "please change cadence",
                },
                follow_redirects=True,
            )
            review_resp = client.post(
                "/admin/execution-profile-requests/1/review",
                data={"action": "approve", "review_comment": "approved"},
                follow_redirects=True,
            )

        assert note_only_resp.status_code == 200
        assert b"note-only changes are not actionable" in note_only_resp.data
        assert schedule_resp.status_code == 200
        assert b"Execution profile follow-up request #1 submitted." in schedule_resp.data
        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(1)
        metadata = request_row["requested_profile"]["metadata_json"]
        assert metadata["note"] == "profile note"
        assert metadata["request_note"] == "please change cadence"
        assert review_resp.status_code == 200
        result = load_execution_profiles(str(db_path))
        assert result.profiles[0]["metadata_json"]["note"] == "profile note"
        assert "request_note" not in result.profiles[0]["metadata_json"]
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_resubmit_changes_requested_request(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            create_resp = client.post(
                "/execution-profile-requests/",
                data={
                    "profile_id": "demoapp-review",
                    "code": "demoapp",
                    "system": "ReviewSystem",
                    "desired_schedule": "0 14 * * * / Asia/Tokyo",
                    "note": "please review",
                },
                follow_redirects=True,
            )
            assert create_resp.status_code == 200

            _login_admin(client)
            change_resp = client.post(
                "/admin/execution-profile-requests/1/review",
                data={
                    "action": "request_changes",
                    "review_comment": "please clarify the schedule",
                },
                follow_redirects=True,
            )
            assert change_resp.status_code == 200

            _login_user(client)
            page_resp = client.get("/execution-profile-requests/")
            page_html = page_resp.data.decode()
            assert page_resp.status_code == 200
            assert "Review comment: please clarify the schedule" in page_html
            assert "Revise Request" in page_html
            assert "Cancel Request" in page_html

            resubmit_resp = client.post(
                "/execution-profile-requests/1/resubmit",
                data={
                    "profile_id": "demoapp-review",
                    "code": "demoapp",
                    "system": "ReviewSystem",
                    "desired_schedule": "30 14 * * * / Asia/Tokyo",
                    "note": "schedule clarified",
                },
                follow_redirects=True,
            )

        resubmit_html = resubmit_resp.data.decode()
        assert resubmit_resp.status_code == 200
        assert "Execution profile request #1 resubmitted." in resubmit_html
        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(1)
        assert request_row["status"] == "submitted"
        assert request_row["reviewer_email"] == ""
        assert request_row["review_comment"] == ""
        assert (
            request_row["requested_profile"]["metadata_json"]["desired_schedule"]
            == "30 14 * * * / Asia/Tokyo"
        )
        assert request_row["requested_profile"]["metadata_json"]["note"] == "schedule clarified"
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_resubmit_linked_changes_requested_request(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    source_profile = _profile(id="demoapp-linked-review")
    store.upsert_profile(source_profile, actor="admin@test.com")
    requested_profile = dict(source_profile)
    requested_profile["metadata_json"] = {
        "desired_schedule": "0 14 * * * / Asia/Tokyo",
        "note": "change cadence",
    }
    request_id = store.create_profile_request(
        requested_profile=requested_profile,
        requester_email="applicant@test.com",
        actor="applicant@test.com",
        request_type="change_profile",
        source_profile_id=source_profile["id"],
    )
    ok, errors = store.review_profile_request(
        request_id,
        action="request_changes",
        actor="admin@test.com",
        comment="please clarify cadence",
    )
    assert ok, errors

    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            page_resp = client.get("/execution-profile-requests/")
            resubmit_resp = client.post(
                f"/execution-profile-requests/{request_id}/resubmit",
                data={
                    "profile_id": "demoapp-linked-review",
                    "code": "demoapp",
                    "system": "SourceSystem",
                    "desired_schedule": "30 14 * * * / Asia/Tokyo",
                    "note": "cadence clarified",
                },
                follow_redirects=True,
            )

        page_html = page_resp.data.decode()
        assert page_resp.status_code == 200
        assert "demoapp-linked-review" in page_html
        assert "Review comment: please clarify cadence" in page_html
        assert "Reviewer requested changes. Update and resubmit this request, or cancel it." in page_html
        assert "Revise Request" in page_html
        assert "Cancel Request" in page_html
        assert resubmit_resp.status_code == 200
        assert f"Execution profile request #{request_id} resubmitted." in resubmit_resp.data.decode()
        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(request_id)
        assert request_row["request_type"] == "change_profile"
        assert request_row["source_profile_id"] == "demoapp-linked-review"
        assert request_row["status"] == "submitted"
        assert request_row["review_comment"] == ""
        assert (
            request_row["requested_profile"]["metadata_json"]["desired_schedule"]
            == "30 14 * * * / Asia/Tokyo"
        )
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_cancel_changes_requested_request(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            create_resp = client.post(
                "/execution-profile-requests/",
                data={"profile_id": "demoapp-cancel", "code": "demoapp", "system": "ReviewSystem"},
                follow_redirects=True,
            )
            assert create_resp.status_code == 200

            _login_admin(client)
            change_resp = client.post(
                "/admin/execution-profile-requests/1/review",
                data={
                    "action": "request_changes",
                    "review_comment": "please revise",
                },
                follow_redirects=True,
            )
            assert change_resp.status_code == 200

            _login_user(client)
            cancel_resp = client.post(
                "/execution-profile-requests/1/cancel",
                follow_redirects=True,
            )

        cancel_html = cancel_resp.data.decode()
        assert cancel_resp.status_code == 200
        assert "Execution profile request #1 cancelled." in cancel_html
        assert "Remove from My Requests" in cancel_html
        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(1)
        assert request_row["status"] == "cancelled"
        assert request_row["reviewer_email"] == ""
        assert request_row["review_comment"] == ""
    finally:
        _cleanup(temp_dirs)


def test_authenticated_user_can_submit_own_execution_profile_request(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            unauthenticated = client.get("/execution-profile-requests/")
            assert unauthenticated.status_code == 302
            assert "/auth/login" in unauthenticated.headers["Location"]

            _login_user(client)
            resp = client.post(
                "/execution-profile-requests/",
                data={
                    "code": "demoapp",
                    "system": "DemoSystem",
                    "desired_schedule": "0 14 * * * / Asia/Tokyo",
                    "note": "please review",
                },
                follow_redirects=True,
            )
            html = resp.data.decode()
            assert resp.status_code == 200
            assert "Execution profile request #1 submitted." in html
            assert "My Requests" in html
            assert "applicant@test.com" in html
            assert "please review" in html

            admin_page = client.get("/admin/execution-profile-requests")
            assert admin_page.status_code == 403

        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(1)
        assert request_row["requester_email"] == "applicant@test.com"
        assert request_row["requester_affiliation"] == ""
        assert request_row["status"] == "submitted"
    finally:
        _cleanup(temp_dirs)


def test_admin_can_open_applicant_execution_profile_requests_view(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.get("/execution-profile-requests/")
            submit_resp = client.post(
                "/execution-profile-requests/",
                data={"code": "demoapp", "system": "DemoSystem"},
                follow_redirects=True,
            )

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Applicant request view" in html
        assert "Create Request" in html
        assert "Open Applicant Request View" not in html
        assert "Open Managed Profiles" in html
        assert "Open Profile Request Review" in html
        form_html = html.split('<form method="POST" action="/execution-profile-requests/"', 1)[1].split(
            "</form>",
            1,
        )[0]
        assert "Submit Request" in form_html
        assert "Execution Profiles" not in form_html
        assert "admin@test.com" in html
        assert "My Requests" in html
        assert submit_resp.status_code == 200
        request_row = ExecutionProfileStore(str(db_path)).get_profile_request(1)
        assert request_row["requester_email"] == "admin@test.com"
    finally:
        _cleanup(temp_dirs)


def test_managed_execution_profiles_filter_by_activity_manager_affiliation(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(
            id="managed-demoapp-profile",
            display_name="Managed DemoApp Profile",
            owner="project-a",
            activity="ActivityAlpha",
            allocation_project_id="project00010",
        ),
        actor="admin@test.com",
    )
    store.upsert_profile(
        _profile(
            id="outside-demoapp-profile",
            display_name="Outside DemoApp Profile",
            owner="project-b",
            activity="ActivityBeta",
            allocation_project_id="project00020",
            system=["OutsideSystem"],
        ),
        actor="admin@test.com",
    )
    store.upsert_trigger_definition(
        _scheduled_trigger(
            id="managed-demoapp-scheduled",
            profile_id="managed-demoapp-profile",
            cron_expr="0 8 * * *",
        ),
        actor="admin@test.com",
    )
    store.upsert_trigger_definition(
        _scheduled_trigger(
            id="outside-demoapp-scheduled",
            profile_id="outside-demoapp-profile",
            cron_expr="0 9 * * *",
        ),
        actor="admin@test.com",
    )

    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            unauthenticated = client.get("/execution-profile-requests/managed-profiles/")
            _login_user(client, affiliations=["ActivityAlpha"])
            activity_member_resp = client.get("/execution-profile-requests/managed-profiles/")
            _login_user(client, affiliations=["activity-manager:ActivityAlpha"])
            resp = client.get("/execution-profile-requests/managed-profiles/")

        activity_member_html = activity_member_resp.data.decode()
        html = resp.data.decode()
        assert unauthenticated.status_code == 302
        assert "/auth/login" in unauthenticated.headers["Location"]
        assert activity_member_resp.status_code == 200
        assert "managed-demoapp-profile" not in activity_member_html
        assert "No registered profiles match the current session." in activity_member_html
        assert resp.status_code == 200
        assert "Managed Profiles" in html
        assert "Open Profile Requests" in html
        assert "managed-demoapp-profile" in html
        assert "Managed DemoApp Profile" in html
        assert "matched by activity manager" in html
        assert "1 / 1 triggers enabled" in html
        assert "managed-demoapp-scheduled" in html
        assert "0 8 * * *" in html
        assert "Recent Events" in html
        assert "profile created" in html
        assert "trigger definition created" in html
        assert "Profile Request Review" not in html
        assert "Approve" not in html
        assert "outside-demoapp-profile" not in html
        assert "project00020" not in html
    finally:
        _cleanup(temp_dirs)


def test_admin_managed_execution_profiles_show_all_profiles(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(id="first-demoapp-profile", owner="project-a"),
        actor="admin@test.com",
    )
    store.upsert_profile(
        _profile(id="second-demoapp-profile", owner="project-b"),
        actor="admin@test.com",
    )

    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.get("/execution-profile-requests/managed-profiles/")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "first-demoapp-profile" in html
        assert "second-demoapp-profile" in html
        assert "matched by admin" in html
        assert "Open Profile Request Review" in html
    finally:
        _cleanup(temp_dirs)


def test_execution_profile_requests_page_shows_only_current_user_requests(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.create_profile_request(
        requested_profile=_profile(id="mine", status="draft"),
        requester_email="applicant@test.com",
        actor="applicant@test.com",
    )
    store.create_profile_request(
        requested_profile=_profile(id="theirs", status="draft"),
        requester_email="other@test.com",
        actor="other@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_user(client)
            resp = client.get("/execution-profile-requests/")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "mine" in html
        assert "theirs" not in html
        assert "Review Queue" not in html
        assert "Open Profile Request Review" not in html
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_renders_profile_summary(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(),
        actor="admin@test.com",
    )
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(
            id="demoapp-demosystem",
            allocation_project_id="test",
            valid_from="",
            valid_until="",
        ),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.get("/admin/execution-profiles?tab=profiles")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "SourceSystem DemoApp nightly" not in html
        assert "source-system-demoapp-nightly" in html
        assert "Approved</span>" in html
        assert "Inactive</span>" in html
        assert "Expired</span>" in html
        assert "project00010" in html
        assert "approved" in html
        assert "admin@test.com" in html
        assert "demoapp" in html
        assert "SourceSystem" in html
        assert "open-ended" in html
        assert 'href="/admin/execution-profiles?edit=source-system-demoapp-nightly"' in html
        assert 'name="profile_id" value="source-system-demoapp-nightly"' in html
        assert 'name="target_ref" value="main"' in html
        assert 'name="confirm_submit" value="on"' in html
        assert 'aria-label="Trigger pipeline on main"' in html
        assert "Preview" not in html
        assert "Manual triggers are launched from Registered Profiles" not in html
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_filters_registered_profiles_by_status(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(id="approved-profile"), actor="admin@test.com")
    store.upsert_profile(
        _profile(id="paused-profile", status="paused"),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.get("/admin/execution-profiles?tab=profiles")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "paused-profile" in html
        assert "approved-profile" in html
        assert 'data-profile-filter="paused"' in html
        assert 'data-status="paused"' in html
        assert 'data-status="approved"' in html
        assert "profile-filter-active" in html
        assert "document.addEventListener" in html
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_upserts_profile_from_form(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/upsert",
                data={
                    "id": "source-system-demoapp-nightly",
                    "enabled": "on",
                    "status": "approved",
                    "activity": "FutureSystem",
                    "allocation_project_id": "project00010",
                    "code": "demoapp, auxapp",
                    "system": "SourceSystem",
                    "exp": "case0",
                    "valid_from": "2026-09-01",
                    "valid_until": "2027-03-31",
                },
                follow_redirects=True,
            )

        result = load_execution_profiles(str(db_path))
        assert resp.status_code == 200
        assert b"Execution profile source-system-demoapp-nightly saved." in resp.data
        assert len(result.profiles) == 1
        assert result.profiles[0]["display_name"] == "source-system-demoapp-nightly"
        assert result.profiles[0]["code"] == ["auxapp", "demoapp"]
        assert result.profiles[0]["system"] == ["SourceSystem"]
        assert result.profiles[0]["allocation_project_id"] == "project00010"
        assert result.profiles[0]["approved_by"] == "admin@test.com"
        assert result.profiles[0]["approved_at"].endswith("Z")
        assert result.profiles[0]["metadata_json"] == {}
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_upserts_scheduled_trigger_from_form(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/triggers/upsert",
                data={
                    "id": "source-system-demoapp-nightly",
                    "trigger_type": "scheduled",
                    "profile_id": "source-system-demoapp-nightly",
                    "enabled": "on",
                    "gitlab_target": "swc",
                    "target_ref": "main",
                    "cron_expr": "0 2 * * *",
                    "timezone": "Asia/Tokyo",
                },
                follow_redirects=True,
            )

        triggers = ExecutionProfileStore(str(db_path)).list_trigger_definitions()
        html = resp.data.decode()
        assert resp.status_code == 200
        assert b"Trigger definition source-system-demoapp-nightly saved." in resp.data
        assert triggers[0]["cron_expr"] == "0 2 * * *"
        assert triggers[0]["target_ref"] == "main"
        assert "Registered Triggers" in html
        assert "source-system-demoapp-nightly" in html
        assert "main" in html
        assert "0 2 * * *" in html
        assert "0 */6 * * * = every 6 hours" in html
        assert 'type="checkbox" name="enabled"' not in html
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_upserts_watch_event_trigger_from_form(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/triggers/upsert",
                data={
                    "id": "source-system-demoapp-watch",
                    "trigger_type": "watch_event",
                    "profile_id": "source-system-demoapp-nightly",
                    "enabled": "on",
                    "target_ref": "main",
                    "watch_kind": "repo_ref",
                    "watch_targets": (
                        "https://example.test/demoapp.git@master\n"
                        "https://example.test/demoapp.git@develop"
                    ),
                    "match_mode": "all",
                },
                follow_redirects=True,
            )

        triggers = ExecutionProfileStore(str(db_path)).list_trigger_definitions()
        html = resp.data.decode()
        assert resp.status_code == 200
        assert triggers[0]["watch_kind"] == "repo_ref"
        assert triggers[0]["watch_targets"] == [
            "https://example.test/demoapp.git@master",
            "https://example.test/demoapp.git@develop",
        ]
        assert triggers[0]["match_mode"] == "all"
        assert triggers[0]["target_ref"] == "main"
        assert (
            "https://example.test/demoapp.git@master, "
            "https://example.test/demoapp.git@develop"
        ) in html
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_edits_pauses_resumes_and_deletes_trigger(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(_profile(), actor="admin@test.com")
    trigger, errors = normalize_trigger_definition(
        {
            "id": "source-system-demoapp-nightly",
            "trigger_type": "scheduled",
            "profile_id": "source-system-demoapp-nightly",
            "enabled": True,
            "cron_expr": "0 2 * * *",
            "timezone": "Asia/Tokyo",
        }
    )
    assert errors == []
    assert trigger is not None
    store.upsert_trigger_definition(trigger, actor="admin@test.com")
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            edit_resp = client.get(
                "/admin/execution-profiles?edit_trigger=source-system-demoapp-nightly"
            )
            pause_resp = client.post(
                "/admin/execution-profiles/triggers/source-system-demoapp-nightly/pause",
                follow_redirects=True,
            )
            resume_resp = client.post(
                "/admin/execution-profiles/triggers/source-system-demoapp-nightly/resume",
                follow_redirects=True,
            )
            delete_resp = client.post(
                "/admin/execution-profiles/triggers/source-system-demoapp-nightly/delete",
                follow_redirects=True,
            )

        edit_html = edit_resp.data.decode()
        assert edit_resp.status_code == 200
        assert "Edit Trigger" in edit_html
        assert 'name="id" required placeholder="demoapp-demosystem-nightly" value="source-system-demoapp-nightly"' in edit_html
        assert "ref not set" in edit_html
        assert pause_resp.status_code == 200
        assert b"Trigger definition source-system-demoapp-nightly paused." in pause_resp.data
        assert resume_resp.status_code == 200
        assert b"Trigger definition source-system-demoapp-nightly resumed." in resume_resp.data
        assert delete_resp.status_code == 200
        assert b"Trigger definition source-system-demoapp-nightly deleted." in delete_resp.data
        assert ExecutionProfileStore(str(db_path)).list_trigger_definitions() == []
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_deletes_profile(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/source-system-demoapp-nightly/delete",
                follow_redirects=True,
            )

        result = load_execution_profiles(str(db_path))
        assert resp.status_code == 200
        assert b"Execution profile source-system-demoapp-nightly deleted." in resp.data
        assert result.profiles == []
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_edit_link_prefills_form(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(
            id="demoapp-demosystem",
            code=["demoapp"],
            system=["DemoSystem"],
            exp=[],
            allocation_project_id="project00010",
            activity="CX",
            valid_from="2026-08-01",
            valid_until="2026-09-30",
        ),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.get("/admin/execution-profiles?edit=demoapp-demosystem")

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Edit Profile" in html
        assert 'name="id" required placeholder="demoapp-demosystem-project00010" value="demoapp-demosystem"' in html
        assert 'name="activity" placeholder="FutureSystem" value="CX"' in html
        assert 'name="allocation_project_id"' not in html
        assert 'Legacy Allocation: project00010' in html
        assert 'name="system" placeholder="DemoSystem" value="DemoSystem"' in html
        assert "demoapp</textarea>" in html
        assert "Cancel Edit" in html
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_rejects_allocation_without_single_system(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    store = ExecutionProfileStore(str(db_path))
    store.upsert_profile(
        _profile(
            id="bad-allocation-scope",
            status="draft",
            allocation_project_id="",
            system=["DemoSystem", "PeerSystem"],
        ),
        actor="admin@test.com",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/upsert",
                data={
                    "id": "bad-allocation-scope",
                    "status": "approved",
                    "allocation_project_id": "project00010",
                    "code": "demoapp",
                    "system": "DemoSystem,PeerSystem",
                },
                follow_redirects=True,
            )

        result = load_execution_profiles(str(db_path))
        assert resp.status_code == 200
        assert b"allocation_project_id requires exactly one system; got 2 (DemoSystem, PeerSystem)" in resp.data
        assert b"Split the profile per system or keep only one system in this profile" in resp.data
        assert b'name="id" required placeholder="demoapp-demosystem-project00010" value="bad-allocation-scope"' in resp.data
        assert result.profiles[0]["allocation_project_id"] == ""
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_allows_approved_profile_without_allocation(tmp_path):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/upsert",
                data={
                    "id": "missing-allocation",
                    "status": "approved",
                    "code": "demoapp",
                    "system": "DemoSystem",
                },
                follow_redirects=True,
            )

        result = load_execution_profiles(str(db_path))
        assert resp.status_code == 200
        assert b"approved profiles require allocation_project_id" not in resp.data
        assert result.profiles[0]["id"] == "missing-allocation"
        assert result.profiles[0]["allocation_project_id"] == ""
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_submit_records_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(_profile(), actor="admin")
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/dry-run-submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                },
            )

        assert resp.status_code == 200

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT status, profile_id, code, system, payload_json FROM execution_requests"
            ).fetchone()
        assert row[:4] == ("dry_run_ready", "source-system-demoapp-nightly", "demoapp", "SourceSystem")
        payload_record = json.loads(row[4])
        variables = payload_record["payload"]["variables"]
        assert variables["code"] == "demoapp"
        assert variables["BK_EXECUTION_ACTIVITY"] == "FutureSystem"
        assert variables["BK_ALLOCATION_PROJECT_ID"] == "project00010"
        assert variables["RESULT_SERVER"] == "http://localhost"
        assert variables["BK_TRIGGER_ID"] == "source-system-demoapp-nightly"
        assert variables["BK_TRIGGER_TYPE"] == "manual_button"
        assert variables["BK_TRIGGER_REASON"] == "manual_button:source-system-demoapp-nightly"
        assert "BK_SCHEDULER_EXTRA_ARGS_SourceSystem" not in variables
        assert "exp" not in variables
        assert payload_record["gitlab_project"] == "gitlab.example.org/group/benchkit.git"
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_uses_profile_scope_values(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(_profile(), actor="admin")
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/dry-run-submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                },
            )

        assert resp.status_code == 200

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                """
                SELECT status, profile_id, code, system, exp, payload_json
                FROM execution_requests
                """
            ).fetchone()
        assert row[:5] == (
            "dry_run_ready",
            "source-system-demoapp-nightly",
            "demoapp",
            "SourceSystem",
            "case0",
        )
        payload_record = json.loads(row[5])
        variables = payload_record["payload"]["variables"]
        assert variables["code"] == "demoapp"
        assert variables["system"] == "SourceSystem"
        assert variables["BK_EXECUTION_ACTIVITY"] == "FutureSystem"
        assert variables["BK_ALLOCATION_PROJECT_ID"] == "project00010"
        assert variables["RESULT_SERVER"] == "http://localhost"
        assert "exp" not in variables
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_uses_portal_prefix_for_result_server(
    tmp_path,
    monkeypatch,
):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_request_context(
            "/dev2/admin/execution-profiles/dry-run-submit",
            base_url="https://fncx.r-ccs.riken.jp",
        ):
            assert _portal_result_server_url() == "https://fncx.r-ccs.riken.jp/dev2"
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_strips_console_prefix_for_result_server(
    tmp_path,
    monkeypatch,
):
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_request_context(
            "/dev2/console/admin/execution-profiles/dry-run-submit",
            base_url="https://portal.example.org",
        ):
            assert _portal_result_server_url() == "https://portal.example.org/dev2"
        with app.test_request_context(
            "/dev/console/admin/execution-profiles/dry-run-submit",
            base_url="https://portal.example.org",
        ):
            assert _portal_result_server_url() == "https://portal.example.org/dev"
        with app.test_request_context(
            "/console/admin/execution-profiles/dry-run-submit",
            base_url="https://portal.example.org",
        ):
            assert _portal_result_server_url() == "https://portal.example.org"
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_uses_configured_result_server_url(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_PUBLIC_URL", "https://portal.example.org/dev2/")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(_profile(), actor="admin")
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/dry-run-submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                },
            )

        assert resp.status_code == 200
        with sqlite3.connect(db_path) as conn:
            row = conn.execute("SELECT payload_json FROM execution_requests").fetchone()
        payload_record = json.loads(row[0])
        variables = payload_record["payload"]["variables"]
        assert variables["RESULT_SERVER"] == "https://portal.example.org/dev2"
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_blocks_without_matching_profile(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/dry-run-submit",
                data={"target_ref": "develop"},
            )

        assert resp.status_code == 200
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT status, errors_json FROM execution_requests"
            ).fetchone()
        assert row[0] == "dry_run_blocked"
        assert "profile_id is required" in json.loads(row[1])
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_dry_run_allows_profile_without_allocation(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(allocation_project_id=""),
        actor="admin",
    )
    app, temp_dirs = _admin_app(db_path)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/dry-run-submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                },
            )

        assert resp.status_code == 200
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT status, errors_json, payload_json FROM execution_requests"
            ).fetchone()
        assert row[0] == "dry_run_ready"
        assert json.loads(row[1]) == []
        variables = json.loads(row[2])["payload"]["variables"]
        assert variables["BK_EXECUTION_ACTIVITY"] == "FutureSystem"
        assert "BK_ALLOCATION_PROJECT_ID" not in variables
    finally:
        _cleanup(temp_dirs)


def test_gitlab_pipeline_submit_posts_trigger_token_without_storing_it(monkeypatch):
    plan = build_pipeline_plan(
        gitlab_repo="gitlab.example.org/group/benchkit.git",
        target_ref="develop",
        code="demoapp",
    )
    captured = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def getcode(self):
            return 201

        def read(self):
            return b'{"id":123,"web_url":"https://gitlab.example.org/p/123"}'

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["data"] = request.data.decode()
        captured["timeout"] = timeout
        return _Response()

    result = submit_pipeline_plan(plan, token="secret-token", urlopen=fake_urlopen)

    assert result.ok is True
    assert result.status_code == 201
    assert result.response["id"] == 123
    assert captured["url"] == "https://gitlab.example.org/api/v4/projects/group%2Fbenchkit/trigger/pipeline"
    assert "Private-token" not in captured["headers"]
    assert captured["headers"]["Content-type"] == "application/x-www-form-urlencoded"
    fields = urllib.parse.parse_qs(captured["data"])
    assert fields["token"] == ["secret-token"]
    assert fields["ref"] == ["develop"]
    assert fields["variables[code]"] == ["demoapp"]


def test_gitlab_pipeline_submit_blocks_without_token():
    plan = build_pipeline_plan(
        gitlab_repo="gitlab.example.org/group/benchkit.git",
        target_ref="develop",
        code="demoapp",
    )

    result = submit_pipeline_plan(plan, token="")

    assert result.ok is False
    assert result.status_code == 0
    assert result.errors == ["RESULT_SERVER_GITLAB_TRIGGER_TOKEN is not set"]


def test_gitlab_pipeline_targets_parse_multiple_destinations():
    env = {
        "RESULT_SERVER_GITLAB_TARGETS": (
            "swc=gitlab.swc.example.org/fugakunext/benchmark/benchkit,"
            "gitlab_com=gitlab.com/yoshifuminakamura/benchkit"
        ),
        "RESULT_SERVER_GITLAB_TRIGGER_TOKEN_SWC": "swc-token",
        "RESULT_SERVER_GITLAB_TRIGGER_TOKEN_GITLAB_COM": "com-token",
    }

    targets, errors = configured_gitlab_targets(env)
    selected, selected_errors = configured_gitlab_target("gitlab_com", env)

    assert errors == []
    assert [target.id for target in targets] == ["swc", "gitlab_com"]
    assert targets[0].token_env == "RESULT_SERVER_GITLAB_TRIGGER_TOKEN_SWC"
    assert selected_errors == []
    assert selected.repo == "gitlab.com/yoshifuminakamura/benchkit"
    assert configured_gitlab_trigger_token(selected, env) == "com-token"


def test_admin_execution_profiles_submit_posts_pipeline_and_records_request(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "secret-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(_profile(), actor="admin")
    app, temp_dirs = _admin_app(db_path)

    def fake_submit(plan, *, token):
        assert token == "secret-token"
        assert plan.api_url == "https://gitlab.example.org/api/v4/projects/group%2Fbenchkit/trigger/pipeline"
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": 123, "web_url": "https://gitlab.example.org/p/123"},
            errors=[],
        )

    monkeypatch.setattr("routes.admin.submit_pipeline_plan", fake_submit)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                    "confirm_submit": "on",
                },
            )

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "Submit request #1" in html
        assert "submitted" in html
        assert "HTTP 201" in html
        assert "secret-token" not in html
        assert "https://gitlab.example.org/p/123" in html

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                """
                SELECT status, dry_run, profile_id, payload_json, errors_json
                FROM execution_requests
                """
            ).fetchone()
        assert row[:3] == ("submitted", 0, "source-system-demoapp-nightly")
        assert json.loads(row[4]) == []
        payload_record = json.loads(row[3])
        assert payload_record["submit"]["status_code"] == 201
        assert payload_record["submit"]["response"]["id"] == 123
        assert payload_record["gitlab_project"] == "gitlab.example.org/group/benchkit.git"
        assert "exp" not in payload_record["payload"]["variables"]
        assert "secret-token" not in row[3]
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_submit_uses_selected_gitlab_target(
    tmp_path,
    monkeypatch,
):
    monkeypatch.delenv("RESULT_SERVER_GITLAB_REPO", raising=False)
    monkeypatch.delenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", raising=False)
    monkeypatch.setenv(
        "RESULT_SERVER_GITLAB_TARGETS",
        "swc=gitlab.swc.example.org/fugakunext/benchmark/benchkit,"
        "gitlab_com=gitlab.com/yoshifuminakamura/benchkit",
    )
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN_GITLAB_COM", "com-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(_profile(), actor="admin")
    app, temp_dirs = _admin_app(db_path)

    def fake_submit(plan, *, token):
        assert token == "com-token"
        assert plan.target_id == "gitlab_com"
        assert plan.api_url == "https://gitlab.com/api/v4/projects/yoshifuminakamura%2Fbenchkit/trigger/pipeline"
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": 456, "web_url": "https://gitlab.com/p/456"},
            errors=[],
        )

    monkeypatch.setattr("routes.admin.submit_pipeline_plan", fake_submit)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/submit",
                data={
                    "gitlab_target": "gitlab_com",
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                    "confirm_submit": "on",
                },
            )

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "submitted" in html
        assert "gitlab_com" in html

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT payload_json FROM execution_requests"
            ).fetchone()
        payload_record = json.loads(row[0])
        assert payload_record["gitlab_target"] == "gitlab_com"
        assert payload_record["gitlab_project"] == "gitlab.com/yoshifuminakamura/benchkit"
        assert payload_record["submit"]["response"]["id"] == 456
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_submit_uses_profile_scope_values(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "secret-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(
        _profile(system=["DemoSystem"]),
        actor="admin",
    )
    app, temp_dirs = _admin_app(db_path)

    def fake_submit(plan, *, token):
        assert token == "secret-token"
        assert plan.payload["variables"]["code"] == "demoapp"
        assert plan.payload["variables"]["system"] == "DemoSystem"
        assert plan.payload["variables"]["BK_EXECUTION_ACTIVITY"] == "FutureSystem"
        assert plan.payload["variables"]["BK_ALLOCATION_PROJECT_ID"] == "project00010"
        assert plan.payload["variables"]["RESULT_SERVER"] == "http://localhost"
        assert plan.payload["variables"]["BK_TRIGGER_ID"] == "source-system-demoapp-nightly"
        assert plan.payload["variables"]["BK_TRIGGER_TYPE"] == "manual_button"
        assert plan.payload["variables"]["BK_TRIGGER_REASON"] == "manual_button:source-system-demoapp-nightly"
        assert "exp" not in plan.payload["variables"]
        return GitLabPipelineSubmitResult(
            status_code=201,
            response={"id": 789, "web_url": "https://gitlab.example.org/p/789"},
            errors=[],
        )

    monkeypatch.setattr("routes.admin.submit_pipeline_plan", fake_submit)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                    "confirm_submit": "on",
                },
            )

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "submitted" in html

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                """
                SELECT status, profile_id, code, system, exp, payload_json
                FROM execution_requests
                """
            ).fetchone()
        assert row[:5] == (
            "submitted",
            "source-system-demoapp-nightly",
            "demoapp",
            "DemoSystem",
            "case0",
        )
        payload_record = json.loads(row[5])
        assert payload_record["submit"]["response"]["id"] == 789
    finally:
        _cleanup(temp_dirs)


def test_admin_execution_profiles_submit_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("RESULT_SERVER_GITLAB_REPO", "gitlab.example.org/group/benchkit.git")
    monkeypatch.setenv("RESULT_SERVER_GITLAB_TRIGGER_TOKEN", "secret-token")
    db_path = tmp_path / "cx_portal.sqlite3"
    ExecutionProfileStore(str(db_path)).upsert_profile(_profile(), actor="admin")
    app, temp_dirs = _admin_app(db_path)

    def fail_submit(*_args, **_kwargs):
        raise AssertionError("submit should not be called without confirmation")

    monkeypatch.setattr("routes.admin.submit_pipeline_plan", fail_submit)
    try:
        with app.test_client() as client:
            _login_admin(client)
            resp = client.post(
                "/admin/execution-profiles/submit",
                data={
                    "target_ref": "develop",
                    "profile_id": "source-system-demoapp-nightly",
                },
            )

        html = resp.data.decode()
        assert resp.status_code == 200
        assert "submit_blocked" in html
        assert "confirm_submit is required" in html
    finally:
        _cleanup(temp_dirs)
