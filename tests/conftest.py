"""Shared pytest fixtures for deterministic socket tests."""

import socket
import ssl
from collections.abc import Iterator

import pytest

import nntp._connection as connection_module
from tests._socket_helpers import make_socket_pair


@pytest.fixture(autouse=True)
def disable_tls_key_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep synthetic TLS sessions out of the caller's key log."""
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)


@pytest.fixture
def recorded_client_tls_sockets(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[ssl.SSLSocket]]:
    """Retain the actual wrapped client transports until cleanup is asserted."""
    wrapped: list[ssl.SSLSocket] = []
    original_wrap = ssl.SSLContext.wrap_socket

    def wrap_socket(context: ssl.SSLContext, *args, **kwargs) -> ssl.SSLSocket:
        tls_sock = original_wrap(context, *args, **kwargs)
        if not tls_sock.server_side:
            wrapped.append(tls_sock)
        return tls_sock

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    try:
        yield wrapped
    finally:
        for tls_sock in wrapped:
            tls_sock.close()


@pytest.fixture
def socket_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[socket.socket, socket.socket]]:
    client, server = make_socket_pair()

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("news.example", 119)
        assert timeout is None
        return client

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    try:
        yield client, server
    finally:
        client.close()
        server.close()
