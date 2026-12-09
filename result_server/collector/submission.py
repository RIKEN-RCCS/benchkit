"""Bounded delivery observation without Runner collection, state, or delivery."""

import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import quote

from .gitlab import MonitorTarget, ObservationError, RunnerClient, validate_target


ACTIVE = ("created", "waiting_for_resource", "preparing", "waiting_for_callback",
          "pending", "running", "canceling", "scheduled")
REQUEST = Path("/request.json")
POLICY = Path("/input/submission.json")
CREDENTIALS = Path("/input/credentials")
FRAME_PREFIX = "CX_COLLECTOR_SUBMISSION_V1 "


def _protected_json(path):
    def unique(pairs):
        fields = dict(pairs)
        if len(pairs) != len(fields):
            raise ValueError
        return fields

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or not os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY or info.st_size > 16384):
            raise ValueError
        return json.loads(stream.read(16385), object_pairs_hook=unique)


def _scope(request, policy, invocation):
    if (type(request) is not dict or set(request) != {"operation_id", "request_id", "scope_sha256"}
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", request["operation_id"])
            or not re.fullmatch(r"[0-9a-f]{32}", request["request_id"])
            or not re.fullmatch(r"[0-9a-f]{64}", request["scope_sha256"])
            or not re.fullmatch(r"[0-9a-f]{32}", invocation)
            or type(policy) is not dict or set(policy) != {"schema_version", "uid", "scope_sha256", "targets"}
            or type(policy["schema_version"]) is not int or policy["schema_version"] != 1
            or policy["scope_sha256"] != request["scope_sha256"]
            or type(policy["uid"]) is not int or policy["uid"] <= 0
            or type(policy["targets"]) is not list or not 1 <= len(policy["targets"]) <= 8):
        raise ValueError
    seen = set()
    targets = []
    for index, row in enumerate(policy["targets"]):
        if (type(row) is not dict or set(row) != {"server", "project", "project_id"}
                or type(row["project_id"]) is not int or row["project_id"] <= 0):
            raise ValueError
        key = (row["server"], row["project_id"])
        if key in seen:
            raise ValueError
        seen.add(key)
        target = MonitorTarget("target-" + str(index), row["server"], row["project"],
                               CREDENTIALS / ("token-" + str(index)))
        validate_target(target)
        targets.append((target, row["project_id"]))
    return targets


def observe(request, policy, invocation, *, client_factory=RunnerClient,
            wall=time.time, clock=time.monotonic):
    """Return a fixed report; one row can reject idle, never walk history."""
    targets = _scope(request, policy, invocation)
    began = wall()
    deadline = clock() + 50
    outcome = "idle"
    try:
        for target, project_id in targets:
            if clock() >= deadline:
                raise ObservationError("collection_timeout")
            client = client_factory(target)
            client.deadline = deadline
            root = "projects/" + quote(target.project, safe="")

            def exists(endpoint, query, statuses):
                if clock() >= deadline:
                    raise ObservationError("collection_timeout")
                rows, next_page = client._get(root + "/" + endpoint, dict(query, per_page=1))
                if (clock() >= deadline or type(rows) is not list or len(rows) > 1
                        or (not rows and next_page is not None)):
                    raise ObservationError("invalid_response")
                for row in rows:
                    if type(row) is not dict or type(row.get("id")) is not int or row["id"] <= 0:
                        raise ObservationError("invalid_response")
                    pipeline = row.get("pipeline") if endpoint == "jobs" else row
                    if (type(pipeline) is not dict or pipeline.get("project_id") != project_id
                            or row.get("status") not in statuses):
                        raise ObservationError("invalid_response")
                return bool(rows)

            # Jobs can exist even when a parent pipeline is no longer active.
            if exists("jobs", {"scope[]": ACTIVE}, ACTIVE):
                outcome = "active"
                break
            for status in ACTIVE:
                if (exists("pipelines", {"status": status}, (status,))
                        or exists("pipelines", {"status": status, "source": "parent_pipeline"}, (status,))):
                    outcome = "active"
                    break
            if outcome == "active":
                break
    except ObservationError as error:
        outcome = {"http_429": "rate_limited", "http_401": "access_denied",
                   "http_403": "access_denied", "http_404": "access_denied",
                   "credential_unavailable": "access_denied"}.get(str(error), "unconfirmed")
    return dict(schema_version=1, **request, invocation_id=invocation,
                started_at=began, observed_at=wall(), outcome=outcome)


def run():
    try:
        request, policy = _protected_json(REQUEST), _protected_json(POLICY)
        uid = os.geteuid()
        if (uid != os.getegid() or any(group != uid for group in os.getgroups())
                or uid != policy["uid"] or uid == 0):
            raise ValueError
        result = observe(request, policy, os.environ.get("INVOCATION_ID", ""))
        print(FRAME_PREFIX + json.dumps(result, allow_nan=False, separators=(",", ":")), flush=True)
        return 0
    except (OSError, ValueError, TypeError, KeyError, ObservationError):
        print('{"status":"submission_observation_rejected"}', flush=True)
        return 1
