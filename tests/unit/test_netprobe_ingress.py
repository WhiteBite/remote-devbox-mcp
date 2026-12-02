import subprocess

from rdm import docker, netprobe

RELAY_LOG = "your url is: https://devbox-abcd1234.loca.lt\n"


def _completed(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["docker"], 0, stdout, "")


def test_relay_mode_prefers_tunnel_url(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(RELAY_LOG))

    url = netprobe.ingress_url({"INGRESS_MODE": "relay", "PUBLIC_URL": "https://devbox.example.test"})

    assert url == "https://devbox-abcd1234.loca.lt"


def test_relay_mode_never_falls_back_to_public_url(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(""))
    monkeypatch.setattr(docker, "run", lambda *a, **k: _completed(""))

    url = netprobe.ingress_url({"INGRESS_MODE": "relay", "PUBLIC_URL": "https://devbox.example.test"})

    assert url == ""


def test_relay_mode_falls_back_to_container_logs(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("compose unavailable")

    monkeypatch.setattr(docker, "compose", boom)
    monkeypatch.setattr(docker, "run", lambda *a, **k: _completed(RELAY_LOG))

    url = netprobe.ingress_url({"INGRESS_MODE": "relay"})

    assert url == "https://devbox-abcd1234.loca.lt"


def test_auto_mode_prefers_relay(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(RELAY_LOG))

    url = netprobe.ingress_url({"INGRESS_MODE": "auto", "RELAY_URL": "https://devbox-abcd1234.loca.lt", "PUBLIC_URL": "https://fallback.example.test"})

    assert url == "https://devbox-abcd1234.loca.lt"


def test_auto_mode_falls_back_to_public_url(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(""))
    monkeypatch.setattr(docker, "run", lambda *a, **k: _completed(""))

    url = netprobe.ingress_url({"INGRESS_MODE": "auto", "PUBLIC_URL": "https://fallback.example.test"})

    assert url == "https://fallback.example.test"


def test_auto_mode_returns_empty_when_nothing_configured(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(""))
    monkeypatch.setattr(docker, "run", lambda *a, **k: _completed(""))

    url = netprobe.ingress_url({"INGRESS_MODE": "auto"})

    assert url == ""


def test_manual_mode_uses_public_url():
    url = netprobe.ingress_url({"INGRESS_MODE": "manual", "PUBLIC_URL": "https://my-vps.example.test"})

    assert url == "https://my-vps.example.test"


def test_manual_mode_returns_empty_without_public_url():
    url = netprobe.ingress_url({"INGRESS_MODE": "manual"})

    assert url == ""


def test_relay_mode_falls_back_to_env_relay_url(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(""))
    monkeypatch.setattr(docker, "run", lambda *a, **k: _completed(""))

    url = netprobe.ingress_url({"INGRESS_MODE": "relay", "RELAY_URL": "https://devbox-abcd1234.loca.lt"})

    assert url == "https://devbox-abcd1234.loca.lt"


def test_issued_url_prefers_stored_relay_url(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(RELAY_LOG))

    url = netprobe.issued_url(
        {"INGRESS_MODE": "auto", "RELAY_URL": "https://devbox-deadbeef.loca.lt"}
    )

    assert url == "https://devbox-deadbeef.loca.lt"


def test_issued_url_falls_back_to_resolution(monkeypatch):
    monkeypatch.setattr(docker, "compose", lambda *a, **k: _completed(RELAY_LOG))
    monkeypatch.setattr(docker, "run", lambda *a, **k: _completed(""))

    url = netprobe.issued_url({"INGRESS_MODE": "auto"})

    assert url == "https://devbox-abcd1234.loca.lt"


def test_issued_url_manual_ignores_relay_url():
    url = netprobe.issued_url(
        {
            "INGRESS_MODE": "manual",
            "PUBLIC_URL": "https://my-vps.example.test",
            "RELAY_URL": "https://devbox-abcd1234.loca.lt",
        }
    )

    assert url == "https://my-vps.example.test"


def test_tunnel_alive_rejects_dead_codes(monkeypatch):
    monkeypatch.setattr(netprobe, "probe_http", lambda url, token, timeout=10.0: 503)

    assert netprobe.tunnel_alive("https://dead.loca.lt", "t") is False


def test_tunnel_alive_accepts_any_http_response(monkeypatch):
    monkeypatch.setattr(netprobe, "probe_http", lambda url, token, timeout=10.0: 404)

    assert netprobe.tunnel_alive("https://live.loca.lt", "t") is True


def test_probe_http_uses_direct_opener_without_system_proxy() -> None:
    """Системный прокси Windows не должен участвовать в loopback-пробах."""
    import urllib.request

    from rdm import netprobe

    # ProxyHandler({}) вытесняет дефолтный (системный) и сам не регистрирует
    # ни одной схемы — в цепочке opener нет активного ProxyHandler вообще.
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in netprobe._DIRECT_OPENER.handlers)


def test_tunnel_alive_proxy_codes_are_dead(monkeypatch) -> None:
    from rdm import netprobe

    for code in (403, 407, 502, 530, 0):
        monkeypatch.setattr(netprobe, "probe_http", lambda url, token, timeout, _c=code: _c)
        assert netprobe.tunnel_alive("https://x.example", "t") is False
    monkeypatch.setattr(netprobe, "probe_http", lambda url, token, timeout: 404)
    assert netprobe.tunnel_alive("https://x.example", "t") is True
