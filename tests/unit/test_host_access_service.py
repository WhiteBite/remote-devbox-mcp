from __future__ import annotations

import json
from pathlib import Path

import pytest

from stitch_devbox import service


def _fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, host_access: str = "off") -> tuple[Path, Path]:
    projects = tmp_path / "projects"
    projects.mkdir()
    profile_path = projects / "alpha.json"
    data = {
        "project_dir": str(tmp_path),
        "git_name": "agent",
        "git_email": "agent@example.test",
        "preview_origin": "http://toolbox:8788",
        "mode": "standard",
    }
    if host_access != "off":
        data["host_access"] = host_access
    profile_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text(
        "ACTIVE_PROFILE=alpha\nMCP_PUBLIC_TOKEN=public\nHOSTMCP_TOKEN=old-host-token\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "ENV_FILE", env_path)
    # Lifecycle-тесты service не запускают настоящие процессы: fast-pipeline
    # проверяется отдельными regression-тестами cli/procman.
    monkeypatch.setattr(
        rdm.cli,
        "apply_host_access_fast",
        lambda name, *, verify_timeout=15.0: {"ok": True, "ready": True, "verified_stopped": True, "report": []},
    )
    monkeypatch.setattr(rdm.cli, "_hostmcp_preflight", lambda port: [])
    monkeypatch.setattr(rdm.procman, "kill_stray_hostmcp_processes", lambda: [])
    monkeypatch.setattr(service.sys, "platform", "win32")
    return profile_path, env_path


def test_profile_put_rejects_host_access_change(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    profile_path, _ = _fixture(monkeypatch, tmp_path)
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    data["host_access"] = "diag"

    result = service.profile_put("alpha", json.dumps(data))

    assert result["valid"] is False
    assert any("host_access_enable" in error for error in result["errors"])
    assert "host_access" not in json.loads(profile_path.read_text(encoding="utf-8"))


def test_profile_put_rejects_unicode_confusable_host_access_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    profile_path, _ = _fixture(monkeypatch, tmp_path)
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    # Cyrillic «е» отбрасывается ASCII-нормализацией rdm.profiles, поэтому этот ключ
    # фактически является host_access и не должен обходить guard.
    data["hostaccessе"] = "diag"

    result = service.profile_put("alpha", json.dumps(data))

    assert result["valid"] is False
    assert any("host_access_enable" in error for error in result["errors"])
    assert "hostaccessе" not in json.loads(profile_path.read_text(encoding="utf-8"))


def test_host_access_enable_admin_requires_confirm_and_generates_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_path, env_path = _fixture(monkeypatch, tmp_path)
    submitted: list[tuple[str, str]] = []

    def fake_submit(fn_name: str, *args, **kwargs):
        submitted.append((fn_name, args[0]))
        return {"accepted": True, "actionId": "job-1"}

    monkeypatch.setattr(service, "_queue_submit", fake_submit)
    monkeypatch.setattr(service, "_queue", None)

    rejected = service.host_access_enable("admin")
    assert rejected["accepted"] is False
    assert "confirm=true" in rejected["reason"]
    assert "host_access" not in json.loads(profile_path.read_text(encoding="utf-8"))
    env_path.write_text("ACTIVE_PROFILE=alpha\nMCP_PUBLIC_TOKEN=public\n", encoding="utf-8")

    accepted = service.host_access_enable("admin", confirm=True)

    assert accepted["accepted"] is True
    assert accepted["tier"] == "admin"
    assert submitted == []
    assert accepted["ready"] is True
    assert json.loads(profile_path.read_text(encoding="utf-8"))["host_access"] == "admin"
    env_text = env_path.read_text(encoding="utf-8")
    token_line = next(line for line in env_text.splitlines() if line.startswith("HOSTMCP_TOKEN="))
    assert token_line != "HOSTMCP_TOKEN=old-host-token"
    assert len(token_line.split("=", 1)[1]) >= 32


def test_host_access_enable_off_kills_rotates_and_queues_apply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_path, env_path = _fixture(monkeypatch, tmp_path, host_access="diag")
    rdm = service._rdm()
    submitted: list[tuple[str, str]] = []
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setattr(
        service,
        "_queue_submit",
        lambda fn_name, *args, **kwargs: submitted.append((fn_name, args[0])) or {"accepted": True},
    )
    monkeypatch.setattr(rdm.hostos, "find_pid_by_port", lambda port: 1000 + port)
    monkeypatch.setattr(rdm.procman, "hostmcp_pair_process", lambda pid: True)
    monkeypatch.setattr(rdm.hostos, "kill_tree", lambda pid: None)

    result = service.host_access_enable("off")

    assert result["accepted"] is True
    assert result["token_rotated"] is True
    assert len(result["killed"]) == 2
    assert submitted == []
    assert json.loads(profile_path.read_text(encoding="utf-8"))["host_access"] == "off"
    assert "HOSTMCP_TOKEN=old-host-token" not in env_path.read_text(encoding="utf-8")


def test_host_access_enable_rejects_bad_tier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fixture(monkeypatch, tmp_path)

    with pytest.raises(ValueError):
        service.host_access_enable("root", confirm=True)


def test_host_access_disable_writes_off_kills_and_rotates_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_path, env_path = _fixture(monkeypatch, tmp_path, host_access="diag")
    rdm = service._rdm()
    kills: list[int] = []
    monkeypatch.setattr(rdm.hostos, "find_pid_by_port", lambda port: 1000 + port)
    monkeypatch.setattr(rdm.procman, "hostmcp_pair_process", lambda pid: True)
    monkeypatch.setattr(rdm.hostos, "kill_tree", lambda pid: kills.append(pid))

    result = service.host_access_disable()

    assert result["disabled"] is True
    assert result["token_rotated"] is True
    assert len(result["killed"]) == 2
    assert kills == result["killed"]
    assert json.loads(profile_path.read_text(encoding="utf-8"))["host_access"] == "off"
    env_text = env_path.read_text(encoding="utf-8")
    token_line = next(line for line in env_text.splitlines() if line.startswith("HOSTMCP_TOKEN="))
    assert token_line != "HOSTMCP_TOKEN=old-host-token"
    assert len(token_line.split("=", 1)[1]) >= 32


def test_host_access_restart_kills_without_disabling_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    profile_path, env_path = _fixture(monkeypatch, tmp_path, host_access="diag")
    rdm = service._rdm()
    monkeypatch.setattr(rdm.hostos, "find_pid_by_port", lambda port: 1000 + port)
    monkeypatch.setattr(rdm.procman, "hostmcp_pair_process", lambda pid: True)
    monkeypatch.setattr(rdm.hostos, "kill_tree", lambda pid: None)

    result = service.host_access_restart()

    assert result["restarted"] is True
    assert result["ready"] is True
    assert "синхронно" in result["note"]
    assert json.loads(profile_path.read_text(encoding="utf-8"))["host_access"] == "diag"
    assert "HOSTMCP_TOKEN=old-host-token" in env_path.read_text(encoding="utf-8")


def test_host_access_kill_is_disable_alias(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fixture(monkeypatch, tmp_path, host_access="diag")
    monkeypatch.setattr(service, "host_access_disable", lambda: {"disabled": True})

    assert service.host_access_kill() == {"disabled": True}


def test_host_access_status_reports_proxy_and_backend_separately(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _fixture(monkeypatch, tmp_path, host_access="diag")
    rdm = service._rdm()
    monkeypatch.setattr(rdm.hostos, "find_pid_by_port", lambda port: 4321 if port == 8801 else None)
    monkeypatch.setattr(rdm.netprobe, "can_connect", lambda port, timeout=0.5: port == 8802)

    result = service.host_access_status()

    assert result["proxy_alive"] is True
    assert result["backend_alive"] is True
    assert result["alive"] is True
    assert result["pid"] == 4321

    monkeypatch.setattr(rdm.netprobe, "can_connect", lambda port, timeout=0.5: False)
    monkeypatch.setattr(rdm.hostos, "find_pid_by_port", lambda port: None)
    result = service.host_access_status()
    assert result["proxy_alive"] is False
    assert result["backend_alive"] is False
    assert result["alive"] is False


def test_profile_put_rejects_host_shell_enabled_change(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    profile_path, _ = _fixture(monkeypatch, tmp_path, host_access="admin")
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    data["host_shell_enabled"] = True

    result = service.profile_put("alpha", json.dumps(data))

    assert result["valid"] is False
    assert any("host_shell_enabled" in error for error in result["errors"])
    assert "host_shell_enabled" not in json.loads(profile_path.read_text(encoding="utf-8"))



def test_host_access_enable_failure_kills_old_boundary_and_rolls_back(monkeypatch, tmp_path):
    profile_path, _ = _fixture(monkeypatch, tmp_path, host_access="diag")
    rdm = service._rdm()
    monkeypatch.setattr(
        rdm.cli,
        "apply_host_access_fast",
        lambda name, *, verify_timeout=15.0: {"ok": False, "ready": False, "error": "synthetic readiness failure", "report": []},
    )
    retired = []
    killed = []
    strays = []
    monkeypatch.setattr(rdm.procman, "retire_hostmcp_entries", lambda name: retired.append(name) or [10])
    monkeypatch.setattr(rdm.procman, "kill_hostmcp_processes", lambda port: killed.append(port) or [11])
    monkeypatch.setattr(rdm.procman, "kill_stray_hostmcp_processes", lambda: strays.append("scan") or [])

    result = service.host_access_enable("admin", confirm=True)

    assert result["accepted"] is False
    assert result["rollback_tier"] == "diag"
    assert retired == ["alpha"]
    assert killed
    assert strays
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    # rollback тоже failed => hard-kill обязан быть durable: профиль forced off,
    # иначе watchdog легально пересоздал бы hostmcp по прежнему tier.
    assert data["host_access"] == "off"



def test_host_access_enable_preflight_failure_leaves_profile_unmodified(monkeypatch, tmp_path):
    profile_path, _ = _fixture(monkeypatch, tmp_path)
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "_hostmcp_preflight", lambda port: ["port 8801 занят pid=42 exe=evil.exe"])

    result = service.host_access_enable("diag", confirm=True)

    assert result["accepted"] is False
    assert result["profile_changed"] is False
    assert "pid=42" in result["reason"]
    assert "host_access" not in json.loads(profile_path.read_text(encoding="utf-8"))
