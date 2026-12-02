from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

from rdm import cli, docker, hostos, netprobe, ports, procman


def _profile_json(root, **overrides) -> str:
    data = {
        "project_dir": str(root / "proj"),
        "toolchain": "",
        "git_name": "agent",
        "git_email": "agent@example.test",
        "preview_origin": "http://host.docker.internal:8080",
        "mode": "standard",
        "host_services": [],
        "allowed_ports": [1],
        "deny_mounts": [],
    }
    data.update(overrides)
    return json.dumps(data)


def _setup(monkeypatch, tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    log_root = tmp_path / "rdm-host"
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("ACCESS_LOG", str(tmp_path / "access.log"))
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(cli, "OVERRIDE_FILE", tmp_path / "docker-compose.override.yml")
    monkeypatch.setattr(cli, "LOG_ROOT", log_root)
    monkeypatch.setattr(cli, "MANIFEST_PATH", log_root / "rdm-manifest.json")
    monkeypatch.setattr(cli, "COMPOSE_FILE", str(tmp_path / "docker-compose.yml"))
    (tmp_path / "proj").mkdir()

    calls: dict[str, list] = {
        "compose": [], "restart": [], "stop": [], "ingress": [],
        "docker_run": [], "gitleaks": [], "watchdog_start": [], "watchdog_stop": [],
        "gateway_stop": [],
    }

    def fake_compose(*args, **kwargs):
        calls["compose"].append(args)
        logs = "Visit it at https://abc123.trycloudflare.com\n" if "logs" in args else ""
        return subprocess.CompletedProcess(["docker"], 0, stdout=logs, stderr="")

    monkeypatch.setattr(docker, "compose", fake_compose)
    monkeypatch.setattr(netprobe, "probe_http", lambda url, token, timeout=10.0: 200)
    monkeypatch.setattr(docker, "compose_ps", lambda *a, **k: "rdm-toolbox healthy")
    monkeypatch.setattr(docker, "run", lambda *a, **k: calls["docker_run"].append(a) or subprocess.CompletedProcess(["docker"], 0, stdout="", stderr=""))
    monkeypatch.setattr(cli.procman, "restart_host_services", lambda *a, **k: calls["restart"].append(a) or [])
    monkeypatch.setattr(cli.procman, "stop_host_services", lambda *a, **k: calls["stop"].append(a))
    monkeypatch.setattr(cli.procman, "stop_ingress", lambda *a, **k: calls["ingress"].append("stop"))
    monkeypatch.setattr(cli.procman, "start_ingress", lambda *a, **k: calls["ingress"].append("start") or 1)
    monkeypatch.setattr(cli.procman, "start_watchdog", lambda env_map, home_dir: calls["watchdog_start"].append((env_map, home_dir)) or 321)
    monkeypatch.setattr(cli.procman, "stop_watchdog", lambda: calls["watchdog_stop"].append(True))
    monkeypatch.setattr(cli.procman, "stop_gateway", lambda: calls["gateway_stop"].append(True))
    monkeypatch.setattr(cli, "_start_gitleaks", lambda *a, **k: calls["gitleaks"].append(a))
    monkeypatch.setattr(cli, "_token_selfcheck", lambda env_map: None)
    return projects, calls


def test_use_applies_profile_and_single_restart(monkeypatch, tmp_path, capsys):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["use", "p1"]) == 0
    assert f"профиль p1 ← {projects}" in capsys.readouterr().out
    assert len(calls["restart"]) == 1
    assert calls["ingress"] == ["stop", "start"]
    assert ("up", "-d", "--force-recreate", "toolbox") in calls["compose"]
    assert (cli.ENV_FILE).read_text(encoding="utf-8").count("ACTIVE_PROFILE=p1") == 1


def test_use_rejects_invalid_profile_exit_1(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "bad.json").write_text(_profile_json(tmp_path, project_dir=str(tmp_path / "missing")), encoding="utf-8")
    assert cli.main(["use", "bad"]) == 1
    assert calls["restart"] == []


def test_use_rejects_malformed_json_exit_1(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "broken.json").write_text("{ not json", encoding="utf-8")
    assert cli.main(["use", "broken"]) == 1
    assert calls["restart"] == []


def test_use_preserves_env_comments(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("# keep me\nACTIVE_PROFILE=\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["use", "p1"]) == 0
    assert "# keep me" in cli.ENV_FILE.read_text(encoding="utf-8")


def test_status_lists_services(monkeypatch, tmp_path, capsys):
    _, calls = _setup(monkeypatch, tmp_path)
    assert cli.main(["status"]) == 0
    assert ("ps", "--format", "{{.Name}} {{.Status}}") in calls["compose"]


def test_stop_host_calls_procman(monkeypatch, tmp_path):
    _, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=foo\n", encoding="utf-8")
    assert cli.main(["stop-host"]) == 0
    assert calls["stop"] == [("foo",)]
    assert calls["gateway_stop"] == [True]


def test_info_masked_vs_share_full(monkeypatch, tmp_path, capsys):
    _, _ = _setup(monkeypatch, tmp_path)
    token = "a" * 64
    cli.ENV_FILE.write_text(
        f"MCP_BEARER_TOKEN={token}\nMCP_PUBLIC_TOKEN={'b' * 64}\nINGRESS_TOKEN={'c' * 64}\nPUBLIC_URL=https://x.example\n",
        encoding="utf-8",
    )
    assert cli.main(["info"]) == 0
    masked = capsys.readouterr().out
    assert token not in masked and "aaaa...aaaa" in masked
    assert cli.main(["share"]) == 0
    full = capsys.readouterr().out
    assert token in full


def test_profile_show_example_service(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    (tmp_path / "projects" / "example-service.json").write_text(
        '{"project_dir": "x"}', encoding="utf-8"
    )
    assert cli.main(["profile", "show", "example-service"]) == 0
    assert "project_dir" in capsys.readouterr().out


def test_issue_tokens_rotates_three(monkeypatch, tmp_path):
    _, _ = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text(
        "MCP_BEARER_TOKEN=" + "0" * 64 + "\nMCP_PUBLIC_TOKEN=" + "0" * 64 + "\nINGRESS_TOKEN=" + "0" * 64 + "\n",
        encoding="utf-8",
    )
    assert cli.main(["issue-tokens"]) == 0
    text = cli.ENV_FILE.read_text(encoding="utf-8")
    assert text.count("0" * 64) == 0
    assert text.count("MCP_BEARER_TOKEN=") == 1


def test_start_prints_handoff_block(monkeypatch, tmp_path, capsys):
    projects, calls = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_issued_url", lambda env_map: "https://devbox.example.test")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1"]) == 0
    out = capsys.readouterr().out
    assert "Репозиторий: https://github.com/WhiteBite/remote-devbox-mcp" in out
    assert "Скилл + инструкция:" in out
    assert "INGRESS=" in out and "BRIDGE_TOKEN=" in out
    assert "(хост) профили:" in out


def test_start_with_preview_starts_preview_profile(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1", "--preview"]) == 0
    assert any("--profile" in args and "preview" in args for args in calls["compose"])


def test_preview_sets_origin(monkeypatch, tmp_path):
    _, calls = _setup(monkeypatch, tmp_path)
    assert cli.main(["preview", "http://host.docker.internal:8080"]) == 0
    assert "PREVIEW_ORIGIN=http://host.docker.internal:8080" in cli.ENV_FILE.read_text(encoding="utf-8")
    assert any("cloudflared-preview" in args for args in calls["compose"])


def test_block_and_url_subcommands(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text(
        "PUBLIC_URL=https://devbox.example.test\n"
        "MCP_BEARER_TOKEN=" + "a" * 64 + "\n"
        "MCP_PUBLIC_TOKEN=" + "b" * 64 + "\n"
        "INGRESS_TOKEN=" + "c" * 64 + "\n",
        encoding="utf-8",
    )
    assert cli.main(["block", "--masked"]) == 0
    assert "BRIDGE_TOKEN=" in capsys.readouterr().out
    assert cli.main(["url"]) == 0
    assert capsys.readouterr().out.strip() == "https://devbox.example.test"


def test_preview_url_prefers_named_tunnel(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("PUBLIC_PREVIEW_URL=https://preview.example.test\n", encoding="utf-8")
    assert cli.main(["url", "--preview"]) == 0
    assert capsys.readouterr().out.strip() == "https://preview.example.test"


def test_down_stops_host_ingress_and_tunnels(monkeypatch, tmp_path):
    _, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    assert cli.main(["down"]) == 0
    assert calls["stop"] == [("p1",)]
    assert "stop" in calls["ingress"]
    assert any("cloudflared-ingress" in args for args in calls["compose"])
    assert any("relay" in args for args in calls["compose"])
    assert calls["watchdog_stop"] == [True]
    assert calls["gateway_stop"] == [True]


def test_full_down_stops_watchdog_host_and_composes_down(monkeypatch, tmp_path):
    _, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    assert cli.main(["full-down"]) == 0
    assert calls["watchdog_stop"] == [True]
    assert calls["stop"] == [("p1",)]
    assert calls["gateway_stop"] == [True]
    assert ("--profile", "preview", "--profile", "cloudflare", "--profile", "relay", "down") in calls["compose"]


def test_full_down_fails_when_compose_down_fails(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    monkeypatch.setattr(
        docker, "compose",
        lambda *a, **k: subprocess.CompletedProcess(["docker"], 1, "", "compose failed"),
    )
    assert cli.main(["full-down"]) == 1


def test_start_autostarts_watchdog(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1"]) == 0
    assert len(calls["watchdog_start"]) == 1
    assert calls["watchdog_start"][0][1] == cli.HOME_DIR


def test_start_no_watchdog_flag(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1", "--no-watchdog"]) == 0
    assert calls["watchdog_start"] == []


def test_start_no_watchdog_env(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("RDM_NO_WATCHDOG", "1")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1"]) == 0
    assert calls["watchdog_start"] == []


def test_watchdog_control_start_stop(monkeypatch, tmp_path, capsys):
    _, calls = _setup(monkeypatch, tmp_path)
    assert cli.main(["watchdog", "start"]) == 0
    assert len(calls["watchdog_start"]) == 1
    assert "watchdog" in capsys.readouterr().out
    assert cli.main(["watchdog", "stop"]) == 0
    assert calls["watchdog_stop"] == [True]


def test_ingress_rejected_while_action_lock_held(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    lock_path = tmp_path / "action.lock"
    ready = tmp_path / "action-lock.ready"
    monkeypatch.setattr(cli, "_action_lock_path", lambda: lock_path)
    monkeypatch.setattr(cli, "_LOCK_WAIT_SECONDS", 0.0)
    script = (
        "import pathlib, sys, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from rdm import hostos\n"
        "with hostos.action_lock(pathlib.Path(sys.argv[2]), timeout=10.0):\n"
        "    pathlib.Path(sys.argv[3]).write_text('1', encoding='utf-8')\n"
        "    time.sleep(60)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(cli.HOME_DIR), str(lock_path), str(ready)]
    )
    try:
        deadline = time.monotonic() + 30.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), "child never acquired the action lock"
        assert cli._ingress("start") == 1
        assert "уже выполняется" in capsys.readouterr().err
    finally:
        child.kill()
        child.wait(timeout=15)
    assert cli._ingress("start") == 0

def test_use_generates_per_install_relay_subdomain(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("INGRESS_MODE=relay\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")

    assert cli.main(["use", "p1"]) == 0
    text = cli.ENV_FILE.read_text(encoding="utf-8")
    match = re.search(r"^RELAY_SUBDOMAIN=(devbox-[0-9a-f]{8})$", text, re.MULTILINE)
    assert match, text

    first = match.group(1)
    assert cli.main(["use", "p1"]) == 0
    assert f"RELAY_SUBDOMAIN={first}" in cli.ENV_FILE.read_text(encoding="utf-8")


def test_health_reflects_stack(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("PUBLIC_URL=https://devbox.example.test\n", encoding="utf-8")
    monkeypatch.setattr(cli.netprobe, "probe_http", lambda url, token, timeout=8.0: 200)
    assert cli.main(["health"]) == 0
    monkeypatch.setattr(cli.netprobe, "probe_http", lambda url, token, timeout=8.0: 530)
    assert cli.main(["health"]) == 1


def test_start_preview_skipped_with_named_preview(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("PUBLIC_PREVIEW_URL=https://preview.example.test\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1", "--preview"]) == 0
    assert not any("preview" in args for args in calls["compose"] if "--profile" in args)


def test_allow_opens_port_and_sets_ui(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["allow", "12345", "--ui"]) == 0
    data = json.loads((projects / "p1.json").read_text(encoding="utf-8"))
    assert 12345 in data["allowed_ports"]
    assert data["ui_port"] == 12345
    assert "12345" in cli.ENV_FILE.read_text(encoding="utf-8")
    assert "start" in calls["ingress"]


def _runner_profile_json(root, **overrides) -> str:
    data = json.loads(_profile_json(root))
    data["runner_commands"] = [{"name": "build", "cmd": ["npm", "run", "build"]}]
    data["runner_port"] = 8796
    data.update(overrides)
    return json.dumps(data)


def _env_value(text: str, key: str) -> str:
    for line in text.splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    return ""


def test_allow_keeps_runner_auth_proxy_in_self_authed(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(_runner_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["allow", "9000"]) == 0
    text = cli.ENV_FILE.read_text(encoding="utf-8")
    assert "8796" in _env_value(text, "SELF_AUTHED_PORTS").split(",")
    assert "9000" in _env_value(text, "ALLOWED_PORTS").split(",")
    manifest = json.loads(cli.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert 8796 in {entry["port"] for entry in manifest["endpoints"]}


def test_allow_rejects_naked_runner_http_port(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(_runner_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["allow", "8797"]) == 1
    data = json.loads((projects / "p1.json").read_text(encoding="utf-8"))
    assert 8797 not in data["allowed_ports"]
    assert calls["ingress"] == []


def test_allow_rejects_port_out_of_range(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    for bad in (0, -1, 65536, 99999):
        assert cli.main(["allow", str(bad)]) == 1
    data = json.loads((projects / "p1.json").read_text(encoding="utf-8"))
    assert data["allowed_ports"] == [1]


def test_allow_rejects_bridge_port(monkeypatch, tmp_path, capsys):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["allow", "8787"]) == 1
    assert "моста" in capsys.readouterr().err
    data = json.loads((projects / "p1.json").read_text(encoding="utf-8"))
    assert 8787 not in data["allowed_ports"]
    assert calls["ingress"] == []


def test_allow_rejects_non_bearer_host_service_port(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(
        _profile_json(
            tmp_path,
            host_services=[{"port": 9100, "auth": "", "cwd": "", "cmd": "python srv.py"}],
        ),
        encoding="utf-8",
    )
    assert cli.main(["allow", "9100"]) == 1
    data = json.loads((projects / "p1.json").read_text(encoding="utf-8"))
    assert 9100 not in data["allowed_ports"]
    assert calls["ingress"] == []


def test_allow_aborts_on_profile_problem_without_write(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    (projects / "p1.json").write_text(_profile_json(tmp_path, ui_port=9999), encoding="utf-8")
    assert cli.main(["allow", "12345"]) == 1
    data = json.loads((projects / "p1.json").read_text(encoding="utf-8"))
    assert data["allowed_ports"] == [1]
    assert calls["ingress"] == []


def test_use_fails_when_compose_up_fails(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        docker, "compose",
        lambda *a, **k: subprocess.CompletedProcess(["docker"], 1, "", "compose failed"),
    )
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["use", "p1"]) == 1


def test_use_fails_when_agent_artifacts_fail(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        docker, "run",
        lambda *a, **k: subprocess.CompletedProcess(["docker"], 1, "", "docker: error"),
    )
    (projects / "p1.json").write_text(_profile_json(tmp_path, toolchain="node22"), encoding="utf-8")
    assert cli.main(["use", "p1"]) == 1
    assert calls["gitleaks"] == []


def test_use_writes_agents_md_to_agent_and_workspace(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["use", "p1"]) == 0
    flat = [arg for args in calls["docker_run"] for arg in args]
    assert "rdm-agent:/agent" in flat
    assert "mkdir -p /workspace/.devbox && cat > /workspace/.devbox/AGENTS.md" in flat
    project = str(tmp_path / "proj").replace("\\", "/")
    assert f"{project}:/workspace" in flat


def test_use_workspace_agents_md_failure_is_not_fatal(monkeypatch, tmp_path, capsys):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")

    def fail_workspace(*args, **kwargs):
        calls["docker_run"].append(args)
        if any("/workspace/.devbox" in arg for arg in args):
            return subprocess.CompletedProcess(["docker"], 1, "", "docker: error")
        return subprocess.CompletedProcess(["docker"], 0, "", "")

    monkeypatch.setattr(docker, "run", fail_workspace)
    assert cli.main(["use", "p1"]) == 0
    assert "/workspace/.devbox/AGENTS.md" in capsys.readouterr().err
    assert calls["gitleaks"] != []


def test_start_without_name_fails_when_compose_up_fails(monkeypatch, tmp_path):
    _, calls = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        docker, "compose",
        lambda *a, **k: subprocess.CompletedProcess(["docker"], 1, "", "compose failed"),
    )
    assert cli.main(["start"]) == 1


def test_start_without_preview_keeps_preview_tunnel(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["start", "p1"]) == 0
    assert not any("cloudflared-preview" in args and "stop" in args for args in calls["compose"])


def test_issue_tokens_fails_when_compose_up_fails(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text(
        "MCP_BEARER_TOKEN=" + "0" * 64 + "\nMCP_PUBLIC_TOKEN=" + "0" * 64 + "\nINGRESS_TOKEN=" + "0" * 64 + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        docker, "compose",
        lambda *a, **k: subprocess.CompletedProcess(["docker"], 1, "", "compose failed"),
    )
    assert cli.main(["issue-tokens"]) == 1


def test_preview_fails_when_compose_up_fails(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("PREVIEW_ORIGIN=http://host.docker.internal:8080\n", encoding="utf-8")
    monkeypatch.setattr(
        docker, "compose",
        lambda *a, **k: subprocess.CompletedProcess(["docker"], 1, "", "compose failed"),
    )
    assert cli.main(["preview"]) == 1


def test_devbox_proxy_subcommand_delegates(monkeypatch):
    import rdm.proxy.__main__ as proxy_main
    import rdm.runner.__main__ as runner_main

    seen: list[list[str]] = []
    monkeypatch.setattr(proxy_main, "main", lambda: seen.append(sys.argv))
    monkeypatch.setattr(runner_main, "main", lambda: seen.append(sys.argv))
    assert cli.main(["proxy", "--mode", "ingress"]) == 0
    assert cli.main(["runner"]) == 0
    assert seen[0][:1] == ["rdm.proxy"]
    assert "--mode" in seen[0] and "ingress" in seen[0]


def test_use_rejects_profile_name_with_shell_characters(monkeypatch, tmp_path):
    projects, calls = _setup(monkeypatch, tmp_path)
    (projects / "bad name.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    assert cli.main(["use", "bad name"]) == 1
    assert calls["restart"] == []


def test_start_manifest_refreshed_after_compose_up(monkeypatch, tmp_path, capsys):
    projects, _ = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    up = {"done": False}

    def fake_compose(*args, **kwargs):
        if "up" in args:
            up["done"] = True
        logs = "Visit it at https://abc123.trycloudflare.com\n" if up["done"] else ""
        return subprocess.CompletedProcess(["docker"], 0, stdout=logs, stderr="")

    monkeypatch.setattr(docker, "compose", fake_compose)
    assert cli.main(["start", "p1"]) == 0
    assert "https://abc123.trycloudflare.com" in capsys.readouterr().out
    manifest = json.loads(cli.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["ingress_url"] == "https://abc123.trycloudflare.com"


def test_start_without_name_refreshes_stale_manifest(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\nPUBLIC_URL=https://devbox.example.test\n", encoding="utf-8")
    cli.LOG_ROOT.mkdir(parents=True, exist_ok=True)
    cli.MANIFEST_PATH.write_text(json.dumps({"ingress_url": "https://stale.example.test"}), encoding="utf-8")
    assert cli.main(["start"]) == 0
    manifest = json.loads(cli.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["ingress_url"] == "https://devbox.example.test"


def test_info_refreshes_stale_manifest(monkeypatch, tmp_path, capsys):
    projects, _ = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    cli.ENV_FILE.write_text(
        "ACTIVE_PROFILE=p1\nPUBLIC_URL=https://devbox.example.test\n"
        "MCP_BEARER_TOKEN=" + "a" * 64 + "\nMCP_PUBLIC_TOKEN=" + "b" * 64 + "\nINGRESS_TOKEN=" + "c" * 64 + "\n",
        encoding="utf-8",
    )
    cli.LOG_ROOT.mkdir(parents=True, exist_ok=True)
    cli.MANIFEST_PATH.write_text(json.dumps({"ingress_url": "https://stale.example.test"}), encoding="utf-8")
    assert cli.main(["info"]) == 0
    assert "https://devbox.example.test" in capsys.readouterr().out
    manifest = json.loads(cli.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["ingress_url"] == "https://devbox.example.test"


def test_issue_tokens_refreshes_stale_manifest(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    cli.ENV_FILE.write_text(
        "ACTIVE_PROFILE=p1\nPUBLIC_URL=https://devbox.example.test\n"
        "MCP_BEARER_TOKEN=" + "0" * 64 + "\nMCP_PUBLIC_TOKEN=" + "0" * 64 + "\nINGRESS_TOKEN=" + "0" * 64 + "\n",
        encoding="utf-8",
    )
    cli.LOG_ROOT.mkdir(parents=True, exist_ok=True)
    cli.MANIFEST_PATH.write_text(json.dumps({"ingress_url": "https://stale.example.test"}), encoding="utf-8")
    assert cli.main(["issue-tokens"]) == 0
    manifest = json.loads(cli.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["ingress_url"] == "https://devbox.example.test"


def test_issue_tokens_fails_when_services_reject_new_tokens(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text(
        "MCP_BEARER_TOKEN=" + "0" * 64 + "\nMCP_PUBLIC_TOKEN=" + "0" * 64 + "\nINGRESS_TOKEN=" + "0" * 64 + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "_token_selfcheck", lambda env_map: "bridge HTTP 401")
    assert cli.main(["issue-tokens"]) == 1
    assert "не приняли новые токены" in capsys.readouterr().err


def test_devbox_ui_subcommand_delegates(monkeypatch):
    import rdm.ui.__main__ as ui_main

    seen: list[list[str]] = []
    monkeypatch.setattr(ui_main, "main", lambda: seen.append(sys.argv))
    assert cli.main(["ui", "--server"]) == 0
    assert seen[0][:1] == ["rdm.ui"]
    assert "--server" in seen[0]


def test_cockpit_starts_ui_prints_url_and_fails_when_unreachable(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)
    started: list[tuple[dict[str, str], object]] = []
    connects: list[int] = []
    opened: list[str] = []
    monkeypatch.setattr(cli.procman, "start_ui", lambda env_map, home_dir: started.append((env_map, home_dir)) or 123)
    monkeypatch.setattr(cli.netprobe, "can_connect", lambda port: connects.append(port) or True)
    monkeypatch.setattr(cli.auth, "write_bootstrap", lambda: "boot-token")
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url) or True)
    assert cli.main(["cockpit"]) == 0
    url = f"http://127.0.0.1:{ports.COCKPIT_PORT}/?t=boot-token"
    out = capsys.readouterr().out
    assert len(started) == 1 and started[0][1] == cli.HOME_DIR
    assert connects == [ports.COCKPIT_PORT]
    assert url in out
    assert opened == [url]

    monkeypatch.setattr(cli.netprobe, "can_connect", lambda port: False)
    monkeypatch.setattr(cli, "_COCKPIT_WAIT_SECONDS", 0.0)
    assert cli.main(["cockpit"]) != 0
    assert capsys.readouterr().out == ""
    assert opened == [url]


_SLEEP_60 = "import time; time.sleep(60)"


def test_stop_ui_kills_owned_pid(monkeypatch, tmp_path):
    state = tmp_path / "ui-state"
    monkeypatch.setenv("RDM_UI_STATE_DIR", str(state))
    pid = hostos.spawn([sys.executable, "-c", _SLEEP_60, "ui --server"])
    state.mkdir(parents=True)
    (state / "pids.txt").write_text(f"{pid}|{hostos.create_time(pid)}|ui --server\n", encoding="utf-8")
    procman.stop_ui()
    deadline = time.monotonic() + 10.0
    while hostos.create_time(pid) is not None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert hostos.create_time(pid) is None
    assert not (state / "pids.txt").exists()


def test_stop_ui_spares_pid_with_foreign_marker(monkeypatch, tmp_path):
    state = tmp_path / "ui-state"
    monkeypatch.setenv("RDM_UI_STATE_DIR", str(state))
    pid = hostos.spawn([sys.executable, "-c", _SLEEP_60])
    try:
        state.mkdir(parents=True)
        (state / "pids.txt").write_text(
            f"{pid}|{hostos.create_time(pid) + 99999.0}|not-our-marker\n", encoding="utf-8"
        )
        procman.stop_ui()
        assert hostos.create_time(pid) is not None
        assert not (state / "pids.txt").exists()
    finally:
        hostos.kill_tree(pid)


def test_verify_audit_forwards_path_argument(monkeypatch, tmp_path):
    import rdm.audit_verify as audit_verify

    seen: list[list[str]] = []
    monkeypatch.setattr(audit_verify, "main", lambda argv: seen.append(list(argv)) or 0)

    assert cli.main(["verify-audit", "audit.log"]) == 0
    assert cli.main(["verify-audit"]) == 0

    assert seen == [["audit.log"], []]


def test_verify_audit_propagates_exit_code(monkeypatch, tmp_path):
    import rdm.audit_verify as audit_verify

    monkeypatch.setattr(audit_verify, "main", lambda argv: 1)

    assert cli.main(["verify-audit", str(tmp_path / "audit.log")]) == 1


def test_clean_tools_delegates(monkeypatch):
    import rdm.clean_tools as clean_tools

    seen: list[bool] = []
    monkeypatch.setattr(clean_tools, "clean_tools", lambda **k: seen.append(True) or 0)
    monkeypatch.setattr(cli.runtime, "resolve", lambda env_map: "docker")

    assert cli.main(["clean-tools"]) == 0

    assert seen == [True]


def _stale_log(tmp_path, name):
    path = tmp_path / name
    path.write_text("old entry\n", encoding="utf-8")
    stale = time.time() - 8 * 86400
    os.utime(path, (stale, stale))
    return path


def test_down_cleans_stale_logs_and_events(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    access_log = _stale_log(tmp_path, "access.log")
    events = _stale_log(tmp_path, "events.jsonl")

    assert cli.main(["down"]) == 0

    assert not access_log.exists()
    assert not (tmp_path / "access.log.1").exists()
    assert not events.exists()


def test_use_cleans_stale_logs_on_success(monkeypatch, tmp_path):
    projects, _ = _setup(monkeypatch, tmp_path)
    (projects / "p1.json").write_text(_profile_json(tmp_path), encoding="utf-8")
    access_log = _stale_log(tmp_path, "access.log")

    assert cli.main(["use", "p1"]) == 0

    assert not access_log.exists()


def test_down_cleanup_failure_does_not_fail_action(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")

    def boom() -> list[str]:
        raise RuntimeError("retention exploded")

    from rdm.proxy import access_log

    monkeypatch.setattr(access_log, "cleanup", boom)

    assert cli.main(["down"]) == 0

def test_await_ingress_url_publishes_only_live_candidate(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("INGRESS_TOKEN=t\n", encoding="utf-8")
    monkeypatch.setattr(
        cli.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://dead.loca.lt"
    )
    monkeypatch.setattr(
        cli.netprobe,
        "probe_http",
        lambda url, token, timeout=10.0: 200 if "devbox-live" in url else 503,
    )
    env_map = {
        "INGRESS_MODE": "relay",
        "RELAY_SUBDOMAIN": "devbox-live",
        "INGRESS_TOKEN": "t",
    }
    cli._await_ingress_url(env_map, timeout=5.0)
    assert "RELAY_URL=https://devbox-live.loca.lt" in cli.ENV_FILE.read_text(encoding="utf-8")


def test_await_ingress_url_skips_dead_subdomain(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    cli.ENV_FILE.write_text("INGRESS_TOKEN=t\n", encoding="utf-8")
    monkeypatch.setattr(
        cli.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://dead.loca.lt"
    )
    monkeypatch.setattr(cli.netprobe, "probe_http", lambda url, token, timeout=10.0: 503)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    env_map = {"INGRESS_MODE": "relay", "INGRESS_TOKEN": "t"}
    cli._await_ingress_url(env_map, timeout=0.5)
    assert "RELAY_URL" not in cli.ENV_FILE.read_text(encoding="utf-8")
