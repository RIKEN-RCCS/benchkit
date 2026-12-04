"""Public portal route tests for result detail and compare views."""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_support import (  # noqa: E402
    StaticAffiliationUserStore,
    build_results_route_app,
    install_portal_test_stubs,
)

install_portal_test_stubs()


def _add_navigation_routes(app):
    app.add_url_rule("/", "home", lambda: "home")
    app.add_url_rule("/changes", "changes", lambda: "changes")
    app.add_url_rule("/systems", "systemlist", lambda: "systems")
    app.add_url_rule("/login", "auth.login", lambda: "login")
    app.add_url_rule("/logout", "auth.logout", lambda: "logout")


def _write_result(received_dir, filename, payload):
    with open(received_dir / filename, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def _eligible_public_result_payload():
    return {
        "code": "demoapp",
        "system": "DemoSystem",
        "Exp": "CASE1",
        "FOM": 1.0,
        "FOM_unit": "s",
        "FOM_version": "demo-v1",
        "node_count": 1,
        "numproc_node": 2,
        "nthreads": 8,
        "pipeline_id": 1234,
        "parent_pipeline_id": 1200,
        "_server_uuid": "11111111-2222-3333-4444-555555555555",
        "_server_timestamp": "20260824_090000",
        "source_info": {
            "source_type": "git",
            "repo_url": "https://github.com/example-owner/repo.git",
            "ref_name": "main",
            "resolved_commit": "abcdef1234567890",
            "public_access_check": {
                "confirmed": True,
                "method": "github_rest_api_anonymous",
                "host": "github.com",
            },
        },
        "input_info": {
            "dataset_id": "demoapp-small",
            "dataset_version": "v1",
            "kind": "public-git",
            "source": "public_url",
            "public_url": "https://github.com/example-owner/inputs.git",
            "source_ref": "main",
            "resolved_commit": "1234567890abcdef",
            "repo_relative_path": "inputs/demoapp-small",
            "verification_status": "public_source_commit",
            "public_access_check": {
                "confirmed": True,
                "method": "github_rest_api_anonymous",
                "host": "github.com",
            },
            "local_path": "local-input-placeholder",
        },
        "profile_data": {
            "tool": "ncu",
            "level": "kernel",
            "report_format": "csv",
            "run_count": 1,
        },
        "fom_breakdown": {
            "sections": [
                {
                    "name": "solve",
                    "estimation_package": "demo-kernel-package",
                    "artifacts": [
                        {
                            "type": "file_reference",
                            "path": "results/demo-profile.tgz",
                        }
                    ],
                }
            ]
        },
        "build_cache": {
            "status": "hit",
            "reason": "non-public-cache-note",
            "stored": False,
            "entry": {
                "created_at": "2026-08-24T09:00:00Z",
                "source": {
                    "type": "git",
                    "ref_name": "main",
                    "resolved_commit": "abcdef1234567890",
                },
                "digests": {
                    "build_inputs": "sha256:build-inputs",
                    "source_info": "sha256:source-info",
                    "artifacts": "sha256:artifacts",
                },
            },
        },
        "environment_snapshot": {
            "hash": "sha256:env",
            "summary": {
                "allocation_project_id": "omitted-a",
                "runner": "omitted-r",
            },
        },
    }


def _build_public_app(tmp_path):
    received_dir = tmp_path / "received"
    received_dir.mkdir()
    app = build_results_route_app(received_dir=str(received_dir))
    _add_navigation_routes(app)
    app.config["PUBLIC_PORTAL_MODE"] = True
    app.config["USER_STORE"] = StaticAffiliationUserStore({"dev@example.test": ["dev"]})
    return app, received_dir


def _build_console_app(tmp_path):
    received_dir = tmp_path / "received"
    received_dir.mkdir()
    app = build_results_route_app(received_dir=str(received_dir))
    _add_navigation_routes(app)
    app.config["USER_STORE"] = StaticAffiliationUserStore({"dev@example.test": ["dev"]})
    return app, received_dir


def _authenticate_dev(client):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["user_email"] = "dev@example.test"
        from test_support import authorize_test_session
        authorize_test_session(client.application, sess)


def test_public_reuse_url_filter_rejects_internal_hostnames():
    from utils.public_reuse import is_public_http_url

    assert is_public_http_url("https://github.com/RIKEN-LQCD/qws.git")
    assert is_public_http_url("https://example.org/inputs.git")

    for value in (
        "http://gitlab/repo.git",
        "https://localhost/repo.git",
        "https://repo.local/project.git",
        "https://repo.localdomain/project.git",
        "https://repo.internal/project.git",
        "https://repo.private/project.git",
        "https://repo.test/project.git",
        "https://repo.invalid/project.git",
        "https://repo.corp/project.git",
        "https://repo.lan/project.git",
        "http://127.0.0.1/repo.git",
        "http://10.0.0.1/repo.git",
        "http://192.168.0.1/repo.git",
        "http://[fd00::1]/repo.git",
        "https://repo_with_underscore.example.org/project.git",
    ):
        assert not is_public_http_url(value)


def test_public_reuse_requires_access_confirmation():
    from utils.public_reuse import has_public_input_info, has_public_source_info

    source_info = {
        "source_type": "git",
        "repo_url": "https://example.org/repo.git",
        "ref_name": "main",
        "resolved_commit": "abcdef1234567890",
        "public_access_confirmed": True,
        "visibility": "public",
    }
    assert not has_public_source_info(source_info)

    source_info["public_access_check"] = {
        "confirmed": True,
        "method": "github_rest_api_anonymous",
        "host": "github.com",
    }
    assert not has_public_source_info(source_info)

    source_info["repo_url"] = "https://github.com/example-owner/repo.git"
    assert has_public_source_info(source_info)

    source_info["repo_url"] = "https://gitlab.com/example-group/subgroup/repo.git"
    source_info["public_access_check"] = {
        "confirmed": True,
        "method": "gitlab_rest_api_anonymous",
        "host": "gitlab.com",
    }
    assert has_public_source_info(source_info)

    input_info = {
        "dataset_id": "demoapp-small",
        "source": "source_url",
        "source_url": "https://example.org/inputs.git",
        "resolved_commit": "1234567890abcdef",
        "verification_status": "source_commit",
        "public_access_confirmed": True,
        "visibility": "public",
    }
    assert not has_public_input_info(input_info, public_source_available=True)

    input_info["public_access_check"] = {
        "confirmed": True,
        "method": "github_rest_api_anonymous",
        "host": "github.com",
    }
    assert not has_public_input_info(input_info, public_source_available=True)

    input_info["source_url"] = "https://github.com/example-owner/inputs.git"
    assert has_public_input_info(input_info, public_source_available=True)

    input_info["source_url"] = "https://gitlab.com/example-group/subgroup/inputs.git"
    input_info["public_access_check"] = {
        "confirmed": True,
        "method": "gitlab_rest_api_anonymous",
        "host": "gitlab.com",
    }
    assert has_public_input_info(input_info, public_source_available=True)


def test_public_portal_detail_hides_confidential_result_for_authorized_session(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(
        received_dir,
        filename,
        {
            "code": "demoapp",
            "system": "DemoSystem",
            "Exp": "CASE1",
            "FOM": 1.0,
            "confidential": ["dev"],
        },
    )

    with app.test_client() as client:
        _authenticate_dev(client)
        response = client.get(f"/results/detail/{filename}")

    assert response.status_code == 404


def test_public_portal_compare_hides_confidential_result_for_authorized_session(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    public_filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    confidential_filename = "result_20260824_091000_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.json"
    _write_result(
        received_dir,
        public_filename,
        {
            "code": "demoapp",
            "system": "DemoSystem",
            "Exp": "CASE1",
            "FOM": 1.0,
        },
    )
    _write_result(
        received_dir,
        confidential_filename,
        {
            "code": "demoapp",
            "system": "DemoSystem",
            "Exp": "CASE2",
            "FOM": 1.1,
            "confidential": ["dev"],
        },
    )

    with app.test_client() as client:
        _authenticate_dev(client)
        response = client.get(
            f"/results/compare?files={public_filename},{confidential_filename}"
        )

    assert response.status_code == 404


def test_public_portal_compare_explains_operator_evidence_is_omitted(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    first = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    second = "result_20260824_091000_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.json"
    for filename, fom in ((first, 1.0), (second, 1.1)):
        _write_result(
            received_dir,
            filename,
            {
                "code": "demoapp",
                "system": "PublicSystem",
                "Exp": "CASE1",
                "FOM": fom,
                "source_info": {
                    "source_type": "git",
                    "repo_url": "https://example.org/repo.git",
                    "ref_name": "main",
                    "resolved_commit": "abcdef1234567890",
                },
                "build_cache": {"status": "hit"},
            },
        )

    with app.test_client() as client:
        response = client.get(f"/results/compare?files={first},{second}")

    text = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "operator evidence is omitted on this surface" in text
    assert "highlights FOM and evidence differences for review" not in text
    assert "Source" not in text
    assert "Build Cache" not in text


def test_public_portal_detail_does_not_link_download_packets(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(
        received_dir,
        filename,
        _eligible_public_result_payload(),
    )

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}")

    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "Download Evidence Packet" not in text
    assert "evidence-packet.md" not in text
    assert "Reuse Package" not in text
    assert "Public packet" not in text
    assert "Review public reuse packet" not in text
    assert "Download Reuse Packet" not in text
    assert "Download Manifest" not in text
    assert "reuse-packet.md" not in text
    assert "reuse-manifest.json" not in text


def test_public_portal_detail_links_current_result_padata_without_archive_scan(tmp_path, monkeypatch):
    app, received_dir = _build_public_app(tmp_path)
    padata_dir = tmp_path / "padata"
    padata_dir.mkdir()
    app.config["RECEIVED_PADATA_DIR"] = str(padata_dir)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    archive = "padata_20260824_090000_11111111-2222-3333-4444-555555555555_demo-profile.tgz"
    _write_result(received_dir, filename, payload)
    (padata_dir / archive).write_bytes(b"public profile archive placeholder")

    original_listdir = os.listdir

    def guarded_listdir(path):
        if os.path.abspath(os.fspath(path)) == os.path.abspath(os.fspath(padata_dir)):
            raise AssertionError("Result Detail should not scan every PA archive")
        return original_listdir(path)

    monkeypatch.setattr(os, "listdir", guarded_listdir)

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}")

    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert archive in text
    assert f'href="/results/{archive}"' in text


def test_console_detail_links_download_packets(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(
        received_dir,
        filename,
        _eligible_public_result_payload(),
    )

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}")

    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "Reuse Package" in text
    assert "Public packet" in text
    assert "Review public reuse packet" in text
    assert "Profile evidence" in text
    assert "recorded; 1 linked artifact" in text
    assert "Download Evidence Packet" in text
    assert "evidence-packet.md" in text
    assert "Download Reuse Packet" in text
    assert "Download Manifest" in text
    assert "reuse-packet.md" in text
    assert "reuse-manifest.json" in text


def test_public_portal_reuse_packet_routes_are_blocked_until_release_review(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(received_dir, filename, _eligible_public_result_payload())

    with app.test_client() as client:
        packet_response = client.get(f"/results/detail/{filename}/reuse-packet.md")
        manifest_response = client.get(f"/results/detail/{filename}/reuse-manifest.json")

    assert packet_response.status_code == 404
    assert manifest_response.status_code == 404


def test_console_reuse_packet_exports_only_public_projection(tmp_path, monkeypatch):
    app, received_dir = _build_console_app(tmp_path)
    padata_dir = tmp_path / "padata"
    padata_dir.mkdir()
    app.config["RECEIVED_PADATA_DIR"] = str(padata_dir)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    archive = "padata_20260824_090000_11111111-2222-3333-4444-555555555555_demo-profile.tgz"
    _write_result(received_dir, filename, payload)
    (padata_dir / archive).write_bytes(b"public profile archive placeholder")

    original_listdir = os.listdir

    def guarded_listdir(path):
        if os.path.abspath(os.fspath(path)) == os.path.abspath(os.fspath(padata_dir)):
            raise AssertionError("Reuse Packet should not scan every PA archive")
        return original_listdir(path)

    monkeypatch.setattr(os, "listdir", guarded_listdir)

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}/reuse-packet.md")

    text = response.get_data(as_text=True)
    assert response.status_code == 200
    assert response.content_type == "text/markdown; charset=utf-8"
    assert "CX Public Reuse Packet" in text
    assert "demoapp / DemoSystem / CASE1" in text
    assert "https://github.com/example-owner/repo.git" in text
    assert "abcdef1234567890" in text
    assert "dataset_id: demoapp-small" in text
    assert "resolved_commit: 1234567890abcdef" in text
    assert "sha256:build-inputs" in text
    assert "demo-kernel-package" in text
    assert archive in text
    assert "Pipeline ID" not in text
    assert "pipeline_id" not in text
    assert "parent_pipeline_id" not in text
    assert "local-input-placeholder" not in text
    assert "non-public-cache-note" not in text
    assert "omitted-a" not in text
    assert "omitted-r" not in text


def test_console_reuse_manifest_exports_machine_readable_projection(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(received_dir, filename, _eligible_public_result_payload())

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}/reuse-manifest.json")

    assert response.status_code == 200
    assert response.content_type == "application/json; charset=utf-8"
    manifest = response.get_json()
    assert manifest["schema_version"] == 1
    assert manifest["kind"] == "cx_public_reuse_packet"
    assert manifest["eligibility"]["status"] == "eligible"
    assert manifest["result"]["experiment"] == "CASE1"
    assert manifest["source"]["repository_url"] == "https://github.com/example-owner/repo.git"
    assert manifest["input"]["summary"] == "input_info declares input fixed by a recorded input source commit."
    assert manifest["input"]["items"][0]["public_url"] == "https://github.com/example-owner/inputs.git"
    assert manifest["build"]["cache_entry"]["digests"]["artifacts"] == "sha256:artifacts"
    assert manifest["estimation"]["package_bindings"][0]["estimation_package"] == "demo-kernel-package"
    assert "environment_snapshot" not in manifest
    assert "pipeline_id" not in json.dumps(manifest)
    assert "local-input-placeholder" not in json.dumps(manifest)


def test_console_reuse_packet_omits_placeholder_values(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    payload["FOM_version"] = "null"
    payload["fom_breakdown"] = {"sections": [], "overlaps": []}
    payload["build_cache"]["stored"] = True
    _write_result(received_dir, filename, payload)

    with app.test_client() as client:
        packet_response = client.get(f"/results/detail/{filename}/reuse-packet.md")
        manifest_response = client.get(f"/results/detail/{filename}/reuse-manifest.json")

    assert packet_response.status_code == 200
    packet_text = packet_response.get_data(as_text=True)
    assert "FOM version" not in packet_text
    assert "| Stored fresh entry | yes |" in packet_text
    assert "| Stored fresh entry | True |" not in packet_text
    assert "| Sections | 0 |" not in packet_text
    assert "0/0 sections" not in packet_text

    manifest = manifest_response.get_json()
    assert "fom_version" not in manifest["result"]
    assert manifest["estimation"] == {"status": "not recorded"}


def test_console_reuse_manifest_accepts_scoped_runtime_parameters(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    payload["Exp"] = "CASE1"
    payload["input_info"] = {
        "schema_version": 1,
        "inputs": [
            {
                "dataset_id": "qws-case0-parameters",
                "kind": "runtime-parameters",
                "source": "inline",
                "parameter_set_id": "CASE0",
                "result_exp": "CASE0",
                "command": "./main",
                "arguments": [
                    "32", "6", "4", "3", "1", "1",
                    "1", "1", "-1", "-1", "6", "50",
                ],
                "verification_status": "self_contained",
            },
            {
                "dataset_id": "qws-case1-parameters",
                "kind": "runtime-parameters",
                "source": "inline",
                "parameter_set_id": "CASE1",
                "result_exp": "CASE1",
                "command": "./main",
                "arguments": [
                    "32", "6", "4", "3", "1", "1",
                    "1", "2", "-1", "-1", "6", "50",
                ],
                "verification_status": "self_contained",
            },
        ],
    }
    _write_result(received_dir, filename, payload)

    with app.test_client() as client:
        manifest_response = client.get(f"/results/detail/{filename}/reuse-manifest.json")
        packet_response = client.get(f"/results/detail/{filename}/reuse-packet.md")

    assert manifest_response.status_code == 200
    manifest = manifest_response.get_json()
    assert manifest["eligibility"]["status"] == "eligible"
    assert manifest["input"]["summary"] == "input_info declares self-contained runtime parameters."
    assert (
        "Use the recorded source commit and runtime parameters as the starting point for reuse."
        in manifest["reuse"]["notes"]
    )
    assert manifest["input"]["items"] == [
        {
            "dataset_id": "qws-case1-parameters",
            "kind": "runtime-parameters",
            "source": "inline",
            "parameter_set_id": "CASE1",
            "result_exp": "CASE1",
            "command": "./main",
            "arguments": [
                "32", "6", "4", "3", "1", "1",
                "1", "2", "-1", "-1", "6", "50",
            ],
            "verification_status": "self_contained",
        }
    ]

    packet_text = packet_response.get_data(as_text=True)
    assert packet_response.status_code == 200
    assert "input_info declares self-contained runtime parameters." in packet_text
    assert "source commit and runtime parameters" in packet_text
    assert "source and input commits" not in packet_text
    assert "dataset_id: qws-case1-parameters" in packet_text
    assert "dataset_id: qws-case0-parameters" not in packet_text


def test_console_reuse_manifest_accepts_inline_parameters_without_command(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    payload["input_info"] = {
        "schema_version": 1,
        "inputs": [
            {
                "dataset_id": "demoapp-case1-parameters",
                "kind": "inline-parameters",
                "source": "inline",
                "parameter_set_id": "CASE1",
                "result_exp": "CASE1",
                "parameters": {"case": "CASE1", "size": "small"},
                "verification_status": "self_contained",
            }
        ],
    }
    _write_result(received_dir, filename, payload)

    with app.test_client() as client:
        manifest_response = client.get(f"/results/detail/{filename}/reuse-manifest.json")
        packet_response = client.get(f"/results/detail/{filename}/reuse-packet.md")

    assert manifest_response.status_code == 200
    manifest = manifest_response.get_json()
    assert manifest["eligibility"]["status"] == "eligible"
    assert manifest["input"]["summary"] == "input_info declares self-contained runtime parameters."
    assert manifest["input"]["items"][0]["parameters"] == {"case": "CASE1", "size": "small"}

    packet_text = packet_response.get_data(as_text=True)
    assert packet_response.status_code == 200
    assert "dataset_id: demoapp-case1-parameters" in packet_text
    assert 'parameters: {"case": "CASE1", "size": "small"}' in packet_text


def test_console_reuse_packet_requires_public_input_binding(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    payload["input_info"] = {"dataset_id": "demoapp-small", "verification_status": "declared"}
    _write_result(received_dir, filename, payload)

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}/reuse-packet.md")
        manifest_response = client.get(f"/results/detail/{filename}/reuse-manifest.json")
        detail_response = client.get(f"/results/detail/{filename}")

    assert response.status_code == 404
    assert manifest_response.status_code == 404
    text = detail_response.get_data(as_text=True)
    assert detail_response.status_code == 200
    assert "Public packet" in text
    assert "needs public input" in text
    assert "Download Reuse Packet" not in text


def test_console_reuse_packet_requires_matching_scoped_input(tmp_path):
    app, received_dir = _build_console_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    payload = _eligible_public_result_payload()
    payload["Exp"] = "CASE1"
    payload["input_info"] = {
        "schema_version": 1,
        "inputs": [
            {
                "dataset_id": "qws-case0-parameters",
                "kind": "runtime-parameters",
                "source": "inline",
                "parameter_set_id": "CASE0",
                "result_exp": "CASE0",
                "command": "./main",
                "arguments": ["32"],
                "verification_status": "self_contained",
            }
        ],
    }
    _write_result(received_dir, filename, payload)

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}/reuse-packet.md")
        detail_response = client.get(f"/results/detail/{filename}")

    assert response.status_code == 404
    text = detail_response.get_data(as_text=True)
    assert detail_response.status_code == 200
    assert "needs public input" in text


def test_public_portal_evidence_packet_route_is_blocked_until_release_review(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(
        received_dir,
        filename,
        {
            "code": "demoapp",
            "system": "DemoSystem",
            "Exp": "CASE1",
            "FOM": 1.0,
        },
    )

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}/evidence-packet.md")

    assert response.status_code == 404


def test_public_portal_evidence_packet_hides_confidential_result_for_authorized_session(tmp_path):
    app, received_dir = _build_public_app(tmp_path)
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(
        received_dir,
        filename,
        {
            "code": "demoapp",
            "system": "DemoSystem",
            "Exp": "CASE1",
            "FOM": 1.0,
            "confidential": ["dev"],
        },
    )

    with app.test_client() as client:
        _authenticate_dev(client)
        response = client.get(f"/results/detail/{filename}/evidence-packet.md")

    assert response.status_code == 404


def test_console_evidence_packet_uses_result_permissions(tmp_path):
    received_dir = tmp_path / "received"
    received_dir.mkdir()
    app = build_results_route_app(received_dir=str(received_dir))
    app.config["USER_STORE"] = StaticAffiliationUserStore({"dev@example.test": ["dev"]})
    filename = "result_20260824_090000_11111111-2222-3333-4444-555555555555.json"
    _write_result(
        received_dir,
        filename,
        {
            "code": "demoapp",
            "system": "DemoSystem",
            "Exp": "CASE1",
            "FOM": 1.0,
            "confidential": ["dev"],
            "source_info": {
                "source_type": "git",
                "repo_url": "https://example.org/demoapp.git",
                "ref_name": "main",
                "resolved_commit": "abcdef1234567890",
            },
        },
    )

    with app.test_client() as client:
        response = client.get(f"/results/detail/{filename}/evidence-packet.md")
        assert response.status_code == 403

        _authenticate_dev(client)
        response = client.get(f"/results/detail/{filename}/evidence-packet.md")

    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "portable review note for one benchmark result" in text
    assert "readers who may not know the surrounding benchmark operation" in text
    assert "does not guarantee independent reproduction" in text
    assert "Pipeline ID" not in text
    assert "Raw Result JSON" in text
    assert "https://example.org/demoapp.git" in text
