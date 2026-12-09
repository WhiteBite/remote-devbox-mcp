"""hermetic tests for home/docker/devbox-session.mjs (node CLI, zero-dep).

Скипаются, если на машине нет node — в CI и на dev-хосте node есть всегда.
Гоняют реальный CLI подпроцессом против tmp-репозитория: это единственный
честный способ проверить контракт, которым пользуется агент через bash-тул.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[2] / "home" / "docker" / "devbox-session.mjs"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node не установлен")

if shutil.which("git") is None:
    pytestmark = pytest.mark.skip(reason="git не установлен")


def run_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [NODE, str(CLI), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "test")
    (tmp_path / "a.txt").write_text("hi\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def checkpoint(repo: Path, *extra: str) -> dict:
    result = run_cli("checkpoint", *extra, cwd=repo)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_bootstrap_empty_journal(repo: Path):
    result = run_cli("bootstrap", cwd=repo)
    assert result.returncode == 0
    assert "checkpoints total: 0" in result.stdout
    assert "первая сессия" in result.stdout


def test_checkpoint_writes_index_and_markdown(repo: Path):
    out = checkpoint(repo, "--summary", "сделали X", "--done", "а;б", "--next", "дальше")
    assert out["ok"] is True
    index = repo / ".devbox" / "sessions" / "index.jsonl"
    assert index.exists()
    entry = json.loads(index.read_text(encoding="utf-8").strip().splitlines()[0])
    assert entry["summary"] == "сделали X"
    assert entry["done"] == ["а", "б"]
    assert entry["next"] == ["дальше"]
    assert entry["git"]["head"]
    assert entry["git"]["branch"]
    md_files = list((repo / ".devbox" / "sessions").rglob("*.md"))
    assert any(out["id"] in f.name for f in md_files)
    assert (repo / ".devbox" / "sessions" / "README.md").exists()


def test_checkpoint_requires_summary(repo: Path):
    result = run_cli("checkpoint", cwd=repo)
    assert result.returncode == 2
    assert "--summary" in result.stderr


def test_bootstrap_after_checkpoints(repo: Path):
    checkpoint(repo, "--summary", "первый", "--next", "второй шаг")
    checkpoint(repo, "--summary", "второй")
    result = run_cli("bootstrap", cwd=repo)
    assert "checkpoints total: 2" in result.stdout
    assert "первый" in result.stdout
    assert "второй шаг" in result.stdout


def test_bootstrap_reports_new_commits(repo: Path):
    checkpoint(repo, "--summary", "точка отсчёта")
    (repo / "b.txt").write_text("new\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "second commit")
    result = run_cli("bootstrap", cwd=repo)
    assert "second commit" in result.stdout


def test_dirty_files_captured(repo: Path):
    checkpoint(repo, "--summary", "base")
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    result = run_cli("bootstrap", cwd=repo)
    assert "Незакоммиченное сейчас" in result.stdout
    assert "a.txt" in result.stdout


def test_list_returns_json(repo: Path):
    checkpoint(repo, "--summary", "one")
    checkpoint(repo, "--summary", "two")
    result = run_cli("list", cwd=repo)
    entries = json.loads(result.stdout)
    assert [e["summary"] for e in entries] == ["one", "two"]


def test_lint_ok_and_missing_journal(repo: Path, tmp_path: Path):
    checkpoint(repo, "--summary", "one")
    assert run_cli("lint", cwd=repo).returncode == 0
    empty = tmp_path / "empty"
    empty.mkdir()
    assert run_cli("lint", cwd=empty).returncode == 0


def test_lint_detects_corruption(repo: Path):
    checkpoint(repo, "--summary", "one")
    index = repo / ".devbox" / "sessions" / "index.jsonl"
    with index.open("a", encoding="utf-8") as fh:
        fh.write("{broken json\n")
    result = run_cli("lint", cwd=repo)
    assert result.returncode == 1
    assert "невалидный JSON" in result.stderr


def test_summary_length_capped(repo: Path):
    long_summary = "x" * 5000
    checkpoint(repo, "--summary", long_summary)
    index = repo / ".devbox" / "sessions" / "index.jsonl"
    entry = json.loads(index.read_text(encoding="utf-8").strip().splitlines()[0])
    assert len(entry["summary"]) == 2000


def test_works_outside_git_repo(tmp_path: Path):
    out = run_cli("checkpoint", "--summary", "без git", cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    index = tmp_path / ".devbox" / "sessions" / "index.jsonl"
    entry = json.loads(index.read_text(encoding="utf-8").strip().splitlines()[0])
    assert entry["git"] is None
    result = run_cli("bootstrap", cwd=tmp_path)
    assert "не git-репозиторий" in result.stdout


def test_rebased_checkpoint_base_reported_missing(repo: Path):
    checkpoint(repo, "--summary", "base")
    # убиваем точку: reset --soft не убирает объект из odb, поэтому имитируем
    # уход базы через amend + prune нельзя надёжно — вместо этого пишем
    # чекпоинт с несуществующим head вручную и проверяем ветку base_missing
    index = repo / ".devbox" / "sessions" / "index.jsonl"
    entries = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines() if line.strip()]
    entries[0]["git"]["head"] = "0" * 40
    index.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    result = run_cli("bootstrap", cwd=repo)
    assert "ушла из истории" in result.stdout
