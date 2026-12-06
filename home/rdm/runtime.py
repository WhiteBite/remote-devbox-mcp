"""Runtime-бэкенды devbox: docker | wsl | host.

`RUNTIME` в .env выбирает, чем поднимается toolbox (opencode-mcp-bridge) и
туннели: `docker` — compose-стек (исторический путь, полная изоляция),
`wsl` — мост внутри WSL2-дистрибутива (Docker Desktop не нужен),
`host` — мост процессом на хосте (degraded: без sandbox и deny-mounts).
`auto` — лесенка docker → podman → wsl по `detect()`; host туда не входит:
неконтейнерный bash никогда не выбирается молча. Если ничего нет — `unavailable`.
Пусто — `docker` (back-compat: старые .env не меняют поведения).

cli/watchdog/doctor/netprobe ничего не знают про compose: вся разница за
интерфейсом бэкенда (toolbox_up/state/stop, tunnel_up/logs, emit_artifacts).
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import time

from rdm import childproc, docker, hostos, procman

# Зеркало в контролируемом org: апстрим nmt3325/notioncode проверен как MIT
# 2026-12-02 и запинен снапшотом в WhiteBite/notioncode-bridge-mirror.
BRIDGE_REPO = "https://github.com/WhiteBite/notioncode-bridge-mirror.git"
BRIDGE_COMMIT = "4a6e45c58ecd2aad47f867aea35e0e8aaf9bac15"
BRIDGE_PORT = 8787
# WSL-side dist integrity: deterministic manifest-hash через sha256sum без
# зависимости от python внутри произвольного дистрибутива. Контролируем только
# случайную/частичную порчу артефакта: локальный attacker может переписать и
# marker, и dist одновременно (та же честная граница, что у host backend).
_WSL_DIST_HASH_FN = (
    "dist_hash() { "
    "(cd dist 2>/dev/null && test -f index.js && "
    "find . -type f -print0 | sort -z | "
    "xargs -0 sha256sum 2>/dev/null | sha256sum | awk '{print $1}'); "
    "}; "
)
TOOLBOX_MARKER = "start:http"
_TUNNEL_MARKER = "cloudflared"
_RELAY_MARKER = "localtunnel"
TUNNEL_SERVICES = ("relay", "cloudflared-ingress", "cloudflared-preview")
_SERVICE_PROFILE = {
    "relay": "relay",
    "cloudflared-ingress": "cloudflare",
    "cloudflared-preview": "preview",
}
_WSL_INTERNAL = frozenset({"docker-desktop", "docker-desktop-data"})
_DETECT_TTL_SECONDS = 60.0
_detect_cache: tuple[float, dict[str, object]] | None = None


def host_root() -> pathlib.Path:
    """Каталог host-runtime состояния: аналог named volumes вне контейнера."""
    return pathlib.Path.home() / ".devbox"


def _run_quiet(
    argv: list[str],
    timeout: int = 15,
    cwd: str | pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(cwd) if cwd is not None else None,
            # git/npm/wsl наследуют только operational-whitelist: postinstall и
            # helper'ы не должны видеть токены родительского процесса.
            env=procman._base_child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(argv, 127, "", "spawn failed")


def docker_available() -> bool:
    # Бюджет detect() — до ~2s: docker info при выключенном Docker Desktop
    # раньше висел 15s и блокировал весь резолв runtime'а.
    result = docker.run("info", "--format", "{{.ServerVersion}}", timeout=2)
    return result.returncode == 0 and bool(result.stdout.strip())


def podman_available() -> bool:
    if _host_bin("podman") is None:
        return False
    result = _run_quiet(["podman", "info", "--format", "{{.Host.OS}}"], timeout=2)
    return result.returncode == 0 and bool(result.stdout.strip())


def wsl_distros() -> list[str]:
    """Пользовательские WSL-дистрибутивы; docker-desktop — кишки Docker Desktop."""
    if sys.platform != "win32" or shutil.which("wsl") is None:
        return []
    # wsl.exe печатает список в UTF-16LE: байтовый захват и честный decode —
    # выкидывание NUL из text-потока давало mojibake на не-ASCII именах.
    try:
        result = subprocess.run(
            ["wsl", "-l", "-q"],
            capture_output=True,
            timeout=10,
            env=procman._base_child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    try:
        text = result.stdout.decode("utf-16-le", errors="replace")
    except ValueError:
        text = result.stdout.decode("utf-8", errors="replace")
    names = [line.strip() for line in text.splitlines() if line.strip()]
    return [name for name in names if name.lower() not in _WSL_INTERNAL]


def _registry_path_entries() -> list[str]:
    """User+Machine PATH entries straight from the Windows registry.

    The plugin-host sandbox reconstructs a minimal child PATH (python + system
    dirs) so secrets don't leak into unsigned children — a correct boundary,
    but it means the real user PATH (``D:\\SDKs\\nodejs``, ``S:\\Git`` and
    other nonstandard tool locations) is invisible to ``shutil.which`` inside
    plugin jobs.  Every restart of a host-runtime stack then dies at
    ``_install_bridge``/toolchain spawns.  Reading the registry directly is
    the documented escape: these are the machine's own tool locations, not
    inherited secrets.  Non-Windows or any failure: empty list, no fallback.
    """
    if sys.platform != "win32":
        return []
    entries: list[str] = []
    try:
        import winreg
    except ImportError:
        return []
    for root, sub in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(root, sub) as key:
                raw, _kind = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        if not isinstance(raw, str):
            continue
        # REG_EXPAND_SZ values reference other vars; the sandboxed env only
        # expands system-level ones.  Entries that stay unexpanded can't
        # resolve to real dirs — skip them rather than probe garbage paths.
        expanded = os.path.expandvars(raw)
        for entry in expanded.split(";"):
            entry = entry.strip()
            if entry and "%" not in entry:
                entries.append(entry)
    return entries


def _host_path_entries() -> list[str]:
    """Real user PATH handed over by the host (``host_env`` handshake)."""
    return [entry for entry in os.environ.get("RDM_HOST_PATH", "").split(os.pathsep) if entry]


def _which_fallback(name: str) -> str | None:
    """Host-PATH search for when the sandboxed process PATH misses the tool.

    The host's ``host_env`` PATH comes first; the registry read is the
    fallback for hosts that predate the capability.
    """
    candidates = [name]
    if sys.platform == "win32":
        candidates = [name + ext for ext in (".cmd", ".exe", ".bat")]
    registry = _registry_path_entries() if sys.platform == "win32" else []
    for directory in [*_host_path_entries(), *registry]:
        for candidate in candidates:
            full = os.path.join(directory, candidate)
            if os.path.isfile(full):
                return full
    return None


def _host_bin(name: str) -> str | None:
    """which() на Windows может отдать extensionless sh-скрипт (npm/npx идут
    парой `npm` + `npm.cmd`) — CreateProcess требует PE, берём .cmd/.exe.
    Песочница plugin-host режет PATH до системного, поэтому при промахе
    ищем по user/machine PATH из реестра — иначе restart стека не находит
    git/npm даже на машине, где они установлены."""
    if sys.platform == "win32":
        for ext in (".cmd", ".exe", ".bat"):
            found = shutil.which(name + ext)
            if found:
                return found
        return _which_fallback(name)
    return shutil.which(name) or _which_fallback(name)


def host_tools() -> dict[str, str | None]:
    return {
        name: _host_bin(name)
        for name in ("node", "npm", "bun", "git", "cloudflared", "lt", "gitleaks")
    }


def detect(force: bool = False) -> dict[str, object]:
    """Снимок возможностей машины; кэш на TTL — doctor/watchdog дёргают часто."""
    global _detect_cache
    now = time.monotonic()
    if not force and _detect_cache is not None and now - _detect_cache[0] < _DETECT_TTL_SECONDS:
        return _detect_cache[1]
    snapshot = {
        "docker": docker_available(),
        "wsl": wsl_distros(),
        "tools": host_tools(),
    }
    # podman-проба только когда docker недоступен: на машине с docker лесенка
    # всё равно резолвится в docker, а podman info при выключенной машине медленный
    snapshot["podman"] = False if snapshot["docker"] else podman_available()
    _detect_cache = (now, snapshot)
    return snapshot


_runtime_notice_printed = False


def _resolve_fresh(env_map: dict[str, str]) -> str:
    """Свежий резолв без учёта запиненного RUNTIME_EFFECTIVE."""
    requested = (env_map.get("RUNTIME") or "").strip().lower()
    if requested in ("docker", "podman", "wsl", "host"):
        return requested
    if requested != "auto":
        return "docker"
    snapshot = detect()
    if snapshot["docker"]:
        return "docker"
    if snapshot["podman"]:
        return "podman"
    if snapshot["wsl"]:
        return "wsl"
    return "unavailable"


def resolve(env_map: dict[str, str]) -> str:
    """docker | podman | wsl | host | unavailable.

    Пустой RUNTIME — docker (back-compat). auto никогда не спускается в host:
    неизолированный bash допустим только как явный informed opt-in RUNTIME=host.

    Split-brain mitigation: apply_use пишет RUNTIME_EFFECTIVE в .env при старте
    стека; пока пин есть, он побеждает свежий резолв — иначе смена окружения
    (например, выключенный Docker Desktop) молча переключила бы backend, а
    процессы/контейнеры старого остались бы висеть неконтролируемо. При
    расхождении печатаем заметку с инструкцией миграции. Полная миграция
    (stop старого backend + start нового) сознательно не автоматизирована.
    """
    global _runtime_notice_printed
    pinned = (env_map.get("RUNTIME_EFFECTIVE") or "").strip().lower()
    fresh = _resolve_fresh(env_map)
    if pinned in ("docker", "podman", "wsl", "host"):
        if pinned != fresh and fresh != "unavailable" and not _runtime_notice_printed:
            _runtime_notice_printed = True
            print(
                f"runtime changed: запинен {pinned}, свежий резолв — {fresh}; "
                "для миграции выполни devbox.py down && devbox.py start",
                file=sys.stderr,
            )
        if pinned == "host":
            _warn_host_runtime()
        return pinned
    if fresh == "host":
        _warn_host_runtime()
    return fresh


def _toolbox_env(env_map: dict[str, str], root: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in procman._CHILD_ENV_KEYS if os.environ.get(key)}
    env.update(
        {
            "OPENCODE_MCP_ROOT": root,
            "OPENCODE_MCP_TOKEN": env_map.get("MCP_BEARER_TOKEN", ""),
            "OPENCODE_MCP_HOST": "127.0.0.1",
            "OPENCODE_MCP_PORT": str(BRIDGE_PORT),
            "OPENCODE_MCP_LSP": "true",
            "OPENCODE_MCP_PERMISSIONS": env_map.get("OPENCODE_MCP_PERMISSIONS", ""),
            "OPENCODE_MCP_JOB_TIMEOUT_SECONDS": env_map.get("JOB_TIMEOUT_SECONDS", "600"),
            "OPENCODE_MCP_WAIT_MAX_SECONDS": "50",
            "OPENCODE_MCP_STATE_DIR": str(host_root() / "state"),
            "TOOLCHAIN": env_map.get("TOOLCHAIN", ""),
            "SETUP_SCRIPT_B64": env_map.get("SETUP_SCRIPT_B64", ""),
            "GIT_NAME": env_map.get("GIT_NAME", ""),
            "GIT_EMAIL": env_map.get("GIT_EMAIL", ""),
        }
    )
    return env


def _read_tail(directory: pathlib.Path, tail: int = 200) -> str:
    chunks: list[str] = []
    for name in ("stdout.log", "stderr.log"):
        try:
            chunks.extend((directory / name).read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            pass
    return "\n".join(chunks[-tail:])


class DockerBackend:
    """Текущая оркестрация: compose-стек, нулевое изменение поведения."""

    name = "docker"

    def __init__(self, compose_file: str, exe: str = "docker") -> None:
        self.compose_file = compose_file
        self.exe = exe

    def toolbox_up(self, recreate: bool = False) -> int:
        args = ["up", "-d"]
        if recreate:
            args.append("--force-recreate")
        return docker.compose(*args, "toolbox", compose_file=self.compose_file, exe=self.exe).returncode

    def toolbox_state(self) -> str:
        ps = docker.compose_ps(self.compose_file, exe=self.exe)
        if "unhealthy" in ps:
            return "unhealthy"
        return "missing" if "toolbox" not in ps else "ok"

    def toolbox_healthy(self) -> bool:
        return "healthy" in docker.compose_ps(self.compose_file, exe=self.exe)

    def toolbox_stop(self) -> None:
        docker.compose("stop", "toolbox", compose_file=self.compose_file, exe=self.exe)

    def stack_up(self) -> int:
        return docker.compose("up", "-d", compose_file=self.compose_file, exe=self.exe).returncode

    def stack_down(self) -> int:
        return docker.compose(
            "--profile", "preview", "--profile", "cloudflare", "--profile", "relay",
            "down", compose_file=self.compose_file, exe=self.exe,
        ).returncode

    def tunnel_up(self, service: str, recreate: bool = False) -> int:
        args = ["--profile", _SERVICE_PROFILE[service], "up", "-d"]
        if recreate:
            args.append("--force-recreate")
        return docker.compose(*args, service, compose_file=self.compose_file, exe=self.exe).returncode

    def tunnels_stop(self) -> None:
        docker.compose(
            "stop", "cloudflared-ingress", "cloudflared-preview", "relay",
            compose_file=self.compose_file, exe=self.exe,
        )

    def logs(self, service: str, tail: int = 200) -> str:
        try:
            logs = docker.compose("logs", "--tail", str(tail), service, compose_file=self.compose_file, exe=self.exe).stdout
        except OSError:
            logs = ""
        if service == "relay" and not logs:
            try:
                logs = docker.run("logs", "--tail", str(tail), "rdm-relay", exe=self.exe).stdout
            except OSError:
                logs = ""
        return logs

    def emit_artifacts(self, profile, name: str, agents: str) -> bool:
        if profile.toolchain:
            result = docker.run(
                "run", "--rm", "-i", "-v", "rdm-tools:/opt/tools", "alpine", "sh", "-c",
                f"mkdir -p /opt/tools/refs && cat > /opt/tools/refs/{name}.list",
                input=profile.toolchain + "\n", exe=self.exe,
            )
            if result.returncode != 0:
                print(f"refs тулчейнов не записаны (rc={result.returncode}): {result.stderr.strip()}", file=sys.stderr)
                return False
        result = docker.run(
            "run", "--rm", "-i", "-v", "rdm-agent:/agent", "alpine", "sh", "-c", "cat > /agent/AGENTS.md",
            input=agents, exe=self.exe,
        )
        if result.returncode != 0:
            print(f"/agent/AGENTS.md не записан (rc={result.returncode}): {result.stderr.strip()}", file=sys.stderr)
            return False
        workspace = profile.project_dir.replace("\\", "/")
        result = docker.run(
            "run", "--rm", "-i", "-v", f"{workspace}:/workspace", "alpine", "sh", "-c",
            "mkdir -p /workspace/.devbox && cat > /workspace/.devbox/AGENTS.md",
            input=agents, exe=self.exe,
        )
        if result.returncode != 0:
            print(f"/workspace/.devbox/AGENTS.md не записан (rc={result.returncode}): {result.stderr.strip()}", file=sys.stderr)
        return True

    def gitleaks(self, profile, name: str, log_root: pathlib.Path, config: pathlib.Path) -> None:
        source = profile.project_dir.replace("\\", "/")
        argv = [
            self.exe, "run", "--rm",
            "-v", f"{source}:/src:ro",
            "-v", f"{str(config).replace(chr(92), '/')}:/cfg.toml:ro",
            "-v", f"{str(log_root).replace(chr(92), '/')}:/out",
            "zricethezav/gitleaks", "detect", "--source", "/src", "--no-git",
            "--config", "/cfg.toml", "--report-format", "json",
            "--report-path", f"/out/gitleaks-{name}.json", "--exit-code", "0",
        ]
        try:
            hostos.spawn(
                argv,
                stdout_path=log_root / f"gitleaks-{name}.out",
                stderr_path=log_root / f"gitleaks-{name}.err",
                env=procman._base_child_env(),
            )
        except OSError:
            pass

    def status(self) -> str:
        return docker.compose("ps", "--format", "{{.Name}} {{.Status}}", compose_file=self.compose_file, exe=self.exe).stdout


class PodmanBackend(DockerBackend):
    """Podman — compose-совместимый дроп-ин docker-бэкенда.

    Rootless podman держит тот же контракт образа/маунтов; вся разница —
    бинарь `podman` (`podman compose` через провайдер). Experimental:
    e2e не прогнан — на дев-машине podman не установлен.
    """

    name = "podman"

    def __init__(self, compose_file: str) -> None:
        super().__init__(compose_file, exe="podman")


class UnavailableBackend:
    """Честный backend-заглушка для RUNTIME=auto без docker/podman/wsl.

    Не падаем молча в host: любая попытка поднять стек возвращает ошибку и
    печатает actionable-инструкцию, а probes видят missing вместо ложного ok.
    """

    name = "unavailable"

    def __init__(self, env_map: dict[str, str] | None = None, compose_file: str | None = None) -> None:
        self.env_map = env_map or {}
        self.compose_file = compose_file

    @staticmethod
    def _instructions() -> str:
        return (
            "RUNTIME=auto: не найден ни Docker/Podman, ни пользовательский WSL-дистрибутив. "
            "Запусти Docker Desktop (или установи WSL-дистрибутив) и повтори. "
            "Для задач только про машину оператора используй host_access=diag; "
            "RUNTIME=host остаётся явным небезопасным opt-in без контейнерной изоляции."
        )

    def _fail(self) -> int:
        print(self._instructions(), file=sys.stderr)
        return 1

    def toolbox_up(self, recreate: bool = False) -> int:
        return self._fail()

    def stack_up(self) -> int:
        return self._fail()

    def tunnel_up(self, service: str, recreate: bool = False) -> int:
        return self._fail()

    def toolbox_state(self) -> str:
        return "missing"

    def toolbox_healthy(self) -> bool:
        return False

    def toolbox_stop(self) -> None:
        return None

    def stack_down(self) -> int:
        return 0

    def tunnels_stop(self) -> None:
        return None

    def logs(self, service: str, tail: int = 200) -> str:
        return ""

    def emit_artifacts(self, profile, name: str, agents: str) -> bool:
        print(self._instructions(), file=sys.stderr)
        return False

    def gitleaks(self, profile, name: str, log_root: pathlib.Path, config: pathlib.Path) -> None:
        return None

    def status(self) -> str:
        return "rdm-runtime unavailable\n"


class HostBackend:
    """Toolbox и туннели — процессы на хосте через procman-примитивы.

    Нет container-mount'а: файловые тулы моста всё ещё заперты в
    OPENCODE_MCP_ROOT, но bash исполняется от юзера оператора — это осознанная
    деградация (см. RUNTIME в .env.example).
    """

    name = "host"

    def __init__(self, env_map: dict[str, str], compose_file: str | None = None) -> None:
        self.env_map = env_map
        self.compose_file = compose_file
        self.bridge_dir = host_root() / "bridge"

    def _pids(self, service: str) -> pathlib.Path:
        return hostos.state_dir() / f"rdm-{service}" / "pids.txt"

    def _log_dir(self, service: str) -> pathlib.Path:
        path = hostos.state_dir() / f"rdm-{service}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # --- toolbox -------------------------------------------------------

    def _install_marker(self) -> pathlib.Path:
        return self.bridge_dir / ".install-ok"

    def _git_bridge(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        git = _host_bin("git") or "git"
        return _run_quiet([git, "-C", str(self.bridge_dir), *args], timeout=timeout)

    def _ensure_marker_excluded(self) -> None:
        """`.install-ok` — локальная метка, не часть upstream tree.

        Без исключения сама метка делала бы `git status --porcelain` грязным и
        provenance-гейт бесконечно переустанавливал мост.
        """
        info = self.bridge_dir / ".git" / "info"
        exclude = info / "exclude"
        try:
            info.mkdir(parents=True, exist_ok=True)
            text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if ".install-ok" not in text.splitlines():
                with open(exclude, "a", encoding="utf-8") as handle:
                    handle.write(("\n" if text and not text.endswith("\n") else "") + ".install-ok\n")
        except OSError:
            pass

    def _bridge_provenance_error(self) -> str:
        """Пусто, если checkout точно соответствует pinned mirror+commit и чист.

        Маркер `.install-ok` означает только «npm ci/build уже делали»; он никогда
        не заменяет provenance-проверку supply chain.
        """
        if not (self.bridge_dir / ".git").exists():
            return "отсутствует .git"
        remote = self._git_bridge("remote", "get-url", "origin")
        if remote.returncode != 0 or remote.stdout.strip() != BRIDGE_REPO:
            return f"origin mismatch: {remote.stdout.strip() or 'unavailable'}"
        head = self._git_bridge("rev-parse", "HEAD")
        if head.returncode != 0 or head.stdout.strip() != BRIDGE_COMMIT:
            return f"HEAD mismatch: {head.stdout.strip() or 'unavailable'}"
        self._ensure_marker_excluded()
        dirty = self._git_bridge("status", "--porcelain")
        if dirty.returncode != 0 or dirty.stdout.strip():
            return "working tree dirty"
        return ""

    def _repair_bridge_checkout(self) -> bool:
        """Вернуть существующий клон на pinned commit; чужой origin не трогаем."""
        if not (self.bridge_dir / ".git").exists():
            return True
        remote = self._git_bridge("remote", "get-url", "origin")
        if remote.returncode != 0 or remote.stdout.strip() != BRIDGE_REPO:
            print(
                "host runtime: bridge origin mismatch "
                f"({remote.stdout.strip() or 'unavailable'} != {BRIDGE_REPO}); "
                "каталог не перезаписываю автоматически",
                file=sys.stderr,
            )
            return False
        # fetch по SHA не гарантирован сервером, но для зеркала pinned commit
        # находится на main; обычного fetch достаточно, а локальный fast path
        # просто не упадёт при отсутствии сети.
        self._git_bridge("fetch", "origin", "main", timeout=120)
        for argv in (
            ("reset", "--hard", BRIDGE_COMMIT),
            ("clean", "-fd"),
        ):
            result = self._git_bridge(*argv, timeout=120)
            if result.returncode != 0:
                print(f"host runtime: bridge repair failed: git {' '.join(argv)}", file=sys.stderr)
                return False
        self._ensure_marker_excluded()
        return True

    def _dist_integrity(self) -> str:
        """Manifest-hash всего dist/ моста после npm build.

        Дешёвый anti-tamper слой поверх git provenance: маркер содержит digest
        относительных путей+содержимого dist, а spawn проверяет его заново.
        Граница честная: локальный attacker с write-доступом может переписать и
        dist, и `.install-ok` одновременно — это не защита от компрометации
        машины, а контроль случайной/частичной порчи артефакта после build.
        """
        root = self.bridge_dir / "dist"
        if not (root / "index.js").is_file():
            return ""
        digest = hashlib.sha256()
        try:
            files = sorted(path for path in root.rglob("*") if path.is_file())
            for path in files:
                relative = path.relative_to(root).as_posix().encode("utf-8")
                data = path.read_bytes()
                digest.update(relative + b"\0" + str(len(data)).encode("ascii") + b"\0")
                digest.update(hashlib.sha256(data).digest())
        except OSError:
            return ""
        return digest.hexdigest()

    def _marker_payload_ok(self, text: str) -> bool:
        lines = text.splitlines()
        return len(lines) >= 2 and lines[0].strip() == BRIDGE_COMMIT and lines[1].strip() == f"dist={self._dist_integrity()}"

    def _bridge_installed(self) -> bool:
        # Маркер пишется только после ВСЕХ npm-шагов и включает dist-manifest;
        # provenance git-проверяется всегда, dist-integrity — перед каждым spawn.
        try:
            marker_ok = self._marker_payload_ok(self._install_marker().read_text(encoding="utf-8"))
        except OSError:
            return False
        return marker_ok and not self._bridge_provenance_error()

    def _install_bridge(self) -> bool:
        git = _host_bin("git")
        npm = _host_bin("npm")
        if git is None or npm is None:
            print("host runtime: нужны git и node/npm на PATH", file=sys.stderr)
            return False
        self.bridge_dir.parent.mkdir(parents=True, exist_ok=True)
        # npm-шаги обязаны идти с cwd=bridge_dir: без cwd они выполнялись в каталоге
        # процесса devbox и «успешно» собирали не тот проект. clone пропускаем,
        # если каталог уже склонирован — повторный install идёт идемпотентно.
        cloned = (self.bridge_dir / ".git").exists()
        if cloned:
            if not self._repair_bridge_checkout():
                return False
        else:
            result = _run_quiet([git, "clone", BRIDGE_REPO, str(self.bridge_dir)], timeout=900)
            if result.returncode != 0 or not self._repair_bridge_checkout():
                print(f"host runtime: bridge clone/repair failed: {result.stderr.strip()[:400]}", file=sys.stderr)
                self._install_marker().unlink(missing_ok=True)
                return False
        steps: list[tuple[list[str], pathlib.Path | None]] = [
            ([npm, "ci"], self.bridge_dir),
            ([npm, "run", "build"], self.bridge_dir),
            ([npm, "run", "setup:native"], self.bridge_dir),
        ]
        for argv, cwd in steps:
            result = _run_quiet(argv, timeout=900, cwd=cwd)
            if result.returncode != 0:
                print(f"host runtime: bridge install failed: {' '.join(argv)}\n{result.stderr.strip()[:400]}", file=sys.stderr)
                self._install_marker().unlink(missing_ok=True)
                return False
        self._warm_native_cache()
        dist_integrity = self._dist_integrity()
        if not dist_integrity:
            print("host runtime: bridge build не дал dist/index.js — маркер не пишу", file=sys.stderr)
            self._install_marker().unlink(missing_ok=True)
            return False
        try:
            self._install_marker().write_text(f"{BRIDGE_COMMIT}\ndist={dist_integrity}\n", encoding="utf-8")
        except OSError:
            return False
        provenance_error = self._bridge_provenance_error()
        if provenance_error:
            print(f"host runtime: bridge provenance failed after install: {provenance_error}", file=sys.stderr)
            self._install_marker().unlink(missing_ok=True)
            return False
        return True

    def _warm_native_cache(self, timeout: float = 240.0) -> None:
        """Прогрев bun-transpile кэша после установки.

        Воркер моста импортирует весь opencode-monorepo: холодный прогон на
        Windows занимает >30s — а upstream-таймаут старта воркера хардкоднут
        ровно в 30s и убивает первый запуск (opencodeClient.ts). Спавним тот
        же `bun entry.ts` с env-формой workerEnvironment и ждём ready-handshake:
        кэш пишется в <state>/home/cache/bun/@t@ и следующий старт идёт по
        горячему. Best-effort: фейл прогрева не ломает install — watchdog
        дотранспилирует на втором respawn'е.
        """
        buns = [
            b for b in self.bridge_dir.glob("node_modules/@oven/bun-*/bin/bun*")
            if b.is_file() and (sys.platform == "win32") == (b.suffix == ".exe")
        ]
        entry = self.bridge_dir / ".opencode-runtime" / "packages" / "opencode" / ".mcp-toolbox" / "entry.ts"
        if not buns or not entry.exists():
            return
        home = host_root() / "state" / "home"
        try:
            (home / "tmp").mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT") if os.environ.get(k)}
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(home / "config"),
                "XDG_DATA_HOME": str(home / "data"),
                "XDG_STATE_HOME": str(home / "state"),
                "XDG_CACHE_HOME": str(home / "cache"),
                "APPDATA": str(home / "config"),
                "LOCALAPPDATA": str(home / "data"),
                "TMPDIR": str(home / "tmp"),
                "TEMP": str(home / "tmp"),
                "TMP": str(home / "tmp"),
                "OPENCODE_DISABLE_MODELS_FETCH": "true",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                "OPENCODE_PURE": "true",
                "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
                "OPENCODE_DISABLE_EXTERNAL_SKILLS": "true",
                "OPENCODE_DISABLE_CLAUDE_CODE": "true",
                "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
            }
        )
        root = self.env_map.get("PROJECT_DIR") or str(host_root())
        try:
            proc = subprocess.Popen(
                [str(buns[0]), str(entry), json.dumps({"root": root, "permissions": None, "lsp": False, "formatter": False})],
                cwd=str(entry.parents[1]),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            return
        lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
        deadline = time.monotonic() + timeout
        ready = False
        while not ready and time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            ready = '"type":"ready"' in line
            if proc.poll() is not None:
                break
        proc.kill()
        if not ready:
            print("host runtime: bun transpile cache не прогрет — первый старт toolbox может уйти на restart", file=sys.stderr)

    def _toolbox_argv(self) -> list[str] | None:
        npm = _host_bin("npm")
        return [npm, "run", "start:http"] if npm else None

    def toolbox_up(self, recreate: bool = False) -> int:
        self.toolbox_stop()
        if not self._bridge_installed() and not self._install_bridge():
            return 1
        argv = self._toolbox_argv()
        if argv is None:
            print("host runtime: npm не найден на PATH", file=sys.stderr)
            return 1
        self._free_bridge_port()
        log_dir = self._log_dir("toolbox")
        (host_root() / "state").mkdir(parents=True, exist_ok=True)
        env = _toolbox_env(self.env_map, self.env_map.get("PROJECT_DIR", ""))
        pid = hostos.spawn(
            argv,
            cwd=self.bridge_dir,
            stdout_path=log_dir / "stdout.log",
            stderr_path=log_dir / "stderr.log",
            env=env,
        )
        procman._write_entries(self._pids("toolbox"), [(pid, hostos.create_time(pid), TOOLBOX_MARKER)])
        return 0

    def _free_bridge_port(self) -> None:
        """Освободить :8787 для host-моста.

        Свои сироты снимаются по маркерам; держатель без наших маркеров —
        типично docker-toolbox, оживлённый сиротой-стражем старого кода.
        Гасим контейнер через compose: иначе мост вечно падает в EADDRINUSE,
        а watchdog репортит ложный ok (порт отвечает чужим процессом).
        """
        procman._free_port(BRIDGE_PORT, (TOOLBOX_MARKER, _TUNNEL_MARKER))
        if hostos.find_pid_by_port(BRIDGE_PORT) is None or self.compose_file is None:
            return
        if docker_available():
            docker.compose("stop", "toolbox", compose_file=self.compose_file)
        owner = hostos.find_pid_by_port(BRIDGE_PORT)
        if owner is not None:
            print(f"host runtime: :{BRIDGE_PORT} занят чужим pid={owner} — мост может не подняться", file=sys.stderr)

    def _bridge_owns_port(self) -> bool:
        """Порт :8787 слушает именно наш мост, а не чужой процесс на том же порту."""
        return procman.port_owned_by(BRIDGE_PORT, "dist/index.js", self.bridge_dir)

    def toolbox_state(self) -> str:
        entries = procman._read_entries(self._pids("toolbox"))
        if not any(procman._owned(pid, recorded, TOOLBOX_MARKER) for pid, recorded, _ in entries):
            return "missing"
        return "ok" if self._bridge_owns_port() else "unhealthy"

    def toolbox_healthy(self) -> bool:
        return self.toolbox_state() == "ok"

    def toolbox_stop(self) -> None:
        procman.stop_daemon(self._pids("toolbox"), TOOLBOX_MARKER)

    def stack_up(self) -> int:
        return self.toolbox_up()

    def stack_down(self) -> int:
        self.toolbox_stop()
        self.tunnels_stop()
        return 0

    # --- tunnels -------------------------------------------------------

    def _tunnel_argv(self, service: str) -> list[str] | None:
        if service == "relay":
            lt = _host_bin("lt") or _host_bin("localtunnel")
            argv = [lt] if lt else [_host_bin("npx") or "npx", "-y", "localtunnel"]
            argv += ["--port", str(procman.INGRESS_PORT), "--local-host", "127.0.0.1"]
            subdomain = (self.env_map.get("RELAY_SUBDOMAIN") or "").strip()
            if subdomain:
                argv += ["--subdomain", subdomain]
            return argv
        cloudflared = _host_bin("cloudflared")
        if cloudflared is None:
            return None
        if service == "cloudflared-preview":
            origin = (self.env_map.get("PREVIEW_ORIGIN") or "").strip() or f"http://127.0.0.1:{BRIDGE_PORT + 1}"
            origin = origin.replace("host.docker.internal", "127.0.0.1")
            return [cloudflared, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", origin]
        tail = (self.env_map.get("TUNNEL_TAIL") or "").strip()
        if tail:
            return [cloudflared, "tunnel", "--no-autoupdate", *shlex.split(tail)]
        return [cloudflared, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{procman.INGRESS_PORT}"]

    def tunnel_up(self, service: str, recreate: bool = False) -> int:
        procman.stop_daemon(self._pids(service))
        argv = self._tunnel_argv(service)
        if argv is None:
            print(f"host runtime: {service} — cloudflared не найден на PATH", file=sys.stderr)
            return 1
        log_dir = self._log_dir(service)
        marker = _RELAY_MARKER if service == "relay" else _TUNNEL_MARKER
        pid = hostos.spawn(
            argv,
            stdout_path=log_dir / "stdout.log",
            stderr_path=log_dir / "stderr.log",
            # cloudflared/localtunnel — доверенные tunnel helper'ы: в корпоративной
            # сети наружу они ходят только через системный прокси.
            env=childproc.infra_child_env(),
        )
        procman._write_entries(self._pids(service), [(pid, hostos.create_time(pid), marker)])
        return 0

    def tunnels_stop(self) -> None:
        for service in TUNNEL_SERVICES:
            procman.stop_daemon(self._pids(service))

    def logs(self, service: str, tail: int = 200) -> str:
        return _read_tail(hostos.state_dir() / f"rdm-{service}", tail)

    # --- artifacts ------------------------------------------------------

    def emit_artifacts(self, profile, name: str, agents: str) -> bool:
        try:
            if profile.toolchain:
                refs = host_root() / "tools" / "refs"
                refs.mkdir(parents=True, exist_ok=True)
                (refs / f"{name}.list").write_text(profile.toolchain + "\n", encoding="utf-8")
            agent_dir = host_root() / "agent"
            agent_dir.mkdir(parents=True, exist_ok=True)
            (agent_dir / "AGENTS.md").write_text(agents, encoding="utf-8")
            devbox_dir = pathlib.Path(profile.project_dir) / ".devbox"
            devbox_dir.mkdir(parents=True, exist_ok=True)
            (devbox_dir / "AGENTS.md").write_text(agents, encoding="utf-8")
        except OSError as error:
            print(f"host runtime: артефакты не записаны: {error}", file=sys.stderr)
            return False
        return True

    def gitleaks(self, profile, name: str, log_root: pathlib.Path, config: pathlib.Path) -> None:
        gitleaks = _host_bin("gitleaks")
        if gitleaks is None:
            return
        argv = [
            gitleaks, "detect", "--source", profile.project_dir, "--no-git",
            "--config", str(config), "--report-format", "json",
            "--report-path", str(log_root / f"gitleaks-{name}.json"), "--exit-code", "0",
        ]
        try:
            hostos.spawn(
                argv,
                stdout_path=log_root / f"gitleaks-{name}.out",
                stderr_path=log_root / f"gitleaks-{name}.err",
                env=procman._base_child_env(),
            )
        except OSError:
            pass

    def status(self) -> str:
        lines = []
        for service in ("toolbox", *TUNNEL_SERVICES):
            for pid, recorded, marker in procman._read_entries(self._pids(service)):
                alive = "Up" if procman._owned(pid, recorded, marker) else "dead"
                lines.append(f"rdm-{service} {alive} pid {pid}\n")
        return "".join(lines)


class WslBackend(HostBackend):
    """Toolbox внутри WSL2-дистрибутива; туннели — как у host (Windows-сторона).

    localhostForwarding отдаёт :8787 дистрибутива на 127.0.0.1 Windows, поэтому
    ingress/пробы не меняются. Experimental: не прогонялся end-to-end.
    """

    name = "wsl"

    def __init__(self, env_map: dict[str, str], distro: str) -> None:
        super().__init__(env_map)
        self.distro = distro

    def _wsl(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        return _run_quiet(["wsl", "-d", self.distro, "--", *args], timeout=timeout)

    @staticmethod
    def _wsl_path(win_path: str) -> str:
        """D:\\Sources\\x → /mnt/d/Sources/x."""
        normalized = win_path.replace("\\", "/")
        if len(normalized) > 2 and normalized[1] == ":":
            return f"/mnt/{normalized[0].lower()}{normalized[2:]}"
        return normalized

    def _bridge_installed(self) -> bool:
        # Как у host-backend: marker пропускает только npm ci/build, provenance
        # (origin + pinned HEAD + чистое дерево + dist-manifest) проверяется
        # при каждом старте. Однострочный legacy-marker не принимается.
        script = (
            "cd ~/.devbox/bridge 2>/dev/null && "
            + _WSL_DIST_HASH_FN
            + f"test \"$(sed -n '1p' .install-ok 2>/dev/null)\" = {shlex.quote(BRIDGE_COMMIT)} && "
            "test -n \"$(dist_hash)\" && "
            "test \"$(sed -n '2p' .install-ok 2>/dev/null)\" = \"dist=$(dist_hash)\" && "
            f"test \"$(git remote get-url origin 2>/dev/null)\" = {shlex.quote(BRIDGE_REPO)} && "
            f"test \"$(git rev-parse HEAD 2>/dev/null)\" = {shlex.quote(BRIDGE_COMMIT)} && "
            "test -z \"$(git status --porcelain 2>/dev/null)\""
        )
        return self._wsl("bash", "-c", script).returncode == 0

    def _install_bridge(self) -> bool:
        script = (
            "set -e; "
            "mkdir -p ~/.devbox; "
            "if [ ! -d ~/.devbox/bridge/.git ]; then "
            f"git clone {shlex.quote(BRIDGE_REPO)} ~/.devbox/bridge; "
            "fi; "
            "cd ~/.devbox/bridge; "
            + _WSL_DIST_HASH_FN
            + f"if [ \"$(git remote get-url origin)\" != {shlex.quote(BRIDGE_REPO)} ]; then "
            "echo 'bridge origin mismatch' >&2; exit 1; fi; "
            "git fetch origin main >/dev/null 2>&1 || true; "
            f"git reset --hard {shlex.quote(BRIDGE_COMMIT)}; git clean -fd; "
            "grep -qxF '.install-ok' .git/info/exclude 2>/dev/null || echo '.install-ok' >> .git/info/exclude; "
            "npm ci; npm run build; npm run setup:native; "
            "bridge_dist=\"$(dist_hash)\"; "
            "test -n \"$bridge_dist\"; "
            f"printf '%s\\ndist=%s\\n' {shlex.quote(BRIDGE_COMMIT)} \"$bridge_dist\" > .install-ok; "
            "test -z \"$(git status --porcelain)\""
        )
        result = self._wsl("bash", "-lc", script, timeout=900)
        if result.returncode != 0:
            print(f"wsl runtime: bridge install/provenance failed: {result.stderr.strip()[:400]}", file=sys.stderr)
            return False
        return True

    def _linux_pid(self) -> int | None:
        result = self._wsl("bash", "-c", "cat ~/.devbox/state/toolbox.pid 2>/dev/null")
        try:
            return int(result.stdout.strip())
        except ValueError:
            return None

    def toolbox_up(self, recreate: bool = False) -> int:
        self.toolbox_stop()
        if not self._bridge_installed() and not self._install_bridge():
            return 1
        procman._free_port(BRIDGE_PORT, (TOOLBOX_MARKER, _TUNNEL_MARKER))
        log_dir = self._log_dir("toolbox")
        env = _toolbox_env(self.env_map, self._wsl_path(self.env_map.get("PROJECT_DIR", "")))
        # OPENCODE_MCP_STATE_DIR из _toolbox_env — Windows-путь хоста; внутри WSL
        # мост обязан писать состояние в linux-native home дистрибутива, иначе
        # state уходил в несуществующий /mnt/-путь или литеральный C:\...
        # Значение — фиксированная константа с $HOME: двойные кавычки (не
        # shlex.quote) сознательно, чтобы bash раскрыл $HOME на стороне WSL.
        env["OPENCODE_MCP_STATE_DIR"] = "$HOME/.devbox/state"
        parts = []
        for key, value in env.items():
            if not key.startswith(("OPENCODE_", "GIT_", "TOOLCHAIN", "SETUP_")):
                continue
            if key == "OPENCODE_MCP_STATE_DIR":
                parts.append(f'{key}="{value}"')
            else:
                parts.append(f"{key}={shlex.quote(value)}")
        exports = " ".join(parts)
        script = (
            "mkdir -p ~/.devbox/state && cd ~/.devbox/bridge && "
            f"{exports} nohup npm run start:http >>~/.devbox/state/toolbox.log 2>&1 & "
            "echo $! > ~/.devbox/state/toolbox.pid"
        )
        pid = hostos.spawn(
            # bash -lc, как в install: login-shell поднимает профиль пользователя
            # (nvm и т.п. инициализируют PATH там), иначе npm на nvm-системах
            # находился при install, но не находился при старте демона.
            ["wsl", "-d", self.distro, "--", "bash", "-lc", script],
            stdout_path=log_dir / "stdout.log",
            stderr_path=log_dir / "stderr.log",
            env=procman._base_child_env(),
        )
        procman._write_entries(self._pids("toolbox"), [(pid, hostos.create_time(pid), "wsl")])
        return 0

    def toolbox_state(self) -> str:
        linux_pid = self._linux_pid()
        if linux_pid is None:
            return "missing"
        if self._wsl("kill", "-0", str(linux_pid)).returncode != 0:
            return "missing"
        from rdm import netprobe

        return "ok" if netprobe.can_connect(BRIDGE_PORT) else "unhealthy"

    def toolbox_stop(self) -> None:
        linux_pid = self._linux_pid()
        if linux_pid is not None:
            # npm — тонкий launcher: без детей node/bun продолжали держать :8787.
            # WSL не даёт надёжно отобразить linux pgid на Windows-процесс, поэтому
            # best-effort: сначала дети, затем сам pid и escalation в KILL.
            script = (
                f"pid={linux_pid}; "
                "pkill -TERM -P \"$pid\" 2>/dev/null || true; "
                "kill -TERM \"$pid\" 2>/dev/null || true; "
                "sleep 1; "
                "pkill -KILL -P \"$pid\" 2>/dev/null || true; "
                "kill -KILL \"$pid\" 2>/dev/null || true"
            )
            self._wsl("bash", "-c", script)
        procman.stop_daemon(self._pids("toolbox"), "wsl")

    def _wsl_stdin(self, script: str, input_text: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["wsl", "-d", self.distro, "--", "bash", "-c", script],
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                env=procman._base_child_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return subprocess.CompletedProcess([], 127, "", "spawn failed")

    def emit_artifacts(self, profile, name: str, agents: str) -> bool:
        if self._wsl("bash", "-c", "mkdir -p ~/.devbox/tools/refs ~/.devbox/agent").returncode != 0:
            print("wsl runtime: каталоги артефактов не созданы", file=sys.stderr)
            return False
        if profile.toolchain:
            refs = self._wsl_stdin(f"cat > ~/.devbox/tools/refs/{name}.list", profile.toolchain + "\n")
            if refs.returncode != 0:
                print("wsl runtime: refs тулчейнов не записаны", file=sys.stderr)
                return False
        if self._wsl_stdin("cat > ~/.devbox/agent/AGENTS.md", agents).returncode != 0:
            print("wsl runtime: /agent/AGENTS.md не записан", file=sys.stderr)
            return False
        try:
            devbox_dir = pathlib.Path(profile.project_dir) / ".devbox"
            devbox_dir.mkdir(parents=True, exist_ok=True)
            (devbox_dir / "AGENTS.md").write_text(agents, encoding="utf-8")
        except OSError as error:
            print(f"wsl runtime: .devbox/AGENTS.md не записан: {error}", file=sys.stderr)
            return False
        return True


_host_warning_printed = False
_host_warning_stream = None


def _warn_host_runtime() -> None:
    """Громкое предупреждение для явного RUNTIME=host, один раз на stderr процесса."""
    global _host_warning_printed, _host_warning_stream
    if _host_warning_printed and _host_warning_stream is sys.stderr:
        return
    _host_warning_printed = True
    _host_warning_stream = sys.stderr
    print(
        "ВНИМАНИЕ: RUNTIME=host — bash агента выполняется от Windows-пользователя "
        "без контейнерной изоляции; deny-mounts и sandbox не действуют.",
        file=sys.stderr,
    )


def backend_for(
    env_map: dict[str, str],
    compose_file: str | None = None,
) -> DockerBackend | HostBackend | WslBackend | UnavailableBackend:
    """Бэкенд по RUNTIME из env_map; compose_file нужен только docker-ветке."""
    name = resolve(env_map)
    if name == "docker":
        from rdm.freeze import app_dir

        return DockerBackend(compose_file or str(app_dir() / "docker-compose.yml"))
    if name == "podman":
        from rdm.freeze import app_dir

        return PodmanBackend(compose_file or str(app_dir() / "docker-compose.yml"))
    if name == "wsl":
        distros = wsl_distros()
        distro = (env_map.get("WSL_DISTRO") or "").strip() or (distros[0] if distros else "Ubuntu")
        return WslBackend(env_map, distro)
    if name == "unavailable":
        return UnavailableBackend(env_map, compose_file=compose_file)
    _warn_host_runtime()
    return HostBackend(env_map, compose_file=compose_file)
