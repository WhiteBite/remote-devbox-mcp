from __future__ import annotations

import subprocess

from rdm import docker, runtime


def test_resolve_explicit_and_empty() -> None:
    assert runtime.resolve({"RUNTIME": "docker"}) == "docker"
    assert runtime.resolve({"RUNTIME": "wsl"}) == "wsl"
    assert runtime.resolve({"RUNTIME": "host"}) == "host"
    assert runtime.resolve({}) == "docker"
    assert runtime.resolve({"RUNTIME": ""}) == "docker"
    assert runtime.resolve({"RUNTIME": "  WSL  "}) == "wsl"


def test_resolve_auto_ladder(monkeypatch) -> None:
    def snap(docker_: bool, podman: bool = False, wsl: list[str] | None = None) -> dict[str, object]:
        return {"docker": docker_, "podman": podman, "wsl": wsl or [], "tools": {}}

    monkeypatch.setattr(runtime, "detect", lambda force=False: snap(True, True, ["Ubuntu"]))
    assert runtime.resolve({"RUNTIME": "auto"}) == "docker"
    monkeypatch.setattr(runtime, "detect", lambda force=False: snap(False, True, ["Ubuntu"]))
    assert runtime.resolve({"RUNTIME": "auto"}) == "podman"
    monkeypatch.setattr(runtime, "detect", lambda force=False: snap(False, False, ["Ubuntu"]))
    assert runtime.resolve({"RUNTIME": "auto"}) == "wsl"
    monkeypatch.setattr(runtime, "detect", lambda force=False: snap(False))
    assert runtime.resolve({"RUNTIME": "auto"}) == "unavailable"


def test_backend_for_picks_class(monkeypatch) -> None:
    assert isinstance(runtime.backend_for({"RUNTIME": "docker"}, "compose.yml"), runtime.DockerBackend)
    podman = runtime.backend_for({"RUNTIME": "podman"}, "compose.yml")
    assert isinstance(podman, runtime.PodmanBackend)
    assert podman.exe == "podman"
    assert isinstance(runtime.backend_for({"RUNTIME": "host"}), runtime.HostBackend)
    backend = runtime.backend_for({"RUNTIME": "wsl", "WSL_DISTRO": "Ubuntu-24.04"})
    assert isinstance(backend, runtime.WslBackend)
    assert backend.distro == "Ubuntu-24.04"


def test_backend_for_auto_unavailable_never_falls_back_to_host(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        runtime,
        "detect",
        lambda force=False: {"docker": False, "podman": False, "wsl": [], "tools": {}},
    )

    backend = runtime.backend_for({"RUNTIME": "auto"}, "compose.yml")

    assert isinstance(backend, runtime.UnavailableBackend)
    assert backend.toolbox_up() == 1
    assert "Запусти Docker Desktop" in capsys.readouterr().err


def test_explicit_host_runtime_prints_loud_warning(monkeypatch, capsys) -> None:
    monkeypatch.setattr(runtime, "_host_warning_printed", False)

    assert isinstance(runtime.backend_for({"RUNTIME": "host"}), runtime.HostBackend)

    assert "без контейнерной изоляции" in capsys.readouterr().err


def test_docker_backend_delegates_to_compose(monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        docker,
        "compose",
        lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(["docker"], 0, "", ""),
    )
    monkeypatch.setattr(docker, "compose_ps", lambda compose_file, **k: "rdm-toolbox Up healthy")
    backend = runtime.DockerBackend("compose.yml")
    assert backend.toolbox_up(recreate=True) == 0
    assert calls[-1] == ("up", "-d", "--force-recreate", "toolbox")
    assert backend.toolbox_state() == "ok"
    assert backend.toolbox_healthy() is True
    backend.tunnel_up("cloudflared-ingress", recreate=True)
    assert calls[-1] == ("--profile", "cloudflare", "up", "-d", "--force-recreate", "cloudflared-ingress")
    backend.tunnel_up("relay")
    assert calls[-1] == ("--profile", "relay", "up", "-d", "relay")


def test_docker_toolbox_state_mapping(monkeypatch) -> None:
    backend = runtime.DockerBackend("compose.yml")
    monkeypatch.setattr(docker, "compose_ps", lambda compose_file, **k: "rdm-toolbox Up unhealthy")
    assert backend.toolbox_state() == "unhealthy"
    monkeypatch.setattr(docker, "compose_ps", lambda compose_file, **k: "rdm-egress Up")
    assert backend.toolbox_state() == "missing"


def test_host_toolbox_state_from_pidfile(monkeypatch, tmp_path) -> None:
    backend = runtime.HostBackend({})
    monkeypatch.setattr(runtime.hostos, "tempdir", lambda: tmp_path)
    monkeypatch.setattr(runtime.procman, "_read_entries", lambda path: [])
    assert backend.toolbox_state() == "missing"
    monkeypatch.setattr(runtime.procman, "_read_entries", lambda path: [(1234, 111.0, "start:http")])
    monkeypatch.setattr(runtime.procman, "_owned", lambda pid, recorded, marker: True)
    monkeypatch.setattr(runtime.hostos, "find_pid_by_port", lambda port: None)
    assert backend.toolbox_state() == "unhealthy"
    monkeypatch.setattr(runtime.hostos, "find_pid_by_port", lambda port: 4321)
    monkeypatch.setattr(runtime.hostos, "process_cwd", lambda pid: str(backend.bridge_dir))
    monkeypatch.setattr(runtime.hostos, "cmdline_matches", lambda pid, marker: marker == "dist/index.js")
    assert backend.toolbox_state() == "ok"
    # порт держит чужой процесс (docker-прокси и т.п.) — не ok
    monkeypatch.setattr(runtime.hostos, "process_cwd", lambda pid: "C:\\other")
    assert backend.toolbox_state() == "unhealthy"


def test_host_free_bridge_port_stops_docker_toolbox(monkeypatch) -> None:
    backend = runtime.HostBackend({}, compose_file="compose.yml")
    calls = []
    monkeypatch.setattr(runtime.procman, "_free_port", lambda *a, **k: None)
    monkeypatch.setattr(runtime.hostos, "find_pid_by_port", lambda port: 999)
    monkeypatch.setattr(runtime, "docker_available", lambda: True)
    monkeypatch.setattr(
        runtime.docker,
        "compose",
        lambda *a, **k: calls.append((a, k)) or subprocess.CompletedProcess(a, 0, "", ""),
    )
    backend._free_bridge_port()
    assert calls == [(("stop", "toolbox"), {"compose_file": "compose.yml"})]


def test_host_emit_artifacts_writes_plain_dirs(monkeypatch, tmp_path) -> None:
    backend = runtime.HostBackend({})
    monkeypatch.setattr(runtime, "host_root", lambda: tmp_path / "devbox")
    project = tmp_path / "proj"
    project.mkdir()
    profile = type("P", (), {"toolchain": "java21", "project_dir": str(project)})()
    assert backend.emit_artifacts(profile, "p1", "# agents") is True
    assert (tmp_path / "devbox" / "tools" / "refs" / "p1.list").read_text() == "java21\n"
    assert (tmp_path / "devbox" / "agent" / "AGENTS.md").read_text() == "# agents"
    assert (project / ".devbox" / "AGENTS.md").read_text() == "# agents"


def test_wsl_path_conversion() -> None:
    assert runtime.WslBackend._wsl_path("D:\\Sources\\proj") == "/mnt/d/Sources/proj"
    assert runtime.WslBackend._wsl_path("C:\\x") == "/mnt/c/x"
    assert runtime.WslBackend._wsl_path("/already/posix") == "/already/posix"


def _wsl_script_capture(backend: runtime.WslBackend, monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_wsl(*args, timeout=120):
        calls.append(list(args))
        return subprocess.CompletedProcess(list(args), 0, "", "")

    monkeypatch.setattr(backend, "_wsl", fake_wsl)
    return calls


def test_wsl_bridge_installed_requires_dist_integrity(monkeypatch) -> None:
    backend = runtime.WslBackend({}, "Ubuntu")
    calls = _wsl_script_capture(backend, monkeypatch)

    assert backend._bridge_installed() is True
    script = calls[0][2]
    assert "dist_hash()" in script
    assert "sha256sum" in script
    assert "sed -n '2p' .install-ok" in script
    assert '"dist=$(dist_hash)"' in script


def test_wsl_install_writes_commit_and_dist_integrity_marker(monkeypatch) -> None:
    backend = runtime.WslBackend({}, "Ubuntu")
    calls = _wsl_script_capture(backend, monkeypatch)

    assert backend._install_bridge() is True
    script = calls[0][2]
    assert "bridge_dist=\"$(dist_hash)\"" in script
    assert "test -n \"$bridge_dist\"" in script
    assert "printf '%s\\ndist=%s\\n'" in script
    assert "\"$bridge_dist\" > .install-ok" in script


def test_detect_caches_snapshot(monkeypatch) -> None:
    calls = {"info": 0, "wsl": 0}
    monkeypatch.setattr(runtime, "docker_available", lambda: calls.__setitem__("info", calls["info"] + 1) or True)
    monkeypatch.setattr(runtime, "wsl_distros", lambda: calls.__setitem__("wsl", calls["wsl"] + 1) or [])
    monkeypatch.setattr(runtime, "host_tools", lambda: {})
    runtime.detect(force=True)
    runtime.detect()
    assert calls == {"info": 1, "wsl": 1}
    runtime.detect(force=True)
    assert calls == {"info": 2, "wsl": 2}


def test_host_warm_native_cache_skips_without_bun(monkeypatch, tmp_path) -> None:
    backend = runtime.HostBackend({})
    backend.bridge_dir = tmp_path / "bridge"
    spawned = []
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: spawned.append(a))
    backend._warm_native_cache(timeout=1)
    assert spawned == []


def test_host_warm_native_cache_waits_for_ready(monkeypatch, tmp_path) -> None:
    backend = runtime.HostBackend({})
    backend.bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(runtime, "host_root", lambda: tmp_path / "devbox")
    exe = "bun.exe" if runtime.sys.platform == "win32" else "bun"
    bun = backend.bridge_dir / "node_modules" / "@oven" / "bun-test" / "bin" / exe
    bun.parent.mkdir(parents=True)
    bun.write_text("fake")
    entry = backend.bridge_dir / ".opencode-runtime" / "packages" / "opencode" / ".mcp-toolbox" / "entry.ts"
    entry.parent.mkdir(parents=True)
    entry.write_text("// entry")
    spawned = {}

    class _Proc:
        def __init__(self, argv, **kwargs):
            spawned["argv"] = argv
            spawned["cwd"] = kwargs["cwd"]
            spawned["env"] = kwargs["env"]
            self.stdout = iter(['{"type":"ready","protocol":1}\n'])
            self.killed = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True
            spawned["killed"] = True

    monkeypatch.setattr(runtime.subprocess, "Popen", _Proc)
    backend._warm_native_cache(timeout=5)
    assert spawned["argv"][0] == str(bun)
    assert spawned["argv"][1] == str(entry)
    assert spawned["cwd"] == str(entry.parents[1])
    assert spawned["env"]["XDG_CACHE_HOME"].endswith("cache")
    assert spawned["killed"] is True


def test_host_bin_prefers_cmd_on_windows(monkeypatch) -> None:
    found = {"npm": "D:\nodejs\npm", "npm.cmd": "D:\nodejs\npm.cmd"}
    monkeypatch.setattr(runtime.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    assert runtime._host_bin("npm") == "D:\nodejs\npm.cmd"
    monkeypatch.setattr(runtime.sys, "platform", "linux")
    assert runtime._host_bin("npm") == "D:\nodejs\npm"


def test_host_bin_registry_fallback_when_sandboxed(monkeypatch, tmp_path) -> None:
    """Sandboxed plugin jobs get a stripped PATH (python+system only); without
    the registry fallback a host-runtime restart cannot find git/npm even on a
    machine that has them — this was the live stack_start failure."""
    fake_bin = tmp_path / "nodejs"
    fake_bin.mkdir()
    npm_cmd = fake_bin / "npm.cmd"
    npm_cmd.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setattr(runtime.shutil, "which", lambda name, *a, **k: None)
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    monkeypatch.setattr(runtime, "_registry_path_entries", lambda: [str(fake_bin)])
    assert runtime._host_bin("npm") == str(npm_cmd)
    # not-present tools stay missing — fallback must not invent positives
    assert runtime._host_bin("definitely-absent-tool") is None


def test_registry_path_entries_nonwindows() -> None:
    monkeypatch_platform = runtime.sys.platform
    if monkeypatch_platform == "win32":
        # on a Windows dev machine the function may legitimately return real
        # entries; the contract under test is only "no crash, list of str"
        entries = runtime._registry_path_entries()
        assert all(isinstance(entry, str) for entry in entries)
    else:
        assert runtime._registry_path_entries() == []


def test_install_bridge_passes_cwd_to_npm(monkeypatch, tmp_path) -> None:
    """npm-шаги обязаны идти в каталоге клона: без cwd npm ci собирал чужой проект."""
    backend = runtime.HostBackend({})
    backend.bridge_dir = tmp_path / "bridge"
    (backend.bridge_dir / ".git").mkdir(parents=True)
    monkeypatch.setattr(runtime, "_host_bin", lambda name: f"/bin/{name}")
    monkeypatch.setattr(runtime.HostBackend, "_warm_native_cache", lambda self: None)
    monkeypatch.setattr(runtime.HostBackend, "_repair_bridge_checkout", lambda self: True)
    monkeypatch.setattr(runtime.HostBackend, "_bridge_provenance_error", lambda self: "")
    calls: list[tuple[list[str], object]] = []

    def fake_run(argv, timeout=15, cwd=None):
        calls.append((argv, cwd))
        if argv[:2] == ["/bin/npm", "run"] and "build" in argv:
            (backend.bridge_dir / "dist").mkdir(exist_ok=True)
            (backend.bridge_dir / "dist" / "index.js").write_text("built\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(runtime, "_run_quiet", fake_run)
    assert backend._install_bridge() is True
    npm_calls = [(argv, cwd) for argv, cwd in calls if "/bin/npm" in argv[0]]
    assert len(npm_calls) == 3
    for _argv, cwd in npm_calls:
        assert cwd == backend.bridge_dir
    # маркер пишется только после всех шагов и содержит dist-manifest
    marker_lines = (backend.bridge_dir / ".install-ok").read_text(encoding="utf-8").splitlines()
    assert marker_lines[0] == runtime.BRIDGE_COMMIT
    assert marker_lines[1].startswith("dist=")


def test_bridge_not_installed_without_marker(monkeypatch, tmp_path) -> None:
    """package.json клона — не признак установки: упавший install переустанавливается."""
    monkeypatch.setattr(runtime.HostBackend, "_bridge_provenance_error", lambda self: "")
    backend = runtime.HostBackend({})
    backend.bridge_dir = tmp_path / "bridge"
    backend.bridge_dir.mkdir(parents=True)
    (backend.bridge_dir / "package.json").write_text("{}", encoding="utf-8")
    assert backend._bridge_installed() is False
    (backend.bridge_dir / "dist").mkdir(exist_ok=True)
    (backend.bridge_dir / "dist" / "index.js").write_text("built\n", encoding="utf-8")
    (backend.bridge_dir / ".install-ok").write_text(
        f"{runtime.BRIDGE_COMMIT}\ndist={backend._dist_integrity()}\n",
        encoding="utf-8",
    )
    assert backend._bridge_installed() is True


def test_install_bridge_failure_removes_marker(monkeypatch, tmp_path) -> None:
    backend = runtime.HostBackend({})
    backend.bridge_dir = tmp_path / "bridge"
    (backend.bridge_dir / ".git").mkdir(parents=True)
    monkeypatch.setattr(runtime, "_host_bin", lambda name: f"/bin/{name}")
    monkeypatch.setattr(runtime.HostBackend, "_warm_native_cache", lambda self: None)

    def fake_run(argv, timeout=15, cwd=None):
        rc = 1 if "ci" in argv else 0
        return subprocess.CompletedProcess(argv, rc, "", "boom")

    monkeypatch.setattr(runtime, "_run_quiet", fake_run)
    assert backend._install_bridge() is False
    assert not (backend.bridge_dir / ".install-ok").exists()


def test_wsl_distros_decodes_utf16(monkeypatch) -> None:
    """wsl -l -q печатает UTF-16LE — не-ASCII имена не должны давать mojibake."""
    payload = "Ubuntu\r\ndocker-desktop\r\nдомашний\r\n".encode("utf-16-le")
    monkeypatch.setattr(runtime.sys, "platform", "win32")
    monkeypatch.setattr(runtime.shutil, "which", lambda name: "wsl.exe")
    monkeypatch.setattr(
        runtime.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, payload, b""),
    )
    assert runtime.wsl_distros() == ["Ubuntu", "домашний"]


def test_resolve_prefers_pinned_runtime(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        runtime,
        "detect",
        lambda force=False: {"docker": True, "podman": False, "wsl": [], "tools": {}},
    )
    env = {"RUNTIME": "auto", "RUNTIME_EFFECTIVE": "wsl"}
    runtime._runtime_notice_printed = False
    assert runtime.resolve(env) == "wsl"
    assert "runtime changed" in capsys.readouterr().err
    # пин совпадает со свежим резолвом — без заметки
    runtime._runtime_notice_printed = False
    assert runtime.resolve({"RUNTIME": "auto", "RUNTIME_EFFECTIVE": "docker"}) == "docker"
    assert "runtime changed" not in capsys.readouterr().err


def test_write_entries_atomic_under_concurrency(tmp_path):
    """Конкурентный читатель никогда не видит частично записанный pidfile."""
    import threading

    from rdm import procman

    path = tmp_path / "pids.txt"
    stop = threading.Event()
    violations: list[str] = []

    def writer(tag: int) -> None:
        for i in range(60):
            procman._write_entries(path, [(1000 + tag, 1.5, f"marker-{tag}-{i}")])

    def reader() -> None:
        while not stop.is_set():
            for pid, _ct, marker in procman._read_entries(path):
                parts = marker.split("-")
                if len(parts) != 3:
                    violations.append(f"torn entry: {pid}|{marker}")
                elif not parts[2].isdigit():
                    violations.append(f"bad marker tail: {marker}")

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(2)]
    threads.append(threading.Thread(target=reader))
    for t in threads:
        t.start()
    for t in threads[:2]:
        t.join()
    stop.set()
    threads[2].join()
    assert violations == []
    assert not list(tmp_path.glob("*.tmp"))
