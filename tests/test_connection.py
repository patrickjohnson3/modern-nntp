import socket
from collections.abc import Iterator

import pytest

import nntp._connection as connection_module
from nntp._connection import Connection, GreetingRejected, ProtocolError, connect
from nntp._response import StatusResponse


@pytest.fixture
def socket_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[socket.socket, socket.socket]]:
    client, server = socket.socketpair()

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


@pytest.mark.parametrize(
    ("line", "code", "posting_allowed"),
    [
        (b"200 server ready - posting allowed\r\n", 200, True),
        (b"201 server ready - posting prohibited\r\n", 201, False),
    ],
)
def test_connect_accepts_service_available_greeting(
    socket_pair: tuple[socket.socket, socket.socket],
    line: bytes,
    code: int,
    posting_allowed: bool,
) -> None:
    client, server = socket_pair
    server.sendall(line)

    connection = connect("news.example")

    assert connection.greeting == StatusResponse(code, line[4:-2])
    assert connection.posting_allowed is posting_allowed
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize("code", [400, 502])
def test_connect_reports_server_rejection_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket], code: int
) -> None:
    client, server = socket_pair
    server.sendall(f"{code} service unavailable\r\n".encode())

    with pytest.raises(GreetingRejected) as caught:
        connect("news.example")

    assert caught.value.response == StatusResponse(code, b"service unavailable")
    assert client.fileno() == -1


def test_connect_rejects_unexpected_greeting_code_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"205 closing connection\r\n")

    with pytest.raises(ProtocolError, match="unexpected initial greeting status 205"):
        connect("news.example")

    assert client.fileno() == -1


@pytest.mark.parametrize("line", [b"20A malformed\r\n", b"200 malformed\n"])
def test_connect_rejects_malformed_greeting_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket], line: bytes
) -> None:
    client, server = socket_pair
    server.sendall(line)

    with pytest.raises(ProtocolError, match="invalid initial greeting") as caught:
        connect("news.example")

    assert isinstance(caught.value.__cause__, ValueError)
    assert client.fileno() == -1


def test_connect_accepts_exactly_512_octet_greeting(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    line = b"200 " + b"x" * 506 + b"\r\n"
    server.sendall(line)

    connection = connect("news.example")

    assert connection.greeting.remainder == b"x" * 506
    assert client.fileno() != -1
    connection.close()


def test_connect_rejects_oversized_greeting_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 " + b"x" * 507 + b"\r\n")

    with pytest.raises(
        ProtocolError, match="initial greeting is not terminated within 512 octets"
    ):
        connect("news.example")

    assert client.fileno() == -1


def test_connect_reports_premature_eof_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 incomplete")
    server.close()

    with pytest.raises(ConnectionError, match="closed before initial greeting"):
        connect("news.example")

    assert client.fileno() == -1


def test_connect_propagates_receive_error_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, _server = socket_pair
    client.close()

    with pytest.raises(OSError):
        connect("news.example")

    assert client.fileno() == -1


def test_connection_close_is_idempotent(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")

    connection.close()
    connection.close()

    assert client.fileno() == -1


def test_connection_context_manager_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"201 server ready\r\n")

    with connect("news.example") as connection:
        assert isinstance(connection, Connection)
        assert client.fileno() != -1

    assert client.fileno() == -1
