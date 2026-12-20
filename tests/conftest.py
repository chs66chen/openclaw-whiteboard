"""Shared test fixtures.

The public-URL tests used to resolve example.com through the real DNS. That
fails offline and can also fail when the resolver returns a reserved address.
The autouse fixture pins example.com to a documented public address instead.
"""
from __future__ import annotations

import socket

import pytest


@pytest.fixture(autouse=True)
def _allow_test_client_host(monkeypatch):
    # Starlette TestClient sends Host: testserver. Production code does not
    # hard-code that name; tests opt in through the allow-list environment.
    monkeypatch.setenv("WHITEBOARD_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _reset_auth_failures():
    try:
        import server
    except Exception:
        yield
        return
    server._AUTH_FAILURES.clear()
    yield
    server._AUTH_FAILURES.clear()


@pytest.fixture(autouse=True)
def _pin_example_dns(monkeypatch):
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        name = host.decode("ascii") if isinstance(host, (bytes, bytearray)) else str(host)
        if name in ("example.com", "www.example.com"):
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("93.184.216.34", int(port or 0)),
                )
            ]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    try:
        import webcards
    except Exception:
        return
    monkeypatch.setattr(webcards.socket, "getaddrinfo", fake)
