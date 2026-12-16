import os
import sys
import json
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_support import (
    StaticAffiliationUserStore,
    authorize_test_session,
    build_portal_route_app,
    build_portal_shell_app,
    install_portal_test_stubs,
)

install_portal_test_stubs(include_otp=False)


def test_systemlist_page_renders_summary_and_table():
    app = build_portal_shell_app(
        templates_dir=os.path.join(os.path.dirname(__file__), "..", "templates"),
    )

    with app.test_request_context("/systems"):
        from flask import render_template

        html = render_template(
            "systemlist.html",
            systems_summary={
                "total_count": 2,
                "gpu_enabled_count": 1,
                "cpu_only_count": 1,
            },
            systems_info={
                "DemoSystem": {
                    "name": "DemoSystem",
                    "cpu_name": "A64FX",
                    "cpu_per_node": "1",
                    "cpu_cores": "48",
                    "gpu_name": "-",
                    "gpu_per_node": "-",
                    "memory": "32GB",
                },
                "PeerSystem": {
                    "name": "PeerSystem",
                    "cpu_name": "NVIDIA Grace CPU",
                    "cpu_per_node": "1",
                    "cpu_cores": "72",
                    "gpu_name": "NVIDIA Hopper H100 GPU",
                    "gpu_per_node": "1",
                    "memory": "120GB",
                },
            },
        )

    assert "Available Systems" in html
    assert "Current systems" in html
    assert "systems-table" in html
    assert "systems-table-wrap" in html
    assert "Filter by name, CPU, GPU, memory, or interconnect" in html
    assert "<th>Node interconnect</th>" in html
    assert "GPU-enabled" in html
    assert "CPU-only" in html
    assert "Past systems" not in html
    assert "DemoSystem" in html
    assert "PeerSystem" in html


def test_public_catalog_separates_retired_systems_but_keeps_historical_queries(tmp_path, monkeypatch):
    from flask import render_template
    from utils import system_info

    catalog = tmp_path / "public-systems.csv"
    catalog.write_text(
        "system,name,gpu_name,lifecycle_status,retirement_date,official_url,node_interconnect\n"
        "LegacyID,Official Former System,-,retired,2024-02-29,https://example.org/former,Tofu Interconnect D\n"
        "PendingID,Official Current System,Demo GPU,retirement_planned,2020-01-01,https://example.org/current, InfiniBand NDR (200 Gbps) \n"
        "DefaultID,Default System,-,,,,\n"
        "UnknownStateID,Unknown State,-,misspelled,2024-02-30,javascript:alert(1),\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(system_info, "SYSTEM_INFO_CSV", str(catalog))
    info, order = system_info._load_csv()
    monkeypatch.setattr(system_info, "_SYSTEM_INFO", info)
    monkeypatch.setattr(system_info, "_SYSTEM_ORDER", order)
    assert system_info.get_system_info("NotCataloged")["lifecycle_status"] == "unknown"
    assert system_info.get_system_info("NotCataloged")["node_interconnect"] == ""
    assert info["DefaultID"]["node_interconnect"] == ""
    assert info["UnknownStateID"]["retirement_date"] == info["UnknownStateID"]["official_url"] == ""
    page = system_info.systems_page_context()
    assert list(page["retired_systems"]) == ["LegacyID"]
    assert page["systems_summary"]["total_count"] == 3

    received, estimated = tmp_path / "received", tmp_path / "estimated"
    received.mkdir()
    estimated.mkdir()
    uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    result = f"result_20260410_120000_{uuid}.json"
    estimate = f"estimate_20260410_120000_{uuid}.json"
    (received / result).write_text(json.dumps({
        "code": "historicapp", "system": "LegacyID", "Exp": "CASE0",
        "FOM": 12, "FOM_unit": "s", "node_count": 2,
    }), encoding="utf-8")
    (estimated / estimate).write_text(json.dumps({
        "code": "historicapp", "exp": "CASE0", "performance_ratio": 0.5,
        "current_system": {"system": "LegacyID"}, "future_system": {"system": "PendingID"},
    }), encoding="utf-8")
    app = build_portal_route_app(
        templates_dir=str(Path(__file__).resolve().parents[1] / "templates"),
        received_dir=str(received), estimated_dir=str(estimated),
        user_store=StaticAffiliationUserStore({"reader@example.com": ["dev"]}),
    )
    @app.get("/catalog-test")
    def catalog_page():
        return render_template("systemlist.html", **system_info.systems_page_context())

    with app.test_client() as client:
        html = client.get("/catalog-test").text
        current, past = html.split('<details class="past-systems">')
        assert "Official Current System" in current and "Retirement planned" in current
        assert 'datetime="2020-01-01"' in current
        assert "Official Former System" not in current
        assert 'href="https://example.org/former"' in past and "LegacyID" in past
        assert 'datetime="2024-02-29"' in past and "data-system-row" not in past
        assert '<td class="spec-cell">InfiniBand NDR (200 Gbps)</td>' in current
        assert '<td class="spec-cell">Tofu Interconnect D</td>' in past
        default_row = current.split("<strong>Default System</strong>", 1)[1].split("</tr>", 1)[0]
        assert default_row.rstrip().endswith('<td class="spec-cell"></td>')
        assert "javascript:alert" not in html
        with client.session_transaction() as session:
            session.update(authenticated=True, user_email="reader@example.com")
            authorize_test_session(app, session)
        for url, marker in (
            ("/results/?system=LegacyID&search=1", "historicapp"),
            ("/estimated/?system=LegacyID", "historicapp"),
            (f"/results/detail/{result}", "LegacyID"),
            (f"/estimated/detail/{estimate}", "LegacyID"),
        ):
            response = client.get(url)
            assert response.status_code == 200, url
            assert marker in response.text, url
            assert "Tofu Interconnect D" not in response.text, url
