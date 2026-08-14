"""Small shared helpers for deterministic socket tests."""

import socket

TEST_SOCKET_TIMEOUT = 5.0


def make_socket_pair() -> tuple[socket.socket, socket.socket]:
    """Return a socket pair whose operations cannot block indefinitely."""
    client, peer = socket.socketpair()
    client.settimeout(TEST_SOCKET_TIMEOUT)
    peer.settimeout(TEST_SOCKET_TIMEOUT)
    return client, peer


def assert_received(sock: socket.socket, expected: bytes) -> None:
    """Assert that exactly the expected octets arrive, tolerating short reads."""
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
