from io import BytesIO
from pathlib import Path
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collector import gitlab, submission  # noqa: E402


REQUEST = dict(operation_id="synthetic", request_id="a" * 32, scope_sha256="b" * 64)
POLICY = dict(schema_version=1, uid=9000, scope_sha256=REQUEST["scope_sha256"],
              targets=[dict(server="https://gitlab.example.invalid", project="example/ci", project_id=7)])


@pytest.mark.parametrize("case,calls,wanted", [
    ("idle", 17, "idle"), ("active_job", 1, "active"), ("child", 3, "active"),
    ("http_429", 1, "rate_limited"), ("http_403", 1, "access_denied"),
    ("wrong_project", 1, "unconfirmed"), ("missing_page", 1, "unconfirmed"),
])
def test_fixed_bounded_observation(case, calls, wanted):
    requests = []

    class Client:
        def __init__(self, target):
            assert target.project == "example/ci"
            assert target.token_file == Path("/input/credentials/token-0")

        def _get(self, path, query):
            requests.append((path, query))
            assert path.startswith("projects/example%2Fci/") and query["per_page"] == 1
            if case.startswith("http_"):
                raise gitlab.ObservationError(case)
            if case == "missing_page":
                return [], 2
            if case in ("active_job", "wrong_project"):
                return [dict(id=1, status="canceling",
                             pipeline=dict(project_id=7 if case == "active_job" else 8))], None
            if case == "child" and query.get("source") == "parent_pipeline":
                return [dict(id=2, project_id=7, status=query["status"])], None
            return [], None

    result = submission.observe(REQUEST, POLICY, "c" * 32, client_factory=Client)
    assert len(requests) == calls and result["outcome"] == wanted
    assert result["request_id"] == REQUEST["request_id"] and result["invocation_id"] == "c" * 32
    assert result["started_at"] <= result["observed_at"]


@pytest.mark.parametrize("request_fields", [
    {"scope_sha256": "f" * 64}, {"project": "unreviewed/ci"}, {"operation_id": "../different"},
])
def test_unreviewed_request_is_rejected_before_network(request_fields):
    with pytest.raises(ValueError):
        submission.observe(dict(REQUEST, **request_fields), POLICY, "c" * 32,
                           client_factory=lambda _: pytest.fail("unapproved remote read"))


def test_entry_does_not_accept_alternate_config_for_submission():
    entry = Path(__file__).resolve().parents[1] / "collector_submission_entry.py"
    stopped = subprocess.run([sys.executable, "-I", "-B", str(entry), "--config", "/other.json"],
                             capture_output=True, timeout=5)
    assert stopped.returncode == 2 and not stopped.stdout


def test_gitlab_encodes_all_job_scope_values(monkeypatch):
    seen = []

    class Response(BytesIO):
        headers = {}

    class Opener:
        def open(self, request, *, timeout):
            seen.append(request.full_url)
            return Response(b"[]")

    monkeypatch.setattr(gitlab, "read_monitor_token", lambda path: "synthetic")
    monkeypatch.setattr(gitlab.RunnerClient, "_opener", lambda self: Opener())
    target = gitlab.MonitorTarget("synthetic", "https://gitlab.example.invalid", "example/ci", Path("/unused"))
    assert gitlab.RunnerClient(target)._get("projects/example%2Fci/jobs",
                                           {"scope[]": ("running", "canceling"), "per_page": 1}) == ([], None)
    assert parse_qs(urlsplit(seen[0]).query)["scope[]"] == ["running", "canceling"]
