import json
import os
import types
from pathlib import Path

import pytest
from rdm import cli, docker, hostos, procman, profiles, watchdog


def _arm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: list, runner_commands: tuple) -> Path:
    (tmp_path / ".env").write_text("", encoding="utf-8")
    pids = tmp_path / "pids.txt"
    monkeypatch.setattr(cli, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(procman, "_pids_path", lambda name: pids)
    monkeypatch.setattr(procman, "watchdog_pids_path", lambda: tmp_path / "wd" / "pids.txt")
    monkeypatch.setattr(procman, "action_lock_path", lambda: tmp_path / "action.lock")
    monkeypatch.setattr(watchdog.netprobe, "can_connect", lambda port: True)
    monkeypatch.setattr(watchdog.netprobe, "ingress_url", lambda env_map, compose_file: "")
    monkeypatch.setattr(docker, "compose_ps", lambda compose_file, **k: "healthy")
    monkeypatch.setattr(
        docker, "compose", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    monkeypatch.setattr(profiles, "find", lambda name: tmp_path / "profile.json")
    monkeypatch.setattr(
        profiles, "load", lambda path: types.SimpleNamespace(exposed_mcps=(), runner_commands=runner_commands)
    )
    monkeypatch.setattr(
        cli,
        "_with_runner",
        lambda profile, name: types.SimpleNamespace(host_services=bool(runner_commands), exposed_mcps=()),
    )
    monkeypatch.setattr(procman, "restart_host_services", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(procman, "start_gateway", lambda *a, **k: None)
    monkeypatch.setattr(procman, "stop_gateway", lambda: None)
    return pids


def _run(tmp_path: Path) -> None:
    watchdog.run(
        {"ACTIVE_PROFILE": "p"},
        compose_file=str(tmp_path / "compose.yml"),
        iterations=1,
        prober=lambda *args: 200,
    )


def test_watchdog_starts_services_when_pids_unrecorded(monkeypatch, tmp_path):
    calls: list = []
    _arm(monkeypatch, tmp_path, calls, ("cmd",))
    _run(tmp_path)
    assert len(calls) == 1


def test_watchdog_idle_when_profile_has_no_services(monkeypatch, tmp_path):
    calls: list = []
    _arm(monkeypatch, tmp_path, calls, ())
    _run(tmp_path)
    assert calls == []


def test_watchdog_idle_when_recorded_services_owned(monkeypatch, tmp_path):
    calls: list = []
    pids = _arm(monkeypatch, tmp_path, calls, ("cmd",))
    procman._write_entries(pids, [(os.getpid(), hostos.create_time(os.getpid()), "pytest")])
    _run(tmp_path)
    assert calls == []


def test_watchdog_rereads_profile_and_does_not_revive_disabled_hostmcp(monkeypatch, tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    profile_path = projects / "alpha.json"

    def write_profile(tier: str) -> None:
        profile_path.write_text(
            json.dumps({"project_dir": str(tmp_path), "host_access": tier}),
            encoding="utf-8",
        )

    write_profile("diag")
    env_path = tmp_path / ".env"
    env_path.write_text("ACTIVE_PROFILE=alpha\nINGRESS_MODE=manual\n", encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setattr(cli, "ENV_FILE", env_path)
    monkeypatch.setattr(hostos, "tempdir", lambda: tmp_path)
    monkeypatch.setattr(procman, "action_lock_path", lambda: tmp_path / "action.lock")
    monkeypatch.setattr(watchdog.netprobe, "can_connect", lambda port: True)
    monkeypatch.setattr(procman, "start_gateway", lambda *a, **k: None)
    monkeypatch.setattr(procman, "stop_gateway", lambda: None)

    class FakeBackend:
        def toolbox_state(self):
            return "ok"

    monkeypatch.setattr(watchdog.runtime, "backend_for", lambda env_map, compose_file: FakeBackend())

    # pid записан, но процесса нет: watchdog обязан перечитать профиль и пересобрать services.
    pids = tmp_path / "rdm-host" / "alpha-pids.txt"
    pids.parent.mkdir(parents=True)
    pids.write_text("99999999||host-mcp.py\n", encoding="utf-8")
    service_counts: list[int] = []

    def fake_restart(profile, *args, **kwargs):
        service_counts.append(len(profile.host_services))
        if len(service_counts) == 1:
            write_profile("off")
        return []

    monkeypatch.setattr(procman, "restart_host_services", fake_restart)

    watchdog.run(
        {"ACTIVE_PROFILE": "alpha", "INGRESS_MODE": "manual"},
        compose_file=str(tmp_path / "compose.yml"),
        iterations=2,
        prober=lambda *args: 200,
    )

    # После перехода в off reconcile удаляет stale hostmcp entries до следующего
    # restart-цикла: второго вызова restart_host_services быть не должно вовсе.
    assert service_counts == [1]
