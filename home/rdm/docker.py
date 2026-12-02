from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from rdm import hostos
from rdm.childproc import base_child_env

_DEFAULT_COMPOSE_FILE = str(Path(__file__).resolve().parent.parent / "docker-compose.yml")
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _kill(proc: subprocess.Popen[str]) -> None:
    """Убить ребёнка вместе с внуками.

    subprocess.run на timeout убивает только прямого ребёнка; сирота-внук
    (docker-compose.exe, переживший docker.exe) держит stdout-pipe открытым,
    и повторный communicate() внутри run() висит на EOF бесконечно.
    """
    hostos.kill_tree(proc.pid)
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _exec(
    argv: list[str],
    *,
    input: str | None = None,
    timeout: int = 120,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    popen_kwargs: dict[str, object] = {}
    if sys.platform != "win32":
        # своя process group, чтобы killpg в _kill_tree добивал внуков
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_CREATE_NO_WINDOW,
        # docker-cli исполняет credential/helper plugins: не отдаём им unrelated
        # секреты родителя, только системный whitelist и docker-контекст.
        env=base_child_env(),
        **popen_kwargs,
    )
    try:
        stdout, stderr = proc.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        try:
            # Жёсткий дедлайн и на финальный дренаж: внук, унаследовавший
            # stdout-pipe, держит его открытым вечно, и communicate() без
            # timeout раньше висел здесь бесконечно (замороженный watchdog).
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # Дедлайн важнее хвоста вывода: закрываем pipe'ы на своей стороне —
            # зависший читатель внутри communicate не нужен, процесс уже убит.
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        return subprocess.CompletedProcess(argv, 124, "", "docker timeout")
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def compose(
    *args: str,
    compose_file: str = _DEFAULT_COMPOSE_FILE,
    cwd: str | None = None,
    timeout: int = 120,
    exe: str = "docker",
) -> subprocess.CompletedProcess[str]:
    argv = [exe, "compose", "-f", compose_file, *args]
    try:
        return _exec(argv, timeout=timeout, cwd=cwd)
    except FileNotFoundError:
        return subprocess.CompletedProcess([exe], 127, "", f"{exe} not found")


def compose_ps(compose_file: str, fmt: str = "{{.Name}} {{.Status}}", exe: str = "docker") -> str:
    result = compose("ps", "--format", fmt, compose_file=compose_file, exe=exe)
    return result.stdout


def run(
    *args: str,
    input: str | None = None,
    timeout: int = 120,
    exe: str = "docker",
) -> subprocess.CompletedProcess[str]:
    argv = [exe, *args]
    try:
        return _exec(argv, input=input, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess([exe], 127, "", f"{exe} not found")
