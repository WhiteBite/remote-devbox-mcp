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
