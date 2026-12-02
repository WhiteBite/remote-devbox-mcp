"""Verify the runner audit.log SHA-256 chain (rdm.runner.audit) and report the first break.

Each entry hashes {ts, event, prev} and carries prev = hash of the previous
entry, genesis being 64 zeros. A line whose stored hash does not match its
payload, or whose prev does not match the preceding hash, is the first break.
Rotation is continuity-preserving: the first entry of audit.log references the
last hash retained in audit.log.1 instead of restarting at genesis.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
from dataclasses import dataclass

GENESIS = "0" * 64


@dataclass(frozen=True)
class ChainReport:
    ok: bool
    entries: int
    broken_line: int | None
    reason: str


def default_audit_log() -> pathlib.Path:
    return pathlib.Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "rdm-runner" / "audit.log"


def _rehash(entry: dict) -> str:
    payload = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _read_entries(path: pathlib.Path) -> tuple[list[dict] | None, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        return None, f"cannot read {path}: {error}"
    entries: list[dict] = []
    for number, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
        except ValueError:
            return None, f"entry is not valid JSON at line {number}"
        if not isinstance(entry, dict) or not isinstance(entry.get("hash"), str):
            return None, f"entry has no hash field at line {number}"
        entries.append(entry)
    return entries, ""


def _last_hash(path: pathlib.Path) -> str:
    entries, _ = _read_entries(path)
    return entries[-1]["hash"] if entries else ""


def _verify_entries(entries: list[dict], expected: str, base_entries: int = 0) -> ChainReport:
    for number, entry in enumerate(entries, 1):
        if _rehash(entry) != entry["hash"]:
            return ChainReport(False, base_entries + number - 1, number, f"line {number}: entry tampered (hash mismatch)")
        if entry.get("prev") != expected:
            return ChainReport(False, base_entries + number - 1, number, f"line {number}: chain break (prev != previous hash)")
        expected = entry["hash"]
    return ChainReport(True, base_entries + len(entries), None, "")


def _verify_file(path: pathlib.Path, *, rotated_segment: bool = False) -> ChainReport:
    entries, error = _read_entries(path)
    if entries is None:
        broken_line = None
        if "line " in error:
            try:
                broken_line = int(error.rsplit("line ", 1)[1])
            except ValueError:
                broken_line = None
        return ChainReport(False, 0, broken_line, error)
    if not entries:
        return ChainReport(True, 0, None, "")

    first_prev = entries[0].get("prev")
    expected = GENESIS
    base_entries = 0
    if first_prev != GENESIS:
        rotated = path.with_name(path.name + ".1")
        if rotated.exists() and not rotated_segment:
            # audit.log начинается с hash-хвоста audit.log.1. Сам rotated segment
            # проверяем внутри retained window: если это уже второй rotation,
            # более ранний кусок физически перезаписан и не может быть доказан.
            rotated_report = _verify_file(rotated, rotated_segment=True)
            if not rotated_report.ok:
                return rotated_report
            if _last_hash(rotated) != first_prev:
                return ChainReport(
                    False,
                    rotated_report.entries,
                    1,
                    "line 1: rotation continuity break (prev != audit.log.1 tail hash)",
                )
            base_entries = rotated_report.entries
            expected = str(first_prev)
        elif rotated_segment:
            # Более раннее rotation-окно перезаписано retention=1; внутри retained
            # файла принимаем первый prev как внешний seed, но дальше цепочку
            # проверяем строго. Это честная граница проверки, а не silent trust.
            expected = str(first_prev)
        else:
            return ChainReport(False, 0, 1, "line 1: chain break (rotated predecessor missing)")
    return _verify_entries(entries, expected, base_entries)


def verify_file(path: pathlib.Path) -> ChainReport:
    return _verify_file(path)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    path = pathlib.Path(argv[0]) if argv else default_audit_log()
    report = verify_file(path)
    if report.ok:
        print(f"audit chain OK: {report.entries} entries in {path}")
        return 0
    print(f"audit chain BROKEN: {report.reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
