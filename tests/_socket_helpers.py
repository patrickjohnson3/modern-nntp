"""Small shared helpers for deterministic socket tests."""

import socket

import pytest

import nntp._connection as connection_module

TEST_SOCKET_TIMEOUT = 5.0


class ScriptedReceiveSocket:
    """Minimal socket double whose recv chunks are fixed by the test."""

    def __init__(self, *chunks: bytes | BaseException) -> None:
        self._chunks = list(chunks)
        self.sent = bytearray()
        self.recv_sizes: list[int] = []
        self.closed = False

    def recv(self, size: int) -> bytes:
        self.recv_sizes.append(size)
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        if len(chunk) <= size:
            return chunk
        self._chunks.insert(0, chunk[size:])
        return chunk[:size]

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def close(self) -> None:
        self.closed = True


def make_socket_pair() -> tuple[socket.socket, socket.socket]:
    """Return a socket pair whose operations cannot block indefinitely."""
    client, peer = socket.socketpair()
    client.settimeout(TEST_SOCKET_TIMEOUT)
    peer.settimeout(TEST_SOCKET_TIMEOUT)
    return client, peer


def use_scripted_socket(
    monkeypatch: pytest.MonkeyPatch, *chunks: bytes | BaseException
) -> ScriptedReceiveSocket:
    scripted = ScriptedReceiveSocket(*chunks)

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("news.example", 119)
        assert timeout is None
        return scripted  # type: ignore[return-value]

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    return scripted


def assert_received_prefix(sock: socket.socket, expected: bytes) -> None:
    """Read the expected prefix, leaving later octets for the next protocol step."""
    received = bytearray()
    while len(received) < len(expected):
        try:
            chunk = sock.recv(len(expected) - len(received))
        except TimeoutError as exc:
            raise AssertionError(
                f"timed out after receiving {len(received)} of "
                f"{len(expected)} expected bytes"
            ) from exc
        if not chunk:
            raise AssertionError(
                f"premature EOF after receiving {len(received)} of "
                f"{len(expected)} expected bytes"
            )
        received.extend(chunk)

    assert bytes(received) == expected


def assert_received_exact(sock: socket.socket, expected: bytes) -> None:
    """Assert the complete output through EOF; the sending side must be closed."""
    assert_received_prefix(sock, expected)
    assert sock.recv(1) == b"", "unexpected trailing protocol bytes"
