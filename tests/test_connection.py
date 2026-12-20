import socket

import pytest

from nntp import (
    Connection,
    GreetingRejected,
    ProtocolError,
    StatusResponse,
    connect,
)
from tests._socket_helpers import assert_received_exact, use_scripted_socket


@pytest.mark.parametrize(
    ("line", "code", "greeting_allows_posting"),
    [
        (b"200 server ready - posting allowed\r\n", 200, True),
        (b"201 server ready - posting prohibited\r\n", 201, False),
    ],
)
def test_connect_accepts_service_available_greeting(
    socket_pair: tuple[socket.socket, socket.socket],
    line: bytes,
    code: int,
    greeting_allows_posting: bool,
) -> None:
    client, server = socket_pair
    server.sendall(line)

    connection = connect("news.example")

    assert connection.greeting == StatusResponse(code, line[4:-2])
    assert connection.greeting_allows_posting is greeting_allows_posting
    assert connection.closed is False
    # Pin the documented default policy; limit enforcement is exercised with
    # smaller budgets in the multiline tests.
    assert connection._max_response_lines == 100_000
    assert connection._max_response_octets == 64 * 1024 * 1024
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

    with pytest.raises(ProtocolError, match="invalid response line") as caught:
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
        ProtocolError, match="response line is not terminated within 512 octets"
    ):
        connect("news.example")

    assert client.fileno() == -1


def test_connect_reports_premature_eof_and_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 incomplete")
    server.close()

    with pytest.raises(ConnectionError, match="closed before complete response line"):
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

    assert connection.closed is False
    connection.close()
    assert connection.closed is True
    connection.close()

    assert connection.closed is True
    assert client.fileno() == -1
    assert server.recv(1) == b""


def test_connection_context_manager_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"201 server ready\r\n")

    with connect("news.example") as connection:
        assert isinstance(connection, Connection)
        assert connection.closed is False
        assert client.fileno() != -1

    assert connection.closed is True
    assert client.fileno() == -1


def test_quit_sends_exact_command_returns_205_and_clears_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"223 7 <article.7@example> article exists\r\n"
        b"205 closing connection\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(7)

    response = connection.quit()

    assert response == StatusResponse(205, b"closing connection")
    assert connection.closed is True
    assert connection.selected_group is None
    assert connection.current_article is None
    assert client.fileno() == -1
    assert_received_exact(server, b"GROUP example.group\r\nSTAT 7\r\nQUIT\r\n")


@pytest.mark.parametrize("status", [403, 502])
def test_quit_returns_generic_failure_and_still_closes(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        + f"{status} shutdown rejected\r\n".encode()
    )
    connection = connect("news.example")

    response = connection.quit()

    assert response == StatusResponse(status, b"shutdown rejected")
    assert connection.closed is True
    assert client.fileno() == -1
    assert_received_exact(server, b"QUIT\r\n")


@pytest.mark.parametrize("status", [101, 200, 340])
def test_quit_rejects_unexpected_nonfailure_response_and_closes(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n" + f"{status} unexpected\r\n".encode())
    connection = connect("news.example")

    with pytest.raises(
        ProtocolError, match=f"unexpected QUIT response status {status}"
    ):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    assert_received_exact(server, b"QUIT\r\n")


def test_quit_malformed_response_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n205 malformed framing\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    assert_received_exact(server, b"QUIT\r\n")


def test_quit_premature_eof_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    assert_received_exact(server, b"QUIT\r\n")


def test_quit_receive_failure_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        OSError("synthetic QUIT receive failure"),
    )
    connection = connect("news.example")

    with pytest.raises(OSError, match="synthetic QUIT receive failure"):
        connection.quit()

    assert connection.closed is True
    assert scripted.closed is True
    assert scripted.sent == b"QUIT\r\n"


def test_quit_with_unconsumed_article_closes_without_sending_command(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"unread body\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.body(7)
    assert content is not None

    with pytest.raises(RuntimeError, match="article content has not been fully consumed"):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="article content stream is closed"):
        next(content)
    assert_received_exact(server, b"GROUP example.group\r\nBODY 7\r\n")
