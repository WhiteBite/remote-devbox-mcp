import hashlib
import json
import os
import threading
import time
from pathlib import Path

_ROTATE_BYTES = 10 * 1024 * 1024
_LOCK = threading.Lock()


def _last_entry_hash(log: Path) -> str:
    """Hash последней валидной строки JSONL; нужен как continuity anchor ротации."""
    try:
        for line in reversed(log.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            value = entry.get("hash") if isinstance(entry, dict) else None
            if isinstance(value, str) and len(value) == 64:
                return value
    except OSError:
        pass
    return ""


def _audit(obj: object, run_dir: Path) -> None:
    """JSONL-аудит с SHA-256 цепочкой (tamper-evident) и ротацией 10МБ.

    Ротация НЕ начинает цепочку с нуля: первый entry нового audit.log ссылается
    на последний hash ушедшего audit.log.1. Иначе rotation была криптографическим
    разрывом и позволяла незаметно подменить старый хвост.
    """
    with _LOCK:
        log = run_dir / "audit.log"
        chain = run_dir / "audit.chain"
        prev = chain.read_text().strip() if chain.exists() else ""
        try:
            if log.exists() and log.stat().st_size > _ROTATE_BYTES:
                if not prev:
                    # Совместимость с файлами, созданными старым кодом, где chain
                    # при ротации удалялся: anchor восстанавливаем из последней строки.
                    prev = _last_entry_hash(log)
                os.replace(log, run_dir / "audit.log.1")
        except OSError:
            pass
        if not prev and not chain.exists():
            prev = "0" * 64
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": obj, "prev": prev}
        h = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
        entry["hash"] = h
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            chain.write_text(h)
        except OSError:
            pass
