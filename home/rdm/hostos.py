import contextlib
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from rdm.childproc import base_child_env, shim_cmdline

try:
    import psutil
except ImportError:
    psutil = None

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_LAUNCH_BASE = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP

LAUNCH_FLAGS = (
    _LAUNCH_BASE | _CREATE_BREAKAWAY_FROM_JOB
    if sys.platform == "win32"
    else 0
)

_spawned: set[int] = set()


def state_dir() -> pathlib.Path:
    """Машинно-глобальное состояние rdm: pid-файлы, локи, runner-конфиги, логи.

    НЕ temp: Storage Sense и клинеры вытирают %TEMP% — потеря pid-файлов при
    живых сервисах превращала их в зомби, а исчезающий lock ломал mutex.
    Домашний каталог плагин восстанавливает в реальное значение, поэтому
    состояние едино через границу песочницы без хаков. RDM_STATE_DIR —
    override для тестов и изолированных прогонов.
    """
    override = os.environ.get("RDM_STATE_DIR", "").strip()
    if override:
        return pathlib.Path(override)
    return pathlib.Path.home() / ".devbox" / "state"


def tempdir() -> pathlib.Path:
    """Машинно-глобальный temp для состояния rdm.

    Песочница plugin-host'а scoped'ит TEMP/TMP per-plugin, а pid-файлы и
    watchdog-lock — машинно-глобальная инфраструктура: раздвоение вселенных
    tempdir порождает парные watchdog'и, которые вечно убивают сервисы друг
    друга через общие порты. Внутри scoped-окружения (маркер sidecar-env)
    выводим настоящий пользовательский temp из USERPROFILE — его plugin
    восстанавливает в реальное значение. Вне песочницы поведение не меняется.
    """
    t = pathlib.Path(tempfile.gettempdir())
    if sys.platform != "win32" or "sidecar-env" not in os.path.normcase(str(t)):
        return t
    profile = os.environ.get("USERPROFILE", "")
    if not profile or "sidecar-env" in os.path.normcase(profile):
        return t
    candidate = pathlib.Path(profile) / "AppData" / "Local" / "Temp"
    return candidate if candidate.is_dir() else t


def _netstat_parse(text: str, port: int) -> int | None:
    suffix = f":{port}"
    for line in text.splitlines():
        fields = line.split()
        if (
            len(fields) < 5
            or fields[0].upper() != "TCP"
            or fields[3].upper() != "LISTENING"
        ):
            continue
        if not fields[1].endswith(suffix):
            continue
        try:
            return int(fields[4])
        except ValueError:
            return None
    return None


def find_pid_by_port(port: int) -> int | None:
    if psutil is not None:
        for conn in psutil.net_connections(kind="tcp"):
            if (
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and conn.laddr.port == port
            ):
                return conn.pid
        return None
    result = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True)
    return _netstat_parse(result.stdout.decode("utf-8", errors="replace"), port)


def process_cwd(pid: int) -> str | None:
    if psutil is None:
        return None
    try:
        return psutil.Process(pid).cwd()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def process_exe(pid: int) -> str | None:
    """Executable владельца pid для диагностики коллизий портов."""
    if psutil is None:
        return None
    try:
        return psutil.Process(pid).exe()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def iter_cmdlines() -> list[tuple[int, list[str]]]:
    """Снимок cmdline всех читаемых процессов; без psutil reconcile невозможен."""
    if psutil is None:
        return []
    rows: list[tuple[int, list[str]]] = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = proc.info.get("cmdline") or proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if cmdline:
            rows.append((int(proc.info.get("pid") or proc.pid), list(cmdline)))
    return rows


def process_cmdline(pid: int) -> list[str]:
    """Cmdline одного pid без substring-интерпретации; нужен exact ownership-match."""
    if psutil is None:
        return []
    try:
        return list(psutil.Process(pid).cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []


def cmdline_matches(pid: int, marker: str) -> bool:
    if psutil is None or not marker:
        return False
    try:
        cmdline = psutil.Process(pid).cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return marker in " ".join(" ".join(cmdline).split())


def create_time(pid: int) -> float | None:
    if psutil is None:
        return None
    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def owned(pid: int, recorded: float | None, marker: str) -> bool:
    if cmdline_matches(pid, marker):
        return True
    return recorded is not None and create_time(pid) == recorded


class ActionLockError(RuntimeError):
    """Конкурент держит lock-файл дольше timeout."""


_LOCK_OFFSET = 4096


def _lock_region(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_region(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _holder_pid(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    text = os.read(fd, 128).decode("utf-8", errors="replace").strip()
    return text.split("|", 1)[0] if text else ""


@contextlib.contextmanager
def action_lock(path: pathlib.Path, timeout: float = 10.0, poll: float = 0.05):
    """Кросс-процессный мьютекс для мутирующих действий devbox.

    Регион блокировки смещён за контент: Windows LockFile закрывает чужим
    хендлам чтение заблокированного диапазона, а pid держателя в начале
    файла должен оставаться читаемым конкуренту для сообщения об ошибке.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + timeout
    locked = False
    try:
        while not locked:
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            try:
                _lock_region(fd)
                locked = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise ActionLockError(f"pid {_holder_pid(fd) or 'unknown'}") from None
                time.sleep(poll)
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}|{create_time(os.getpid()) or ''}\n".encode("ascii"))
        yield
    finally:
        if locked:
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            _unlock_region(fd)
        os.close(fd)


def _resolve(argv: list[str]) -> list[str] | str:
    """Разрешить exe и безопасно завернуть .cmd/.bat в System32 cmd.exe.

    Возврат строки для шима осознанный: CreateProcess на Windows принимает её
    как уже разобранную командную строку, а childproc.shim_cmdline квотит аргументы
    без удвоения кавычек list2cmdline. Голый `cmd` здесь не используется никогда —
    он резолвится через cwd раньше PATH и потому hijack'абелен.
    """
    exe = argv[0]
    if not os.path.isabs(exe):
        found = shutil.which(exe)
        if found:
            exe = os.path.abspath(found)
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return shim_cmdline(exe, argv[1:])
    return [exe, *argv[1:]]


_ENV_UNSET = object()


def spawn(
    argv: list[str],
    *,
    cwd: pathlib.Path | str | None = None,
    stdout_path: pathlib.Path | str | None = None,
    stderr_path: pathlib.Path | str | None = None,
    env: dict[str, str] | None | object = _ENV_UNSET,
) -> int:
    """Spawn фонового процесса без неявного наследования секретов родителя.

    production-callers обязаны передавать явный env. Совместимый вызов без env
    (включая старые тестовые helpers) получает whitelist base_child_env(), а не
    полное os.environ: env=None у subprocess был fail-open наследованием всех
    токенов родительской сессии.
    """
    stdout = open(stdout_path, "ab") if stdout_path is not None else subprocess.DEVNULL
    stderr = open(stderr_path, "ab") if stderr_path is not None else subprocess.DEVNULL
    resolved = _resolve(list(argv))
    effective_env = base_child_env() if env is _ENV_UNSET or env is None else env
    kwargs = {
        "cwd": cwd,
        "stdout": stdout,
        "stderr": stderr,
        "env": effective_env,
        "shell": False,
        "start_new_session": sys.platform != "win32",
    }
    try:
        try:
            proc = subprocess.Popen(resolved, creationflags=LAUNCH_FLAGS, **kwargs)
        except OSError:
            if sys.platform != "win32" or LAUNCH_FLAGS == _LAUNCH_BASE:
                raise
            # CREATE_BREAKAWAY_FROM_JOB отклоняется, когда процесс в job без breakaway
            proc = subprocess.Popen(resolved, creationflags=_LAUNCH_BASE, **kwargs)
    finally:
        if stdout_path is not None:
            stdout.close()
        if stderr_path is not None:
            stderr.close()
    _spawned.add(proc.pid)
    return proc.pid


def _reap_if_direct_child(pid: int) -> None:
    if pid not in _spawned:
        return
    _spawned.discard(pid)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            reaped, _ = os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            return
        if reaped == pid:
            return
        time.sleep(0.05)


def kill(pid: int) -> None:
    """Убить один процесс без дерева: дети watchdog (ingress и прочие host-
    сервисы) отслеживаются своими pid-файлами и не должны умирать вместе с
    supervisor'ом — рестарт watch не должен ронять сервисы."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    _reap_if_direct_child(pid)


def kill_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        return
    try:
        pgid = os.getpgid(pid)
        # killpg по собственной группе убил бы сам хост
        if pgid == os.getpgid(0):
            os.kill(pid, signal.SIGKILL)
        else:
            os.killpg(pgid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    _reap_if_direct_child(pid)