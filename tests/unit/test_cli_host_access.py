from __future__ import annotations

import json
from pathlib import Path

from rdm import cli


def test_apply_use_generates_separate_hostmcp_token_and_prints_failures(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "alpha.json").write_text(
        json.dumps(
            {
                "project_dir": str(tmp_path),
                "git_name": "agent",
                "git_email": "agent@example.test",
                "mode": "standard",
                "host_access": "diag",
            }
        ),
        encoding="utf-8",
    )
    env_path = tmp_path / ".env"
    env_path.write_text("MCP_PUBLIC_TOKEN=public-token\n", encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("RDM_NO_WATCHDOG", "1")
    monkeypatch.setattr(cli, "ENV_FILE", env_path)
    monkeypatch.setattr(cli, "OVERRIDE_FILE", tmp_path / "override.yml")
    monkeypatch.setattr(cli.profiles, "validate", lambda profile: [])

    class FakeBackend:
        def toolbox_up(self, recreate: bool = False) -> int:
            return 0

        def emit_artifacts(self, profile, name: str, agents: str) -> bool:
            return True

        def gitleaks(self, profile, name: str, log_root: Path, config: Path) -> None:
            return None

    restart_calls: list[dict[str, object]] = []

    def fake_restart(*args, **kwargs):
        restart_calls.append({"args": args, "kwargs": kwargs})
        return ["host :8801 pid 10 proxy pid 11", "FAILED (exited): synthetic"]

    monkeypatch.setattr(cli, "_backend", lambda env_map: FakeBackend())
    monkeypatch.setattr(cli.procman, "stop_host_services", lambda name: None)
    monkeypatch.setattr(cli.procman, "restart_host_services", fake_restart)
    monkeypatch.setattr(cli.procman, "stop_gateway", lambda: None)
    monkeypatch.setattr(cli.procman, "stop_ingress", lambda: None)
    monkeypatch.setattr(cli.procman, "start_ingress", lambda env_map, home_dir: 1)
    monkeypatch.setattr(cli, "_start_relay", lambda env_map: 0)
    monkeypatch.setattr(cli, "_await_ingress_url", lambda env_map: None)
    monkeypatch.setattr(cli, "_write_manifest", lambda profile, name, env_map: None)
    monkeypatch.setattr(cli, "_cleanup_logs", lambda: None)

    assert cli.apply_use("alpha") == 0

    assert restart_calls
    token = restart_calls[0]["kwargs"]["hostmcp_token"]
    assert token
    assert token != "public-token"
    env_text = env_path.read_text(encoding="utf-8")
    assert f"HOSTMCP_TOKEN={token}" in env_text
    out = capsys.readouterr()
    assert "host-service: FAILED (exited): synthetic" in out.out
    assert "ВНИМАНИЕ: часть host-сервисов не поднялась" in out.err


def test_print_host_service_report_without_failures_is_quiet_warningless(capsys) -> None:
    cli._print_host_service_report(["host :8801 pid 10 proxy pid 11"])

    out = capsys.readouterr()
    assert "host-service: host :8801 pid 10 proxy pid 11" in out.out
    assert out.err == ""


def test_hostmcp_access_advertises_only_enabled_active_profile(monkeypatch, tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "alpha.json").write_text(
        json.dumps({"project_dir": str(tmp_path), "host_access": "diag", "host_mcp_port": 8811}),
        encoding="utf-8",
    )
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))

    assert cli._hostmcp_access({"ACTIVE_PROFILE": "alpha"}) == (8811, "diag")

    (projects / "alpha.json").write_text(
        json.dumps({"project_dir": str(tmp_path), "host_access": "off", "host_mcp_port": 8811}),
        encoding="utf-8",
    )
    assert cli._hostmcp_access({"ACTIVE_PROFILE": "alpha"}) == (None, "")
