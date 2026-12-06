import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

import pytest
from rdm import hostos

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_DETACHED_PROCESS = 0x00000008

TOY_SCRIPT = (
    "import socket,time;"
    "s=socket.socket();s.bind(('127.0.0.1',0));s.listen();"
    "print(s.getsockname()[1],flush=True);time.sleep(60)"
)

_CHILD_LOCK_HOLDER = (
    "import pathlib, sys\n"
    "sys.path.insert(0, {home!r})\n"
    "from rdm import hostos\n"
    "with hostos.action_lock(pathlib.Path({path!r}), timeout=5.0):\n"
    "    print('locked', flush=True)\n"
    "    sys.stdin.readline()\n"
)


class _FakeNoSuchProcess(Exception):
    pass


class _FakeAccessDenied(Exception):
    pass


class _FakeProcess:
    def __init__(self, cmdline):
        self._cmdline = cmdline

    def cmdline(self):
        return self._cmdline

    def create_time(self):
        return _FakePsutil.create_time_value


class _FakePsutil:
    NoSuchProcess = _FakeNoSuchProcess
    AccessDenied = _FakeAccessDenied
    create_time_value = 100.0

    @staticmethod
    def Process(pid):
        if pid < 0:
            raise _FakeNoSuchProcess(pid)
        return _FakeProcess(["python", "serve.py", "--port", "8080"])


def _wait_until(predicate, timeout=15.0, interval=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _read_port(path, timeout=15.0):
    def read():
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        return int(text.split()[0]) if text else None

    return _wait_until(read, timeout=timeout)


def test_tempdir_uses_env(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert hostos.tempdir() == tmp_path


def test_netstat_parse_port_not_substring():
    text = (
        "  TCP    0.0.0.0:8080    0.0.0.0:0    LISTENING    4321\n"
        "  TCP    0.0.0.0:80      0.0.0.0:0    LISTENING    8765\n"
    )
    assert hostos._netstat_parse(text, 80) == 8765
    assert hostos._netstat_parse(text, 8080) == 4321
    only_8080 = "  TCP    0.0.0.0:8080    0.0.0.0:0    LISTENING    4321\n"
    assert hostos._netstat_parse(only_8080, 80) is None


def test_psutil_absent_falls_back_to_netstat(monkeypatch):
    monkeypatch.setattr(hostos, "psutil", None)
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=b"  TCP    127.0.0.1:54321    0.0.0.0:0    LISTENING    4242\n",
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert hostos.find_pid_by_port(54321) == 4242
    assert seen["argv"][0] == "netstat"


def test_cmdline_marker_matches(monkeypatch):
    monkeypatch.setattr(hostos, "psutil", _FakePsutil)
    assert hostos.cmdline_matches(1, "--port 8080") is True
    assert hostos.cmdline_matches(1, "missing") is False
    assert hostos.cmdline_matches(-1, "python") is False


def test_cmdline_absent_psutil_returns_false(monkeypatch):
    monkeypatch.setattr(hostos, "psutil", None)
    assert hostos.cmdline_matches(1, "python") is False


def test_create_time_guard_rejects_reused_pid(monkeypatch):
    monkeypatch.setattr(hostos, "psutil", _FakePsutil)
    recorded = hostos.create_time(42)
    assert recorded == 100.0
    monkeypatch.setattr(_FakePsutil, "create_time_value", 200.0)
    assert hostos.create_time(42) != recorded


def test_create_time_absent_psutil_returns_none(monkeypatch):
    monkeypatch.setattr(hostos, "psutil", None)
    assert hostos.create_time(1) is None


def test_spawn_flags_win32():
    assert hostos.LAUNCH_FLAGS & CREATE_DETACHED_PROCESS == 0
    if sys.platform == "win32":
        assert hostos.LAUNCH_FLAGS == (
            CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        )
    else:
        assert hostos.LAUNCH_FLAGS == 0


def test_spawn_find_kill_roundtrip(tmp_path):
    stdout = tmp_path / "toy.out"
    stderr = tmp_path / "toy.err"
    pid = hostos.spawn(
        [sys.executable, "-c", TOY_SCRIPT],
        cwd=tmp_path,
        stdout_path=stdout,
        stderr_path=stderr,
    )
    try:
        port = _read_port(stdout)
        assert port is not None
        found = _wait_until(lambda: hostos.find_pid_by_port(port))
        assert found == pid
        hostos.kill_tree(pid)
        assert _wait_until(lambda: hostos.find_pid_by_port(port) is None)
    finally:
        hostos.kill_tree(pid)


def test_action_lock_writes_holder_pid(tmp_path):
    path = tmp_path / "action.lock"
    with hostos.action_lock(path, timeout=1.0):
        text = path.read_text(encoding="utf-8")
    assert text.startswith(f"{os.getpid()}|")


def test_action_lock_released_for_next_acquire(tmp_path):
    path = tmp_path / "action.lock"
    with hostos.action_lock(path, timeout=1.0):
        pass
    with hostos.action_lock(path, timeout=1.0):
        pass


def test_action_lock_blocks_same_process_other_handle(tmp_path):
    path = tmp_path / "action.lock"
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with hostos.action_lock(path, timeout=1.0):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5)
        with pytest.raises(hostos.ActionLockError) as error:
            with hostos.action_lock(path, timeout=0.0):
                pass
        assert f"pid {os.getpid()}" in str(error.value)
    finally:
        release.set()
        thread.join(timeout=5)


def test_action_lock_waits_until_holder_releases(tmp_path):
    path = tmp_path / "action.lock"
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with hostos.action_lock(path, timeout=1.0):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    release.set()
    with hostos.action_lock(path, timeout=10.0):
        pass
    thread.join(timeout=5)


def test_action_lock_excludes_other_process(tmp_path):
    path = tmp_path / "action.lock"
    home = str(pathlib.Path(__file__).resolve().parents[2] / "home")
    code = _CHILD_LOCK_HOLDER.format(home=home, path=str(path))
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "locked"
        with pytest.raises(hostos.ActionLockError) as error:
            with hostos.action_lock(path, timeout=0.0):
                pass
        assert f"pid {proc.pid}" in str(error.value)
    finally:
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=15)
        proc.stdout.close()
        proc.stdin.close()
    with hostos.action_lock(path, timeout=10.0):
        pass

def test_tempdir_unscopes_sandboxed_temp(monkeypatch, tmp_path):
    """Plugin-host sandbox scoped TEMP must not split the rdm state universe."""
    profile = tmp_path / "user"
    real_temp = profile / "AppData" / "Local" / "Temp"
    scoped = real_temp / "sidecar-env" / "plugin_x" / "tmp"
    scoped.mkdir(parents=True)
    monkeypatch.setenv("TEMP", str(scoped))
    monkeypatch.setenv("TMP", str(scoped))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setattr(hostos.tempfile, "tempdir", None)
    if hostos.sys.platform == "win32":
        assert hostos.tempdir() == real_temp


def test_tempdir_real_temp_untouched(monkeypatch, tmp_path):
    """Outside the sandbox tempdir() passes the env value through."""
    plain = tmp_path / "plain-temp"
    plain.mkdir()
    monkeypatch.setenv("TEMP", str(plain))
    monkeypatch.setenv("TMP", str(plain))
    monkeypatch.setattr(hostos.tempfile, "tempdir", None)
    assert hostos.tempdir() == plain


def test_tempdir_scoped_userprofile_falls_back(monkeypatch, tmp_path):
    """Scoped USERPROFILE means we cannot recover the real temp: keep scoped."""
    scoped = tmp_path / "sidecar-env" / "plugin_x" / "tmp"
    scoped.mkdir(parents=True)
    monkeypatch.setenv("TEMP", str(scoped))
    monkeypatch.setenv("TMP", str(scoped))
    monkeypatch.setenv("USERPROFILE", str(scoped.parent))
    monkeypatch.setattr(hostos.tempfile, "tempdir", None)
    assert hostos.tempdir() == scoped


def test_state_dir_home_default(monkeypatch):
    monkeypatch.delenv("RDM_STATE_DIR", raising=False)
    monkeypatch.setenv("USERPROFILE" if hostos.sys.platform == "win32" else "HOME", str(pathlib.Path.home()))
    assert hostos.state_dir() == pathlib.Path.home() / ".devbox" / "state"


def test_state_dir_override_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("RDM_STATE_DIR", str(tmp_path))
    assert hostos.state_dir() == tmp_path
