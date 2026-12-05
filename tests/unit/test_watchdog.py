from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

from rdm import docker, hostos, procman, watchdog

_REAL_SCAN = watchdog._scan_sibling_watchdog

_SLEEP_60 = "import time; time.sleep(60)"


def _wire(monkeypatch, tmp_path, dead=False, ingress_up=True, ps="rdm-toolbox healthy"):
    projects = tmp_path / "projects"
    projects.mkdir(exist_ok=True)
    (projects / "p1.json").write_text(json.dumps({"project_dir": str(tmp_path), "git_name": "a", "git_email": "a@b"}), encoding="utf-8")
    calls: dict[str, list] = {"compose": [], "restart": [], "ingress_start": []}
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(watchdog.procman, "watchdog_pids_path", lambda: tmp_path / "watchdog.pids")
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(projects))
    monkeypatch.setattr("rdm.cli.ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(watchdog, "_log", lambda path, message: None)
    monkeypatch.setattr(watchdog.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://x")
    monkeypatch.setattr(watchdog.netprobe, "probe_http", lambda url, token, timeout=10.0: 200)
    monkeypatch.setattr(watchdog.netprobe, "can_connect", lambda port: ingress_up)
    monkeypatch.setattr(watchdog.procman, "stop_ingress", lambda: None)
    monkeypatch.setattr(watchdog.procman, "start_ingress", lambda env_map, host_dir: calls["ingress_start"].append(env_map) or 4242)
    monkeypatch.setattr(watchdog.procman, "host_services_dead", lambda active: dead)
    monkeypatch.setattr(docker, "compose", lambda *a, **k: calls["compose"].append(a) or subprocess.CompletedProcess(["docker"], 0, stdout="", stderr=""))
    monkeypatch.setattr(docker, "compose_ps", lambda *a, **k: ps)
    monkeypatch.setattr(watchdog.procman, "restart_host_services", lambda *a, **k: calls["restart"].append(a) or [])
    calls["retire_hostmcp"] = []
    calls["stray_hostmcp"] = []
    monkeypatch.setattr(watchdog.procman, "retire_hostmcp_entries", lambda active: calls["retire_hostmcp"].append(active) or [])
    monkeypatch.setattr(watchdog.procman, "kill_stray_hostmcp_processes", lambda: calls["stray_hostmcp"].append("scan") or [])
    calls["owned"] = {}
    monkeypatch.setattr(
        watchdog.hostos, "owned", lambda pid, *a, **k: calls["owned"].get(pid, False)
    )
    monkeypatch.setattr(watchdog, "_scan_sibling_watchdog", lambda: None)
    return calls


def _env():
    return {"ACTIVE_PROFILE": "p1", "MCP_BEARER_TOKEN": "b" * 64, "MCP_PUBLIC_TOKEN": "p" * 64}


def test_watchdog_recreates_ingress_after_three_failures(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    watchdog.run(_env(), iterations=4, prober=lambda url, token, timeout=10.0: 0)
    recreates = [c for c in calls["compose"] if "--force-recreate" in c]
    assert len(recreates) == 1
    assert "cloudflared-ingress" in recreates[0]


def test_watchdog_relay_mode_probes_published_url_and_recreates_relay(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    probed: list[str] = []
    # _await после recreate перечитывает ingress_url и пишет RELAY_URL —
    # мок держит тот же адрес, чтобы публикуемый URL не уехал в "https://x"
    monkeypatch.setattr(
        watchdog.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://devbox-abc123.loca.lt"
    )
    env = {
        **_env(),
        "INGRESS_MODE": "relay",
        "RELAY_SUBDOMAIN": "devbox-abc123",
        "RELAY_URL": "https://devbox-abc123.loca.lt",
    }
    watchdog.run(
        env,
        iterations=4,
        prober=lambda url, token, timeout=10.0: probed.append(url) or 0,
    )
    assert probed and all("devbox-abc123.loca.lt" in url for url in probed)
    recreates = [c for c in calls["compose"] if "--force-recreate" in c]
    assert len(recreates) == 1
    assert "relay" in recreates[0]
    assert "cloudflared-ingress" not in recreates[0]


def test_watchdog_relay_mode_uses_subdomain_when_nothing_published(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path)
    probed: list[str] = []
    env = {**_env(), "INGRESS_MODE": "relay", "RELAY_SUBDOMAIN": "devbox-xyz"}
    watchdog.run(env, iterations=1, prober=lambda url, token, timeout=10.0: probed.append(url) or 200)
    assert probed == ["https://devbox-xyz.loca.lt/p/8787/healthz"]


def test_watchdog_manual_mode_never_recreates_our_containers(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    logs: list[str] = []
    monkeypatch.setattr(watchdog, "_log", lambda path, message: logs.append(message))
    env = {**_env(), "INGRESS_MODE": "manual", "PUBLIC_URL": "https://devbox.example.test"}
    watchdog.run(env, iterations=4, prober=lambda url, token, timeout=10.0: 503)
    assert [c for c in calls["compose"] if "--force-recreate" in c] == []
    assert any("внешний" in message for message in logs)


def test_watchdog_tunnel_recreate_cooldown(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    env = {
        **_env(),
        "INGRESS_MODE": "relay",
        "RELAY_SUBDOMAIN": "devbox-abc123",
        "RELAY_URL": "https://devbox-abc123.loca.lt",
    }
    monkeypatch.setattr(watchdog.time, "sleep", lambda seconds: None)
    # _await после recreate перезапишет RELAY_URL адресом из ingress_url —
    # канонический URL стабилен, пробы продолжают падать по нему же
    monkeypatch.setattr(
        watchdog.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://devbox-abc123.loca.lt"
    )
    watchdog.run(env, iterations=8, prober=lambda url, token, timeout=10.0: 0)
    recreates = [c for c in calls["compose"] if "--force-recreate" in c]
    assert len(recreates) == 1


def test_watchdog_adopts_relay_url_drift_instead_of_recreate(monkeypatch, tmp_path):
    # RELAY_URL протух (lt переехал на другой субдомен), живой туннель в логах —
    # adopt вместо force-recreate: recreate убивал рабочий вход
    calls = _wire(monkeypatch, tmp_path)
    monkeypatch.setattr("rdm.cli.ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(
        watchdog.netprobe, "ingress_url", lambda env_map, compose_file=None: "https://live-zz9.loca.lt"
    )
    env = {
        **_env(),
        "INGRESS_MODE": "relay",
        "RELAY_URL": "https://dead-aa1.loca.lt",
    }

    def prober(url, token, timeout=10.0):
        return 200 if "live-zz9" in url else 503

    watchdog.run(env, iterations=5, prober=prober)
    assert [c for c in calls["compose"] if "--force-recreate" in c] == []
    assert env["RELAY_URL"] == "https://live-zz9.loca.lt"
    assert "RELAY_URL=https://live-zz9.loca.lt" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_watchdog_recreates_relay_when_no_live_url(monkeypatch, tmp_path):
    # никакого живого URL нет (lt лежит) — recreate как раньше
    calls = _wire(monkeypatch, tmp_path)
    monkeypatch.setattr("rdm.cli.ENV_FILE", tmp_path / ".env")
    env = {
        **_env(),
        "INGRESS_MODE": "relay",
        "RELAY_URL": "https://dead-aa1.loca.lt",
    }
    monkeypatch.setattr(watchdog.netprobe, "ingress_url", lambda env_map, compose_file=None: "")
    watchdog.run(env, iterations=5, prober=lambda url, token, timeout=10.0: 503)
    recreates = [c for c in calls["compose"] if "--force-recreate" in c]
    assert len(recreates) == 1
    assert "relay" in recreates[0]


def test_watchdog_restarts_dead_host_service(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, dead=True)
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
    assert len(calls["restart"]) == 1


def test_watchdog_bounded_iterations(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    watchdog.run(_env(), iterations=2, prober=lambda url, token, timeout=10.0: 200)
    assert [c for c in calls["compose"] if "--force-recreate" in c] == []


def test_watchdog_restarts_dead_ingress_origin(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ingress_up=False)
    (tmp_path / ".env").write_text("INGRESS_TOKEN=fresh-token\n", encoding="utf-8")
    monkeypatch.setattr("rdm.cli.ENV_FILE", tmp_path / ".env")
    logs: list[str] = []
    monkeypatch.setattr(watchdog, "_log", lambda path, message: logs.append(message))
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 0)
    assert len(calls["ingress_start"]) == 1
    assert calls["ingress_start"][0]["INGRESS_TOKEN"] == "fresh-token"
    assert "ingress proxy dead: restart" in logs
    assert [c for c in calls["compose"] if "--force-recreate" in c] == []


def test_watchdog_recreates_unhealthy_toolbox(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="rdm-toolbox Up (unhealthy)")
    watchdog.run(_env(), iterations=3, prober=lambda url, token, timeout=10.0: 200)
    toolbox = [c for c in calls["compose"] if "toolbox" in c]
    assert len(toolbox) == 1
    assert "--force-recreate" in toolbox[0]


def test_watchdog_starts_absent_toolbox(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="cloudflared-ingress Up (healthy)")
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
    toolbox = [c for c in calls["compose"] if "toolbox" in c]
    assert len(toolbox) == 1
    assert "--force-recreate" not in toolbox[0]


def test_watchdog_leaves_starting_toolbox_alone(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="rdm-toolbox Up (health: starting)")
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
    assert [c for c in calls["compose"] if "toolbox" in c] == []


def test_watchdog_keeps_ingress_when_origin_alive(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    watchdog.run(_env(), iterations=2, prober=lambda url, token, timeout=10.0: 200)
    assert calls["ingress_start"] == []


def _wire_manifest(monkeypatch, tmp_path):
    log_root = tmp_path / "rdm-host"
    manifest_path = log_root / "rdm-manifest.json"
    monkeypatch.setenv("RDM_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr("rdm.cli.LOG_ROOT", log_root)
    monkeypatch.setattr("rdm.cli.MANIFEST_PATH", manifest_path)
    log_root.mkdir(parents=True)
    manifest_path.write_text(json.dumps({"ingress_url": "https://stale.example.test"}), encoding="utf-8")
    return manifest_path


def test_watchdog_recreate_refreshes_manifest(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    manifest_path = _wire_manifest(monkeypatch, tmp_path)
    watchdog.run(_env(), iterations=4, prober=lambda url, token, timeout=10.0: 0)
    assert len([c for c in calls["compose"] if "--force-recreate" in c]) == 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["ingress_url"] == "https://x"


def test_watchdog_ingress_restart_refreshes_manifest(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ingress_up=False)
    (tmp_path / ".env").write_text("ACTIVE_PROFILE=p1\n", encoding="utf-8")
    manifest_path = _wire_manifest(monkeypatch, tmp_path)
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
    assert len(calls["ingress_start"]) == 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["ingress_url"] == "https://x"


def test_watchdog_single_instance_guard_exits_when_foreign_alive(monkeypatch, tmp_path, capsys):
    calls = _wire(monkeypatch, tmp_path)
    pid = hostos.spawn([sys.executable, "-c", _SLEEP_60, " watch"])
    try:
        calls["owned"][pid] = True
        path = procman.watchdog_pids_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{pid}|{hostos.create_time(pid)}| watch\n", encoding="utf-8")
        watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
        assert "уже запущен" in capsys.readouterr().out
        assert calls["compose"] == []
        assert procman._read_entries(path) == [(pid, hostos.create_time(pid), " watch")]
    finally:
        hostos.kill_tree(pid)


def test_watchdog_guard_treats_venv_launcher_pid_as_self(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="rdm-toolbox Up (unhealthy)")
    path = procman.watchdog_pids_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parent = os.getppid()
    path.write_text(f"{parent}|{hostos.create_time(parent)}| watch\n", encoding="utf-8")

    watchdog.run(_env(), iterations=3, prober=lambda url, token, timeout=10.0: 200)

    assert calls["compose"] != []


def test_watchdog_guard_passes_on_stale_pidfile(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="rdm-toolbox Up (unhealthy)")
    path = procman.watchdog_pids_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("2147483647|| watch\n", encoding="utf-8")
    watchdog.run(_env(), iterations=3, prober=lambda url, token, timeout=10.0: 200)
    assert calls["compose"] != []
    assert not path.exists()


def test_watchdog_guard_passes_on_own_pid(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="rdm-toolbox Up (unhealthy)")
    path = procman.watchdog_pids_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()}|{hostos.create_time(os.getpid())}| watch\n", encoding="utf-8")
    watchdog.run(_env(), iterations=3, prober=lambda url, token, timeout=10.0: 200)
    assert calls["compose"] != []
    assert not path.exists()


def test_watchdog_guard_blocks_on_live_foreign_pid(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, ps="rdm-toolbox Up (unhealthy)")
    calls["owned"][424242] = True
    path = procman.watchdog_pids_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("424242|| watch\n", encoding="utf-8")
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
    assert calls["compose"] == []


def test_watchdog_reconciles_stray_hostmcp_when_profile_off(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path)
    profile_path = tmp_path / "projects" / "p1.json"
    data = json.loads(profile_path.read_text(encoding="utf-8"))
    data["host_access"] = "off"
    profile_path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(watchdog.procman, "retire_hostmcp_entries", lambda active: calls["retire_hostmcp"].append(active) or [11])
    monkeypatch.setattr(watchdog.procman, "kill_stray_hostmcp_processes", lambda: calls["stray_hostmcp"].append("scan") or [12])

    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)

    assert calls["retire_hostmcp"] == ["p1"]
    assert calls["stray_hostmcp"] == ["scan"]


def test_watchdog_reconcile_rereads_profile_inside_lock_before_killing(monkeypatch, tmp_path):
    """Cheap-check мог увидеть off прямо перед enable; kill только по версии внутри lock."""
    from types import SimpleNamespace

    profile_path = tmp_path / "projects" / "p1.json"
    monkeypatch.setattr(watchdog.profiles, "find", lambda active: profile_path)
    monkeypatch.setattr(watchdog.procman, "action_lock_path", lambda: tmp_path / "action.lock")
    loads = {"count": 0}

    def fake_load(path):
        loads["count"] += 1
        return SimpleNamespace(host_access="off" if loads["count"] == 1 else "diag")

    monkeypatch.setattr(watchdog.profiles, "load", fake_load)
    retired: list[str] = []
    strays: list[str] = []
    monkeypatch.setattr(watchdog.procman, "retire_hostmcp_entries", lambda active: retired.append(active) or [])
    monkeypatch.setattr(watchdog.procman, "kill_stray_hostmcp_processes", lambda: strays.append("scan") or [])

    watchdog._reconcile_host_access_off("p1", tmp_path / "watchdog.log")

    assert loads["count"] == 2
    assert retired == []
    assert strays == []


def test_watchdog_rereads_profile_inside_restart_lock_and_cannot_resurrect_hostmcp(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, dead=True)
    seen_profiles = []

    def fake_restart(profile, *args, **kwargs):
        seen_profiles.append(profile.host_access)
        return []

    monkeypatch.setattr(watchdog.procman, "restart_host_services", fake_restart)
    # Внешний kill-switch перевёл профиль в off уже после stale-check: restart
    # обязан читать именно эту durable-версию внутри action lock.
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)

    assert seen_profiles == ["off"]
    assert calls["retire_hostmcp"] or calls["stray_hostmcp"]
def test_scan_sibling_watchdog_matches_marker(monkeypatch):
    class _Proc:
        def __init__(self, pid, cmdline):
            self.pid = pid
            self.info = {"cmdline": cmdline}

    fake = [
        _Proc(100, ["python.exe", "C:/x/devbox.py", "watch"]),
        _Proc(101, ["python.exe", "-c", "print(1)"]),
        _Proc(102, None),
    ]
    monkeypatch.setattr(hostos.psutil, "process_iter", lambda attrs: iter(fake))
    assert _REAL_SCAN() == 100


def test_scan_sibling_watchdog_ignores_self(monkeypatch):
    class _Proc:
        def __init__(self, pid, cmdline):
            self.pid = pid
            self.info = {"cmdline": cmdline}

    fake = [_Proc(os.getpid(), ["python.exe", "devbox.py", "watch"])]
    monkeypatch.setattr(hostos.psutil, "process_iter", lambda attrs: iter(fake))
    assert _REAL_SCAN() is None


def test_watchdog_guard_exits_on_scan_hit_with_dead_pidfile(monkeypatch, tmp_path, capsys):
    """Гонка двойного спавна: pidfile пуст/мертв (venv-лончер завершился),
    но живой sibling находится сканом cmdline."""
    calls = _wire(monkeypatch, tmp_path)
    monkeypatch.setattr(watchdog, "_scan_sibling_watchdog", lambda: 424242)
    watchdog.run(_env(), iterations=1, prober=lambda url, token, timeout=10.0: 200)
    assert "уже запущен" in capsys.readouterr().out
    assert calls["compose"] == []


def test_scan_sibling_watchdog_ignores_npm_run_watch(monkeypatch):
    """Регрессия ложного срабатывания: `npm run watch` — не watchdog."""

    class _Proc:
        def __init__(self, pid, cmdline):
            self.pid = pid
            self.info = {"cmdline": cmdline}

    fake = [
        _Proc(100, ["node.exe", "C:/x/npm", "run", "watch"]),
        _Proc(101, ["cargo.exe", "watch"]),
    ]
    monkeypatch.setattr(hostos.psutil, "process_iter", lambda attrs: iter(fake))
    assert _REAL_SCAN() is None
