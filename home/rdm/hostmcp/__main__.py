#!/usr/bin/env python3
"""host-mcp — доступ внешнего агента к самой машине оператора (host-access surface).

Отдельная поверхность от sandbox/toolbox: агент здесь работает с реальным ПК —
диагностика сети, диска, процессов, служб и (в admin-тировом режиме) установка
пакетов и очистка. Контейнерной изоляции нет по дизайну; граница — bearer-токен,
строгая валидация аргументов и отсутствие произвольного shell.

Тиры (env HOSTMCP_TIER):
- `diag`  — только read-only диагностические тулы;
- `admin` — дополнительно mutating-тулы (winget, очистка %TEMP%, службы).
Полного shell нет намеренно: каждый тул — фиксированная операция с typed-и
валидированными аргументами (pattern runner-mcp, но операции зашиты в код,
а не объявлены профилем).

Элевация: процесс не должен быть элеваирован. При запуске от администратора
admin-тир degrade'ится в diag, если оператор явно не поставил HOSTMCP_ALLOW_ELEVATED=1.
Действия, требующие admin (часть winget, sc.exe), честно возвращают ошибку или
вызывают интерактивный UAC у оператора — silent elevation нет и не будет.

Транспорт: streamable-http на 127.0.0.1, наружу через auth-proxy (bearer) +
ingress /p/<port>/ — как runner-mcp. Backend дополнительно сам требует
HOSTMCP_TOKEN на каждом HTTP-запросе: proxy является первым периметром, а не
единственным. Каждый вызов — в tamper-evident аудит
%LOCALAPPDATA%\\rdm-hostmcp\\audit.log (тот же JSONL hash-chain, что у runner).
"""

import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from rdm import childproc, hostos
from rdm.childproc import base_child_env
from rdm.childproc import resolve as resolve_child_argv
from rdm.redact import redact_text
from rdm.runner.audit import _audit
from rdm.runner.policy import _check_args, _check_cmd_shim

if sys.platform == "win32":
    CREATE_NO_WINDOW = 0x08000000
else:
    CREATE_NO_WINDOW = 0

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]{0,252})?$")
_NAME_RE = re.compile(r"^[A-Za-z0-9._\- ]{0,64}$")
_PACKAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{1,80}$")
_QUERY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+\-]{0,79}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-_]{0,40}$")

_STDOUT_LIMIT = 60000
_STDERR_LIMIT = 16000
_MUTATION_LOCK = threading.Lock()
_MUTATING_TOOLS = {
    "host_package_install",
    "host_package_remove",
    "host_clean_temp",
    "host_service_control",
    "host_shell_open",
    "host_shell_exec",
    "host_shell_close",
}
_SHELL_GRANTS: dict[str, dict[str, object]] = {}
_SHELL_GRANTS_LOCK = threading.Lock()
_SHELL_TTL_MAX_SECONDS = 3600
_SHELL_TTL_DEFAULT_SECONDS = 1800
_SHELL_GRANTS_MAX = 8
_EXECUTABLE_RE = re.compile(r"^[^\x00-\x1f<>|]{1,260}$")
# tier-3 — argv-runner для обычных утилит, а не полноценный shell. Интерпретаторы
# отклоняются basename-политикой: через powershell/cmd/python/certutil и т.п.
# regex-redline обходится тривиально, поэтому они запрещены как executable всегда.
_SHELL_INTERPRETER_DENY = (
    "powershell", "pwsh", "cmd", "bash", "sh", "python", "pythonw", "perl",
    "wscript", "cscript", "mshta", "rundll32", "regsvr32", "certutil",
    "bitsadmin", "wsl", "wmic",
)


_CRITICAL_SERVICES = {
    "windefend",
    "sense",
    "wdnissvc",
    "mpssvc",
    "eventlog",
    "wscsvc",
    "vss",
    "wbengine",
}


# --- bearer-аутентификация backend'а --------------------------------------


def _is_junction(path: Path) -> bool:
    """Junction/reparse check, совместимый с Python 3.10.

    `os.path.isjunction` появился только в 3.12; на Windows reparse point
    надёжно виден через `st_file_attributes` (`FILE_ATTRIBUTE_REPARSE_POINT`).
    На POSIX fallback — False, symlink отдельно ловит `os.path.islink`.
    """
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    if sys.platform != "win32":
        return False
    try:
        return bool(os.lstat(path).st_file_attributes & 0x400)
    except (AttributeError, OSError):
        return False


def _token_digest(value: bytes) -> bytes:
    import hashlib

    return hashlib.sha256(value).digest()


def _authorization_valid(header: str | None, token: str) -> bool:
    """Проверка Bearer без early-exit по значению токена.

    Схему принимаем регистронезависимо по RFC 7235, сам токен — только exact
    match через hmac.compare_digest. Пустой токен никогда не валиден.
    """
    if not header or not token or len(header) < 8 or header[:7].lower() != "bearer ":
        return False
    supplied = header[7:].encode("utf-8", errors="surrogatepass")
    expected = token.encode("utf-8", errors="surrogatepass")
    return bool(supplied) and hmac.compare_digest(_token_digest(supplied), _token_digest(expected))


class _BearerAuthASGI:
    """Минимальная ASGI-обёртка: 401 до MCP-диспетчера, включая initialize."""

    def __init__(self, app, token: str):
        self._app = app
        self._token = token

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        authorizations = [
            value.decode("latin-1")
            for name, value in scope.get("headers", [])
            if name.decode("latin-1").lower() == "authorization"
        ]
        if len(authorizations) == 1 and _authorization_valid(authorizations[0], self._token):
            await self._app(scope, receive, send)
            return
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"error": "unauthorized"}, separators=(",", ":")).encode("ascii")
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b"Bearer"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


def build_http_app(mcp: MCPServer, port: int, token: str):
    """StreamableHTTP app с обязательной bearer-проверкой на каждом запросе."""
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=_transport_security(port),
        host="127.0.0.1",
    )
    return _BearerAuthASGI(app, token)


# --- базовые утилиты ---------------------------------------------------------


def _decode_raw(data: bytes) -> str:
    """Консольные утилиты Windows пишут в OEM cp866, PowerShell с принудительным
    OutputEncoding — в UTF-8; пробуем UTF-8 и падаем на OEM.

    Два краевых случая host_file_read: обрезка по лимиту посередине
    многобайтового UTF-8 символа (strict-декод падал и ВЕСЬ файл уезжал в
    cp866-мojibake — режем только неполный хвост) и UTF-16 файлы (BOM или
    плотные NUL в первых байтах)."""
    if not data:
        return ""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    sample = data[:64]
    if len(sample) >= 4 and sample.count(b"\x00") * 2 >= len(sample):
        # UTF-16 без BOM: ASCII-текст даёт NUL в каждом втором байте;
        # чётные позиции — BE, нечётные — LE.
        even_nuls = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
        odd_nuls = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
        codec = "utf-16-le" if odd_nuls >= even_nuls else "utf-16-be"
        return data.decode(codec, errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.reason == "unexpected end of data":
            # обрезанный хвост многобайтового символа — выкидываем только его
            return data[: error.start].decode("utf-8", errors="replace")
        return data.decode("cp866" if sys.platform == "win32" else "latin-1", errors="replace")


def _decode(data: bytes) -> str:
    """Декодирование вывода плюс вырезание управляющих последовательностей.

    Ответ MCP отображается агентом и иногда терминалом оператора; ANSI/OSC
    из untrusted-вывода не должны перерисовывать экран или инжектить paste.
    Сохраняем только tab/CR/LF, остальные C0/C1 и DEL заменяем на �.
    """
    text = _decode_raw(data)
    return "".join(
        ch if ch in "\t\r\n" or (ord(ch) >= 32 and not 0x7F <= ord(ch) <= 0x9F) else "�"
        for ch in text
    )


def _system32_exe(name: str) -> str:
    """Абсолютный путь к системной утилите, чтобы не исполнить одноимённый бинарь
    из PATH; если файл неожиданно отсутствует — мягкий fallback на имя."""
    if sys.platform != "win32":
        return name[:-4] if name.lower().endswith(".exe") else name
    candidate = os.path.join((os.environ.get("SystemRoot") or r"C:\Windows"), "System32", name)
    return candidate if os.path.exists(candidate) else name


def _winget_exe() -> str:
    """Путь winget строго из канонических WindowsApps locations.

    PATH-fallback сознательно убран: пользовательский PATH может начинаться с
    writable-каталога, где `winget.exe` подменяется trivially, а installer surface
    эквивалентен выполнению чужого кода. Отсутствие winget — операторская ошибка,
    а не повод искать исполняемый файл где попало.
    """
    if sys.platform != "win32":
        return "winget"
    local = os.environ.get("LOCALAPPDATA")
    candidates = []
    if local:
        candidates.append(os.path.join(local, "Microsoft", "WindowsApps", "winget.exe"))
    candidates.append(os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "WindowsApps", "winget.exe"))
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    raise FileNotFoundError(
        "winget не найден в канонических WindowsApps locations; установи/почини App Installer. "
        "PATH fallback отключён защитой от binary hijack"
    )


def _powershell_exe() -> str:
    if sys.platform != "win32":
        return "pwsh"
    candidate = os.path.join(
        (os.environ.get("SystemRoot") or r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    return candidate if os.path.exists(candidate) else "powershell.exe"


# Байтовые потолки ХРАНЕНИЯ pipe-дренажа: 4x от символьных лимитов результата,
# чтобы многобайтовый UTF-8 не обрезался раньше символьного cap. Потолок именно
# на хранение — pipe дренируется до EOF всегда, иначе ребёнок встал бы на
# полном pipe (см. childproc.start_capped_readers).
_STDOUT_CAP_BYTES = _STDOUT_LIMIT * 4
_STDERR_CAP_BYTES = _STDERR_LIMIT * 4


def _run(argv: list[str] | str, timeout: int = 20, *, pid_callback=None, cwd: str | Path | None = None) -> dict:
    """Фиксированный argv без shell; вывод урезан, timeout убивает дерево.
    Байтовый захват: кодировка консольных утилит непредсказуема (cp866/utf-8),
    разбор в _decode — text=True тут был бы гарантированным мојibake.
    subprocess.run(timeout) убивает только прямого ребёнка: внуки инсталлеров
    winget убегали сиротами — поэтому Popen + kill_tree, как в rdm.docker.
    Вывод дренируется потоками с байтовым потолком хранения (OOM-защита), а reap
    идёт wait-based с жёстким дедлайном: внук, унаследовавший pipe, раньше вешал
    второй communicate() навсегда и блокировал mutation-lock смежных тулов."""
    popen_kwargs: dict[str, object] = {}
    if sys.platform != "win32":
        # своя process group, чтобы killpg в kill_tree добивал внуков
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            cwd=str(cwd) if cwd is not None else None,
            creationflags=CREATE_NO_WINDOW,
            **popen_kwargs,
            env=base_child_env(),
        )
        if pid_callback is not None:
            pid_callback(proc.pid)
    except FileNotFoundError:
        return {"exit_code": 127, "stdout": "", "stderr": f"{argv if isinstance(argv, str) else argv[0]} не найден"}
    except OSError as error:
        return {"exit_code": 127, "stdout": "", "stderr": f"{argv if isinstance(argv, str) else argv[0]}: {error}"}
    buffers, readers = childproc.start_capped_readers(proc, _STDOUT_CAP_BYTES, _STDERR_CAP_BYTES)
    completed = childproc.reap_with_deadline(proc, timeout, hostos.kill_tree)
    # Хвост вывода забираем с коротким join: pipe может держать внук, поэтому
    # EOF никому не гарантирован; daemon-потоки докончат дренаж в фоне.
    childproc.join_readers(readers)
    stdout = bytes(buffers["stdout"])
    stderr = bytes(buffers["stderr"])
    if not completed:
        return {
            "exit_code": 124,
            "stdout": redact_text(_decode(stdout)[:_STDOUT_LIMIT]),
            "stderr": redact_text((_decode(stderr) + f"\ntimeout {timeout}s")[:_STDERR_LIMIT]),
            "timeout": True,
        }
    return {
        "exit_code": proc.returncode,
        "stdout": redact_text(_decode(stdout)[:_STDOUT_LIMIT]),
        "stderr": redact_text(_decode(stderr)[:_STDERR_LIMIT]),
    }


def _ps(script: str, timeout: int = 20) -> dict:
    """PowerShell с фиксированным скриптом; пользовательский ввод попадает
    внутрь только через _psq (single-quote с удвоением) после regex-валидации."""
    prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    return _run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", prefix + script], timeout=timeout)


def _psq(value: str) -> str:
    """single-quote literal для PowerShell: единственная безопасная интерполяция."""
    return "'" + value.replace("'", "''") + "'"


def _json_result(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _validate(pattern: re.Pattern, value: str, what: str) -> str:
    if not pattern.fullmatch(value or ""):
        raise ValueError(f"{what}: недопустимое значение {value!r}")
    return value


def _validate_host_target(value: str) -> str:
    """Hostname/IPv4 по regex либо IPv6 через ipaddress (включая zone id после '%').
    argv всё равно не shell, но whitelist не даёт пронести URL, пробелы и опции."""
    text = (value or "").strip()
    if _HOSTNAME_RE.fullmatch(text):
        return text
    candidate = text[1:-1] if text.startswith("[") and text.endswith("]") else text
    address, _, _zone = candidate.partition("%")
    try:
        if ipaddress.ip_address(address).version == 6:
            return candidate
    except ValueError:
        pass
    raise ValueError(f"target: недопустимое значение {value!r}")


def _clamp_int(value: int | str | None, lo: int, hi: int, default: int) -> int:
    try:
        n = int(value) if value is not None else default
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _loads_ps_json(result: dict):
    """Разбор JSON из PowerShell-вывода; пустой/ошибочный вывод — None."""
    if result.get("exit_code") != 0:
        return None
    text = (result.get("stdout") or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _strip_mac_fields(value):
    """Рекурсивно выкидывает MAC/PhysicalAddress из JSON-подобной структуры."""
    if isinstance(value, dict):
        return {
            key: _strip_mac_fields(item)
            for key, item in value.items()
            if "mac" not in re.sub(r"[^a-z0-9]", "", key.lower())
            and "physicaladdress" not in re.sub(r"[^a-z0-9]", "", key.lower())
        }
    if isinstance(value, list):
        return [_strip_mac_fields(item) for item in value]
    return value


def _ipv4_mask(prefix_length) -> str | None:
    """Dotted-mask для IPv4 prefix length; невалидный prefix просто опускаем."""
    try:
        prefix = int(prefix_length)
    except (TypeError, ValueError):
        return None
    if not 0 <= prefix <= 32:
        return None
    bits = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF if prefix else 0
    return ".".join(str((bits >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _clean_ip_value(value: str) -> str:
    """Убирает суффиксы вида (Preferred)/(Основной) из значения ipconfig."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", value.strip())


def _parse_ipconfig_all(text: str) -> list[dict]:
    """Минимальный parser ipconfig /all как fallback для машин без Net* cmdlets.

    Raw-вывод наружу не возвращается; MAC/Physical Address здесь просто не
    переносится в результат. Локализованные ключи распознаём по IPv4/IPv6/DNS и
    паре слов mask/маска, gateway/шлюз.
    """
    ipv4_re = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    ipv6_re = re.compile(r"\b(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:.]*(?:%\d+)?\b")
    adapters: list[dict] = []
    current: dict | None = None
    continuation = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continuation = ""
            continue
        header = stripped[:-1] if stripped.endswith(":") else ""
        if header and ("adapter" in header.lower() or "адаптер" in header.lower()) and " . " not in header:
            name = header
            adapter_match = re.search(r"adapter\s+(.+)$", name, re.I)
            if adapter_match:
                name = adapter_match.group(1).strip() or header
            current = {"name": name, "status": "", "ipv4": [], "ipv6": [], "gateway": [], "dns_servers": []}
            adapters.append(current)
            continuation = ""
            continue
        if current is None:
            continue
        labeled = re.match(r"^(.*?)(?:\.\s*)+:\s*(.*)$", stripped)
        if labeled:
            key = labeled.group(1).rstrip(" .").lower()
            value = _clean_ip_value(labeled.group(2))
            key_is_dns = "dns" in key
            continuation = "dns" if key_is_dns else ""
            if "physical" in key or "физическ" in key:
                continue
            if "ipv4" in key:
                found = ipv4_re.search(value)
                if found:
                    current["ipv4"].append({"address": found.group(0)})
                continue
            if "ipv6" in key:
                found = ipv6_re.search(value)
                if found:
                    current["ipv6"].append({"address": found.group(0)})
                continue
            if "mask" in key or "маска" in key:
                found = ipv4_re.search(value)
                if found and current["ipv4"]:
                    current["ipv4"][-1]["mask"] = found.group(0)
                continue
            if "gateway" in key or "шлюз" in key:
                continuation = "gateway"
                for found in ipv4_re.finditer(value):
                    if found.group(0) not in current["gateway"]:
                        current["gateway"].append(found.group(0))
                continue
            if key_is_dns:
                for pattern in (ipv4_re, ipv6_re):
                    for found in pattern.finditer(value):
                        server = found.group(0)
                        if server not in current["dns_servers"]:
                            current["dns_servers"].append(server)
                continue
            continue
        # Продолжения DNS/gateway — просто indented IP на отдельной строке.
        if continuation and line[:1].isspace():
            value = _clean_ip_value(stripped)
            values = [match.group(0) for match in ipv4_re.finditer(value)]
            values.extend(match.group(0) for match in ipv6_re.finditer(value))
            for server in values:
                target = current["dns_servers"] if continuation == "dns" else current["gateway"]
                if server not in target:
                    target.append(server)
    return adapters


# --- elevation и аудит -------------------------------------------------------


def _is_elevated() -> bool:
    """True, если Windows-процесс уже запущен с админ-токеном."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _effective_tier(requested: str) -> str:
    """Применяет политику элевации к запрошенному тиру на старте процесса."""
    tier = (requested or "diag").strip().lower()
    if tier not in ("diag", "admin"):
        tier = "diag"
    if not _is_elevated():
        return tier
    print("WARNING: host-mcp запущен elevated; это увеличивает blast radius", file=sys.stderr)
    if tier == "admin" and os.environ.get("HOSTMCP_ALLOW_ELEVATED") != "1":
        print("WARNING: admin tier отклонён, degrade в diag; HOSTMCP_ALLOW_ELEVATED=1 отключает защиту", file=sys.stderr)
        return "diag"
    return tier


def _write_effective_status(requested: str, effective: str, port: int) -> None:
    """Marker фактического tier после elevation-degrade для CLI/doctor/status.

    Отдельный unauthenticated endpoint сознательно не делаем: даже read-only
    status расширял бы attack surface. Файл локален, не содержит секретов и
    валидируется читателем по живому pid+cmdline.
    """
    try:
        from rdm import procman

        path = procman.hostmcp_status_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "create_time": hostos.create_time(os.getpid()),
            "requested_tier": requested,
            "tier": effective,
            "degraded": effective != requested,
            "port": port,
            "ts": time.time(),
        }
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".hostmcp-status.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.write("\n")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        # Статусный marker best-effort: отказ записи не должен мешать запуску
        # защищённой поверхности; doctor покажет отсутствие effective tier.
        pass


def _audit_root() -> Path:
    """Аудит host-mcp вне %TEMP%: TEMP не является durable и чистится host_clean_temp."""
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / "rdm-hostmcp"


def _audit_writable(run_dir: Path) -> bool:
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        with open(run_dir / "audit.log", "ab"):
            pass
        # chain — вторая половина tamper-evident формата. Пустой chain создавать
        # нельзя (runner._audit читает его как prev), поэтому проверяем либо
        # append существующего файла, либо возможность создать временный файл.
        chain = run_dir / "audit.chain"
        if chain.exists():
            with open(chain, "ab"):
                pass
        else:
            with tempfile.NamedTemporaryFile(dir=run_dir, delete=True):
                pass
        return True
    except OSError:
        return False


def _audit_event(obj: object, run_dir: Path) -> bool:
    """Локальная обёртка вокруг runner._audit с проверкой, что запись реально появилась.

    runner._audit намеренно не бросает OSError наружу (его контракт менять нельзя),
    поэтому host-mcp проверяет доступность файлов и смену hash-chain сам. Это не
    даёт строгой durability-гарантии после fsync, но закрывает практический случай
    незаписываемого каталога/файла.
    """
    if not _audit_writable(run_dir):
        return False
    log = run_dir / "audit.log"
    chain = run_dir / "audit.chain"
    try:
        before_chain = chain.read_text().strip() if chain.exists() else ""
    except OSError:
        return False
    _audit(obj, run_dir)
    try:
        # hash-chain обновляется при каждой успешной записи, включая ротацию
        # audit.log (при ней размер может уменьшиться, поэтому одного роста мало).
        after_chain = chain.read_text().strip() if chain.exists() else ""
        return bool(after_chain) and after_chain != before_chain and log.exists() and log.stat().st_size > 0
    except OSError:
        return False


# --- безопасное чтение файлов ------------------------------------------------


def _has_ads(path_text: str) -> bool:
    """Alternate Data Stream: двоеточие допустимо только как буква диска."""
    text = path_text.replace("/", "\\")
    if re.match(r"^[A-Za-z]:", text):
        text = text[2:]
    return ":" in text


def _component_paths(path: Path) -> list[Path]:
    """Все префиксы пути от anchor до листа — для проверки reparse points."""
    parts = path.parts
    if not parts:
        return []
    current = Path(parts[0])
    out = [current]
    for part in parts[1:]:
        current = current / part
        out.append(current)
    return out


def _has_reparse_component(path: Path) -> bool:
    """Проверка symlink/junction на каждом компоненте пути.

    Hardlink визуально неотличим от обычного файла и полностью не детектируется;
    отдельная защита — отказ при st_nlink > 1 там, где Windows её сообщает.
    """
    try:
        for component in _component_paths(path):
            if _is_junction(component) or os.path.islink(component):
                return True
    except OSError:
        return True
    return False


def _deny_fragments() -> tuple[str, ...]:
    builtin = (
        r"\.ssh", r"\.aws", r"\.gnupg", r"\.azure", r"\.kube",
        r"\appdata\roaming\microsoft\credentials",
        r"\appdata\local\microsoft\credentials",
        r"\appdata\roaming\microsoft\protect",
        r"\cookies", r"\login data", r"\web data",
        r"\appdata\local\google\chrome\user data",
        r"\appdata\roaming\mozilla\firefox",
        "\\.git\\", r"\.env",
    )
    extra = tuple(
        fragment.lower().replace("/", "\\")
        for fragment in (os.environ.get("HOSTMCP_DENY_MOUNTS") or "").split(":")
        if fragment
    )
    return builtin + extra


def _is_denied_path(resolved: Path) -> bool:
    lowered = os.path.normcase(str(resolved)).replace("/", "\\")
    is_file_secret = lowered.endswith((".pem", ".key", ".pfx", ".p12", ".kdbx", ".ppk", "id_rsa", "id_ed25519"))
    return is_file_secret or any(fragment in lowered + "\\" for fragment in _deny_fragments()) or lowered.endswith(r"\.env")


def _allowed_file_roots() -> tuple[Path, ...]:
    """Узкий default-deny allowlist host_file_read."""
    temp = Path(tempfile.gettempdir()).resolve()
    roots = [
        (Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "drivers" / "etc").resolve(),
        temp / "rdm-hostmcp",
        temp / "rdm-runner",
        # Реальный audit host-mcp живёт в %LOCALAPPDATA%\\rdm-hostmcp (TEMP —
        # только legacy/runner). Без этого root обещанный tool не читал свой аудит.
        _audit_root().resolve(),
    ]
    project = (os.environ.get("HOSTMCP_PROJECT_DIR") or "").strip()
    if project:
        roots.append(Path(project).resolve())
    return tuple(roots)


def _file_read_allowed(resolved: Path) -> bool:
    temp = Path(tempfile.gettempdir()).resolve()
    audit_roots = (temp / "rdm-hostmcp", temp / "rdm-runner", _audit_root().resolve())
    if any(_inside(resolved, root) for root in audit_roots):
        # Инфраструктурные audit-артефакты read-only; произвольные файлы в этих
        # каталогах не считаются разрешёнными только из-за расположения.
        return resolved.name.lower() in {"audit.log", "audit.log.1", "audit.chain"}
    fixed = [root for root in _allowed_file_roots() if root not in audit_roots]
    return any(_inside(resolved, root) for root in fixed)


def _read_file_secure(raw_path: str, limit: int) -> dict:
    """Валидация + единственное открытие файла с post-open проверкой identity."""
    raw = (raw_path or "").strip()
    if not raw or chr(0) in raw:
        raise ValueError("path: пустой или некорректный")
    if _has_ads(raw):
        raise ValueError("path: alternate data streams запрещены")
    target = Path(raw)
    if not target.is_absolute() and not target.drive:
        raise ValueError("path: нужен абсолютный путь")

    absolute = Path(os.path.abspath(str(target)))
    if _has_reparse_component(absolute):
        raise ValueError("path: symlink/junction в компонентах пути запрещены")
    resolved = target.resolve()
    if _has_reparse_component(resolved):
        raise ValueError("path: symlink/junction в каноническом пути запрещены")
    if _is_denied_path(resolved):
        raise ValueError("path: секретная зона или deny-mount, чтение отклонено политикой")
    if not _file_read_allowed(resolved):
        raise ValueError(
            "path: вне разрешённых корней (Windows drivers/etc, HOSTMCP_PROJECT_DIR, "
            "rdm audit logs в TEMP/LOCALAPPDATA)"
        )

    try:
        pre_stat = resolved.stat()
    except FileNotFoundError:
        return {"error": f"файл не найден: {resolved}"}
    except PermissionError:
        return {"error": f"нет доступа (нужны права): {resolved}"}
    except OSError as error:
        return {"error": f"{type(error).__name__}: {error}"}
    if getattr(pre_stat, "st_nlink", 1) > 1:
        raise ValueError("path: hardlink count > 1, чтение отклонено")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    fd = None
    try:
        fd = os.open(resolved, flags)
        opened = os.fstat(fd)
        if getattr(opened, "st_nlink", 1) > 1:
            raise ValueError("path: hardlink count > 1, чтение отклонено")
        # Прагматичная TOCTOU-проверка без ctypes: объект, который реально открыт,
        # обязан остаться тем же device+inode, что и freshly-resolved путь.
        post_path = target.resolve()
        post_stat = post_path.stat()
        identity = (opened.st_dev, opened.st_ino)
        if identity != (post_stat.st_dev, post_stat.st_ino) or identity != (pre_stat.st_dev, pre_stat.st_ino):
            raise ValueError("path: файл изменился во время открытия (TOCTOU), отказ")
        if post_path != resolved or _has_reparse_component(post_path) or _is_denied_path(post_path):
            raise ValueError("path: файл изменился во время открытия (TOCTOU), отказ")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)[:limit]
    except FileNotFoundError:
        return {"error": f"файл не найден: {resolved}"}
    except PermissionError:
        return {"error": f"нет доступа (нужны права): {resolved}"}
    except OSError as error:
        return {"error": f"{type(error).__name__}: {error}"}
    finally:
        if fd is not None:
            os.close(fd)

    size = post_stat.st_size
    return {
        "path": str(resolved),
        "size_bytes": size,
        "truncated": size > limit,
        "text": redact_text(_decode(data)),
    }


# --- очистка TEMP ------------------------------------------------------------


def _path_has_reparse(path: Path) -> bool:
    return _has_reparse_component(path)


_SCAN_CAP = 20000


def _clean_temp_tree(root: Path, days: int, dry: bool) -> dict:
    """Обход TEMP без спуска в junction/symlink и без инфраструктуры rdm-*.

    Глубина обхода ограничена 4 уровнями, суммарное число осмотренных файлов —
    _SCAN_CAP: лимиты честно репортятся (scan_limit_hit/skipped_by_cap), а не
    молча прячут хвост, как раньше делал срез filenames[:4000]."""
    original_root = Path(os.path.abspath(str(root)))
    if _path_has_reparse(original_root):
        raise ValueError("temp root: symlink/junction в компонентах пути запрещены")
    root = original_root.resolve()
    cutoff = time.time() - days * 86400
    scanned = matched = deleted = errors = skipped_locked = skipped_by_cap = 0
    bytes_relevant = 0
    scan_limit_hit = False
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        try:
            relative = current.relative_to(root)
        except ValueError:
            dirnames[:] = []
            continue
        depth = len(relative.parts)
        if depth > 4 or _path_has_reparse(current):
            dirnames[:] = []
            continue

        keep_dirs = []
        for dirname in dirnames:
            candidate = current / dirname
            top_level_infra = depth == 0 and dirname.lower().startswith("rdm-")
            if top_level_infra or _is_junction(candidate) or os.path.islink(candidate):
                continue
            keep_dirs.append(dirname)
        dirnames[:] = keep_dirs

        for filename in filenames:
            if scanned >= _SCAN_CAP:
                scan_limit_hit = True
                skipped_by_cap += 1
                continue
            if depth == 0 and filename.lower().startswith("rdm-"):
                continue
            scanned += 1
            path = current / filename
            try:
                st = path.lstat()
                if st.st_mtime > cutoff or not path.is_file() or path.is_symlink() or _is_junction(path):
                    continue
                matched += 1
                if dry:
                    bytes_relevant += st.st_size
                else:
                    try:
                        path.unlink()
                        deleted += 1
                        bytes_relevant += st.st_size
                    except OSError:
                        skipped_locked += 1
            except OSError:
                errors += 1
        if scan_limit_hit:
            break
    result = {
        "temp_root": str(root),
        "older_than_days": days,
        "dry_run": dry,
        "files_scanned": scanned,
        "bytes_total": bytes_relevant,
        "mb": round(bytes_relevant / 1048576, 1),
        "locked_or_busy": skipped_locked,
        "errors": errors,
        "scan_limit_hit": scan_limit_hit,
        "skipped_by_cap": skipped_by_cap,
        "truncated": scan_limit_hit,
    }
    if dry:
        result["files_matched"] = matched
    else:
        result["files_deleted"] = deleted
    return result


# --- tier-3 shell grants -------------------------------------------------------


def _shell_enabled() -> bool:
    return (os.environ.get("HOSTMCP_SHELL_ENABLED") or "").strip() == "1"


def _kill_grant_process(record: dict[str, object]) -> int | None:
    """Убить активное дерево grant'а по сохранённому pid; возвращает pid или None."""
    pid = record.get("pid")
    if isinstance(pid, int) and pid > 0:
        hostos.kill_tree(pid)
        return pid
    return None


def _purge_shell_grants() -> list[int]:
    """Удалить истёкшие grants и добить их ещё живые process trees."""
    now = time.monotonic()
    expired: list[dict[str, object]] = []
    with _SHELL_GRANTS_LOCK:
        for grant, record in list(_SHELL_GRANTS.items()):
            if float(record.get("expires", 0.0)) <= now:
                expired.append(record)
                del _SHELL_GRANTS[grant]
    killed: list[int] = []
    for record in expired:
        pid = _kill_grant_process(record)
        if pid is not None:
            killed.append(pid)
    return killed


def _shell_grant_record(grant_id: str) -> dict[str, object] | None:
    _purge_shell_grants()
    with _SHELL_GRANTS_LOCK:
        return _SHELL_GRANTS.get(grant_id)


def _shell_grant_valid(grant_id: str) -> bool:
    return _shell_grant_record(grant_id) is not None


def _split_shell_args(args: str) -> list[str]:
    """Split пользовательской строки аргументов без shell-интерпретации.

    CommandLineToArgvW-совместимый разбор (childproc.split_argv_win): shlex
    ломал форму `--opt="a b"`, а strip('"') срезал кавычки, являющиеся частью
    значения. Сами значения остаются argv-токенами: `&`, `|` и `;` не создают
    вторую команду, но всё равно проходят runner redline-policy.
    """
    if not (args or "").strip():
        return []
    return childproc.split_argv_win(args)


def _shell_cwd() -> Path:
    """cwd tier-3 команд: проект, если он живой каталог, иначе TEMP."""
    project = Path(os.environ.get("HOSTMCP_PROJECT_DIR") or tempfile.gettempdir())
    return project if project.is_dir() else Path(tempfile.gettempdir())


def _interpreter_basename(executable: str) -> str:
    base = os.path.basename(executable.replace("\\", "/")).lower()
    return base[:-4] if base.endswith(".exe") else base


def _denied_interpreter(executable: str) -> bool:
    base = _interpreter_basename(executable)
    for denied in _SHELL_INTERPRETER_DENY:
        # powershell*/cmd*/python*/certutil* ловят и versioned binary names
        # (python3.12.exe, certutil64.exe), а точные sh/bash/wsl остаются exact.
        if denied in {"powershell", "cmd", "python", "pythonw", "certutil"}:
            if base.startswith(denied):
                return True
        elif base == denied:
            return True
    return False


def _shell_argv(executable: str, args: str) -> list[str] | str:
    exe = (executable or "").strip()
    if not _EXECUTABLE_RE.fullmatch(exe) or chr(0) in exe:
        raise ValueError("executable: недопустимое значение")
    if _denied_interpreter(exe):
        raise ValueError(
            "executable: интерпретаторы и lolbin'ы запрещены в tier-3 "
            "(powershell/cmd/python/certutil/rundll32/...); запусти конкретную utility argv-ом"
        )
    argv = [exe, *_split_shell_args(args)]
    # runner redline остаётся defense-in-depth поверх interpreter denylist:
    # exec-векторы и download-and-execute отклоняются даже внутри явно
    # разрешённого tier-3 shell. Проверяем и токены, и joined-форму.
    _check_args([*argv, " ".join(argv)])
    cwd = _shell_cwd()
    resolved = resolve_child_argv(argv, cwd)
    if isinstance(resolved, str):
        _check_cmd_shim(argv)
    return resolved


# --- MCP server ---------------------------------------------------------------


def make_server(tier: str) -> MCPServer:
    mcp = MCPServer("devbox-host")
    run_dir = _audit_root()
    audit_ready = _audit_event({"tool": "host-mcp", "kind": "startup"}, run_dir)
    if not audit_ready:
        print(f"WARNING: audit directory is not writable: {run_dir}", file=sys.stderr)

    def audited(tool: str, args: dict, fn):
        mutating = tool in _MUTATING_TOOLS
        start_event = {
            "tool": tool,
            "kind": "start",
            "args": {
                k: "[REDACTED]" if "grant" in k.lower() or "token" in k.lower() else redact_text(str(v)[:200])
                for k, v in args.items()
            },
        }
        started = time.monotonic()
        if mutating and not _audit_event(start_event, run_dir):
            return _json_result({"error": "audit unavailable: mutating tool refused"})
        if not mutating:
            _audit_event(start_event, run_dir)

        exit_kind = "ok"
        try:
            if mutating and tool != "host_shell_exec":
                # Только одна системная host-мутация за раз: сериализация снижает
                # шанс гонок winget/sc/clean. shell_exec специально не держит
                # глобальный lock на весь timeout — у него per-grant lock/pid.
                with _MUTATION_LOCK:
                    result = fn()
            else:
                result = fn()
        except ValueError as error:
            exit_kind = "validation_error"
            result = {"error": str(error)}
        except Exception as error:  # backend не должен ронять MCP-сессию
            exit_kind = "error"
            result = {"error": f"{type(error).__name__}: {error}"}
        if exit_kind == "ok" and isinstance(result, dict) and result.get("error"):
            exit_kind = "error"
        duration_ms = int((time.monotonic() - started) * 1000)
        completion_written = _audit_event(
            {"tool": tool, "kind": "completion", "exit_kind": exit_kind, "duration_ms": duration_ms},
            run_dir,
        )
        # Mutating tool уже мог изменить машину; потеря completion-записи —
        # часть результата, а не молчаливый audit gap. Само действие не откатываем.
        if mutating and not completion_written:
            if isinstance(result, dict):
                result = dict(result)
                result["audit_completion_error"] = "completion audit write failed"
            else:
                result = {"result": result, "audit_completion_error": "completion audit write failed"}
        return _json_result(result)

    # --- tier diag: read-only -------------------------------------------

    @mcp.tool()
    def host_system_info() -> str:
        """Сводка о машине: ОС, uptime, память, CPU. Read-only."""
        def go():
            return _ps(
                "$os = Get-CimInstance Win32_OperatingSystem; "
                "$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1; "
                "[pscustomobject]@{"
                " os = $os.Caption; version = $os.Version;"
                " boot = $os.LastBootUpTime;"
                " uptime_hours = [math]::Round(((Get-Date) - $os.LastBootUpTime).TotalHours, 1);"
                " mem_total_mb = [math]::Round($os.TotalVisibleMemorySize/1024);"
                " mem_free_mb = [math]::Round($os.FreePhysicalMemory/1024);"
                " cpu = $cpu.Name; cores = $cpu.NumberOfCores;"
                "} | ConvertTo-Json"
            )
        return audited("host_system_info", {}, go)

    @mcp.tool()
    def host_disk_usage() -> str:
        """Свободное/занятое место по логическим дискам. Read-only."""
        def go():
            return _ps(
                "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | "
                "Select-Object DeviceID,"
                " @{n='size_gb';e={[math]::Round($_.Size/1GB,1)}},"
                " @{n='free_gb';e={[math]::Round($_.FreeSpace/1GB,1)}} | ConvertTo-Json"
            )
        return audited("host_disk_usage", {}, go)

    @mcp.tool()
    def host_processes(top: str = "15", name_filter: str = "") -> str:
        """Топ процессов по памяти. top 1-50, name_filter — подстрока имени (опц.)."""
        def go():
            n = _clamp_int(top, 1, 50, 15)
            filt = _validate(_NAME_RE, name_filter, "name_filter") if name_filter else ""
            where = f" | Where-Object {{$_.Name -like '*{filt}*'}}" if filt else ""
            return _ps(
                "Get-Process" + where + " | Sort-Object WorkingSet64 -Descending | "
                f"Select-Object -First {n} Name, Id,"
                " @{n='mem_mb';e={[math]::Round($_.WorkingSet64/1MB)}},"
                " @{n='cpu_s';e={if ($_.CPU) {[math]::Round($_.CPU,1)} else {0}}}"
                " | ConvertTo-Json"
            )
        return audited("host_processes", {"top": top, "name_filter": name_filter}, go)

    @mcp.tool()
    def host_services(name_filter: str = "", state: str = "") -> str:
        """Службы Windows (до 60). state: running|stopped|'' ; фильтр по имени опц."""
        def go():
            filt = _validate(_NAME_RE, name_filter, "name_filter") if name_filter else ""
            st = (state or "").strip().lower()
            if st and st not in ("running", "stopped"):
                raise ValueError("state: running|stopped")
            script = "Get-Service"
            if filt:
                script += f" | Where-Object {{$_.Name -like '*{filt}*' -or $_.DisplayName -like '*{filt}*'}}"
            if st:
                script += f" | Where-Object {{$_.Status -eq '{st}'}}"
            script += " | Select-Object -First 60 Name, DisplayName, Status, StartType | ConvertTo-Json"
            return _ps(script)
        return audited("host_services", {"name_filter": name_filter, "state": state}, go)

    @mcp.tool()
    def host_net_summary() -> str:
        """Сеть машины в минимальном виде: per-adapter IPv4/IPv6/mask/gateway/DNS
        и системный прокси. MAC-адреса не возвращаются; userinfo в PAC URL вырезается."""
        def go():
            # Get-NetIPConfiguration на части машин подолгу опрашивает сетевой
            # стек; узкие cmdlets дают тот же минимум заметно быстрее.
            adapters_result = _ps(
                "[pscustomobject]@{"
                " adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue | Select-Object Name, Status);"
                " addresses = @(Get-NetIPAddress -ErrorAction SilentlyContinue |"
                " Select-Object InterfaceAlias, AddressFamily, IPAddress, PrefixLength);"
                " routes = @(Get-NetRoute -ErrorAction SilentlyContinue |"
                " Where-Object {$_.DestinationPrefix -in @('0.0.0.0/0','::/0')} |"
                " Select-Object InterfaceAlias, NextHop, DestinationPrefix);"
                " dns = @(Get-DnsClientServerAddress -ErrorAction SilentlyContinue |"
                " Select-Object InterfaceAlias, ServerAddresses);"
                "} | ConvertTo-Json -Depth 5",
                timeout=20,
            )
            proxy_result = _ps(
                "Get-ItemProperty 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'"
                " -ErrorAction SilentlyContinue | "
                "Select-Object ProxyEnable, ProxyServer, AutoConfigURL | ConvertTo-Json"
            )
            proxy = _loads_ps_json(proxy_result)
            if isinstance(proxy, dict):
                # PAC URL может содержать userinfo; креды прокси не покидают машину.
                for key in ("AutoConfigURL", "ProxyServer"):
                    value = proxy.get(key)
                    if isinstance(value, str):
                        proxy[key] = re.sub(r"(https?://)[^/@\s]+@", r"\1", value, flags=re.I)
            netdata = _loads_ps_json(adapters_result)
            adapters = []
            if isinstance(netdata, list):
                # Совместимость с простым JSON-ответом уже собранных адаптеров
                # (и с unit-fake'ами): нормализуем только mask/MAC ниже.
                adapters = netdata
            elif isinstance(netdata, dict):
                addresses = _as_list(netdata.get("addresses"))
                routes = _as_list(netdata.get("routes"))
                dns_rows = _as_list(netdata.get("dns"))
                for row in _as_list(netdata.get("adapters")):
                    if not isinstance(row, dict):
                        continue
                    name = row.get("Name")
                    if not name:
                        continue
                    ipv4 = []
                    ipv6 = []
                    for address in addresses:
                        if not isinstance(address, dict) or address.get("InterfaceAlias") != name:
                            continue
                        family = str(address.get("AddressFamily", "")).lower()
                        item = {
                            "address": address.get("IPAddress"),
                            "prefix_length": address.get("PrefixLength"),
                        }
                        if family in ("2", "ipv4"):
                            mask = _ipv4_mask(item["prefix_length"])
                            if mask:
                                item["mask"] = mask
                            ipv4.append(item)
                        elif family in ("23", "ipv6"):
                            ipv6.append(item)
                    gateway = []
                    for route in routes:
                        if isinstance(route, dict) and route.get("InterfaceAlias") == name and route.get("NextHop"):
                            if route["NextHop"] not in gateway:
                                gateway.append(route["NextHop"])
                    dns_servers = []
                    for dns_row in dns_rows:
                        if not isinstance(dns_row, dict) or dns_row.get("InterfaceAlias") != name:
                            continue
                        for server in _as_list(dns_row.get("ServerAddresses")):
                            if server and server not in dns_servers:
                                dns_servers.append(server)
                    adapters.append({
                        "name": name,
                        "status": str(row.get("Status") or ""),
                        "ipv4": ipv4,
                        "ipv6": ipv6,
                        "gateway": gateway,
                        "dns_servers": dns_servers,
                    })
            if not adapters and sys.platform == "win32":
                # Fallback для машин без Net* cmdlets: ipconfig вызывается только
                # по абсолютному System32-пути, raw-output в результат не попадает.
                ipconfig = _run([_system32_exe("ipconfig.exe"), "/all"], timeout=15)
                if ipconfig.get("exit_code") == 0:
                    adapters = _parse_ipconfig_all(ipconfig.get("stdout") or "")
            adapters = _strip_mac_fields(adapters)
            for adapter in adapters:
                if not isinstance(adapter, dict):
                    continue
                for address in _as_list(adapter.get("ipv4")):
                    if isinstance(address, dict) and "mask" not in address:
                        mask = _ipv4_mask(address.get("prefix_length"))
                        if mask:
                            address["mask"] = mask
            return {
                "adapters": adapters,
                "proxy": proxy if proxy is not None else {"error": proxy_result.get("stderr") or "unavailable"},
                "note": "raw ipconfig /all не возвращается; физические адреса исключены",
            }
        return audited("host_net_summary", {}, go)

    @mcp.tool()
    def host_net_test(target: str, count: str = "4") -> str:
        """Проверка связности: ping + DNS-resolve цели (hostname, IPv4 или IPv6-литерал)."""
        def go():
            host = _validate_host_target(target or "")
            n = _clamp_int(count, 1, 10, 4)
            ping = _run([_system32_exe("ping.exe"), "-n", str(n), host], timeout=5 + n * 5)
            dns = _ps(
                f"Resolve-DnsName {_psq(host)} -ErrorAction SilentlyContinue | "
                "Select-Object -First 8 Name, Type, IPAddress, NameHost | ConvertTo-Json",
                timeout=15,
            )
            return {"ping": ping, "dns": dns}
        return audited("host_net_test", {"target": target, "count": count}, go)

    @mcp.tool()
    def host_net_listeners() -> str:
        """Listening TCP-порты машины (netstat), сгруппировано по порту."""
        def go():
            result = _run([_system32_exe("netstat.exe"), "-ano", "-p", "tcp"], timeout=15)
            listeners: dict[str, list[str]] = {}
            for line in (result.get("stdout") or "").splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING":
                    local = parts[1]
                    port = local.rsplit(":", 1)[-1]
                    listeners.setdefault(port, [])
                    if len(listeners[port]) < 3 and parts[4] not in listeners[port]:
                        listeners[port].append(parts[4])
            ordered = dict(sorted(listeners.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0))
            return {"listeners_by_port": ordered, "note": "pid-ы процессов в значениях (до 3 на порт)"}
        return audited("host_net_listeners", {}, go)

    @mcp.tool()
    def host_file_read(path: str, max_bytes: str = "32768") -> str:
        """Чтение текстового файла с хоста. Разрешены только: Windows\\System32\\drivers\\etc,
        активный проект из env HOSTMCP_PROJECT_DIR (с deny-правилами) и audit.log/audit.chain
        в %LOCALAPPDATA%\\rdm-hostmcp, %TEMP%\\rdm-hostmcp / %TEMP%\\rdm-runner.
        Секретные зоны, ADS, symlink/junction и hardlink count > 1 отклоняются всегда."""
        def go():
            limit = _clamp_int(max_bytes, 256, 262144, 32768)
            return _read_file_secure(path, limit)
        return audited("host_file_read", {"path": path}, go)

    @mcp.tool()
    def host_package_search(query: str) -> str:
        """Поиск пакета в официальном source winget (msstore не используется)."""
        def go():
            q = _validate(_QUERY_RE, (query or "").strip(), "query")
            return _run(
                [
                    _winget_exe(), "search", q,
                    "--source", "winget",
                    "--accept-source-agreements", "--disable-interactivity",
                ],
                timeout=60,
            )
        return audited("host_package_search", {"query": query}, go)


    if tier != "admin":
        return mcp

    # --- tier admin: mutating --------------------------------------------

    def _winget(action: str, package_id: str, version: str = "", timeout: int = 600) -> dict:
        pid = _validate(_PACKAGE_ID_RE, package_id or "", "package_id")
        argv = [
            _winget_exe(), action, "--exact", "--id", pid,
            "--source", "winget",
            "--accept-source-agreements", "--accept-package-agreements",
            "--disable-interactivity",
        ]
        if version and action == "install":
            argv += ["--version", _validate(_VERSION_RE, version, "version")]
        return _run(argv, timeout=timeout)

    @mcp.tool()
    def host_package_install(package_id: str, version: str = "") -> str:
        """Установка пакета winget по точному id (Publisher.App) из официального source.
        Workflow: сначала вызови host_package_search, если пользователь не дал exact id.
        Установка запускает installer code — admin tier считать shell-equivalent; может
        появиться UAC на машине оператора. Таймаут не retry'ить автоматически."""
        def go():
            return _winget("install", package_id, version)
        return audited("host_package_install", {"package_id": package_id, "version": version}, go)

    @mcp.tool()
    def host_package_remove(package_id: str) -> str:
        """Удаление пакета winget по точному id из официального source. Может запустить
        uninstaller code — admin tier считать shell-equivalent."""
        def go():
            return _winget("uninstall", package_id)
        return audited("host_package_remove", {"package_id": package_id}, go)

    @mcp.tool()
    def host_clean_temp(older_than_days: str = "1", dry_run: str = "true") -> str:
        """Очистка %TEMP% текущего пользователя: файлы старше N дней, минимум 1 день.
        Обязательный workflow: всегда сначала dry_run=true, сообщить пользователю результат
        и только после его подтверждения вызывать dry_run=false. Junction/symlink не
        travers'ятся, инфраструктура %TEMP%\\rdm-* не трогается никогда."""
        def go():
            days = _clamp_int(older_than_days, 1, 365, 1)
            dry = (dry_run or "true").strip().lower() != "false"
            root = Path(tempfile.gettempdir()).resolve()
            return _clean_temp_tree(root, days, dry)
        return audited("host_clean_temp", {"older_than_days": older_than_days, "dry_run": dry_run}, go)

    @mcp.tool()
    def host_service_control(name: str, action: str) -> str:
        """Управление службой Windows: action start|stop|restart. Часто требует
        admin-прав — ошибка возвращается честно. Критические security/system-службы
        (WinDefend, EventLog, VSS и др.) отклоняются denylist'ом."""
        def go():
            svc = _validate(re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{0,60}$"), name or "", "name")
            if svc.strip().lower() in _CRITICAL_SERVICES:
                raise ValueError("name: критическая служба, управление запрещено политикой")
            act = (action or "").strip().lower()
            if act not in ("start", "stop", "restart"):
                raise ValueError("action: start|stop|restart")
            results = []
            steps = ["stop", "start"] if act == "restart" else [act]
            for step in steps:
                results.append({step: _run([_system32_exe("sc.exe"), step, svc], timeout=30)})
                if step == "stop" and act == "restart":
                    time.sleep(1.0)
            return {"service": svc, "results": results}
        return audited("host_service_control", {"name": name, "action": action}, go)

    if _shell_enabled():
        @mcp.tool()
        def host_shell_open(ttl_minutes: str = "30") -> str:
            """Открыть tier-3 session grant для argv-исполнения утилит на хосте.
            Доступно только когда оператор явно поставил host_shell_enabled=true в профиле
            и host_access=admin. TTL максимум 60 минут; restart/kill-switch host-mcp отзывает grants.
            Это НЕ полный shell: интерпретаторы/lolbin'ы (powershell, cmd, python, certutil,
            rundll32 и т.п.) отклоняются, shell-операторы не исполняются; runner redline —
            дополнительный defense-in-depth. Одновременно живёт не больше 8 grants."""
            def go():
                minutes = _clamp_int(ttl_minutes, 1, 60, 30)
                _purge_shell_grants()
                evicted = 0
                killed: list[int] = []
                grant = secrets.token_urlsafe(24)
                with _SHELL_GRANTS_LOCK:
                    while len(_SHELL_GRANTS) >= _SHELL_GRANTS_MAX:
                        # dict preservation order здесь является порядком open:
                        # вытесняется именно самый старый активный grant, а не
                        # произвольный/самый короткий по оставшемуся TTL.
                        oldest, record = next(iter(_SHELL_GRANTS.items()))
                        del _SHELL_GRANTS[oldest]
                        evicted += 1
                        pid = record.get("pid")
                        if isinstance(pid, int) and pid > 0:
                            killed.append(pid)
                    _SHELL_GRANTS[grant] = {
                        "expires": time.monotonic() + minutes * 60,
                        "pid": None,
                        "lock": threading.Lock(),
                    }
                # kill вне grants-lock: завершение дерева может занять время, а умирающий
                # процесс не должен блокировать остальные grant operations.
                for pid in killed:
                    hostos.kill_tree(pid)
                return {
                    "grant_id": grant,
                    "expires_in_seconds": minutes * 60,
                    "evicted_oldest": evicted,
                    "warning": (
                        "argv tool runner без контейнерной изоляции; shell-интерпретаторы и lolbin'ы "
                        "запрещены denylist'ом, runner redline остаётся defense-in-depth"
                    ),
                }
            return audited("host_shell_open", {"ttl_minutes": ttl_minutes}, go)

        @mcp.tool()
        def host_shell_exec(grant_id: str, executable: str, args: str = "", timeout_seconds: str = "30") -> str:
            """Выполнить executable с argv-аргументами в рамках живого grant.
            Shell-операторы не интерпретируются (argv-only), а powershell/cmd/python и прочие
            интерпретаторы/lolbin'ы отклоняются denylist'ом: tier-3 является runner'ом утилит,
            а не полноценным shell. Долгий exec не держит глобальный mutation-lock."""
            def go():
                grant = (grant_id or "").strip()
                record = _shell_grant_record(grant)
                if record is None:
                    raise ValueError("grant_id: отсутствует или истёк; открой новый host_shell_open")
                timeout = _clamp_int(timeout_seconds, 1, 600, 30)
                argv = _shell_argv(executable, args)
                grant_lock = record.get("lock")
                if not (hasattr(grant_lock, "acquire") and hasattr(grant_lock, "release")):
                    raise ValueError("grant_id: повреждённое состояние grant")

                def remember_pid(pid: int) -> None:
                    with _SHELL_GRANTS_LOCK:
                        current = _SHELL_GRANTS.get(grant)
                        if current is record:
                            current["pid"] = pid
                            return
                    # close/expiry могли отозвать grant в крошечном окне между
                    # Popen и pid_callback: такой ребёнок не имеет права уйти сиротой.
                    hostos.kill_tree(pid)

                # Одна команда на grant; разные grants могут идти параллельно,
                # не блокируя winget/sc/clean глобальным mutation-lock.
                # cwd пробрасывается в сам процесс: раньше argv резолвился от
                # проекта, а ребёнок стартовал в cwd hostmcp — команды с
                # относительными путями работали не там.
                with grant_lock:
                    try:
                        return _run(argv, timeout=timeout, pid_callback=remember_pid, cwd=_shell_cwd())
                    finally:
                        with _SHELL_GRANTS_LOCK:
                            current = _SHELL_GRANTS.get(grant)
                            if current is record:
                                current["pid"] = None
            return audited(
                "host_shell_exec",
                {"grant_id": grant_id, "executable": executable, "args": args, "timeout_seconds": timeout_seconds},
                go,
            )

        @mcp.tool()
        def host_shell_close(grant_id: str) -> str:
            """Досрочно отозвать tier-3 session grant и убить его активное process tree."""
            def go():
                record = None
                with _SHELL_GRANTS_LOCK:
                    record = _SHELL_GRANTS.pop((grant_id or "").strip(), None)
                killed_pid = _kill_grant_process(record) if record is not None else None
                return {"revoked": record is not None, "killed_pid": killed_pid}
            return audited("host_shell_close", {"grant_id": grant_id}, go)

    return mcp


def _transport_security(port: int):
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"],
        allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"],
    )


def main() -> None:
    # v1 сознательно Windows-only: winget/sc/PowerShell semantics нельзя молча
    # подменять POSIX-командами. POSIX-сборки используются только в unit-тестах.
    if sys.platform != "win32":
        print("host-mcp v1 is Windows-only; refusing to start on this platform", file=sys.stderr)
        raise SystemExit(2)
    token = (os.environ.get("HOSTMCP_TOKEN") or "").strip()
    if not token:
        print("HOSTMCP_TOKEN is required; refusing to start host-mcp", file=sys.stderr)
        raise SystemExit(2)
    requested_tier = (os.environ.get("HOSTMCP_TIER") or "diag").strip().lower()
    tier = _effective_tier(requested_tier)
    port = int(os.environ.get("MCP_HTTP_PORT", "8802"))
    _write_effective_status(requested_tier, tier, port)
    mcp = make_server(tier)

    # Не mcp.run: нужно обернуть Starlette app bearer-мидлварью до uvicorn.
    import anyio
    import uvicorn

    async def serve() -> None:
        config = uvicorn.Config(
            build_http_app(mcp, port, token),
            host="127.0.0.1",
            port=port,
            log_level=mcp.settings.log_level.lower(),
        )
        await uvicorn.Server(config).serve()

    anyio.run(serve)


if __name__ == "__main__":
    main()
