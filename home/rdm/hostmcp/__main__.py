#!/usr/bin/env python3
"""host-mcp — доступ внешнего агента к самой машине оператора (host-access surface).

Отдельная поверхность от sandbox/toolbox: агент здесь работает с реальным ПК —
диагностика сети, диска, процессов, служб и (в admin-тировом режиме) установка
пакетов и очистка. Контейнерной изоляции нет по дизайну; граница — строгая
валидация аргументов и отсутствие произвольного shell.

Тиры (env HOSTMCP_TIER):
- `diag`  — только read-only диагностические тулы;
- `admin` — дополнительно mutating-тулы (winget, очистка %TEMP%, службы).
Полного shell нет намеренно: каждый тул — фиксированная операция с typed-и
валидированными аргументами (pattern runner-mcp, но операции зашиты в код,
а не объявлены профилем).

Элевация: процесс неэлеваирован. Действия, требующие admin (часть winget,
sc.exe), честно возвращают ошибку или вызывают интерактивный UAC у оператора —
silent elevation нет и не будет.

Транспорт: streamable-http на 127.0.0.1, наружу через auth-proxy (bearer) +
ingress /p/<port>/ — как runner-mcp. Каждый вызов — в tamper-evident аудит
%TEMP%\\rdm-hostmcp\\audit.log (тот же формат, что у runner).
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from rdm.redact import redact_text
from rdm.runner.audit import _audit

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


def _decode(data: bytes) -> str:
    """Консольные утилиты Windows пишут в OEM cp866, PowerShell с принудительным
    OutputEncoding — в UTF-8; пробуем UTF-8 и падаем на OEM."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp866" if sys.platform == "win32" else "latin-1", errors="replace")


def _run(argv: list[str], timeout: int = 20) -> dict:
    """Фиксированный argv без shell; вывод урезан, timeout убивает процесс.
    Байтовый захват: кодировка консольных утилит непредсказуема (cp866/utf-8),
    разбор в _decode — text=True тут был бы гарантированным мојibake."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        return {"exit_code": 127, "stdout": "", "stderr": f"{argv[0]} не найден"}
    except subprocess.TimeoutExpired:
        return {"exit_code": 124, "stdout": "", "stderr": f"timeout {timeout}s"}
    return {
        "exit_code": proc.returncode,
        "stdout": redact_text(_decode(proc.stdout or b"")[:_STDOUT_LIMIT]),
        "stderr": redact_text(_decode(proc.stderr or b"")[:_STDERR_LIMIT]),
    }


def _ps(script: str, timeout: int = 20) -> dict:
    """PowerShell с фиксированным скриптом; пользовательский ввод попадает
    внутрь только через _psq (single-quote с удвоением) после regex-валидации."""
    exe = "powershell.exe" if sys.platform == "win32" else "pwsh"
    prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    return _run([exe, "-NoProfile", "-NonInteractive", "-Command", prefix + script], timeout=timeout)


def _psq(value: str) -> str:
    """single-quote literal для PowerShell: единственная безопасная интерполяция."""
    return "'" + value.replace("'", "''") + "'"


def _json_result(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _validate(pattern: re.Pattern, value: str, what: str) -> str:
    if not pattern.fullmatch(value or ""):
        raise ValueError(f"{what}: недопустимое значение {value!r}")
    return value


def _clamp_int(value: int | None, lo: int, hi: int, default: int) -> int:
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

def make_server(tier: str) -> MCPServer:
    mcp = MCPServer("devbox-host")
    run_dir = Path(os.environ.get("TEMP", tempfile.gettempdir())) / "rdm-hostmcp"
    run_dir.mkdir(parents=True, exist_ok=True)

    def audited(tool: str, args: dict, fn):
        _audit({"tool": tool, "args": {k: str(v)[:200] for k, v in args.items()}}, run_dir)
        try:
            result = fn()
        except ValueError as error:
            _audit({"tool": tool, "error": str(error)[:300]}, run_dir)
            return _json_result({"error": str(error)})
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
        """Сеть машины: адаптеры, IP/DNS, системный прокси. Read-only."""
        def go():
            adapters = _ps(
                "Get-NetAdapter -ErrorAction SilentlyContinue | "
                "Select-Object Name, InterfaceDescription, Status, LinkSpeed | ConvertTo-Json"
            )
            ipcfg = _run(["ipconfig", "/all"], timeout=15) if sys.platform == "win32" else _run(["ip", "addr"], timeout=15)
            proxy = _ps(
                "Get-ItemProperty 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'"
                " -ErrorAction SilentlyContinue | "
                "Select-Object ProxyEnable, ProxyServer, AutoConfigURL | ConvertTo-Json"
            )
            return {"adapters": adapters, "ipconfig": ipcfg, "proxy": proxy}
        return audited("host_net_summary", {}, go)

    @mcp.tool()
    def host_net_test(target: str, count: str = "4") -> str:
        """Проверка связности: ping + DNS-resolve цели (hostname или IP)."""
        def go():
            host = _validate(_HOSTNAME_RE, target or "", "target")
            n = _clamp_int(count, 1, 10, 4)
            ping = _run(["ping", "-n", str(n), host], timeout=5 + n * 5)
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
            result = _run(["netstat", "-ano", "-p", "tcp"], timeout=15)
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
        """Чтение текстового файла с хоста. Только внутри allowlist-корней
        (системные журналы/конфиги), секретные зоны отклонены всегда."""
        def go():
            limit = _clamp_int(max_bytes, 256, 262144, 32768)
            raw = (path or "").strip()
            if not raw or chr(0) in raw:
                raise ValueError("path: пустой или некорректный")
            target = Path(raw)
            if not target.is_absolute() and not target.drive:
                raise ValueError("path: нужен абсолютный путь")
            resolved = target.resolve()
            denied_fragments = (
                r"\.ssh", r"\.aws", r"\.gnupg", r"\.azure", r"\.kube",
                r"\appdata\roaming\microsoft\credentials",
                r"\appdata\local\microsoft\credentials",
                r"\appdata\roaming\microsoft\protect",
                r"\cookies", r"\login data", r"\web data",
                r"\appdata\local\google\chrome\user data",
                r"\appdata\roaming\mozilla\firefox",
                "\\.git\\", r"\.env",
            )
            lowered = str(resolved).lower().replace("/", "\\")
            is_file_secret = lowered.endswith((".pem", ".key", ".pfx", ".p12", ".kdbx", ".ppk", "id_rsa", "id_ed25519"))
            if is_file_secret or any(fragment in lowered + "\\" for fragment in denied_fragments) or lowered.endswith(r"\.env"):
                raise ValueError("path: секретная зона, чтение отклонено политикой")
            home = Path.home()
            temp = Path(tempfile.gettempdir())
            allowed_roots = (
                Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "drivers" / "etc",
                temp,
                Path(os.environ.get("ProgramData", "C:/ProgramData")),
                home / ".devbox",
                home / "AppData" / "Local" / "stitch-workspaces",
            )
            project = os.environ.get("PROJECT_DIR") or ""
            roots = list(allowed_roots) + ([Path(project)] if project else [])
            if not any(_inside(resolved, root) for root in roots):
                raise ValueError(
                    "path: вне разрешённых корней (drivers/etc, TEMP, ProgramData, "
                    ".devbox, stitch-workspaces, PROJECT_DIR)"
                )
            try:
                size = resolved.stat().st_size
                data = resolved.read_bytes()[:limit]
            except FileNotFoundError:
                return {"error": f"файл не найден: {resolved}"}
            except PermissionError:
                return {"error": f"нет доступа (нужны права): {resolved}"}
            except OSError as error:
                return {"error": f"{type(error).__name__}: {error}"}
            return {
                "path": str(resolved),
                "size_bytes": size,
                "truncated": size > limit,
                "text": redact_text(_decode(data)),
            }
        return audited("host_file_read", {"path": path}, go)

    if tier != "admin":
        return mcp

    # --- tier admin: mutating --------------------------------------------

    def _winget(action: str, package_id: str, version: str = "", timeout: int = 600) -> dict:
        pid = _validate(_PACKAGE_ID_RE, package_id or "", "package_id")
        argv = [
            "winget", action, "--exact", "--id", pid,
            "--accept-source-agreements", "--accept-package-agreements",
            "--disable-interactivity",
        ]
        if version and action == "install":
            argv += ["--version", _validate(_VERSION_RE, version, "version")]
        return _run(argv, timeout=timeout)

    @mcp.tool()
    def host_package_search(query: str) -> str:
        """Поиск пакета в winget по строке (до 80 символов)."""
        def go():
            q = _validate(_QUERY_RE, (query or "").strip(), "query")
            return _run(
                ["winget", "search", q, "--accept-source-agreements", "--disable-interactivity"],
                timeout=60,
            )
        return audited("host_package_search", {"query": query}, go)

    @mcp.tool()
    def host_package_install(package_id: str, version: str = "") -> str:
        """Установка пакета winget по точному id (Publisher.App). Может занять
        минуты; при необходимости admin-прав у оператора появится окно UAC."""
        def go():
            return _winget("install", package_id, version)
        return audited("host_package_install", {"package_id": package_id, "version": version}, go)

    @mcp.tool()
    def host_package_remove(package_id: str) -> str:
        """Удаление пакета winget по точному id (Publisher.App)."""
        def go():
            return _winget("uninstall", package_id)
        return audited("host_package_remove", {"package_id": package_id}, go)

    @mcp.tool()
    def host_clean_temp(older_than_days: str = "1", dry_run: str = "true") -> str:
        """Очистка %TEMP% текущего пользователя: файлы старше N дней.
        dry_run=true (дефолт) — только отчёт, что было бы удалено."""
        def go():
            days = _clamp_int(older_than_days, 0, 365, 1)
            dry = (dry_run or "true").strip().lower() != "false"
            root = Path(tempfile.gettempdir()).resolve()
            cutoff = time.time() - days * 86400
            scanned = deleted = errors = 0
            bytes_total = bytes_deleted = 0
            skipped_locked = 0
            for dirpath, dirnames, filenames in os.walk(root):
                depth = len(Path(dirpath).relative_to(root).parts)
                if depth > 4:
                    dirnames[:] = []
                    continue
                for filename in filenames[:4000]:
                    scanned += 1
                    path = Path(dirpath) / filename
                    try:
                        st = path.lstat()
                        if st.st_mtime > cutoff or not path.is_file() or path.is_symlink():
                            continue
                        bytes_total += st.st_size
                        if dry:
                            deleted += 1
                            bytes_deleted += st.st_size
                            continue
                        try:
                            path.unlink()
                            deleted += 1
                            bytes_deleted += st.st_size
                        except OSError:
                            skipped_locked += 1
                    except OSError:
                        errors += 1
                if scanned >= 20000:
                    break
            return {
                "temp_root": str(root),
                "older_than_days": days,
                "dry_run": dry,
                "files_scanned": scanned,
                "files_matched" if dry else "files_deleted": deleted,
                "mb": round(bytes_deleted / 1048576, 1),
                "locked_or_busy": skipped_locked,
                "errors": errors,
            }
        return audited("host_clean_temp", {"older_than_days": older_than_days, "dry_run": dry_run}, go)

    @mcp.tool()
    def host_service_control(name: str, action: str) -> str:
        """Управление службой Windows: action start|stop|restart. Часто требует
        admin-прав — ошибка возвращается честно."""
        def go():
            svc = _validate(re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{0,60}$"), name or "", "name")
            act = (action or "").strip().lower()
            if act not in ("start", "stop", "restart"):
                raise ValueError("action: start|stop|restart")
            results = []
            steps = ["stop", "start"] if act == "restart" else [act]
            for step in steps:
                results.append({step: _run(["sc.exe", step, svc], timeout=30)})
                if step == "stop" and act == "restart":
                    time.sleep(1.0)
            return {"service": svc, "results": results}
        return audited("host_service_control", {"name": name, "action": action}, go)

    return mcp


def _transport_security(port: int):
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"],
        allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"],
    )


def main() -> None:
    tier = (os.environ.get("HOSTMCP_TIER") or "diag").strip().lower()
    if tier not in ("diag", "admin"):
        tier = "diag"
    port = int(os.environ.get("MCP_HTTP_PORT", "8802"))
    mcp = make_server(tier)
    mcp.run(
        transport="streamable-http",
        host="127.0.0.1",
        port=port,
        transport_security=_transport_security(port),
    )


if __name__ == "__main__":
    main()
