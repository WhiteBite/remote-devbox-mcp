from __future__ import annotations

import os
from pathlib import Path

from rdm import ports, procman
from rdm.profiles import HostService, Profile, RunnerCommand


def test_restart_host_services_uses_whitelist_env_and_per_service_tokens(monkeypatch, tmp_path: Path) -> None:
    runner_config = tmp_path / "rdm-host" / "runner-alpha.json"
    runner_config.parent.mkdir(parents=True)
    runner_config.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(procman.hostos, "tempdir", lambda: tmp_path)
    monkeypatch.setattr(procman, "_free_port", lambda port, extra_markers=(): None)
    monkeypatch.setattr(procman.hostos, "create_time", lambda pid: 1.0)
    monkeypatch.setattr(procman, "_owned", lambda pid, recorded, marker: True)
    monkeypatch.setattr(procman, "_START_GRACE_SECONDS", 0.0)
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("SECRET_API_KEY", "must-not-leak")

    spawned: list[dict[str, object]] = []

    def fake_spawn(argv, **kwargs):
        spawned.append({"argv": list(argv), **kwargs})
        return 1000 + len(spawned)

    monkeypatch.setattr(procman.hostos, "spawn", fake_spawn)
    base = Profile(
        project_dir=str(tmp_path),
        host_access="diag",
        deny_mounts=(".git", "secrets"),
        runner_commands=(RunnerCommand(name="build", cmd=("echo", "ok")),),
        host_services=(HostService(port=9100, auth="bearer", cmd="custom-service"),),
    )
    profile = ports.with_hostmcp_service(ports.with_runner_service(base))

    report = procman.restart_host_services(
        profile,
        "alpha",
        tmp_path,
        "public-token",
        hostmcp_token="host-token",
    )

    assert not any("FAILED" in line for line in report)
    assert len(spawned) == 6
    envs = [dict(item["env"]) for item in spawned]
    assert all("SECRET_API_KEY" not in env for env in envs)
    assert all("PATH" in env for env in envs)

    host_backend = next(env for env in envs if env.get("HOSTMCP_TOKEN") == "host-token")
    assert host_backend["HOSTMCP_TIER"] == "diag"
    assert host_backend["HOSTMCP_PROJECT_DIR"] == str(tmp_path)
    assert host_backend["HOSTMCP_DENY_MOUNTS"] == ".git:secrets"
    assert host_backend["MCP_HTTP_PORT"] == str(ports.DEFAULT_HOSTMCP_PORT + 1)

    host_proxy = next(
        env for env in envs if env.get("PROXY_PORT") == str(ports.DEFAULT_HOSTMCP_PORT)
    )
    assert host_proxy["MCP_PUBLIC_TOKEN"] == "host-token"
    assert host_proxy["TARGET_PORT"] == str(ports.DEFAULT_HOSTMCP_PORT + 1)

    runner_proxy = next(env for env in envs if env.get("PROXY_PORT") == str(ports.DEFAULT_RUNNER_PORT))
    assert runner_proxy["MCP_PUBLIC_TOKEN"] == "public-token"
    runner_backend = next(env for env in envs if env.get("RUNNER_CONFIG") == str(runner_config))
    assert runner_backend["MCP_HTTP_PORT"] == str(ports.DEFAULT_RUNNER_PORT + 1)

    custom_proxy = next(env for env in envs if env.get("PROXY_PORT") == "9100")
    assert custom_proxy["MCP_PUBLIC_TOKEN"] == "public-token"


def test_start_gateway_passes_backend_token_without_inheriting_process_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(procman.hostos, "tempdir", lambda: tmp_path)
    monkeypatch.setattr(procman, "_free_port", lambda port, extra_markers=(): None)
    monkeypatch.setattr(procman.hostos, "create_time", lambda pid: 1.0)
    monkeypatch.setattr(procman, "_owned", lambda pid, recorded, marker: True)
    monkeypatch.setenv("SECRET_API_KEY", "must-not-leak")
    spawned: list[dict[str, object]] = []

    def fake_spawn(argv, **kwargs):
        spawned.append({"argv": list(argv), **kwargs})
        return 2000 + len(spawned)

    monkeypatch.setattr(procman.hostos, "spawn", fake_spawn)
    procman.start_gateway(Profile(project_dir=str(tmp_path), gateway_port=9700), "gateway-token", tmp_path)

    assert len(spawned) == 2
    backend_env = dict(spawned[0]["env"])
    proxy_env = dict(spawned[1]["env"])
    assert backend_env["GATEWAY_TOKEN"] == "gateway-token"
    assert proxy_env["MCP_PUBLIC_TOKEN"] == "gateway-token"
    assert "SECRET_API_KEY" not in backend_env
    assert "SECRET_API_KEY" not in proxy_env


def test_start_ingress_uses_explicit_env_without_inheriting_process_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(procman.hostos, "tempdir", lambda: tmp_path)
    monkeypatch.setattr(procman, "_free_port", lambda port, extra_markers=(): None)
    monkeypatch.setattr(procman.hostos, "create_time", lambda pid: 1.0)
    monkeypatch.setattr(procman, "_owned", lambda pid, recorded, marker: True)
    monkeypatch.setenv("SECRET_API_KEY", "must-not-leak")
    spawned: list[dict[str, object]] = []

    def fake_spawn(argv, **kwargs):
        spawned.append({"argv": list(argv), **kwargs})
        return 3000 + len(spawned)

    monkeypatch.setattr(procman.hostos, "spawn", fake_spawn)
    procman.start_ingress(
        {
            "INGRESS_TOKEN": "ingress-token",
            "PROXY_PORT": "8799",
            "SELF_AUTHED_PORTS": "8792",
            "ALLOWED_PORTS": "8000",
            "ALLOWED_PORT_RANGES": "9000-9010",
            "DENIED_PORTS": "22",
            "RDM_MANIFEST_PATH": str(tmp_path / "manifest.json"),
        },
        tmp_path,
    )

    assert len(spawned) == 1
    env = dict(spawned[0]["env"])
    assert env["INGRESS_TOKEN"] == "ingress-token"
    assert env["RDM_MANIFEST_PATH"].endswith("manifest.json")
    assert "SECRET_API_KEY" not in env


def test_start_ui_and_watchdog_do_not_inherit_unrelated_secret_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(procman.hostos, "tempdir", lambda: tmp_path)
    monkeypatch.setenv("RDM_UI_STATE_DIR", str(tmp_path / "ui-state"))
    monkeypatch.setattr(procman, "_free_port", lambda port, extra_markers=(): None)
    monkeypatch.setattr(procman.hostos, "create_time", lambda pid: 1.0)
    monkeypatch.setattr(procman, "_owned", lambda pid, recorded, marker: True)
    monkeypatch.setenv("SECRET_API_KEY", "must-not-leak")
    spawned: list[dict[str, object]] = []

    def fake_spawn(argv, **kwargs):
        spawned.append({"argv": list(argv), **kwargs})
        return 4000 + len(spawned)

    monkeypatch.setattr(procman.hostos, "spawn", fake_spawn)
    procman.start_ui({"MCP_BEARER_TOKEN": "needed"}, tmp_path)
    procman.start_watchdog({"MCP_BEARER_TOKEN": "needed"}, tmp_path)

    assert len(spawned) == 2
    for item in spawned:
        env = dict(item["env"])
        assert env["MCP_BEARER_TOKEN"] == "needed"
        assert "SECRET_API_KEY" not in env
        assert "PATH" in env
