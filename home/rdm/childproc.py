"""Общие хелперы спавна детей на Windows: resolve .cmd-шимов, сырая cmdline, скудное окружение."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from pathlib import Path


def shim_cmdline(exe: str, args: list[str]) -> str:
    """Сырая командная строка для cmd-шимов: list2cmdline экранирует наши
    кавычки бэкслешами (\"), и аргумент приходит в .cmd с литеральными
    кавычками; поэтому шимовый путь собираем строкой и квотим сами. `"`/`%`/`!`
    в аргументах уже отклонены _check_cmd_shim, внутри кавычек метасимволы
    cmd литеральны. Внешняя пара кавычек обязательна: иначе cmd /c срезает
    первую и последнюю кавычки строки и ломает путь шима."""
    parts = [f'"{exe}"']
    for a in args:
        parts.append(f'"{a}"' if any(c in a for c in " \t&|<>()^") else a)
    return f'cmd /c "{" ".join(parts)}"'


def resolve(argv: list[str], cwd: Path) -> list[str] | str:
    """npm/npx на Windows = .cmd-шимы; shutil.which матчит и бесрасширенный
    sh-скрипт (WinError 193), поэтому ищем только явные расширения.
    Относительный exe Windows резолвит от cwd процесса (папка home), а не от
    cwd команды — поэтому сначала делаем его абсолютным от cwd проекта.
    argv остаётся allowlist-ным; .cmd-путь собирается в сырую строку
    (shim_cmdline), .exe идёт списком."""
    first = argv[0]
    if not os.path.isabs(first):
        candidate = cwd / first
        if candidate.exists():
            first = str(candidate)
    exe = None
    if os.name == "nt":
        for ext in (".exe", ".cmd", ".bat"):
            exe = shutil.which(first + ext)
            if exe:
                break
    exe = exe or shutil.which(first) or first
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return shim_cmdline(exe, argv[1:])
    return [exe] + argv[1:]


# Единый whitelist для host-детей: installer'ы winget и npm/postinstall —
# чужой код, поэтому наследуем только операционные переменные, никогда не
# HOSTMCP_TOKEN/MCP_*/INGRESS_TOKEN/GATEWAY_TOKEN и пользовательские API-ключи.
# Регистр ключей Windows нестабилен (SystemRoot/SYSTEMROOT, ComSpec/COMSPEC),
# поэтому перечислены обе встречающиеся формы.
SAFE_ENV_KEYS = (
    "PATH",
    "SystemRoot", "SYSTEMROOT", "windir", "WINDIR",
    "ComSpec", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "TMPDIR",
    "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
    "CommonProgramFiles", "CommonProgramFiles(x86)",
    "USERNAME", "PUBLIC", "PSModulePath", "PROCESSOR_ARCHITECTURE",
    "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
    "SystemDrive", "NUMBER_OF_PROCESSORS", "HOMEDRIVE", "HOMEPATH",
    "HOME", "LANG", "USER", "SHELL",
    # Тулчейн-переменные нужны runner-процессам проекта; секретами не являются.
    "JAVA_HOME", "FLUTTER_ROOT",
    # Docker/Podman иногда живут на нестандартном socket/контексте.
    "DOCKER_HOST", "DOCKER_CONTEXT", "PODMAN_HOST",
)


def base_child_env() -> dict[str, str]:
    """Whitelist-окружение без наследования родительских секретов."""
    return {key: os.environ[key] for key in SAFE_ENV_KEYS if os.environ.get(key)}


def child_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Минимальное окружение ребёнка: whitelist + явно разрешённый env команды."""
    base = base_child_env()
    base.update(env or {})
    return base
