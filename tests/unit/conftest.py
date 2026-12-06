import pytest


@pytest.fixture(autouse=True)
def _no_machine_process_scan(monkeypatch):
    """Unit-уровень не видит таблицу процессов машины.

    Reconcile-пути (kill_stray_hostmcp_processes) сканируют все процессы через
    psutil: ~4 с на тест и, хуже, возможность убить живой hostmcp разработчика.
    Тесты, которым нужен конкретный снимок, подменяют iter_cmdlines своим.
    Реальный скан проверяют integration-тесты.
    """
    from rdm import hostos

    monkeypatch.setattr(hostos, "iter_cmdlines", lambda: [])


@pytest.fixture(autouse=True)
def _win32_module_stubs(monkeypatch):
    """Posix-раннеры: тесты, патчащие sys.platform='win32', не должны умирать
    на win32-only импортах (msvcrt). Сама блокировка здесь не проверяется —
    реальный msvcrt/fcntl покрыт платформенными ногами CI."""
    import sys
    import types

    if sys.platform == "win32":
        return
    if "msvcrt" not in sys.modules:
        fake = types.ModuleType("msvcrt")
        fake.LK_NBLCK = 2
        fake.LK_UNLCK = 3
        fake.locking = lambda fd, mode, nbytes: None
        monkeypatch.setitem(sys.modules, "msvcrt", fake)
