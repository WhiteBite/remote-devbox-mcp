"""Гейт handoff-поверхности host-access: HOSTMCP_TOKEN/HOST_MCP_URL в chat_block,
endpoint в connection_payload, расширенная секция в render_agents_md.
"""

from __future__ import annotations

import dataclasses

from rdm import ports, profiles, render
from rdm.prompt import connection_payload
from rdm.tokens import chat_block

_ENV = {
    "MCP_BEARER_TOKEN": "b" * 64,
    "MCP_PUBLIC_TOKEN": "c" * 64,
    "INGRESS_TOKEN": "d" * 64,
    "HOSTMCP_TOKEN": "e" * 64,
}


def test_chat_block_hostmcp_lines_when_enabled():
    block = chat_block(
        _ENV, "https://x", full=True, hostmcp_port=8801, hostmcp_tier="admin"
    )

    assert "HOST_MCP_URL=https://x/p/8801/mcp" in block
    assert "реальный ПК оператора, tier=admin" in block
    assert f"HOSTMCP_TOKEN={'e' * 64}" in block


def test_chat_block_hostmcp_masked_by_default():
    block = chat_block(
        _ENV, "https://x", full=False, hostmcp_port=8801, hostmcp_tier="diag"
    )

    assert "e" * 64 not in block
    assert "HOSTMCP_TOKEN=eeee...eeee" in block


def test_chat_block_no_hostmcp_lines_without_port():
    block = chat_block(_ENV, "https://x", full=True)

    assert "HOSTMCP_TOKEN" not in block
    assert "HOST_MCP_URL" not in block


def test_chat_block_hostmcp_missing_token_marked():
    env = {key: value for key, value in _ENV.items() if key != "HOSTMCP_TOKEN"}
    block = chat_block(env, "https://x", full=True, hostmcp_port=8801)

    assert "не сгенерирован" in block


def test_connection_payload_host_access_endpoint():
    payload = connection_payload(
        _ENV, "https://x", full=True, hostmcp_port=8801, hostmcp_tier="diag"
    )

    entry = next(ep for ep in payload["endpoints"] if ep["id"] == "host-access")
    assert entry["url"] == "https://x/p/8801/mcp"
    assert entry["token"] == "e" * 64
    assert "tier=diag" in entry["note"]


def test_connection_payload_no_host_access_without_port():
    payload = connection_payload(_ENV, "https://x", full=True)

    assert all(ep["id"] != "host-access" for ep in payload["endpoints"])


def test_manifest_host_access_token_is_hostmcp_token():
    profile = dataclasses.replace(profiles.Profile(), host_access="diag", project_dir="D:/x")
    manifest = render.build_manifest(ports.with_hostmcp_service(profile), "t", "https://x", "standard")

    assert manifest["host_access"]["token"] == "HOSTMCP_TOKEN"


def test_agents_md_host_access_guidance():
    profile = dataclasses.replace(profiles.Profile(), host_access="admin", project_dir="D:/x")
    text = render.render_agents_md(ports.with_hostmcp_service(profile), "t", "", "standard", "")

    assert "HOSTMCP_TOKEN" in text
    assert "host_package_search" in text
    assert "dry_run=true" in text
    assert "UAC" in text
    assert "RUNTIME=host" in text


def test_cockpit_hostmcp_log_source_localappdata_and_temp(monkeypatch, tmp_path):
    """Источник hostmcp в cockpit: LOCALAPPDATA приоритетно, TEMP — фолбэк."""
    from rdm import hostos
    from rdm.ui import api

    local = tmp_path / "localappdata"
    temp = tmp_path / "temp"
    for base in (local, temp):
        (base / "rdm-hostmcp").mkdir(parents=True)
    (local / "rdm-hostmcp" / "audit.log").write_text("new-line\n", encoding="utf-8")
    (temp / "rdm-hostmcp" / "audit.log").write_text("old-line\n", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(hostos, "tempdir", lambda: temp)
    monkeypatch.setattr(api, "_active_profile", lambda: "")

    entries = api.collect_logs("hostmcp", "")

    assert "hostmcp" in api.LOG_SOURCES
    texts = [line for entry in entries for line in entry["lines"]]
    assert "new-line" in texts
    assert "old-line" in texts


def test_cockpit_hostmcp_log_source_temp_only(monkeypatch, tmp_path):
    """Без LOCALAPPDATA источник читается из TEMP."""
    from rdm import hostos
    from rdm.ui import api

    temp = tmp_path / "temp"
    (temp / "rdm-hostmcp").mkdir(parents=True)
    (temp / "rdm-hostmcp" / "audit.log").write_text("temp-line\n", encoding="utf-8")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(hostos, "tempdir", lambda: temp)
    monkeypatch.setattr(api, "_active_profile", lambda: "")

    entries = api.collect_logs("hostmcp", "")

    assert [line for entry in entries for line in entry["lines"]] == ["temp-line"]
