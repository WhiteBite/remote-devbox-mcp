import subprocess
import sys
import time

from rdm import docker


class _FakePopen:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "", expire: bool = False):
        self.calls: list[dict] = []
        self._stdout = stdout
        self._returncode = returncode
        self._stderr = stderr
        self._expire = expire
        self.returncode = returncode
        self.pid = 4242
        self.killed = False

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": argv, **kwargs})
        return self

    def communicate(self, input=None, timeout=None):
        if self._expire:
            self._expire = False
            raise subprocess.TimeoutExpired("docker", timeout)
        return self._stdout, self._stderr

    def kill(self):
        self.killed = True


def _patch_popen(monkeypatch, popen):
    monkeypatch.setattr(subprocess, "Popen", popen)


def test_compose_command_shape(monkeypatch):
    popen = _FakePopen()
    _patch_popen(monkeypatch, popen)
    result = docker.compose("up", "-d", "toolbox", compose_file="custom.yml")
    assert popen.calls[0]["argv"] == [
        "docker", "compose", "-f", "custom.yml", "up", "-d", "toolbox",
    ]
    assert isinstance(popen.calls[0]["argv"], list)
    assert result.returncode == 0


def test_compose_default_compose_file(monkeypatch):
    popen = _FakePopen()
    _patch_popen(monkeypatch, popen)
    docker.compose("ps")
    argv = popen.calls[0]["argv"]
    assert argv[:2] == ["docker", "compose"]
    assert argv[2] == "-f"
    assert argv[3].endswith("home/docker-compose.yml") or argv[3].endswith("home\\docker-compose.yml")
    assert argv[4:] == ["ps"]


def test_compose_ps_format(monkeypatch):
    popen = _FakePopen(stdout="rdm-toolbox Up (healthy)\n")
    _patch_popen(monkeypatch, popen)
    out = docker.compose_ps("c.yml")
    assert out == "rdm-toolbox Up (healthy)\n"
    assert popen.calls[0]["argv"] == [
        "docker", "compose", "-f", "c.yml", "ps",
        "--format", "{{.Name}} {{.Status}}",
    ]


def test_compose_timeout_returns_124_and_kills_tree(monkeypatch):
    popen = _FakePopen(expire=True)
    _patch_popen(monkeypatch, popen)
    kills: list[int] = []
    monkeypatch.setattr(docker, "_kill", lambda proc: kills.append(proc.pid))
    result = docker.compose("up", "-d", timeout=5)
    assert result.returncode == 124
    assert result.stdout == ""
    assert result.stderr == "docker timeout"
    assert kills == [4242]


def test_run_timeout_returns_124(monkeypatch):
    popen = _FakePopen(expire=True)
    _patch_popen(monkeypatch, popen)
    monkeypatch.setattr(docker, "_kill", lambda proc: None)
    result = docker.run("ps", timeout=5)
    assert result.returncode == 124
    assert result.stdout == ""
    assert result.stderr == "docker timeout"


def test_exec_timeout_kills_orphaned_grandchild_holding_pipe():
    # регрессия: docker.exe убит по таймауту, а внук держит stdout-pipe —
    # subprocess.run висел бы на communicate() до бесконечности (watchdog froze)
    script = (
        "import subprocess, sys, time;"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
        "time.sleep(30)"
    )
    start = time.monotonic()
    result = docker._exec([sys.executable, "-c", script], timeout=2)
    elapsed = time.monotonic() - start
    assert result.returncode == 124
    assert result.stderr == "docker timeout"
    assert elapsed < 30
