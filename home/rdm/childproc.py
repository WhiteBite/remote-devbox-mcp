"""Общие хелперы спавна детей на Windows: resolve .cmd-шимов, сырая cmdline, скудное окружение."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections.abc import Mapping
from pathlib import Path


def _system_cmd_exe() -> str:
    """Абсолютный System32\\cmd.exe: голое `cmd` резолвится через cwd/PATH и hijack'абельно."""
    if os.name != "nt":
        return "cmd"
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(root) / "System32" / "cmd.exe"
    return str(candidate) if candidate.exists() else str(Path(root) / "System32" / "cmd.exe")


def shim_cmdline(exe: str, args: list[str]) -> str:
    """Сырая командная строка для cmd-шимов: list2cmdline экранирует наши
    кавычки бэкслешами (\"), и аргумент приходит в .cmd с литеральными
    кавычками; поэтому шимовый путь собираем строкой и квотим сами. `"`/`%`/`!`
    в аргументах runner отклонены _check_cmd_shim, внутри кавычек остальные
    метасимволы cmd литеральны. Внешняя пара кавычек обязательна: иначе cmd /c
    срезает первую и последнюю кавычки строки и ломает путь шима. Сам cmd.exe
    адресуем абсолютно — голое `cmd` сначала ищется в cwd и hijack'абельно."""
    parts = [f'"{exe}"']
    for a in args:
        parts.append(f'"{a}"' if any(c in a for c in " \t&|<>()^") else a)
    return f'"{_system_cmd_exe()}" /c "{" ".join(parts)}"'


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
    # Корпоративные toolchain-конфигурации: пути к CA/сертификатам и ssh-командa
    # git — это конфиг, а не секреты (сами ключи/пароли там не хранятся).
    "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
    # Override расположения state-каталога — путь, не секрет; без наследования
    # дети писали бы состояние в дефолтный ~/.devbox/state в обход override.
    "RDM_STATE_DIR",
    # Реальный PATH пользователя от хоста (host_env): только для поиска
    # host-инструментов в _host_bin, PATH процесса остаётся песочным.
    "RDM_HOST_PATH",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "GIT_SSH_COMMAND",
)

# Прокси-переменные могут содержать креды в userinfo (http://user:pass@proxy),
# поэтому в общий whitelist они НЕ входят: их получают только доверенные
# инфраструктурные дети (watchdog/ingress/tunnel helper'ы), которым корпоративный
# прокси нужен для работы, а не arbitrary installer'ы и hostmcp _run.
_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
)


def infra_child_env() -> dict[str, str]:
    """Whitelist + прокси-переменные для доверенной инфраструктуры devbox.

    Двухъярусная схема: base_child_env() — для чужого кода (installer'ы,
    postinstall, hostmcp-команды), infra_child_env() — только для своих
    долгоживущих helper'ов (ingress/watchdog/tunnel), которым в корпоративной
    сети нужен системный прокси. userinfo прокси при этом не покидает машину:
    дети используют его для CONNECT, но наружу через devbox не публикуют.
    """
    env = base_child_env()
    for key in _PROXY_ENV_KEYS:
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def base_child_env() -> dict[str, str]:
    """Whitelist-окружение без наследования родительских секретов."""
    return {key: os.environ[key] for key in SAFE_ENV_KEYS if os.environ.get(key)}


def child_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Минимальное окружение ребёнка: whitelist + явно разрешённый env команды."""
    base = base_child_env()
    base.update(env or {})
    return base


# --- дренаж pipe'ов с потолком и жёсткий дедлайн reap'а ----------------------


def start_capped_readers(
    proc: subprocess.Popen,
    stdout_cap: int,
    stderr_cap: int,
) -> tuple[dict[str, bytearray], list[threading.Thread]]:
    """Daemon-потоки, дренирующие stdout/stderr с байтовым потолком ХРАНЕНИЯ.

    communicate() буферизует весь вывод в память до применения всяких caps:
    процесс, печатающий сотни мегабайт, раздувал бы host-процесс. Здесь пайп
    читается до EOF всегда (иначе ребёнок встал бы на полном pipe), но сверх
    cap байты просто выбрасываются. Потоки daemon'ские: внук, унаследовавший
    pipe, не удерживает потоки вечными блокираторами интерпретатора.
    """
    buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}

    def pump(stream, buf: bytearray, cap: int) -> None:
        # read1 — один raw-read за вызов: partial-output ребёнка попадает в
        # буфер сразу, а не после накопления полных 64KB или EOF (важно для
        # диагностики timeout-кейсов). read() с большим n на BufferedReader
        # сейчас ведёт так же, но это деталь реализации, а не контракт.
        reader = getattr(stream, "read1", None) or stream.read
        try:
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                if len(buf) < cap:
                    buf.extend(chunk[: cap - len(buf)])
        except (OSError, ValueError):
            # pipe закрыт на нашей стороне при force-drain или ребёнок умер
            pass

    threads: list[threading.Thread] = []
    for stream, key, cap in (
        (proc.stdout, "stdout", stdout_cap),
        (proc.stderr, "stderr", stderr_cap),
    ):
        if stream is None:
            continue
        thread = threading.Thread(target=pump, args=(stream, buffers[key], cap), daemon=True)
        thread.start()
        threads.append(thread)
    return buffers, threads


def join_readers(threads: list[threading.Thread], timeout: float = 1.0) -> None:
    """Дождаться дренажа хвоста вывода, но не дольше timeout на поток.

    После смерти прямого ребёнка pipe может оставаться открытым внуком:
    join с дедлайном отдаёт уже накопленное, не вешаясь на EOF навсегда.
    """
    for thread in threads:
        thread.join(timeout=timeout)


def reap_with_deadline(proc: subprocess.Popen, timeout: float, kill) -> bool:
    """wait с жёстким дедлайном; False — сработал timeout и дерево убито.

    Классический deadlock communicate-после-timeout: внук наследует stdout-pipe,
    EOF не наступает никогда и второй communicate() без timeout висит вечно.
    wait() следит только за прямым ребёнком, поэтому pipe-наследники не блокируют
    reap; после kill даём ещё до 5с и выходим в любом случае.
    """
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        pass
    kill(proc.pid)
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        # Неубиваемый ребёнок — крайний случай; результат всё равно timeout,
        # а вечное ожидание здесь блокировало бы вызывающий tool-поток.
        pass
    return False


def split_argv_win(args: str) -> list[str]:
    """Разбор строки аргументов по правилам CommandLineToArgvW, без shell.

    shlex(posix=False) ломал форму `--opt="a b"` (делил внутри кавычек, потому
    что quote начинается не с начала токена), а strip('"') срезал кавычки,
    являющиеся частью значения. Правила здесь — как у Windows C runtime:
    бэкслеш литерален, кроме позиции перед кавычкой; 2n бэкслешей + кавычка —
    n бэкслешей и кавычка-переключатель; 2n+1 — n бэкслешей и литеральная
    кавычка; нечётная кавычка в конце просто закрывает quoting.
    Пустые `""` дают пустой токен, пробелы вне кавычек разделяют.
    """
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    has_token = False
    backslashes = 0

    def flush_backslashes(count: int) -> None:
        buf.extend("\\" * count)

    pos = 0
    while pos < len(args):
        ch = args[pos]
        if ch == "\\":
            backslashes += 1
            pos += 1
            continue
        if ch == '"':
            if backslashes % 2 == 0:
                flush_backslashes(backslashes // 2)
                if in_quotes and pos + 1 < len(args) and args[pos + 1] == '"':
                    # Пара кавычек внутри quoting — литеральная кавычка в значении
                    # (поведение MSVC runtime с VS2005). Самостоятельное `""` сюда
                    # не попадает: первая кавычка пары открывает quoting до проверки.
                    buf.append('"')
                    has_token = True
                    backslashes = 0
                    pos += 2
                    continue
                in_quotes = not in_quotes
                has_token = True
            else:
                flush_backslashes(backslashes // 2)
                buf.append('"')
                has_token = True
            backslashes = 0
            pos += 1
            continue
        flush_backslashes(backslashes)
        backslashes = 0
        if ch in " \t" and not in_quotes:
            if has_token:
                tokens.append("".join(buf))
                buf = []
                has_token = False
            pos += 1
            continue
        buf.append(ch)
        has_token = True
        pos += 1
    flush_backslashes(backslashes)
    if has_token or buf:
        tokens.append("".join(buf))
    return tokens
