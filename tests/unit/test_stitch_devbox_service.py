from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from stitch_devbox import service

REPO = Path(__file__).resolve().parents[2]
MANIFEST = REPO / "plugin.json"

_REAL_ENV = {
    "USERPROFILE": r"C:\Users\real",
    "HOMEDRIVE": "C:",
    "HOMEPATH": r"\Users\real",
    "TEMP": r"C:\Users\real\AppData\Local\Temp",
    "TMP": r"C:\Users\real\AppData\Local\Temp",
}


def _sandbox_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", r"C:\sandbox\home")
    monkeypatch.setenv("USERPROFILE", r"C:\sandbox\home")
    monkeypatch.setenv("HOMEDRIVE", "C:")
    monkeypatch.setenv("HOMEPATH", r"\sandbox\home")
    monkeypatch.setenv("TEMP", r"C:\sandbox\temp")
    monkeypatch.setenv("TMP", r"C:\sandbox\temp")


def _profile_data(tmp_path: Path) -> dict[str, Any]:
    return {
        "project_dir": str(tmp_path),
        "git_name": "agent",
        "git_email": "agent@example.test",
        "preview_origin": "http://toolbox:8788",
        "mode": "standard",
    }


@pytest.mark.skipif(os.name != "nt", reason="registry-backed env adoption is Windows-only")
def test_adopt_real_home_restores_temp_and_home_vars(monkeypatch):
    monkeypatch.setattr(service, "_real_user_env", lambda: dict(_REAL_ENV), raising=False)
    _sandbox_env(monkeypatch)

    service._adopt_real_home()

    assert os.environ["HOME"] == r"C:\Users\real"
    assert os.environ["USERPROFILE"] == r"C:\Users\real"
    assert os.environ["HOMEDRIVE"] == "C:"
    assert os.environ["HOMEPATH"] == r"\Users\real"
    assert os.environ["TEMP"] == r"C:\Users\real\AppData\Local\Temp"
    assert os.environ["TMP"] == r"C:\Users\real\AppData\Local\Temp"


@pytest.mark.skipif(os.name != "nt", reason="registry-backed env adoption is Windows-only")
def test_adopt_real_home_runs_despite_host_driver(monkeypatch):
    monkeypatch.setattr(service, "_real_user_env", lambda: dict(_REAL_ENV), raising=False)
    monkeypatch.setattr(service, "_host_capabilities", frozenset({"host_driver"}), raising=False)
    _sandbox_env(monkeypatch)

    service._adopt_real_home()

    assert os.environ["HOME"] == r"C:\Users\real"
    assert os.environ["USERPROFILE"] == r"C:\Users\real"
    assert os.environ["TEMP"] == r"C:\Users\real\AppData\Local\Temp"


def test_set_host_capabilities_stores_supported(monkeypatch):
    monkeypatch.setattr(service, "_host_capabilities", frozenset(), raising=False)

    service.set_host_capabilities(["host_driver", "plugin_rpc"])

    assert service._host_capabilities == frozenset({"host_driver", "plugin_rpc"})


def _patch_ingress(monkeypatch: pytest.MonkeyPatch, recorded: list[str], done: threading.Event) -> None:
    rdm = service._rdm()

    def fake_ingress(action: str) -> int:
        recorded.append(action)
        done.set()
        return 0

    monkeypatch.setattr(rdm.cli, "_ingress", fake_ingress)


def test_ingress_control_maps_up_to_start(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    recorded: list[str] = []
    done = threading.Event()
    _patch_ingress(monkeypatch, recorded, done)

    result = service.ingress_control("up")

    assert result["accepted"] is True
    assert done.wait(5)
    assert recorded == ["start"]


def test_ingress_control_maps_down_to_stop(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    recorded: list[str] = []
    done = threading.Event()
    _patch_ingress(monkeypatch, recorded, done)

    result = service.ingress_control("down")

    assert result["accepted"] is True
    assert done.wait(5)
    assert recorded == ["stop"]


def test_ingress_control_rejects_unknown_action():
    with pytest.raises(ValueError):
        service.ingress_control("sideways")


def _patch_cli_fn(monkeypatch: pytest.MonkeyPatch, fn_name: str, recorded: list[str], done: threading.Event) -> None:
    rdm = service._rdm()

    def fake_fn(action: str) -> int:
        recorded.append(action)
        done.set()
        return 0

    monkeypatch.setattr(rdm.cli, fn_name, fake_fn)


def _patch_watchdog_start(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stack_up: bool,
    stays_alive: bool,
) -> list[str]:
    rdm = service._rdm()
    calls: list[str] = []
    state = {"watchdog": False}

    def fake_build_status(port: int) -> dict[str, Any]:
        return {
            "ports": {"ingress": stack_up, "bridge": stack_up, "runner": None},
            "watchdog": state["watchdog"],
        }

    def fake_start_watchdog(env_map: dict[str, str], home_dir: Path) -> int:
        calls.append("start")
        state["watchdog"] = stays_alive
        return 4242

    def fake_stop_watchdog() -> None:
        calls.append("stop")
        state["watchdog"] = False

    monkeypatch.setattr(rdm.ui.api, "build_status", fake_build_status)
    monkeypatch.setattr(rdm.procman, "start_watchdog", fake_start_watchdog)
    monkeypatch.setattr(rdm.procman, "stop_watchdog", fake_stop_watchdog)
    monkeypatch.setattr(service, "_WATCHDOG_START_GRACE_SECONDS", 0.0, raising=False)
    return calls


def test_watchdog_control_start_refuses_when_stack_down(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "ENV_FILE", tmp_path / "missing.env")
    calls = _patch_watchdog_start(monkeypatch, stack_up=False, stays_alive=True)
    _patch_cli_fn(monkeypatch, "_watchdog_control", [], threading.Event())

    result = service.watchdog_control("start")

    assert result["accepted"] is False
    assert result["reason"]
    assert calls == []


def test_watchdog_control_start_accepts_when_watchdog_stays_alive(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "ENV_FILE", tmp_path / "missing.env")
    calls = _patch_watchdog_start(monkeypatch, stack_up=True, stays_alive=True)
    _patch_cli_fn(monkeypatch, "_watchdog_control", [], threading.Event())

    result = service.watchdog_control("start")

    assert result["accepted"] is True
    assert calls == ["start"]


def test_watchdog_control_start_fails_and_cleans_up_when_watchdog_dies(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "ENV_FILE", tmp_path / "missing.env")
    calls = _patch_watchdog_start(monkeypatch, stack_up=True, stays_alive=False)
    _patch_cli_fn(monkeypatch, "_watchdog_control", [], threading.Event())

    result = service.watchdog_control("start")

    assert result["accepted"] is False
    assert result["reason"]
    assert calls == ["start", "stop"]


def test_watchdog_control_passes_stop(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    recorded: list[str] = []
    done = threading.Event()
    _patch_cli_fn(monkeypatch, "_watchdog_control", recorded, done)

    result = service.watchdog_control("stop")

    assert result["accepted"] is True
    assert done.wait(5)
    assert recorded == ["stop"]


def test_watchdog_control_rejects_unknown_action():
    with pytest.raises(ValueError):
        service.watchdog_control("up")


def test_stack_full_down_enqueues_cli_full_down(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    recorded: list[str] = []
    done = threading.Event()
    rdm = service._rdm()

    def fake_full_down() -> int:
        recorded.append("called")
        done.set()
        return 0

    monkeypatch.setattr(rdm.cli, "_full_down", fake_full_down)

    result = service.stack_full_down()

    assert result["accepted"] is True
    assert done.wait(5)
    assert recorded == ["called"]


def test_overview_rows_carry_id_tone_and_i18n_titles(monkeypatch):
    rdm = service._rdm()
    payload = {
        "env": {"ACTIVE_PROFILE": "alpha"},
        "ports": {"ingress": True, "bridge": False, "runner": None},
        "watchdog": False,
        "host_services": {"alive": 2, "recorded": 3},
        "manifest": {"project_dir": "D:/work/alpha"},
        "compose_ps": "healthy",
    }
    monkeypatch.setattr(rdm.ui.api, "build_status", lambda port: payload)

    result = service.overview()
    rows = result["cards"]

    assert set(result) == {"cards", "gateway"}
    assert [row["id"] for row in rows] == [
        "profile", "ingress", "bridge", "runner", "watchdog", "host_services",
    ]
    assert [row["title"] for row in rows] == [
        "stitch-devbox.card.profile",
        "stitch-devbox.card.ingress",
        "stitch-devbox.card.bridge",
        "stitch-devbox.card.runner",
        "stitch-devbox.card.watchdog",
        "stitch-devbox.card.hostServices",
    ]
    assert rows[0]["value"] == "alpha"
    assert rows[1]["value"] == "up"
    assert rows[2]["value"] == "down"
    assert rows[5]["value"] == "2/3"
    assert [row["tone"] for row in rows] == ["warn", "ok", "down", "ok", "warn", "ok"]
    assert rows[0]["hint"] == "stitch-devbox.hint.profile"
    assert rows[2]["hint"] == "stitch-devbox.hint.bridge"
    assert rows[3]["value"] == "off"


def test_overview_runner_off_is_ok_when_profile_has_no_runner(monkeypatch, tmp_path):
    _overview_fixture(
        monkeypatch,
        tmp_path,
        ports={"ingress": True, "bridge": True},
        profile_body={"project_dir": str(tmp_path), "git_name": "a", "git_email": "a@b.c"},
    )

    rows = {row["id"]: row for row in service.overview()["cards"]}

    assert rows["runner"]["value"] == "off"
    assert rows["runner"]["tone"] == "ok"
    assert "hint" not in rows["runner"]


def test_overview_runner_down_when_configured_and_closed(monkeypatch, tmp_path):
    _overview_fixture(
        monkeypatch,
        tmp_path,
        ports={"ingress": True, "bridge": True, "runner": False},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "runner_commands": [{"name": "build", "cmd": ["echo", "hi"]}],
        },
    )

    rows = {row["id"]: row for row in service.overview()["cards"]}

    assert rows["runner"]["value"] == "down"
    assert rows["runner"]["tone"] == "down"
    assert rows["runner"]["hint"] == "stitch-devbox.hint.runner"


def _overview_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    ports: dict[str, Any],
    profile_body: dict[str, Any] | None,
) -> None:
    rdm = service._rdm()
    projects = tmp_path / "projects"
    projects.mkdir(exist_ok=True)
    if profile_body is not None:
        (projects / "alpha.json").write_text(json.dumps(profile_body), encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(rdm.ui.api, "build_status", lambda port: {
        "env": {"ACTIVE_PROFILE": "alpha" if profile_body is not None else ""},
        "ports": dict(ports),
        "watchdog": False,
        "host_services": {"alive": 0, "recorded": 0},
    })


def test_overview_gateway_block_shape(monkeypatch, tmp_path):
    _overview_fixture(
        monkeypatch,
        tmp_path,
        ports={"gateway": True},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "exposed_mcps": [
                {"name": "codegraph", "mode": "readonly", "tool_allow": ["explore", "symbols"]},
                {"name": "demo", "mode": "full", "tool_allow": ["click"]},
            ],
        },
    )

    gateway = service.overview()["gateway"]

    assert set(gateway) == {"enabled", "up", "port", "calls", "errors", "exposed_mcps"}
    assert gateway["enabled"] is True
    assert gateway["up"] is True
    assert gateway["port"] == 8794
    assert gateway["exposed_mcps"] == [
        {"name": "codegraph", "mode": "readonly", "tools": ["explore", "symbols"]},
        {"name": "demo", "mode": "full", "tools": ["click"]},
    ]


def test_overview_gateway_block_reports_custom_port(monkeypatch, tmp_path):
    _overview_fixture(
        monkeypatch,
        tmp_path,
        ports={"gateway": False},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "gateway_port": 9100,
            "exposed_mcps": [{"name": "codegraph", "mode": "readonly", "tool_allow": ["explore"]}],
        },
    )

    gateway = service.overview()["gateway"]

    assert gateway["port"] == 9100
    assert gateway["enabled"] is True
    assert gateway["up"] is False


def test_overview_gateway_block_disabled_without_exposed(monkeypatch, tmp_path):
    _overview_fixture(
        monkeypatch,
        tmp_path,
        ports={},
        profile_body={"project_dir": str(tmp_path), "git_name": "a", "git_email": "a@b.c"},
    )

    assert service.overview()["gateway"] == {
        "enabled": False,
        "up": False,
        "port": None,
        "calls": 0,
        "errors": 0,
        "exposed_mcps": [],
    }


def test_overview_gateway_block_absent_profile(monkeypatch, tmp_path):
    _overview_fixture(monkeypatch, tmp_path, ports={"gateway": True}, profile_body=None)

    assert service.overview()["gateway"] == {
        "enabled": False,
        "up": False,
        "port": None,
        "calls": 0,
        "errors": 0,
        "exposed_mcps": [],
    }


def _prompt_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    ports: dict[str, Any],
    profile_body: dict[str, Any],
) -> None:
    rdm = service._rdm()
    projects = tmp_path / "projects"
    projects.mkdir(exist_ok=True)
    (projects / "alpha.json").write_text(json.dumps(profile_body), encoding="utf-8")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "ACTIVE_PROFILE=alpha",
                "MCP_BEARER_TOKEN=" + "b" * 64,
                "MCP_PUBLIC_TOKEN=" + "c" * 64,
                "INGRESS_TOKEN=" + "d" * 64,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rdm.cli, "ENV_FILE", env_path)
    monkeypatch.setattr(rdm.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://x.example")
    monkeypatch.setattr(rdm.ui.api, "build_status", lambda port: {"ports": dict(ports)})


def test_agent_prompt_ready_gateway_true_when_up(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"gateway": True, "bridge": True, "ingress": True},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "exposed_mcps": [{"name": "codegraph", "mode": "readonly", "tool_allow": ["explore"]}],
        },
    )

    ready = service.agent_prompt()["ready"]

    assert ready["gateway"] is True


def test_agent_prompt_ready_gateway_false_when_port_down(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"gateway": False, "bridge": True, "ingress": True},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "exposed_mcps": [{"name": "codegraph", "mode": "readonly", "tool_allow": ["explore"]}],
        },
    )

    ready = service.agent_prompt()["ready"]

    assert ready["gateway"] is False


def test_agent_prompt_ready_gateway_false_when_disabled(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"gateway": True, "bridge": True, "ingress": True},
        profile_body={"project_dir": str(tmp_path), "git_name": "a", "git_email": "a@b.c"},
    )

    ready = service.agent_prompt()["ready"]

    assert ready["gateway"] is False


def test_agent_prompt_runner_off_without_runner_commands(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"bridge": True, "ingress": True},
        profile_body={"project_dir": str(tmp_path), "git_name": "a", "git_email": "a@b.c"},
    )

    assert service.agent_prompt()["ready"]["runner"] == "off"


def test_agent_prompt_runner_up_when_configured_and_probed(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"bridge": True, "ingress": True, "runner": True},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "runner_commands": [{"name": "build", "cmd": ["echo", "hi"]}],
        },
    )

    assert service.agent_prompt()["ready"]["runner"] == "up"


def test_agent_prompt_runner_down_when_configured_and_closed(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"bridge": True, "ingress": True, "runner": False},
        profile_body={
            "project_dir": str(tmp_path),
            "git_name": "a",
            "git_email": "a@b.c",
            "runner_commands": [{"name": "build", "cmd": ["echo", "hi"]}],
        },
    )

    assert service.agent_prompt()["ready"]["runner"] == "down"


def test_agent_prompt_ready_profile_false_when_profile_file_missing(monkeypatch, tmp_path):
    _prompt_env(
        monkeypatch,
        tmp_path,
        ports={"bridge": True, "ingress": True},
        profile_body={"project_dir": str(tmp_path), "git_name": "a", "git_email": "a@b.c"},
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(empty))

    assert service.agent_prompt()["ready"]["profile"] is False


def test_profile_detect_missing_path(tmp_path):
    result = service.profile_detect(str(tmp_path / "nope"))

    assert result["exists"] is False
    assert result["suggested"] is None
    assert {"code": "missing"} in result["warnings"]


def test_profile_detect_vite_suggests_port_and_stack(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"vite": "^5"}}), encoding="utf-8"
    )

    result = service.profile_detect(str(tmp_path))

    assert result["exists"] is True
    assert [stack["id"] for stack in result["stacks"]] == ["vite"]
    assert result["suggested"]["project_dir"] == str(tmp_path).replace("\\", "/")
    assert result["suggested"]["ui_port"] == 5173
    assert result["suggested"]["allowed_ports"] == [5173]
    assert result["requires_choice"] is False


def test_profile_detect_monorepo_requires_choice(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    server = tmp_path / "server"
    server.mkdir()
    (server / "build.gradle").write_text("", encoding="utf-8")

    result = service.profile_detect(str(tmp_path))

    assert result["requires_choice"] is True
    monorepo = next(warning for warning in result["warnings"] if warning["code"] == "monorepo")
    assert "server/java" in monorepo["stacks"]


def test_profile_detect_rejects_relative_path():
    result = service.profile_detect("relative/project")

    assert result["exists"] is False
    assert result["suggested"] is None
    assert {"code": "not_absolute"} in result["warnings"]


def test_profile_detect_scans_workspace_children(tmp_path):
    web = tmp_path / "packages" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(
        json.dumps({"dependencies": {"vite": "^5"}}), encoding="utf-8"
    )

    result = service.profile_detect(str(tmp_path))

    assert any(
        stack["id"] == "vite" and stack.get("subdir") == "packages/web"
        for stack in result["stacks"]
    )
    assert result["suggested"]["ui_port"] == 5173


def test_logs_text_empty_uses_i18n_key(monkeypatch):
    rdm = service._rdm()
    monkeypatch.setattr(rdm.ui.api, "collect_logs", lambda source, needle: [])

    assert service.logs_text() == {"text": "stitch-devbox.logsEmpty"}


def test_profiles_list_rows_always_full_keys(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "ENV_FILE", tmp_path / "missing.env")
    (tmp_path / "good.json").write_text(json.dumps(_profile_data(tmp_path)), encoding="utf-8")
    (tmp_path / "broken.json").write_text("{oops", encoding="utf-8")

    rows = service.profiles_list()

    by_name = {row["name"]: row for row in rows}
    assert {"good", "broken"} <= set(by_name)
    for row in rows:
        assert set(row) == {"name", "mode", "project_dir", "active", "git_placeholder"}
        assert isinstance(row["active"], bool)
        assert isinstance(row["git_placeholder"], bool)
    assert by_name["good"]["mode"] == "standard"
    assert by_name["good"]["project_dir"] == str(tmp_path)
    assert by_name["good"]["active"] is False
    assert by_name["good"]["git_placeholder"] is False
    assert by_name["broken"]["mode"] == "?"
    assert by_name["broken"]["project_dir"] == ""
    assert by_name["broken"]["git_placeholder"] is False


def test_profiles_flags_fabricated_git_identity(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.cli, "ENV_FILE", tmp_path / "missing.env")
    data = _profile_data(tmp_path) | {"git_email": "alpha@devbox.local"}
    (tmp_path / "alpha.json").write_text(json.dumps(data), encoding="utf-8")

    row = next(item for item in service.profiles_list() if item["name"] == "alpha")
    info = service.profile_get("alpha")

    assert row["git_placeholder"] is True
    assert info["git_placeholder"] is True


def test_mcp_candidates_lists_config_servers(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    project = tmp_path / "proj"
    project.mkdir()
    (project / "opencode.json").write_text(
        json.dumps(
            {
                "mcp": {
                    "codegraph": {
                        "type": "local",
                        "command": ["python", "-m", "codegraph"],
                    },
                    "remote-demo": {
                        "type": "remote",
                        "url": "https://example.test/mcp",
                    },
                    "ssh": {
                        "type": "local",
                        "command": ["ssh-mcp"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "alpha.json").write_text(json.dumps(_profile_data(project)), encoding="utf-8")

    result = service.mcp_candidates("alpha")

    assert result.get("error") is None
    by_name = {row["name"]: row for row in result["candidates"]}
    assert by_name["codegraph"]["valid"] is True
    assert by_name["codegraph"]["command"] == ["python", "-m", "codegraph"]
    assert by_name["remote-demo"]["valid"] is False
    assert "remote" in by_name["remote-demo"]["error"]
    assert by_name["ssh"]["denied"] is True
    assert by_name["codegraph"]["denied"] is False


def test_jobs_payload_surfaces_stall_alarm(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    now = time.time()
    events = [
        {"ts": now - 400, "kind": "mcp_request", "rpc_method": "tools/call", "job_id": "j1", "tool": "bash", "session": "s1"},
        {"ts": now - 399, "kind": "mcp_response", "job_id": "j1", "tool": "bash", "status": "running"},
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")

    payload = service.jobs()

    assert "stalled" in payload
    assert any(alarm.get("job_id") == "j1" for alarm in payload["stalled"])


def test_logs_groups_lines_per_source(monkeypatch):
    rdm = service._rdm()
    entries = [
        {"source": "ingress", "file": "ingress.out", "lines": ["a", "b"]},
        {"source": "ingress", "file": "ingress.err", "lines": ["c"]},
        {"source": "host", "file": "svc.out", "lines": ["d"]},
    ]
    calls: list[tuple[str, str]] = []

    def fake_collect(source: str, needle: str) -> list[dict[str, Any]]:
        calls.append((source, needle))
        return entries

    monkeypatch.setattr(rdm.ui.api, "collect_logs", fake_collect)

    result = service.logs("ingress", "ERR", 2)

    assert calls == [("ingress", "err")]
    assert result == {
        "sources": [
            {"name": "ingress", "files": ["ingress.out", "ingress.err"], "lines": ["b", "c"]},
            {"name": "host", "files": ["svc.out"], "lines": ["d"]},
        ]
    }


def test_profile_put_writes_valid_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    path = tmp_path / "alpha.json"
    path.write_text(json.dumps(_profile_data(tmp_path)), encoding="utf-8")
    updated = dict(_profile_data(tmp_path), git_name="agent2")

    result = service.profile_put("alpha", json.dumps(updated))

    assert result == {"valid": True, "errors": []}
    assert json.loads(path.read_text(encoding="utf-8"))["git_name"] == "agent2"


def test_profile_put_returns_validation_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    (tmp_path / "alpha.json").write_text(json.dumps(_profile_data(tmp_path)), encoding="utf-8")
    broken = dict(_profile_data(tmp_path), project_dir="")

    result = service.profile_put("alpha", json.dumps(broken))

    assert result["valid"] is False
    assert any(problem.startswith("R1") for problem in result["errors"])


def test_profile_put_rejects_invalid_name(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))

    with pytest.raises(ValueError):
        service.profile_put("bad name!", json.dumps(_profile_data(tmp_path)))


def test_cockpit_open_returns_bootstrap_url(monkeypatch):
    rdm = service._rdm()
    from rdm.ui import auth

    spawned: list[tuple[dict[str, str], str]] = []

    def fake_start_ui(env_map: dict[str, str], home_dir: Path) -> int:
        spawned.append((env_map, str(home_dir)))
        return 123

    monkeypatch.setattr(rdm.procman, "start_ui", fake_start_ui)
    monkeypatch.setattr(rdm.netprobe, "can_connect", lambda port: True)
    monkeypatch.setattr(auth, "write_bootstrap", lambda: "tok123")

    result = service.cockpit_open()

    assert result == {"url": f"http://127.0.0.1:{rdm.ports.COCKPIT_PORT}/?t=tok123"}
    assert len(spawned) == 1


def test_reconcile_open_actions_marks_orphans_interrupted(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    now = time.time()
    lines = [
        {"ts": now, "kind": "action", "job_id": "a1", "tool": "start", "status": "started"},
        {"ts": now, "kind": "action", "job_id": "a2", "tool": "down", "status": "started"},
        {"ts": now, "kind": "action", "job_id": "a2", "tool": "down", "status": "finished", "exit": 0},
    ]
    events_path = tmp_path / "events.jsonl"
    events_path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    from rdm.ui import control

    assert control.reconcile_open_actions() == 1

    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    interrupted = [event for event in events if event.get("status") == "interrupted"]
    assert len(interrupted) == 1
    assert interrupted[0]["job_id"] == "a1"
    assert control.reconcile_open_actions() == 0


def test_reconcile_actions_counts_interrupted(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    now = time.time()
    line = {"ts": now, "kind": "action", "job_id": "a1", "tool": "start", "status": "started"}
    (tmp_path / "events.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")

    assert service.reconcile_actions() == {"interrupted": 1}


def test_handle_init_wires_capabilities(monkeypatch):
    from stitch_devbox import __main__ as plugin_main

    monkeypatch.setattr(service, "_host_capabilities", frozenset(), raising=False)
    monkeypatch.setattr(service, "reconcile_actions", lambda: {"interrupted": 0})

    result = plugin_main._handle_init({"plugin_id": "stitch-devbox", "supported": ["host_driver"]})

    assert result["plugin_id"] == "stitch-devbox"
    assert service._host_capabilities == frozenset({"host_driver"})


def test_build_server_registers_contract_commands():
    from stitch_devbox import __main__ as plugin_main

    handlers = plugin_main._build_server()._handlers

    for name in (
        "cockpit_open",
        "profile_put",
        "logs",
        "ingress_control",
        "watchdog_control",
        "stack_full_down",
        "stack_start",
        "stack_down",
        "profiles_list",
        "action_status",
    ):
        assert name in handlers


def _manifest() -> dict[str, Any]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_declares_host_driver_and_contract_commands():
    manifest = _manifest()

    assert manifest["capabilities"] == ["host_driver"]
    commands = {command["name"]: command["readonly"] for command in manifest["contributions"]["commands"]}
    assert commands["cockpit_open"] is False
    assert commands["profile_put"] is False
    assert commands["watchdog_control"] is False
    assert commands["stack_full_down"] is False
    assert commands["logs"] is True


def test_manifest_i18n_resolves_service_keys_in_both_locales():
    strings = _manifest()["contributions"]["i18n"]
    card_keys = ("profile", "ingress", "bridge", "runner", "watchdog", "hostServices", "project", "compose", "gateway")
    hint_keys = ("profile", "ingress", "bridge", "runner", "watchdog", "hostServices", "gateway")

    for locale in ("ru", "en"):
        plugin_strings = strings[locale]["stitch-devbox"]
        for key in card_keys:
            assert plugin_strings["card"][key]
        for key in hint_keys:
            assert plugin_strings["hint"][key]
        assert plugin_strings["logsEmpty"]
        assert plugin_strings["permissions"]


def test_profiles_rows_carry_frozen_contract_keys():
    for row in service.profiles_list():
        assert {"name", "mode", "project_dir", "active"} <= set(row)
        assert isinstance(row["active"], bool)


def test_profile_put_creates_missing_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    project = tmp_path / "proj"
    project.mkdir()
    body = {
        "project_dir": str(project),
        "mode": "readonly",
        "toolchain": "",
        "git_name": "tester",
        "git_email": "tester@example.com",
    }

    result = service.profile_put("brand-new", json.dumps(body))

    assert result == {"valid": True, "errors": []}
    assert (tmp_path / "brand-new.json").exists()


def test_profile_delete_removes_and_rejects_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    project = tmp_path / "proj"
    project.mkdir()
    body = {
        "project_dir": str(project),
        "mode": "readonly",
        "toolchain": "",
        "git_name": "tester",
        "git_email": "tester@example.com",
    }
    service.profile_put("doomed", json.dumps(body))

    assert service.profile_delete("doomed") == {"deleted": True}
    assert not (tmp_path / "doomed.json").exists()
    with pytest.raises(ValueError):
        service.profile_delete("doomed")


def test_profile_put_git_identity_from_host_config(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    seen: list[str] = []

    def fake_config(key: str, project_dir: str = "", scope: str = "") -> str:
        seen.append(project_dir)
        return {"user.name": "Host User", "user.email": "h@x.dev"}.get(key, "")

    monkeypatch.setattr(service, "_git_config_value", fake_config)
    project = tmp_path / "proj"
    project.mkdir()

    result = service.profile_put(
        "hostgit", json.dumps({"project_dir": str(project), "mode": "readonly"})
    )

    assert result == {"valid": True, "errors": []}
    written = json.loads((tmp_path / "hostgit.json").read_text(encoding="utf-8"))
    assert written["git_name"] == "Host User"
    assert written["git_email"] == "h@x.dev"
    assert seen and all(path == str(project) for path in seen)


def test_profile_put_requires_real_git_identity_without_config(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    monkeypatch.setattr(service, "_git_config_value", lambda key, project_dir="", scope="": "")
    project = tmp_path / "proj"
    project.mkdir()

    result = service.profile_put(
        "nogit", json.dumps({"project_dir": str(project), "mode": "readonly"})
    )

    assert result["valid"] is False
    assert any(problem.startswith("R5") for problem in result["errors"])
    assert not (tmp_path / "nogit.json").exists()


def _gateway_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]) -> Path:
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    (project / "opencode.json").write_text(
        json.dumps({"mcp": {"codegraph": {"type": "local", "command": command}}}),
        encoding="utf-8",
    )
    return project


def _exposed_body(project: Path) -> dict[str, Any]:
    return {
        "project_dir": str(project),
        "git_name": "agent",
        "git_email": "agent@example.test",
        "mode": "standard",
        "exposed_mcps": [{"name": "codegraph", "mode": "readonly", "tool_allow": ["explore"]}],
    }


def test_profile_put_rebuilds_gateway_snapshot_on_exposed_change(monkeypatch, tmp_path):
    project = _gateway_env(monkeypatch, tmp_path, ["npx", "-y", "demo@1.0.0"])
    (tmp_path / "alpha.json").write_text(
        json.dumps({**_exposed_body(project), "exposed_mcps": []}), encoding="utf-8"
    )

    result = service.profile_put("alpha", json.dumps(_exposed_body(project)))

    assert result == {"valid": True, "errors": []}
    snapshot = json.loads((tmp_path / "alpha.mcpsnap.json").read_text(encoding="utf-8"))
    assert snapshot["servers"]["codegraph"]["args"] == ["-y", "demo@1.0.0"]
    written = json.loads((tmp_path / "alpha.json").read_text(encoding="utf-8"))
    assert written["exposed_mcps"] == _exposed_body(project)["exposed_mcps"]


def test_profile_put_snapshot_error_rejects_write(monkeypatch, tmp_path):
    project = _gateway_env(monkeypatch, tmp_path, ["npx", "-y", "demo"])
    old = {**_exposed_body(project), "exposed_mcps": []}
    (tmp_path / "alpha.json").write_text(json.dumps(old), encoding="utf-8")

    result = service.profile_put("alpha", json.dumps(_exposed_body(project)))

    assert result["valid"] is False
    assert any("unpinned" in problem for problem in result["errors"])
    assert json.loads((tmp_path / "alpha.json").read_text(encoding="utf-8")) == old
    assert not (tmp_path / "alpha.mcpsnap.json").exists()


def test_profile_put_skips_snapshot_when_exposed_unchanged(monkeypatch, tmp_path):
    project = _gateway_env(monkeypatch, tmp_path, ["npx", "-y", "demo@1.0.0"])
    body = _exposed_body(project)
    (tmp_path / "alpha.json").write_text(json.dumps(body), encoding="utf-8")
    from rdm.gateway import snapshot

    saved: list[str] = []
    monkeypatch.setattr(snapshot, "save_snapshot", lambda *args, **kwargs: saved.append("saved"))

    result = service.profile_put("alpha", json.dumps({**body, "git_name": "agent2"}))

    assert result == {"valid": True, "errors": []}
    assert saved == []
    assert json.loads((tmp_path / "alpha.json").read_text(encoding="utf-8"))["git_name"] == "agent2"


def test_profile_put_refreshes_manifest_for_active_profile(monkeypatch, tmp_path):
    project = _gateway_env(monkeypatch, tmp_path, ["npx", "-y", "demo@1.0.0"])
    rdm = service._rdm()
    env_path = tmp_path / ".env"
    env_path.write_text("ACTIVE_PROFILE=alpha\n", encoding="utf-8")
    monkeypatch.setattr(rdm.cli, "ENV_FILE", env_path)
    refreshed: list[str] = []
    monkeypatch.setattr(rdm.cli, "_refresh_manifest_from_env", lambda: refreshed.append("called"))
    (tmp_path / "alpha.json").write_text(
        json.dumps({**_exposed_body(project), "exposed_mcps": []}), encoding="utf-8"
    )

    result = service.profile_put("alpha", json.dumps(_exposed_body(project)))

    assert result == {"valid": True, "errors": []}
    assert refreshed == ["called"]


def test_profile_put_skips_manifest_refresh_for_inactive_profile(monkeypatch, tmp_path):
    project = _gateway_env(monkeypatch, tmp_path, ["npx", "-y", "demo@1.0.0"])
    rdm = service._rdm()
    env_path = tmp_path / ".env"
    env_path.write_text("ACTIVE_PROFILE=beta\n", encoding="utf-8")
    monkeypatch.setattr(rdm.cli, "ENV_FILE", env_path)
    refreshed: list[str] = []
    monkeypatch.setattr(rdm.cli, "_refresh_manifest_from_env", lambda: refreshed.append("called"))
    (tmp_path / "alpha.json").write_text(
        json.dumps({**_exposed_body(project), "exposed_mcps": []}), encoding="utf-8"
    )

    result = service.profile_put("alpha", json.dumps(_exposed_body(project)))

    assert result == {"valid": True, "errors": []}
    assert refreshed == []


def test_folder_check_reports_dir_and_git(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    assert service.folder_check(str(plain)) == {"exists": True, "is_git": False}
    assert service.folder_check(str(repo)) == {"exists": True, "is_git": True}
    assert service.folder_check(str(tmp_path / "ghost")) == {"exists": False, "is_git": False}


def test_profile_defaults_exposes_host_git_identity(monkeypatch, tmp_path):
    monkeypatch.setattr(
        service,
        "_git_config_value",
        lambda key, project_dir="", scope="": {
            "user.name": "Host User",
            "user.email": "h@x.dev",
        }[key],
    )
    project = tmp_path / "proj"
    project.mkdir()

    assert service.profile_defaults(str(project)) == {
        "git_name": "Host User",
        "git_email": "h@x.dev",
        "git_source": "local",
    }


def test_poll_batch_matches_individual_commands(monkeypatch, tmp_path):
    from stitch_devbox import jobcontrol

    rdm = service._rdm()
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    now = time.time()
    events = [
        {"ts": now - 60, "kind": "mcp_request", "rpc_method": "tools/call", "tool": "bash", "session": "s1"},
        {"ts": now - 59, "kind": "mcp_response", "job_id": "j1", "tool": "bash", "status": "running"},
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    status_payload = {
        "env": {"ACTIVE_PROFILE": "alpha"},
        "ports": {"ingress": True, "bridge": True, "runner": None},
        "watchdog": True,
        "host_services": {"alive": 1, "recorded": 1},
    }
    monkeypatch.setattr(rdm.ui.api, "build_status", lambda port: dict(status_payload))
    monkeypatch.setattr(jobcontrol, "_bridge_reachable", lambda: False)
    monkeypatch.setattr(jobcontrol, "_bridge_down_until", 0.0)

    batch = service.poll()

    assert set(batch) == {"overview", "action_status", "jobs", "permissions", "events", "env_version"}
    assert batch["env_version"] >= 0

    def _vitals(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{key: value for key, value in row.items() if key != "updatedAt"} for row in rows]

    assert _vitals(batch["overview"]["cards"]) == _vitals(service.overview()["cards"])
    assert batch["overview"]["gateway"] == service.overview()["gateway"]
    assert batch["action_status"] == service.action_status()
    assert batch["jobs"] == jobcontrol.jobs_live()
    assert batch["permissions"] == jobcontrol.permissions_pending()
    assert batch["events"] == service.events_tail(100)


def test_poll_handler_registered_and_manifest_readonly():
    from stitch_devbox import __main__ as plugin_main

    handlers = plugin_main._build_server()._handlers
    assert "poll" in handlers

    commands = {command["name"]: command["readonly"] for command in _manifest()["contributions"]["commands"]}
    assert commands["poll"] is True


def test_action_completion_invalidates_status_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    rdm = service._rdm()
    invalidated = threading.Event()

    def fake_ingress(action: str) -> int:
        return 0

    monkeypatch.setattr(rdm.cli, "_ingress", fake_ingress)
    monkeypatch.setattr(rdm.ui.api, "invalidate_status_cache", invalidated.set)

    assert service.ingress_control("up")["accepted"] is True
    assert invalidated.wait(5)


def test_failed_action_completion_invalidates_status_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    rdm = service._rdm()
    invalidated = threading.Event()

    def failing_ingress(action: str) -> int:
        raise RuntimeError("compose exploded mid-action")

    monkeypatch.setattr(rdm.cli, "_ingress", failing_ingress)
    monkeypatch.setattr(rdm.ui.api, "invalidate_status_cache", invalidated.set)

    assert service.ingress_control("up")["accepted"] is True
    assert invalidated.wait(5)


def test_gateway_block_counts_calls_and_errors(monkeypatch, tmp_path):
    events = tmp_path / "events.jsonl"
    rows = [
        {"kind": "gateway", "status": "ok"},
        {"kind": "gateway", "status": "denied"},
        {"kind": "gateway", "status": "error"},
        {"kind": "tool_call", "status": "ok"},
    ]
    events.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    monkeypatch.setenv("RDM_EVENTS_PATH", str(events))

    block = service._gateway_block({"env": {}, "ports": {}})

    assert block["calls"] == 3
    assert block["errors"] == 1


def test_action_status_reports_events_degraded(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    service._rdm()
    from rdm.events import sink as event_sink

    monkeypatch.setattr(event_sink, "_degraded", True)

    status = service.action_status()

    assert status["eventsDegraded"] is True


def test_action_status_omits_events_degraded_when_healthy(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    service._rdm()
    from rdm.events import sink as event_sink

    monkeypatch.setattr(event_sink, "_degraded", False)

    status = service.action_status()

    assert "eventsDegraded" not in status


def test_reconcile_actions_surfaces_error_and_logs(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(service, "_reconcile_error", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    service._rdm()
    from rdm.ui import control

    def exploding_reconcile() -> int:
        raise RuntimeError("events file corrupted")

    monkeypatch.setattr(control, "reconcile_open_actions", exploding_reconcile)

    with caplog.at_level("WARNING", logger="stitch_devbox.service"):
        result = service.reconcile_actions()

    assert result["interrupted"] == 0
    assert "RuntimeError" in result["reconcileError"]
    assert "events file corrupted" in result["reconcileError"]
    assert any("reconciliation failed" in record.getMessage() for record in caplog.records)

    # and the failure surfaces on the status channel too
    status = service.action_status()
    assert status["reconcileError"] == result["reconcileError"]


def test_reconcile_actions_clears_error_after_success(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_reconcile_error", None)
    monkeypatch.setenv("RDM_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    service._rdm()
    from rdm.ui import control

    monkeypatch.setattr(control, "reconcile_open_actions", lambda: 0)

    result = service.reconcile_actions()

    assert result == {"interrupted": 0}
    assert "reconcileError" not in service.action_status()


def test_runner_preserves_captured_output_when_callable_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "_queue", None)
    events_path = tmp_path / "events.jsonl"
    monkeypatch.setenv("RDM_EVENTS_PATH", str(events_path))
    rdm = service._rdm()
    monkeypatch.setattr(rdm.ui.api, "invalidate_status_cache", lambda: None)

    def exploding_start(name, preview) -> int:
        print("partial compose output before death")
        raise RuntimeError("compose exploded mid-start")

    monkeypatch.setattr(rdm.cli, "_start", exploding_start)

    accepted = service.stack_start("prof")
    assert accepted["accepted"] is True

    deadline = time.time() + 5
    finished = None
    while time.time() < deadline:
        if events_path.exists():
            rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
            done = [row for row in rows if row.get("status") == "finished"]
            if done:
                finished = done[-1]
                break
        time.sleep(0.02)

    assert finished is not None, "finished event never written"
    assert finished["exit"] == 1
    payload = finished["payload"]
    assert "partial compose output before death" in payload["output"]
    assert "RuntimeError" in payload["error"]
    assert "compose exploded mid-start" in payload["error"]

    # the action row visible to the cockpit carries the same detail
    recent = service.action_status()["recent"]
    row = [r for r in recent if r["id"] == accepted["actionId"]][-1]
    assert row["status"] == "finished"
    assert "compose exploded mid-start" in row["payload"]["error"]
