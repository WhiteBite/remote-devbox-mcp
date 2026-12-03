import threading
import time
from pathlib import Path

from rdm import cli
from rdm.ui import control

_RDM_SOURCE = Path(__file__).resolve().parents[2] / "home" / "rdm"


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, event: dict) -> None:
        self.events.append(event)


class _ExplodingFinishedSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, event: dict) -> None:
        if event.get("status") == "finished":
            raise RuntimeError("sabotaged emit")
        self.events.append(event)


def _wait_idle(queue: control.ActionQueue, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while queue.busy():
        if time.monotonic() >= deadline:
            raise AssertionError("action queue stayed busy")
        time.sleep(0.01)


def test_submit_returns_none_while_busy_then_accepts_again(monkeypatch):
    monkeypatch.setattr(control, "sink", _RecordingSink())
    queue = control.ActionQueue()
    release = threading.Event()

    def slow() -> int:
        release.wait(5)
        return 0

    assert queue.submit(slow) is not None
    assert queue.busy()
    assert queue.submit(lambda: 0) is None
    release.set()
    _wait_idle(queue)
    assert queue.submit(lambda: 0) is not None
    _wait_idle(queue)


def test_finished_event_surfaces_rc(monkeypatch):
    recorder = _RecordingSink()
    monkeypatch.setattr(control, "sink", recorder)
    queue = control.ActionQueue()
    release = threading.Event()

    def slow() -> int:
        release.wait(5)
        return 7

    action_id = queue.submit(slow)
    release.set()
    _wait_idle(queue)

    assert [event["status"] for event in recorder.events] == ["started", "finished"]
    assert all(event["kind"] == "action" for event in recorder.events)
    finished = recorder.events[-1]
    assert finished["job_id"] == action_id
    assert finished["exit"] == 7


def test_raising_finished_emit_does_not_deadlock_queue(monkeypatch):
    monkeypatch.setattr(control, "sink", _ExplodingFinishedSink())
    queue = control.ActionQueue()

    assert queue.submit(lambda: 0) is not None
    _wait_idle(queue)

    assert not queue.busy()
    assert queue.submit(lambda: 0) is not None
    _wait_idle(queue)


def test_wrappers_delegate_to_cli_in_process(monkeypatch):
    seen: dict[str, tuple] = {}

    def fake(name: str, rc: int):
        def fn(*args):
            seen[name] = args
            return rc

        return fn

    for name, rc in {
        "apply_use": 3,
        "_allow": 4,
        "_issue_tokens": 5,
        "_doctor": 6,
        "_start": 7,
        "_down": 8,
        "_stop_host": 9,
        "_ingress": 10,
    }.items():
        monkeypatch.setattr(cli, name, fake(name, rc))

    assert control.apply_use("p") == 3
    assert control.allow_port(1234, True) == 4
    assert control.issue_tokens() == 5
    assert control.run_doctor() == 6
    assert control.start("p", False) == 7
    assert control.down() == 8
    assert control.stop_host() == 9
    assert control.ingress("stop") == 10

    assert seen["apply_use"] == ("p",)
    assert seen["_allow"] == (1234, True)
    assert seen["_issue_tokens"] == ()
    assert seen["_doctor"] == ()
    assert seen["_start"] == ("p", False)
    assert seen["_down"] == ()
    assert seen["_stop_host"] == ()
    assert seen["_ingress"] == ("stop",)


class _NeverStartedThread:
    """Fake Thread whose start() is a no-op: simulates the worker never running."""

    def __init__(self, target=None, args=(), daemon=None) -> None:
        self._target = target
        self._args = args

    def start(self) -> None:
        pass


class _ExplodingStartThread:
    def __init__(self, target=None, args=(), daemon=None) -> None:
        self._target = target
        self._args = args

    def start(self) -> None:
        raise RuntimeError("thread start sabotaged")


def test_started_event_written_before_submit_returns(monkeypatch):
    # Process-death scenario: even if the worker thread never runs at all,
    # the durable 'started' record must already exist when submit() returns.
    recorder = _RecordingSink()
    monkeypatch.setattr(control, "sink", recorder)
    monkeypatch.setattr(control.threading, "Thread", _NeverStartedThread)
    queue = control.ActionQueue()

    action_id = queue.submit(lambda: 0)

    assert action_id is not None
    assert [event["status"] for event in recorder.events] == ["started"]
    assert recorder.events[0]["job_id"] == action_id
    current = queue.current()
    assert current is not None and current["id"] == action_id


def test_started_event_present_while_action_still_running(monkeypatch):
    recorder = _RecordingSink()
    monkeypatch.setattr(control, "sink", recorder)
    queue = control.ActionQueue()
    release = threading.Event()

    def slow() -> int:
        release.wait(5)
        return 0

    queue.submit(slow)
    # before the worker finishes, the started event is already recorded
    assert [event["status"] for event in recorder.events] == ["started"]
    release.set()
    _wait_idle(queue)
    assert [event["status"] for event in recorder.events] == ["started", "finished"]


def test_thread_start_failure_releases_lock_and_records_failure(monkeypatch):
    recorder = _RecordingSink()
    monkeypatch.setattr(control, "sink", recorder)
    queue = control.ActionQueue()

    with monkeypatch.context() as m:
        m.setattr(control.threading, "Thread", _ExplodingStartThread)
        action_id = queue.submit(lambda: 0)

    # the failure is durably recorded under the returned id, and the queue
    # is not wedged: a later action must still run.
    assert action_id is not None
    assert not queue.busy()
    assert [event["status"] for event in recorder.events] == ["started", "finished"]
    finished = recorder.events[-1]
    assert finished["job_id"] == action_id
    assert finished["exit"] == 1
    assert "RuntimeError" in finished["payload"]["error"]
    assert "thread start sabotaged" in finished["payload"]["error"]

    assert queue.submit(lambda: 0) is not None
    _wait_idle(queue)


def test_worker_exception_details_land_in_finished_payload(monkeypatch):
    recorder = _RecordingSink()
    monkeypatch.setattr(control, "sink", recorder)
    queue = control.ActionQueue()

    def exploding() -> int:
        raise ValueError("compose exploded with details")

    action_id = queue.submit(exploding)
    _wait_idle(queue)

    assert [event["status"] for event in recorder.events] == ["started", "finished"]
    finished = recorder.events[-1]
    assert finished["job_id"] == action_id
    assert finished["exit"] == 1
    error = finished["payload"]["error"]
    assert "ValueError" in error
    assert "compose exploded with details" in error
    assert len(error) <= 200


def test_worker_exception_error_text_is_redacted(monkeypatch):
    recorder = _RecordingSink()
    monkeypatch.setattr(control, "sink", recorder)
    queue = control.ActionQueue()

    def leaking() -> int:
        raise RuntimeError("token=supersecretvalue123 exploded")

    queue.submit(leaking)
    _wait_idle(queue)

    error = recorder.events[-1]["payload"]["error"]
    assert "supersecretvalue123" not in error
    assert "[REDACTED]" in error


def test_no_redirect_stdout_in_rdm_source():
    offenders = [
        str(path.relative_to(_RDM_SOURCE))
        for path in _RDM_SOURCE.rglob("*.py")
        if "redirect_stdout" in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert offenders == []
