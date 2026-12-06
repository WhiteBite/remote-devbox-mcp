"""Command layer for the stitch-devbox service plugin.

Thin adapter over the remote-devbox-mcp ``rdm`` core: the plugin imports
``rdm`` in-process (``<repo>/home`` on ``sys.path``) and reuses the cockpit
payload builders and single-flight action queue. Read commands return what the
cockpit UI shows; write commands enqueue the same CLI entry points the tray
and cockpit use, with stdout redirected to stderr so the JSON-RPC channel
stays clean.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HOME_DIR = _REPO_ROOT / "home"
if _HOME_DIR.is_dir() and str(_HOME_DIR) not in sys.path:
    sys.path.insert(0, str(_HOME_DIR))

_log = logging.getLogger("stitch_devbox.service")

_rd: Any = None
_queue: Any = None
_reconcile_error: str | None = None
_host_capabilities: frozenset[str] = frozenset()
_host_env_adopted = False

_REAL_ENV_KEYS = ("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP")
_COCKPIT_WAIT_SECONDS = 5.0
_INGRESS_ACTIONS = {"up": "start", "down": "stop"}
_WATCHDOG_START_GRACE_SECONDS = 1.5


def set_host_capabilities(supported: list[str]) -> None:
    """Store host capabilities advertised in the plugin.init handshake."""
    global _host_capabilities
    _host_capabilities = frozenset(supported)


def _real_user_env() -> dict[str, str]:
    """Real user environment values hidden by the sandbox scope.

    Windows: per-session values from HKCU ``Volatile Environment`` (the
    environment the current logon session was launched with).  POSIX: the
    passwd home directory only.
    """
    if os.name == "nt":
        values: dict[str, str] = {}
        try:
            import winreg  # noqa: PLC0415

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, r"Volatile Environment"
            ) as key:
                for name in _REAL_ENV_KEYS:
                    try:
                        values[name] = str(winreg.QueryValueEx(key, name)[0])
                    except OSError:
                        continue
        except OSError:
            return {}
        return values
    try:
        import pwd  # noqa: PLC0415

        return {"HOME": pwd.getpwuid(os.getuid()).pw_dir}
    except (ImportError, KeyError, OSError):
        return {}


def _apply_user_env(profile: str, temp: str | None, homedrive: str = "", homepath: str = "") -> None:
    os.environ["HOME"] = profile
    if os.name == "nt":
        os.environ["USERPROFILE"] = profile
        if homedrive and homepath:
            os.environ["HOMEDRIVE"] = homedrive
            os.environ["HOMEPATH"] = homepath
        else:
            drive, _, tail = profile.partition(":")
            if tail:
                os.environ["HOMEDRIVE"] = f"{drive}:"
                os.environ["HOMEPATH"] = tail
    if temp:
        os.environ["TEMP"] = temp
        os.environ["TMP"] = temp


def adopt_host_env(host_env: object) -> bool:
    """Take real user locations from the ``host_env`` handshake field.

    Hosts with the ``host_env`` capability hand a host_driver plugin its real
    home, temp and PATH in ``plugin.init``. That replaces the registry
    recovery in :func:`_adopt_real_home`, which stays only for older hosts.
    The PATH is kept aside in ``RDM_HOST_PATH`` for host-tool lookups; the
    process PATH itself stays the sandbox one.
    """
    global _host_env_adopted
    if not isinstance(host_env, dict) or not host_env.get("home"):
        return False
    _apply_user_env(str(host_env["home"]), str(host_env.get("temp") or "") or None)
    if host_env.get("path"):
        os.environ["RDM_HOST_PATH"] = str(host_env["path"])
    _host_env_adopted = True
    return True


def _adopt_real_home() -> None:
    """Restore the real user home and temp before rdm resolves its paths.

    The Stitch host spawns plugin children with a sandbox-scoped
    ``USERPROFILE``/``HOME``/``TEMP``; rdm resolves profiles
    (``~/.devbox/projects``) relative to ``Path.home()`` and events, pidfiles
    and log sources relative to the scoped temp, so under the sandbox the
    real stack is invisible and stop actions are no-ops.  Recover the real
    values from the OS (registry on Windows, passwd on POSIX).  The host
    scopes HOME/USERPROFILE for every plugin; ``host_driver`` opens only the
    real TEMP/TMP, never the profile, so this recovery always runs.
    """
    if _host_env_adopted:
        return
    real = _real_user_env()
    profile = real.get("USERPROFILE") or real.get("HOME")
    if not profile or Path(profile) == Path.home():
        return
    temp = (real.get("TEMP") or real.get("TMP")) if os.name == "nt" else None
    _apply_user_env(profile, temp, real.get("HOMEDRIVE", ""), real.get("HOMEPATH", ""))


def _rdm() -> Any:
    """Lazily import the rdm package; raise a clear error when unavailable."""
    global _rd
    if _rd is None:
        _adopt_real_home()
        try:
            import rdm  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "rdm core not importable from the devbox repo checkout"
            ) from exc
        _rd = True
    import rdm.cli  # noqa: PLC0415
    import rdm.prompt  # noqa: PLC0415
    import rdm.ui.api  # noqa: PLC0415

    return rdm


def health_check() -> dict[str, Any]:
    """Cheap liveness probe: rdm importable, active profile, stack hint."""
    try:
        rdm = _rdm()
        env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    except Exception as exc:  # noqa: BLE001 - health must never raise
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "active_profile": env_map.get("ACTIVE_PROFILE", ""),
        "repo": str(_REPO_ROOT),
    }


def status() -> dict[str, Any]:
    rdm = _rdm()
    payload = rdm.ui.api.build_status(0)
    payload.pop("env", None)
    return payload


def _iso(ts: object) -> str:
    if isinstance(ts, int | float) and not isinstance(ts, bool):
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return str(ts) if ts else ""


def _port_card(card_id: str, state: object) -> tuple[str, str, str, str, str | None]:
    if state is None:
        return (card_id, card_id, "off", "warn", None)
    up = bool(state)
    return (
        card_id,
        card_id,
        "up" if up else "down",
        "ok" if up else "down",
        None if up else f"stitch-devbox.hint.{card_id}",
    )


def _runner_card(ports: dict[str, Any], runner_port: int | None) -> tuple[str, str, str, str, str | None]:
    if runner_port is None:
        return ("runner", "runner", "off", "ok", None)
    if ports.get("runner"):
        return ("runner", "runner", "up", "ok", None)
    return ("runner", "runner", "down", "down", "stitch-devbox.hint.runner")


def _gateway_block(payload: dict[str, Any]) -> dict[str, Any]:
    rdm = _rdm()
    env_map = payload.get("env", {}) or {}
    ports = payload.get("ports", {}) or {}
    profile = _load_profile(env_map)
    exposed = profile.exposed_mcps if profile is not None else ()
    enabled = bool(exposed)
    gateway_events = [event for event in rdm.ui.api.read_events() if event.get("kind") == "gateway"]
    return {
        "enabled": enabled,
        "up": enabled and bool(ports.get("gateway")),
        "port": rdm.tokens.gateway_port_for(profile) if profile is not None else None,
        "calls": len(gateway_events),
        "errors": sum(1 for event in gateway_events if event.get("status") == "error"),
        "exposed_mcps": [
            {"name": mcp.name, "mode": mcp.mode, "tools": list(mcp.tool_allow)} for mcp in exposed
        ],
    }


def overview() -> dict[str, Any]:
    """Vitals cards plus the gateway block for the frozen overview contract."""
    rdm = _rdm()
    payload = rdm.ui.api.build_status(0)
    env_map = payload.get("env", {}) or {}
    ports = payload.get("ports", {}) or {}
    host_services = payload.get("host_services") or {}
    updated_at = datetime.now(timezone.utc).isoformat()
    profile = env_map.get("ACTIVE_PROFILE", "")
    profile_loaded = _load_profile(env_map)
    alive = int(host_services.get("alive", 0))
    recorded = int(host_services.get("recorded", 0))
    services_down = recorded > 0 and alive == 0
    cards = [
        (
            "profile",
            "profile",
            profile or "—",
            "ok" if profile_loaded is not None else "warn",
            None if profile_loaded is not None else "stitch-devbox.hint.profile",
        ),
        _port_card("ingress", ports.get("ingress")),
        _port_card("bridge", ports.get("bridge")),
        _runner_card(ports, rdm.cli._runner_port(env_map)),
        (
            "watchdog",
            "watchdog",
            "on" if payload.get("watchdog") else "off",
            "ok" if payload.get("watchdog") else "warn",
            None if payload.get("watchdog") else "stitch-devbox.hint.watchdog",
        ),
        (
            "host_services",
            "hostServices",
            f"{alive}/{recorded}",
            "warn" if services_down else "ok",
            "stitch-devbox.hint.hostServices" if services_down else None,
        ),
    ]
    rows: list[dict[str, Any]] = []
    for card_id, title_key, value, tone, hint in cards:
        row: dict[str, Any] = {
            "id": card_id,
            "title": f"stitch-devbox.card.{title_key}",
            "value": value,
            "tone": tone,
            "updatedAt": updated_at,
        }
        if hint is not None:
            row["hint"] = hint
        rows.append(row)
    return {"cards": rows, "gateway": _gateway_block(payload)}


def jobs() -> dict[str, Any]:
    return _rdm().ui.api.jobs_payload()


def env_get() -> dict[str, Any]:
    return _rdm().ui.api.env_entries_payload()


def env_set(patch: dict[str, Any]) -> dict[str, Any]:
    return _rdm().ui.api.env_apply_patch(patch)


def permissions() -> dict[str, Any]:
    return _rdm().ui.api.permissions_payload()


def exposure() -> dict[str, Any]:
    payload = _rdm().ui.api.exposure_payload()
    return payload if payload is not None else {"profile": None}


def diff() -> dict[str, Any]:
    return _rdm().ui.api.diff_payload()


def manifest() -> dict[str, Any]:
    payload = _rdm().ui.api.read_json(_rdm().cli.MANIFEST_PATH)
    return payload if isinstance(payload, dict) else {}


def events_tail(limit: int = 50) -> list[dict[str, Any]]:
    events = _rdm().ui.api.read_events()
    return events[-max(1, min(int(limit), 500)):]


def logs(source: str = "", filter: str = "", limit: int = 80) -> dict[str, Any]:  # noqa: A002
    entries = _rdm().ui.api.collect_logs(source, filter.lower())
    grouped: dict[str, list[str]] = {}
    files: dict[str, list[str]] = {}
    for entry in entries:
        name = str(entry["source"])
        grouped.setdefault(name, []).extend(str(line) for line in entry["lines"])
        file = str(entry.get("file", ""))
        if file and file not in files.setdefault(name, []):
            files[name].append(file)
    bounded = max(1, min(int(limit), 500))
    return {
        "sources": [
            {"name": name, "files": files.get(name, []), "lines": lines[-bounded:]}
            for name, lines in grouped.items()
        ]
    }


def logs_text(limit: int = 80) -> dict[str, Any]:
    """Markdown block: tail of every log source, for the page."""
    entries = _rdm().ui.api.collect_logs("", "")
    lines: list[str] = []
    for entry in entries[-max(1, min(int(limit), 300)):]:
        lines.append(f"**{entry['source']} — {entry['file']}**")
        lines.append("```")
        lines.extend(str(line) for line in entry["lines"][-40:])
        lines.append("```")
    return {"text": "\n".join(lines) if lines else "stitch-devbox.logsEmpty"}


def profiles_list() -> list[dict[str, Any]]:
    rdm = _rdm()
    active = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map().get("ACTIVE_PROFILE", "")
    rows = []
    for name in rdm.profiles.available():
        row: dict[str, Any] = {
            "name": name,
            "mode": "?",
            "project_dir": "",
            "active": name == active,
            "git_placeholder": False,
        }
        path = rdm.profiles.find(name)
        if path is not None:
            try:
                profile = rdm.profiles.load(path)
            except (ValueError, OSError):
                pass
            else:
                row["mode"] = profile.mode
                row["project_dir"] = profile.project_dir
                row["git_placeholder"] = profile.git_email.endswith("@devbox.local")
        rows.append(row)
    return rows


def profile_get(name: str) -> dict[str, Any]:
    rdm = _rdm()
    path = rdm.profiles.find(name)
    if path is None:
        raise ValueError(f"profile not found: {name}")
    try:
        json_text = path.read_text(encoding="utf-8")
    except OSError:
        raise ValueError(f"profile unreadable: {name}") from None
    try:
        data = json.loads(json_text)
    except ValueError as exc:
        return {
            "json": json_text,
            "valid": False,
            "errors": [f"json: {exc}"],
            "git_placeholder": False,
        }
    if not isinstance(data, dict):
        return {
            "json": json_text,
            "valid": False,
            "errors": ["json: expected an object"],
            "git_placeholder": False,
        }
    git_placeholder = isinstance(data.get("git_email"), str) and data["git_email"].endswith(
        "@devbox.local"
    )
    try:
        problems = [
            problem
            for problem in rdm.profiles.validate(rdm.profiles.load(path))
            if not problem.startswith("WARN")
        ]
    except ValueError as exc:
        return {
            "json": json_text,
            "valid": False,
            "errors": [str(exc)],
            "git_placeholder": git_placeholder,
        }
    return {
        "json": json_text,
        "valid": not problems,
        "errors": problems,
        "git_placeholder": git_placeholder,
    }


def mcp_candidates(name: str = "") -> dict[str, Any]:
    rdm = _rdm()
    target = str(name or "").strip()
    if target:
        path = rdm.profiles.find(target)
        if path is None:
            return {"profile": target, "candidates": [], "error": "profile not found"}
        try:
            profile = rdm.profiles.load(path)
        except (ValueError, OSError) as exc:
            return {"profile": target, "candidates": [], "error": str(exc)}
    else:
        env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
        target = str(env_map.get("ACTIVE_PROFILE", ""))
        profile = _load_profile(env_map)
        if profile is None:
            return {"profile": target, "candidates": [], "error": "no active profile"}
    from rdm.gateway import snapshot  # noqa: PLC0415

    try:
        rows = snapshot.candidates(profile)
    except snapshot.GatewaySnapshotError as exc:
        return {"profile": target, "candidates": [], "error": str(exc)}
    from urllib.parse import urlsplit, urlunsplit  # noqa: PLC0415

    from rdm.redact import redact_argv, redact_text  # noqa: PLC0415

    # snapshot.candidates нужен рендеру в сыром виде — маскируем только на RPC-границе:
    # в command args могут лежать ключи (--token X), в url — креды
    safe_rows = []
    for row in rows:
        row = dict(row)
        if isinstance(row.get("command"), list):
            row["command"] = redact_argv([str(part) for part in row["command"]])
        if isinstance(row.get("url"), str):
            # userinfo-креды (user:pass@) не ловит keyword-регекс — срезаем явно
            parts = urlsplit(row["url"])
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            row["url"] = redact_text(urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment)))
        if isinstance(row.get("error"), str):
            row["error"] = redact_text(row["error"])
        safe_rows.append(row)
    return {"profile": target, "candidates": safe_rows}


def _git_config_value(key: str, project_dir: str = "", scope: str = "") -> str:
    args = ["git"]
    target = Path(project_dir).expanduser() if project_dir else None
    if target is not None and target.is_dir():
        args += ["-C", str(target)]
    args.append("config")
    if scope:
        args.append(f"--{scope}")
    args += ["--get", key]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _git_identity(project_dir: str = "") -> tuple[str, str, str]:
    for scope in ("local", "global"):
        name = _git_config_value("user.name", project_dir, scope)
        email = _git_config_value("user.email", project_dir, scope)
        if name and email:
            return name, email, scope
    return "", "", "none"


def folder_check(path: str) -> dict[str, Any]:
    target = Path(path).expanduser()
    return {"exists": target.is_dir(), "is_git": (target / ".git").exists()}


def profile_defaults(project_dir: str = "") -> dict[str, Any]:
    name, email, source = _git_identity(project_dir)
    return {"git_name": name, "git_email": email, "git_source": source}


_DETECT_CHILD_LIMIT = 20
_DETECT_STACK_LIMIT = 8
_MAX_JSON_BYTES = 2 * 1024 * 1024
_SKIP_DIRS = ("node_modules", "dist", "build", "target", "vendor", ".git")
_WORKSPACE_DIRS = ("packages", "apps", "services", "modules", "crates")


def _normalize_dir(path: str) -> str:
    target = Path(path).expanduser()
    try:
        resolved = target.resolve(strict=False)
    except OSError:
        resolved = target
    return str(resolved).replace("\\", "/")


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > _MAX_JSON_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_git_repo(target: Path) -> bool:
    if (target / ".git").exists():
        return True
    try:
        result = subprocess.run(
            [_rdm().runtime._host_bin("git") or "git", "-C", str(target), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _node_stack(root: Path) -> dict[str, Any] | None:
    manifest = root / "package.json"
    if not manifest.exists():
        return None
    package = _read_json_file(manifest)
    deps: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies"):
        block = package.get(key)
        if isinstance(block, dict):
            deps.update(block)
    markers = ["package.json"]
    if "vite" in deps or (root / "vite.config.ts").exists() or (root / "vite.config.js").exists():
        return {"id": "vite", "markers": markers, "port": 5173, "toolchain": ""}
    if "next" in deps:
        return {"id": "next", "markers": markers, "port": 3000, "toolchain": ""}
    if "@angular/core" in deps:
        return {"id": "angular", "markers": markers, "port": 4200, "toolchain": ""}
    if "react-scripts" in deps:
        return {"id": "cra", "markers": markers, "port": 3000, "toolchain": ""}
    return {"id": "node", "markers": markers, "port": 3000, "toolchain": ""}


def _stack_candidates(root: Path) -> list[dict[str, Any]]:
    stacks: list[dict[str, Any]] = []
    node = _node_stack(root)
    if node is not None:
        stacks.append(node)
    java_markers = [
        name for name in ("pom.xml", "build.gradle", "build.gradle.kts", "gradlew") if (root / name).exists()
    ]
    if java_markers:
        stacks.append({"id": "java", "markers": java_markers[:1], "port": 8080, "toolchain": "java21"})
    if (root / "pubspec.yaml").exists():
        stacks.append({"id": "flutter", "markers": ["pubspec.yaml"], "port": 8080, "toolchain": "flutter"})
    python_markers = [name for name in ("pyproject.toml", "requirements.txt") if (root / name).exists()]
    if python_markers:
        stacks.append({"id": "python", "markers": python_markers[:1], "port": 8000, "toolchain": ""})
    if (root / "go.mod").exists():
        stacks.append({"id": "go", "markers": ["go.mod"], "port": 8080, "toolchain": ""})
    if (root / "Cargo.toml").exists():
        stacks.append({"id": "rust", "markers": ["Cargo.toml"], "port": 0, "toolchain": ""})
    if (root / "composer.json").exists():
        stacks.append({"id": "php", "markers": ["composer.json"], "port": 8000, "toolchain": ""})
    if any(root.glob("*.csproj")) or any(root.glob("*.sln")):
        stacks.append({"id": "dotnet", "markers": ["*.csproj"], "port": 5000, "toolchain": ""})
    return stacks


def _child_dirs(root: Path) -> list[Path]:
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    dirs: list[Path] = []
    for entry in entries:
        if len(dirs) >= _DETECT_CHILD_LIMIT:
            break
        if entry.name.startswith(".") or entry.name in _SKIP_DIRS:
            continue
        try:
            if entry.is_dir():
                dirs.append(entry)
        except OSError:
            continue
    return dirs


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def profile_detect(path: str = "") -> dict[str, Any]:
    raw = str(path or "").strip()
    requested = Path(raw).expanduser() if raw else None
    relative = requested is not None and not requested.is_absolute()
    normalized = _normalize_dir(raw) if raw and not relative else ""
    target = Path(normalized) if normalized else None
    root_like = bool(
        target is not None and (target == Path(target.anchor) or len(target.parts) < 2)
    )
    exists = bool(target is not None and not root_like and target.is_dir())
    is_git = bool(exists and target is not None and _is_git_repo(target))
    result: dict[str, Any] = {
        "path": normalized,
        "exists": exists,
        "is_git": is_git,
        "name": target.name if target is not None else "",
        "stacks": [],
        "suggested": None,
        "provenance": {},
        "warnings": [],
        "port_conflicts": [],
        "requires_choice": False,
    }
    if target is None or not exists:
        result["warnings"].append({"code": "not_absolute" if relative else "missing"})
        return result
    stacks = list(_stack_candidates(target))
    for child in _child_dirs(target):
        for stack in _stack_candidates(child):
            stacks.append({**stack, "subdir": child.name})
        if child.name in _WORKSPACE_DIRS:
            for nested in _child_dirs(child):
                for stack in _stack_candidates(nested):
                    stacks.append({**stack, "subdir": f"{child.name}/{nested.name}"})
    result["stacks"] = stacks[:_DETECT_STACK_LIMIT]
    result["requires_choice"] = len(stacks) > 1
    primary = next((stack for stack in stacks if not stack.get("subdir")), stacks[0] if stacks else None)
    git_name, git_email, git_source = _git_identity(normalized)
    suggested: dict[str, Any] = {"project_dir": normalized, "mode": "standard"}
    if git_name:
        suggested["git_name"] = git_name
    if git_email:
        suggested["git_email"] = git_email
    if primary is not None:
        if primary["toolchain"]:
            suggested["toolchain"] = primary["toolchain"]
        if primary["port"]:
            suggested["ui_port"] = primary["port"]
            suggested["allowed_ports"] = [primary["port"]]
    result["suggested"] = suggested
    result["provenance"] = {
        "git": git_source,
        "toolchain": "detected" if primary is not None and primary["toolchain"] else "none",
        "ui_port": "detected" if primary is not None and primary["port"] else "none",
    }
    if len(stacks) > 1:
        result["warnings"].append(
            {
                "code": "monorepo",
                "stacks": [
                    f"{stack['subdir']}/{stack['id']}" if stack.get("subdir") else stack["id"]
                    for stack in stacks
                ],
            }
        )
    if not stacks:
        result["warnings"].append({"code": "no_stack"})
    if not is_git:
        result["warnings"].append({"code": "not_git"})
    if primary is not None and primary["port"] and _port_in_use(primary["port"]):
        result["port_conflicts"].append({"port": primary["port"]})
    return result


def _previous_exposed(rdm: Any, path: Path) -> tuple[Any, ...] | None:
    try:
        return rdm.profiles.load(path).exposed_mcps
    except (OSError, ValueError):
        return None


def _refresh_manifest_if_active(rdm: Any, name: str) -> None:
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    if env_map.get("ACTIVE_PROFILE") == name:
        rdm.cli._refresh_manifest_from_env()


def _norm_profile_key(key: object) -> str:
    """Та же ASCII-нормализация, что в rdm.profiles._norm (без Unicode-обхода)."""
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _host_access_value(data: dict[str, Any]) -> tuple[bool, str]:
    found = False
    value = "off"
    for key, raw in data.items():
        if _norm_profile_key(key) == "hostaccess":
            found = True
            value = str(raw or "off").lower()
    return found, value


def _host_shell_value(data: dict[str, Any]) -> tuple[bool, bool]:
    found = False
    value = False
    for key, raw in data.items():
        if _norm_profile_key(key) == "hostshellenabled":
            found = True
            value = raw is True
    return found, value


def _raw_profile_host_shell(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return _host_shell_value(data)[1]


def _raw_profile_host_access(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "off"
    if not isinstance(data, dict):
        return "off"
    return _host_access_value(data)[1]


def profile_put(name: str, json_text: str) -> dict[str, Any]:
    rdm = _rdm()
    if not name or not rdm.cli._NAME_RE.fullmatch(name):
        raise ValueError(f"invalid profile name: {name!r}")
    path = rdm.profiles.find(name)
    existed = path is not None
    if path is None:
        path = rdm.profiles.new_path(name)
    try:
        data = json.loads(json_text)
    except ValueError as exc:
        return {"valid": False, "errors": [f"json: {exc}"]}
    if not isinstance(data, dict):
        return {"valid": False, "errors": ["json: expected an object"]}
    has_host_access, incoming = _host_access_value(data)
    if has_host_access:
        current = _raw_profile_host_access(path) if existed else "off"
        if incoming != current:
            return {
                "valid": False,
                "errors": [
                    "host_access изменяется только через host_access_enable/host_access_disable; "
                    "generic profile_put для этого поля запрещён"
                ],
            }
    has_host_shell, incoming_shell = _host_shell_value(data)
    if has_host_shell:
        current_shell = _raw_profile_host_shell(path) if existed else False
        if incoming_shell != current_shell:
            return {
                "valid": False,
                "errors": [
                    "host_shell_enabled изменяется только ручной правкой JSON-профиля оператором; "
                    "generic profile_put для этого поля запрещён"
                ],
            }
    if not data.get("git_name") or not data.get("git_email"):
        fallback_name, fallback_email, _ = _git_identity(str(data.get("project_dir") or ""))
        if not data.get("git_name"):
            data["git_name"] = fallback_name or name
        if not data.get("git_email") and fallback_email:
            data["git_email"] = fallback_email
    try:
        new_profile = rdm.profiles._build(rdm.profiles._fields(data, rdm.profiles._TOP_KEYS, "profile"))
    except ValueError as exc:
        return {"valid": False, "errors": str(exc).split("; ")}
    problems = [problem for problem in rdm.profiles.validate(new_profile) if not problem.startswith("WARN")]
    if problems:
        return {"valid": False, "errors": problems}
    exposed_changed = new_profile.exposed_mcps != _previous_exposed(rdm, path)
    if exposed_changed and new_profile.exposed_mcps:
        from rdm.gateway import snapshot  # noqa: PLC0415

        try:
            snapshot.save_snapshot(path, new_profile)
        except snapshot.GatewaySnapshotError as exc:
            return {"valid": False, "errors": [str(exc)]}
    try:
        rdm.profiles.write_raw(path, data)
    except ValueError as exc:
        return {"valid": False, "errors": str(exc).split("; ")}
    if exposed_changed:
        _refresh_manifest_if_active(rdm, name)
    return {"valid": True, "errors": []}


def profile_delete(name: str) -> dict[str, Any]:
    rdm = _rdm()
    if not name or not rdm.cli._NAME_RE.fullmatch(name):
        raise ValueError(f"invalid profile name: {name!r}")
    path = rdm.profiles.find(name)
    if path is None:
        raise ValueError(f"profile not found: {name}")
    path.unlink()
    return {"deleted": True}


# RPC-имена в action_status/recent: фронт сравнивает cmd со своими константами
# (MUTATION_CMDS, BUSY_CHIP), а не с именами cli-функций; cockpit пишет в тот же
# журнал третьим набором имён — нормализуем всё к RPC-виду
_CMD_LABELS = {
    "_start": "stack_start",
    "start": "stack_start",
    "_down": "stack_down",
    "down": "stack_down",
    "_full_down": "stack_full_down",
    "full_down": "stack_full_down",
    "_ingress": "ingress_control",
    "ingress": "ingress_control",
    "_watchdog_control": "watchdog_control",
    "watchdog_control": "watchdog_control",
    "_issue_tokens": "issue_tokens",
    "issue_tokens": "issue_tokens",
    "_doctor": "run_doctor",
    "doctor": "run_doctor",
    "run_doctor": "run_doctor",
    "apply_use": "profile_use",
    "use": "profile_use",
    "_stop_host": "stop_host",
    "stop_host": "stop_host",
    "allow_port": "allow_port",
}


def _cmd_label(name: str) -> str:
    return _CMD_LABELS.get(name, name)


def _queue_submit(fn_name: str, *args: Any, payload_key: str = "") -> dict[str, Any]:
    """Enqueue a cockpit CLI callable on the single-flight action queue.

    With ``payload_key`` the runner captures the cli callable's stdout and
    returns it as ``{"exit": rc, payload_key: text}`` — failure output is
    kept too, so the Actions table can show why a command died; the
    ActionQueue stores that dict on the finished action event (redacted,
    size-capped).
    """
    import contextlib
    import io

    global _queue
    rdm = _rdm()
    if _queue is None:
        from rdm.ui import control  # noqa: PLC0415

        _queue = control.ActionQueue()

    fn = getattr(rdm.cli, fn_name)

    def _runner() -> int | dict[str, Any]:
        # cli entry points print human output; keep the RPC stdout clean.
        buffer = io.StringIO()
        rc = 1
        error: BaseException | None = None
        try:
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                rc = int(fn(*args))
        except Exception as exc:  # noqa: BLE001 - re-raised or folded into the payload below
            error = exc
        finally:
            # actions mutate host state; the TTL caches must not keep serving
            # pre-action vitals to the poll loop after the action is done.
            rdm.ui.api.invalidate_status_cache()
        if error is not None:
            if not payload_key:
                # no output channel: let the queue worker record the failure
                raise error
            # keep whatever stdout/stderr was captured before the crash next
            # to a redacted error summary, so the Actions table shows why the
            # command died instead of a bare exit:1.
            detail = f"{type(error).__name__}: {error}"[:200]
            return {"exit": 1, payload_key: buffer.getvalue(), "error": detail}
        if not payload_key:
            return rc
        return {"exit": rc, payload_key: buffer.getvalue()}

    _runner.__name__ = _cmd_label(fn_name)

    action_id = _queue.submit(_runner)
    if action_id is None:
        return {"accepted": False, "reason": "another action is already running"}
    return {"accepted": True, "actionId": action_id}


def _recent_actions() -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for event in events_tail(500):
        if event.get("kind") != "action":
            continue
        action_id = str(event.get("job_id") or "")
        if not action_id:
            continue
        row = rows.get(action_id)
        if row is None:
            row = {"id": action_id, "cmd": _cmd_label(str(event.get("tool") or "")), "status": "started", "startedAt": ""}
            rows[action_id] = row
            order.append(action_id)
        status = str(event.get("status") or "")
        if status == "started":
            row["startedAt"] = _iso(event.get("ts"))
        elif status in ("finished", "interrupted"):
            row["status"] = status
            row["finishedAt"] = _iso(event.get("ts"))
            if event.get("exit") is not None:
                row["exit"] = event.get("exit")
            if event.get("payload") is not None:
                row["payload"] = event.get("payload")
    return [rows[action_id] for action_id in order][-10:]


def action_status() -> dict[str, Any]:
    busy = bool(_queue is not None and _queue.busy())
    payload: dict[str, Any] = {"busy": busy, "recent": _recent_actions()}
    if _queue is not None:
        current = _queue.current()
        if current is not None:
            payload["current"] = current
    try:
        from rdm.events import sink as event_sink  # noqa: PLC0415

        if event_sink.degraded():
            payload["eventsDegraded"] = True
    except Exception:  # noqa: BLE001 - degradation reporting must not break status
        pass
    if _reconcile_error is not None:
        payload["reconcileError"] = _reconcile_error
    return payload


def reconcile_actions() -> dict[str, Any]:
    global _reconcile_error
    try:
        _rdm()
        from rdm.ui import control  # noqa: PLC0415

        interrupted = control.reconcile_open_actions()
    except Exception as exc:  # noqa: BLE001 - reconcile must not break plugin init
        interrupted = 0
        detail = f"{type(exc).__name__}: {exc}"[:200]
        try:
            from rdm.redact import redact_text  # noqa: PLC0415

            detail = redact_text(detail)
        except Exception:  # noqa: BLE001 - redaction is best-effort here
            pass
        _reconcile_error = detail
        _log.warning("action reconciliation failed: %s", detail)
    else:
        _reconcile_error = None
    result: dict[str, Any] = {"interrupted": interrupted}
    if _reconcile_error is not None:
        result["reconcileError"] = _reconcile_error
    return result


def stack_start(name: str = "", preview: bool = False) -> dict[str, Any]:
    return _queue_submit("_start", name or None, bool(preview), payload_key="output")


def stack_down() -> dict[str, Any]:
    return _queue_submit("_down")


def profile_use(name: str) -> dict[str, Any]:
    if not name:
        raise ValueError("name is required")
    return _queue_submit("apply_use", name)


def _active_profile_parts(rdm: Any) -> tuple[dict[str, str], str, Path, Any]:
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    name = str(env_map.get("ACTIVE_PROFILE") or "")
    if not name:
        raise ValueError("нет активного профиля")
    path = rdm.profiles.find(name)
    if path is None:
        raise ValueError(f"profile not found: {name}")
    profile = rdm.cli._load_active_profile(env_map)
    if profile is None:
        raise ValueError(f"profile unreadable: {name}")
    return env_map, name, path, profile


def _write_profile_host_access(path: Path, tier: str) -> None:
    """Точечно меняет host_access в JSON профиля без потери остальных полей.

    Уход с admin на diag/off в ТОЙ ЖЕ записи снимает host_shell_enabled: иначе
    профиль становился невалидным по R46, а profile_put это поле исправлять
    запрещает — kill-switch ловил оператора на ручное редактирование JSON.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"profile unreadable: {path.name}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"profile unreadable: {path.name}")
    for candidate in list(data):
        if _norm_profile_key(candidate) == "hostaccess":
            del data[candidate]
    data["host_access"] = tier
    if tier != "admin":
        for candidate in list(data):
            if _norm_profile_key(candidate) == "hostshellenabled":
                del data[candidate]
    # Kill-switch не должен зависеть от валидности остального профиля, поэтому
    # не profiles.write_raw; но сама запись обязана быть atomic: crash посередине
    # write_text раньше оставлял усечённый JSON и ломал последующий use.
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _ensure_hostmcp_token(rdm: Any, *, rotate: bool = False) -> str:
    env = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE)
    token = env.get("HOSTMCP_TOKEN") or ""
    if rotate or not token:
        token = secrets.token_urlsafe(32)
        env.set("HOSTMCP_TOKEN", token)
        env.write(rdm.cli.ENV_FILE)
    return token


def _hostmcp_port(rdm: Any, profile: Any) -> int:
    return (profile.host_mcp_port if profile else None) or rdm.ports.DEFAULT_HOSTMCP_PORT


def _kill_hostmcp_processes(rdm: Any, port: int) -> list[int]:
    """Делегат procman: lifecycle host-mcp принадлежит rdm.procman."""
    return rdm.procman.kill_hostmcp_processes(port)


def _hostmcp_stopped(rdm: Any, port: int) -> bool:
    """Подтверждение kill-switch: оба служебных порта закрыты, не только kill отправлен."""
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not rdm.netprobe.can_connect(port, timeout=0.3) and not rdm.netprobe.can_connect(port + 1, timeout=0.3):
            return True
        time.sleep(0.1)
    return False


def _host_access_lock(rdm: Any):
    # Тот же lock, что у CLI/watchdog: иначе watchdog может пересоздать host-mcp
    # в окне между kill и записью host_access=off.
    return rdm.hostos.action_lock(rdm.procman.action_lock_path(), timeout=10.0)


def host_access_status() -> dict[str, Any]:
    """Честный статус host-access: auth-proxy и backend проверяются раздельно."""
    rdm = _rdm()
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    profile = rdm.cli._load_active_profile(env_map)
    tier = (profile.host_access if profile else "off") or "off"
    port = _hostmcp_port(rdm, profile)
    proxy_alive = False
    backend_alive = False
    pid = None
    if tier != "off":
        pid = rdm.hostos.find_pid_by_port(port)
        proxy_alive = bool(pid) or rdm.netprobe.can_connect(port, timeout=0.5)
        backend_alive = rdm.netprobe.can_connect(port + 1, timeout=0.5)
    effective = rdm.cli.read_hostmcp_effective_status()
    effective_tier = str(effective.get("tier") or "unknown") if tier != "off" else "off"
    return {
        "tier": tier,
        "effective_tier": effective_tier,
        "degraded": bool(effective.get("degraded")) or (bool(effective) and effective_tier != tier),
        "port": port if tier != "off" else None,
        "alive": proxy_alive and backend_alive,
        "proxy_alive": proxy_alive,
        "backend_alive": backend_alive,
        "pid": pid,
        "endpoint": f"/p/{port}/mcp" if tier != "off" else None,
        "warning": "операции на реальном ПК оператора, без контейнерной изоляции" if tier != "off" else "",
    }


def host_access_restart() -> dict[str, Any]:
    """Синхронный restart включённого host-mcp с readiness verification."""
    rdm = _rdm()
    _, name, _, profile = _active_profile_parts(rdm)
    tier = (profile.host_access if profile else "off") or "off"
    if tier == "off":
        return {
            "accepted": False,
            "restarted": False,
            "reason": "host_access=off; restart отклонён, используй host_access_enable",
        }
    port = _hostmcp_port(rdm, profile)
    with _host_access_lock(rdm):
        applied = rdm.cli.apply_host_access_fast(name, verify_timeout=15.0)
    return {
        "accepted": bool(applied.get("ok")),
        "restarted": bool(applied.get("ok")),
        "port": port,
        "ready": bool(applied.get("ready")),
        "error": applied.get("error") or "",
        "note": "kill→spawn→readiness выполнен синхронно; fire-and-forget restart убран",
    }


def host_access_disable() -> dict[str, Any]:
    """Kill-switch: off+kill+rotate и синхронный refresh env/manifest/ingress."""
    rdm = _rdm()
    _, name, path, profile = _active_profile_parts(rdm)
    port = _hostmcp_port(rdm, profile)
    with _host_access_lock(rdm):
        # Сначала durable off: даже если kill/rotation упадёт, watchdog не должен
        # реанимировать surface. Затем kill, ротация bearer и единый fast-pipeline:
        # SELF_AUTHED_PORTS пересчитывается, ingress перезапускается, manifest
        # перестаёт рекламировать host_access.
        _write_profile_host_access(path, "off")
        killed = _kill_hostmcp_processes(rdm, port)
        token = _ensure_hostmcp_token(rdm, rotate=True)
        applied = rdm.cli.apply_host_access_fast(name, verify_timeout=3.0)
        stopped = bool(applied.get("verified_stopped"))
    ok = stopped and bool(applied.get("ok"))
    return {
        "accepted": ok,
        "disabled": True,
        "profile": name,
        "killed": killed,
        "port": port,
        "token_rotated": bool(token),
        "verified_stopped": stopped,
        "ingress_refreshed": True,
        "manifest_refreshed": True,
        "error": applied.get("error") or "",
        "warning": "" if ok else "host-mcp всё ещё отвечает или cleanup завершился с ошибкой; профиль off и токен ротирован",
        "note": "host_access=off записан; watchdog не должен восстановить host-mcp, stray reconcile активен",
    }


def host_access_kill() -> dict[str, Any]:
    """Backward-compatible alias старого kill-switch: теперь это полное disable."""
    return host_access_disable()


def host_access_enable(tier: str, confirm: bool = False) -> dict[str, Any]:
    """Официальный enable-flow: preflight, kill old tier, profile+token, fast apply.

    Docker/toolbox здесь сознательно не provisioning'ится: host-access живёт на
    hostmcp pair + ingress refresh и обязан работать на машине без Docker.
    """
    normalized = str(tier or "").strip().lower()
    if normalized not in ("off", "diag", "admin"):
        raise ValueError("tier must be one of: off, diag, admin")
    if normalized == "admin" and confirm is not True:
        return {
            "accepted": False,
            "reason": "admin tier requires explicit confirm=true in the request",
        }
    if normalized == "off":
        result = host_access_disable()
        result["tier"] = "off"
        return result
    if sys.platform != "win32":
        return {"accepted": False, "reason": "host-access enable поддерживается только на Windows; профиль не изменён"}
    rdm = _rdm()
    _, name, path, profile = _active_profile_parts(rdm)
    previous_tier = ((profile.host_access if profile else "off") or "off").lower()
    port = _hostmcp_port(rdm, profile)
    with _host_access_lock(rdm):
        # preflight тоже внутри lifecycle-lock: иначе чужой процесс мог занять
        # порт между проверкой и записью профиля.
        blockers = rdm.cli._hostmcp_preflight(port)
        if blockers:
            return {"accepted": False, "reason": "; ".join(blockers), "profile_changed": False}
        rotate = previous_tier != normalized
        if rotate:
            # Старый privilege boundary умирает до записи нового tier: при сбое
            # apply не остаётся живой backend со старым token/capabilities.
            # Exact-marker stray scan закрывает смену host_mcp_port/crash-mid-restart,
            # когда процесс уже не числится в pid-file и не держит текущий порт.
            rdm.procman.retire_hostmcp_entries(name)
            _kill_hostmcp_processes(rdm, port)
            rdm.procman.kill_stray_hostmcp_processes()
        _write_profile_host_access(path, normalized)
        # Любая смена tier — смена privilege boundary: bearer ротируется, чтобы
        # diag-токен не продолжал жить после повышения/понижения полномочий.
        token = _ensure_hostmcp_token(rdm, rotate=rotate)
        applied = rdm.cli.apply_host_access_fast(name, verify_timeout=15.0)
        rollback: dict[str, Any] = {}
        if not applied.get("ok"):
            rollback = rdm.cli._rollback_host_access(name, path, previous_tier)
    ok = bool(applied.get("ok"))
    result: dict[str, Any] = {
        "accepted": ok,
        "enabled": ok,
        "tier": normalized,
        "profile": name,
        "profile_changed": True,
        "token_rotated": rotate and bool(token),
        "ready": bool(applied.get("ready")),
        "report": applied.get("report") or [],
    }
    if not ok:
        result.update(
            {
                "error": applied.get("error") or "host-access apply failed",
                "rollback_tier": previous_tier,
                "rollback_ok": bool(rollback.get("ok")),
                "rollback_forced_off": bool(rollback.get("forced_off")),
                "warning": "enable failed; профиль откачен к предыдущему tier или hostmcp hard-killed с forced off",
            }
        )
    return result


def stop_host() -> dict[str, Any]:
    return _queue_submit("_stop_host")


def cockpit_open() -> dict[str, Any]:
    rdm = _rdm()
    from rdm.ui import auth  # noqa: PLC0415

    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    rdm.procman.start_ui(env_map, rdm.cli.HOME_DIR)
    deadline = time.monotonic() + _COCKPIT_WAIT_SECONDS
    while not rdm.netprobe.can_connect(rdm.ports.COCKPIT_PORT):
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"cockpit did not start on 127.0.0.1:{rdm.ports.COCKPIT_PORT}"
            )
        time.sleep(0.2)
    token = auth.write_bootstrap()
    url = f"http://127.0.0.1:{rdm.ports.COCKPIT_PORT}/?t={token}"
    # cockpit_open синхронный и не проходит через очередь — эмитим событие
    # вручную, иначе ui-наблюдатели recent[].cmd === 'cockpit_open' мёртвы
    try:
        from rdm.events import sink  # noqa: PLC0415

        sink.emit(
            {
                "kind": "action",
                "job_id": f"cockpit-{int(time.time())}",
                "tool": "cockpit_open",
                "status": "finished",
                "exit": 0,
                "payload": {"url": url},
            }
        )
    except Exception:
        pass
    return {"url": url}


def ingress_control(action: str = "up") -> dict[str, Any]:
    normalized = _INGRESS_ACTIONS.get(str(action))
    if normalized is None:
        raise ValueError(f"unknown ingress action: {action!r}")
    return _queue_submit("_ingress", normalized)


def watchdog_control(action: str = "start") -> dict[str, Any]:
    if str(action) not in ("start", "stop"):
        raise ValueError(f"unknown watchdog action: {action!r}")
    if str(action) == "stop":
        return _queue_submit("_watchdog_control", "stop")
    # start must stay synchronous: the UI toasts accepted=False from the RPC result itself
    rdm = _rdm()
    ports = rdm.ui.api.build_status(0).get("ports") or {}
    if not any(ports.get(key) for key in ("ingress", "bridge", "runner")):
        return {
            "accepted": False,
            "reason": "watchdog cannot run while the devbox stack is down; raise the project stack first",
        }
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    rdm.procman.start_watchdog(env_map, rdm.cli.HOME_DIR)
    time.sleep(_WATCHDOG_START_GRACE_SECONDS)
    if not rdm.ui.api.build_status(0).get("watchdog"):
        rdm.procman.stop_watchdog()
        return {
            "accepted": False,
            "reason": "watchdog did not stay running; check rdm-watchdog logs and retry",
        }
    return {"accepted": True}


def stack_full_down() -> dict[str, Any]:
    return _queue_submit("_full_down")


def issue_tokens() -> dict[str, Any]:
    return _queue_submit("_issue_tokens", payload_key="chatBlock")


def run_doctor() -> dict[str, Any]:
    return _queue_submit("_doctor", payload_key="report")


def handoff_block(reveal: bool = False) -> dict[str, Any]:
    rdm = _rdm()
    full = bool(reveal)
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    block = rdm.tokens.chat_block(
        env_map,
        rdm.netprobe.issued_url(env_map, rdm.cli.COMPOSE_FILE),
        full,
        preview_url=env_map.get("PUBLIC_PREVIEW_URL", ""),
        runner_port=rdm.cli._runner_port(env_map),
        self_authed_ports=rdm.cli._self_authed_ports(env_map),
        gateway_port=rdm.cli._gateway_port(env_map),
    )
    return {"block": block, "masked": not full}


def _load_profile(env_map: dict[str, Any]) -> Any:
    rdm = _rdm()
    name = env_map.get("ACTIVE_PROFILE", "")
    path = rdm.profiles.find(name) if name else None
    if path is None:
        return None
    try:
        return rdm.profiles.load(path)
    except (ValueError, OSError):
        return None


def _active_profile_context(env_map: dict[str, Any]) -> dict[str, str] | None:
    profile = _load_profile(env_map)
    if profile is None:
        return None
    return {"project_dir": profile.project_dir, "mode": profile.mode, "toolchain": profile.toolchain}


def _gateway_mcps(
    env_map: dict[str, Any], gateway_port: int | None
) -> tuple[tuple[str, str, tuple[str, ...]], ...] | None:
    if gateway_port is None:
        return None
    profile = _load_profile(env_map)
    if profile is None:
        return None
    return tuple((mcp.name, mcp.mode, mcp.tool_allow) for mcp in profile.exposed_mcps)


def agent_prompt(
    task: str = "", acceptance: str = "", reveal: bool = False, client: str = "universal"
) -> dict[str, Any]:
    rdm = _rdm()
    full = bool(reveal)
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    ingress_url = rdm.netprobe.issued_url(env_map, rdm.cli.COMPOSE_FILE)
    gateway_port = rdm.cli._gateway_port(env_map)
    hostmcp_port, hostmcp_tier = rdm.cli._hostmcp_access(env_map)
    prompt_text = rdm.prompt.compose_prompt(
        env_map,
        ingress_url,
        env_map.get("PUBLIC_PREVIEW_URL", ""),
        rdm.cli._runner_port(env_map),
        rdm.cli._self_authed_ports(env_map),
        _active_profile_context(env_map),
        task,
        acceptance,
        full,
        client,
        gateway_port=gateway_port,
        gateway_mcps=_gateway_mcps(env_map, gateway_port),
        hostmcp_port=hostmcp_port,
        hostmcp_tier=hostmcp_tier,
    )
    ports = rdm.ui.api.build_status(0).get("ports", {}) or {}
    runner_port = rdm.cli._runner_port(env_map)
    ready = {
        "profile": _load_profile(env_map) is not None,
        "bridge": bool(ports.get("bridge")),
        # the ingress port probe only sees the local proxy; the agent needs the public tunnel URL
        "ingress": bool(ports.get("ingress")) and bool(ingress_url),
        "runner": "off" if runner_port is None else ("up" if ports.get("runner") else "down"),
        "gateway": gateway_port is not None and bool(ports.get("gateway")),
    }
    connection = rdm.prompt.connection_payload(
        env_map,
        ingress_url,
        full,
        runner_port=rdm.cli._runner_port(env_map),
        gateway_port=gateway_port,
        hostmcp_port=hostmcp_port,
        hostmcp_tier=hostmcp_tier,
    )
    return {"prompt": prompt_text, "masked": not full, "ready": ready, "connection": connection}


def connection_check() -> dict[str, Any]:
    """Probe the public bridge endpoint end-to-end: initialize + tools/list."""
    rdm = _rdm()
    env_map = rdm.envfile.EnvFile.load(rdm.cli.ENV_FILE).as_map()
    mode = (env_map.get("INGRESS_MODE") or "auto").strip().lower()
    ingress_url = rdm.netprobe.issued_url(env_map, rdm.cli.COMPOSE_FILE)
    if not ingress_url:
        return {"ok": False, "mode": mode, "error": f"{mode}: ingress URL unknown"}
    detected = mode
    if mode == "auto":
        public = (env_map.get("PUBLIC_URL") or "").strip()
        if public and ingress_url == public:
            detected = "manual"
        elif ingress_url:
            detected = "relay"
        else:
            detected = "auto"
    url = f"{ingress_url}/p/{rdm.profiles.BRIDGE_PORT}/mcp"
    token = env_map.get("MCP_BEARER_TOKEN", "")
    if not token:
        return {"ok": False, "mode": detected, "url": url, "error": "MCP_BEARER_TOKEN empty"}
    result = {**_probe_bridge(url, token), "mode": detected}
    # префлайт advertised-роутов: бридж жив ≠ манифест жив (зомби-прокси
    # отдаёт 404 именно на /p/9000). PUBLIC_URL — браузерный вход; его
    # 530/404 надо показать, а не молча отдать в хэндофф
    ingress_token = env_map.get("INGRESS_TOKEN", "")
    manifest_url = f"{ingress_url}/p/9000/manifest.json"
    result["manifest_url"] = manifest_url
    result["manifest_status"] = _probe_status(manifest_url, ingress_token)
    public = (env_map.get("PUBLIC_URL") or "").strip()
    if public and public.rstrip("/") != ingress_url.rstrip("/"):
        result["public_url"] = public
        result["public_status"] = _probe_status(
            f"{public.rstrip('/')}/p/9000/manifest.json", ingress_token
        )
    return result


_DIRECT_OPENER = None


def _direct_opener():
    """Opener without the system proxy: probes measure the public tunnel
    path, and a broken machine-local proxy must not stall the RPC loop."""
    global _DIRECT_OPENER
    if _DIRECT_OPENER is None:
        import urllib.request

        _DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _DIRECT_OPENER


def _probe_status(url: str, token: str) -> int:
    """HTTP-статус GET через туннель: 200/401/403/404, 0 — сеть/таймаут."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "bypass-tunnel-reminder": "true",
        },
        method="GET",
    )
    try:
        with _direct_opener().open(request, timeout=3) as response:
            response.read(1)
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError, ValueError):
        return 0


def _probe_bridge(url: str, token: str) -> dict[str, Any]:
    import urllib.error
    import urllib.request

    started = time.monotonic()

    def parse_body(content_type: str, body: str) -> dict[str, Any]:
        # streamable-http мост отвечает text/event-stream — берём последний data-кадр
        if "text/event-stream" in content_type.lower():
            last: dict[str, Any] = {}
            for line in body.splitlines():
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if not chunk or chunk == "[DONE]":
                    continue
                try:
                    parsed = json.loads(chunk)
                except ValueError:
                    continue
                if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                    last = parsed
            return last
        parsed = json.loads(body) if body.strip() else {}
        return parsed if isinstance(parsed, dict) else {}

    def post(payload: dict[str, Any], session: str | None, *, notify: bool = False) -> dict[str, Any]:
        data = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": "2025-06-18",
        }
        if session:
            headers["Mcp-Session-Id"] = session
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        # бюджет намеренно мал: два POST + запас должны уложиться в 30s кап хоста,
        # иначе на таймауте хост убивает весь плагин-процесс
        with _direct_opener().open(request, timeout=4) as response:
            new_session = response.headers.get("Mcp-Session-Id")
            content_type = response.headers.get("Content-Type", "")
            body = response.read().decode("utf-8", "replace")
        message = parse_body(content_type, body)
        if notify:
            return {"ok": True, "session": new_session}
        rpc_error = message.get("error")
        if not message or rpc_error is not None:
            if isinstance(rpc_error, dict):
                detail = str(rpc_error.get("message") or rpc_error)
            else:
                detail = str(rpc_error or message)
            return {"ok": False, "url": url, "error": f"bad response: {detail[:120]}"}
        return {"ok": True, "session": new_session, "result": message.get("result", {})}

    try:
        init = post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "stitch-connection-check", "version": "1.0"},
                },
            },
            None,
        )
        if not init.get("ok"):
            return init
        session = init.get("session")
        post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session, notify=True)
        tools = post(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session,
        )
        if not tools.get("ok"):
            return tools
        tool_count = len(tools.get("result", {}).get("tools", []))
        server_info = init.get("result", {}).get("serverInfo", {})
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": True,
            "url": url,
            "tools": tool_count,
            "server": str(server_info.get("name", "")),
            "latency_ms": latency_ms,
        }
    except urllib.error.HTTPError as exc:
        return {"ok": False, "url": url, "error": f"HTTP {exc.code}"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "url": url, "error": str(exc)[:120]}


def poll() -> dict[str, Any]:
    """Batch the five page-refresh reads into one RPC round-trip.

    Payload keys mirror the individual commands verbatim; overview's cached
    build_status makes the docker compose ps cost paid once per batch.
    """
    from . import jobcontrol  # noqa: PLC0415 - jobcontrol imports service

    rdm = _rdm()
    try:
        stat = rdm.cli.ENV_FILE.stat()
        # mtime в микросекундах — точность fs и помещается в float53;
        # size добивает узкое окно «две записи в один тик»
        env_version = stat.st_mtime_ns // 1000 * 4096 + stat.st_size
    except OSError:
        env_version = 0
    # BridgeDenied (токен ротирован, бридж ещё не поднялся) не должна хоронить
    # весь poll — фронт умеет деградировать по bridge:"down"/"denied"
    try:
        jobs = jobcontrol.jobs_live()
    except Exception:
        jobs = {"rows": [], "source": "error", "bridge": "down"}
    try:
        permissions = jobcontrol.permissions_pending()
    except Exception:
        permissions = {"rows": [], "source": "error", "bridge": "down"}
    return {
        "overview": overview(),
        "action_status": action_status(),
        "jobs": jobs,
        "permissions": permissions,
        "events": events_tail(100),
        "env_version": env_version,
    }
