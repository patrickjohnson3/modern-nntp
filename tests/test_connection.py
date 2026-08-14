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


def assert_received(sock: socket.socket, expected: bytes) -> None:
    received = bytearray()
    while len(received) < len(expected):
        chunk = sock.recv(len(expected) - len(received))
        assert chunk
        received.extend(chunk)
    assert bytes(received) == expected


def begin_multiline(
    socket_pair: tuple[socket.socket, socket.socket], wire_body: bytes
) -> Connection:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n190 data follows\r\n" + wire_body)
    connection = connect("news.example")
    assert connection.command("XBLOCK") == StatusResponse(190, b"data follows")
    return connection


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


def test_command_writes_crlf_terminated_utf8_and_returns_response(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 extension succeeded\r\n")
    connection = connect("news.example")

    response = connection.command("XTEST", "first", "caf\N{LATIN SMALL LETTER E WITH ACUTE}")

    assert_received(server, b"XTEST first caf\xc3\xa9\r\n")
    assert response == StatusResponse(290, b"extension succeeded")
    connection.close()


def test_command_without_arguments_writes_keyword_and_crlf(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"201 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    response = connection.command("DATE")

    assert_received(server, b"DATE\r\n")
    assert response == StatusResponse(111, b"20260813120000")
    connection.close()


@pytest.mark.parametrize(
    "keyword",
    ["", "NO", "1BAD", "B_AD", "B\N{LATIN CAPITAL LETTER A WITH DIAERESIS}D", "BAD\r\n"],
)
def test_command_rejects_invalid_keyword_without_writing_or_closing(
    socket_pair: tuple[socket.socket, socket.socket], keyword: str
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError):
        connection.command(keyword)

    assert client.fileno() != -1
    assert connection.command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


@pytest.mark.parametrize(
    "argument",
    [
        "",
        "two words",
        "tab\there",
        "line\rbreak",
        "line\nbreak",
        "nul\x00octet",
        "delete\x7foctet",
        "bom\N{ZERO WIDTH NO-BREAK SPACE}octet",
    ],
)
def test_command_rejects_invalid_argument_without_writing_or_closing(
    socket_pair: tuple[socket.socket, socket.socket], argument: str
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError):
        connection.command("XTEST", argument)

    assert client.fileno() != -1
    assert connection.command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_command_accepts_exactly_497_argument_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 accepted\r\n")
    connection = connect("news.example")

    response = connection.command("XAA", "x" * 497)

    assert_received(server, b"XAA " + b"x" * 497 + b"\r\n")
    assert response.code == 290
    connection.close()


@pytest.mark.parametrize(
    "argument", ["x" * 498, "\N{LATIN SMALL LETTER E WITH ACUTE}" * 249]
)
def test_command_rejects_more_than_497_argument_octets_before_writing(
    socket_pair: tuple[socket.socket, socket.socket], argument: str
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="arguments exceed 497 octets"):
        connection.command("XAA", argument)

    assert client.fileno() != -1
    assert connection.command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_command_rejects_line_longer_than_512_octets_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="command line exceeds 512 octets"):
        connection.command("X" * 511)

    assert client.fileno() != -1
    assert connection.command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_command_accepts_exactly_512_octet_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 accepted\r\n")
    connection = connect("news.example")
    keyword = "X" * 510

    response = connection.command(keyword)

    assert_received(server, keyword.encode() + b"\r\n")
    assert response.code == 290
    connection.close()


def test_command_returns_server_error_without_invalidating_session(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"500 unknown command\r\n"
        b"111 20260813120000\r\n"
    )
    connection = connect("news.example")

    rejected = connection.command("XUNKNOWN")
    next_response = connection.command("DATE")

    assert rejected == StatusResponse(500, b"unknown command")
    assert next_response.code == 111
    assert client.fileno() != -1
    assert_received(server, b"XUNKNOWN\r\nDATE\r\n")
    connection.close()


def test_command_returns_400_and_invalidates_session(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n400 service discontinued\r\n")
    connection = connect("news.example")

    response = connection.command("XTEST")

    assert response == StatusResponse(400, b"service discontinued")
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.command("DATE")
    assert_received(server, b"XTEST\r\n")


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (b"20A malformed\r\n", "invalid response line"),
        (
            b"200 " + b"x" * 507 + b"\r\n",
            "response line is not terminated within 512 octets",
        ),
    ],
)
def test_command_protocol_failure_invalidates_session(
    socket_pair: tuple[socket.socket, socket.socket], response: bytes, message: str
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n" + response)
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.command("XTEST")

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.command("DATE")
    assert_received(server, b"XTEST\r\n")


def test_command_premature_eof_invalidates_session_after_complete_write(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.command("XTEST")

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.command("DATE")
    assert_received(server, b"XTEST\r\n")


def test_command_send_failure_invalidates_session(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_RDWR)
    server.close()

    with pytest.raises(OSError):
        connection.command("XTEST")

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.command("DATE")


def test_read_multiline_returns_dot_unstuffed_body_and_preserves_framing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"190 data follows\r\n"
        b"first line\r\n"
        b"second line\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    initial = connection.command("XBLOCK")
    body = connection.read_multiline()
    following = connection.command("DATE")

    assert initial == StatusResponse(190, b"data follows")
    assert body == b"first line\r\nsecond line\r\n"
    assert following == StatusResponse(111, b"20260814120000")
    assert client.fileno() != -1
    assert_received(server, b"XBLOCK\r\nDATE\r\n")
    connection.close()


def test_read_multiline_accepts_immediate_terminator(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b".\r\n")

    assert connection.read_multiline() == b""
    connection.close()


def test_read_multiline_preserves_empty_data_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b"\r\n.\r\n")

    assert connection.read_multiline() == b"\r\n"
    connection.close()


@pytest.mark.parametrize(
    ("wire_body", "expected"),
    [
        (b"..leading\r\n.\r\n", b".leading\r\n"),
        (b"....leading\r\n.\r\n", b"...leading\r\n"),
    ],
)
def test_read_multiline_removes_exactly_one_leading_period(
    socket_pair: tuple[socket.socket, socket.socket],
    wire_body: bytes,
    expected: bytes,
) -> None:
    connection = begin_multiline(socket_pair, wire_body)

    assert connection.read_multiline() == expected
    connection.close()


def test_read_multiline_recognizes_only_exact_terminator_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b".not the terminator\r\n.\r\n")

    assert connection.read_multiline() == b"not the terminator\r\n"
    connection.close()


def test_read_multiline_handles_partial_socket_reads(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"a line assembled from many one-octet reads\r\n.\r\n",
    )

    assert (
        connection.read_multiline()
        == b"a line assembled from many one-octet reads\r\n"
    )
    connection.close()


def test_read_multiline_data_line_is_not_limited_to_512_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    payload = b"x" * 4096
    connection = begin_multiline(socket_pair, payload + b"\r\n.\r\n")

    assert connection.read_multiline() == payload + b"\r\n"
    connection.close()


def test_read_multiline_preserves_arbitrary_legal_payload_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    payload = bytes(octet for octet in range(1, 256) if octet not in (0x0A, 0x0D))
    connection = begin_multiline(socket_pair, payload + b"\r\n.\r\n")

    body = connection.read_multiline()

    assert body == payload + b"\r\n"
    with pytest.raises(UnicodeDecodeError):
        body.decode("utf-8")
    connection.close()


@pytest.mark.parametrize(
    ("wire_body", "message"),
    [
        (b"bare LF\n", "must end with CRLF"),
        (b"embedded\rCR\r\n", "forbidden octet"),
        (b"embedded\x00NUL\r\n", "forbidden octet"),
    ],
)
def test_read_multiline_malformed_line_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
    wire_body: bytes,
    message: str,
) -> None:
    client, _server = socket_pair
    connection = begin_multiline(socket_pair, wire_body)

    with pytest.raises(ProtocolError, match=message):
        connection.read_multiline()

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.read_multiline()
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.command("DATE")


def test_read_multiline_eof_before_terminator_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n190 data follows\r\nunterminated body\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    assert connection.command("XBLOCK").code == 190

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.read_multiline()

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.read_multiline()
    assert_received(server, b"XBLOCK\r\n")


def test_read_multiline_transport_failure_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, _server = socket_pair
    connection = begin_multiline(socket_pair, b"")
    client.close()

    with pytest.raises(OSError):
        connection.read_multiline()

    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.read_multiline()
