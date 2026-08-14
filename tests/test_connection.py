import socket
from collections.abc import Iterator

import pytest

import nntp._connection as connection_module
from nntp._connection import (
    ActiveGroup,
    Connection,
    GreetingRejected,
    GroupSelection,
    ProtocolError,
    connect,
)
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


def test_capabilities_sends_command_and_parses_normal_response(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b"POST\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    response, capabilities = connection.capabilities()

    assert response == StatusResponse(101, b"Capability list follows")
    assert capabilities == {
        b"VERSION": (b"2",),
        b"READER": (),
        b"POST": (),
    }
    assert_received(server, b"CAPABILITIES\r\n")
    connection.close()


def test_capabilities_preserves_arguments_and_accepts_space_or_tab_separators(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    implementation = "Café-News/1.0".encode()
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"VERSION 2 3\r\n"
        b"LIST  ACTIVE\tNEWSGROUPS\r\n"
        b"IMPLEMENTATION "
        + implementation
        + b"\r\n.\r\n"
    )
    connection = connect("news.example")

    _response, capabilities = connection.capabilities()

    assert capabilities[b"VERSION"] == (b"2", b"3")
    assert capabilities[b"LIST"] == (b"ACTIVE", b"NEWSGROUPS")
    assert capabilities[b"IMPLEMENTATION"] == (implementation,)
    connection.close()


def test_capabilities_normalizes_names_but_preserves_argument_case(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"version 2\r\n"
        b"reader\r\n"
        b"LiSt active NeWsGrOuPs\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    _response, capabilities = connection.capabilities()

    assert capabilities == {
        b"VERSION": (b"2",),
        b"READER": (),
        b"LIST": (b"active", b"NeWsGrOuPs"),
    }
    connection.close()


def test_capabilities_ignores_reserved_nonletter_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"!future-format \xff\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    _response, capabilities = connection.capabilities()

    assert capabilities == {b"VERSION": (b"2",), b"READER": ()}
    connection.close()


def test_capabilities_rejects_empty_list_without_losing_framing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="does not contain VERSION"):
        connection.capabilities()

    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"CAPABILITIES\r\nDATE\r\n")
    connection.close()


@pytest.mark.parametrize(
    ("malformed_line", "message"),
    [
        (b"BAD_LABEL argument", "label has invalid syntax"),
        (b"XY argument", "label has invalid syntax"),
        (b"READER ", "trailing whitespace"),
        (b"XUTF8 \xff", "argument has invalid syntax"),
        (b"XEMPTY\t", "trailing whitespace"),
        (b"XBOM before\xef\xbb\xbfafter", "argument has invalid syntax"),
        (b"", "empty line"),
    ],
)
def test_capabilities_rejects_malformed_line_without_losing_framing(
    socket_pair: tuple[socket.socket, socket.socket],
    malformed_line: bytes,
    message: str,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"VERSION 2\r\n"
        + malformed_line
        + b"\r\n.\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.capabilities()

    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"CAPABILITIES\r\nDATE\r\n")
    connection.close()


@pytest.mark.parametrize(
    "version_line",
    [b"READER\r\nVERSION 2", b"VERSION", b"VERSION 0", b"VERSION 02", b"VERSION 1234567"],
)
def test_capabilities_requires_valid_first_version_line(
    socket_pair: tuple[socket.socket, socket.socket], version_line: bytes
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        + version_line
        + b"\r\n.\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="VERSION"):
        connection.capabilities()

    connection.close()


def test_capabilities_rejects_duplicate_names_case_insensitively(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b"reader extra\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="duplicate label"):
        connection.capabilities()

    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_capabilities_returns_rejection_without_reading_multiline_body(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"403 capability lookup unavailable\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response, capabilities = connection.capabilities()

    assert response == StatusResponse(403, b"capability lookup unavailable")
    assert capabilities == {}
    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"CAPABILITIES\r\nDATE\r\n")
    connection.close()


def test_capabilities_multiline_failure_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"VERSION 2\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.capabilities()

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.capabilities()
    assert_received(server, b"CAPABILITIES\r\n")


def test_capabilities_fetches_current_list_on_every_call(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 First capability list follows\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b".\r\n"
        b"101 Updated capability list follows\r\n"
        b"VERSION 2\r\n"
        b"STARTTLS\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    _first_response, first = connection.capabilities()
    _second_response, second = connection.capabilities()

    assert b"READER" in first
    assert b"STARTTLS" not in first
    assert b"STARTTLS" in second
    assert b"READER" not in second
    assert_received(server, b"CAPABILITIES\r\nCAPABILITIES\r\n")
    connection.close()


def test_list_active_sends_command_and_parses_multiple_groups(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"comp.lang.python   123  100    y\r\n"
        b"example.moderated 9 10 m\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    response, groups = connection.list_active()

    assert response == StatusResponse(215, b"list of newsgroups follows")
    assert groups == (
        ActiveGroup(b"comp.lang.python", 123, 100, b"y"),
        ActiveGroup(b"example.moderated", 9, 10, b"m"),
    )
    assert_received(server, b"LIST ACTIVE\r\n")
    connection.close()


def test_list_active_preserves_one_utf8_group_name_as_bytes(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    group_name = "fr.comp.langage.python.échanges".encode()
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        + group_name
        + b" 42 1 n\r\n.\r\n"
    )
    connection = connect("news.example")

    _response, groups = connection.list_active()

    assert groups == (ActiveGroup(group_name, 42, 1, b"n"),)
    assert isinstance(groups[0].name, bytes)
    connection.close()


def test_list_active_accepts_empty_list(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    response, groups = connection.list_active()

    assert response.code == 215
    assert groups == ()
    connection.close()


@pytest.mark.parametrize(
    "status", [b"y", b"n", b"m", b"x", b"j", b"=other.group", b"z", b"Y"]
)
def test_list_active_accepts_standard_and_private_statuses(
    socket_pair: tuple[socket.socket, socket.socket], status: bytes
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"example.group 1 1 "
        + status
        + b"\r\n.\r\n"
    )
    connection = connect("news.example")

    _response, groups = connection.list_active()

    assert groups == (ActiveGroup(b"example.group", 1, 1, status),)
    connection.close()


def test_list_active_accepts_article_number_boundaries_and_empty_water_marks(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"zero.group 0 0 y\r\n"
        b"maximum.group 9999999999999999 0000000000000001 n\r\n"
        b"empty.group 7 8 m\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    _response, groups = connection.list_active()

    assert groups == (
        ActiveGroup(b"zero.group", 0, 0, b"y"),
        ActiveGroup(b"maximum.group", 9_999_999_999_999_999, 1, b"n"),
        ActiveGroup(b"empty.group", 7, 8, b"m"),
    )
    connection.close()


@pytest.mark.parametrize(
    "group_name",
    [
        b"bad!group",
        b"bad*group",
        b"bad?group",
        b"bad[group",
        b"bad\\group",
        b"bad]group",
        b"bad\xffgroup",
        b"bad\xef\xbb\xbfgroup",
    ],
)
def test_list_active_rejects_malformed_group_name_without_losing_framing(
    socket_pair: tuple[socket.socket, socket.socket], group_name: bytes
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        + group_name
        + b" 1 1 y\r\n.\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="group name has invalid syntax"):
        connection.list_active()

    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"LIST ACTIVE\r\nDATE\r\n")
    connection.close()


@pytest.mark.parametrize(
    ("high", "low", "message"),
    [
        (b"one", b"1", "article number has invalid syntax"),
        (b"-1", b"1", "article number has invalid syntax"),
        (b"1", b"1.0", "article number has invalid syntax"),
        (b"12345678901234567", b"1", "article number has invalid syntax"),
        (b"1", b"3", "water marks have invalid ordering"),
    ],
)
def test_list_active_rejects_malformed_article_numbers(
    socket_pair: tuple[socket.socket, socket.socket],
    high: bytes,
    low: bytes,
    message: str,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"example.group "
        + high
        + b" "
        + low
        + b" y\r\n.\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.list_active()

    connection.close()


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (b"example.group 1 1", "four fields"),
        (b"example.group 1 1 y extra", "four fields"),
        (b" example.group 1 1 y", "invalid field separation"),
        (b"example.group 1 1 y ", "invalid field separation"),
        (b"example.group\t1\t1\ty", "separated by spaces"),
        (b"", "invalid field separation"),
    ],
)
def test_list_active_rejects_malformed_field_layout(
    socket_pair: tuple[socket.socket, socket.socket], line: bytes, message: str
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        + line
        + b"\r\n.\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.list_active()

    connection.close()


@pytest.mark.parametrize(
    "status", [b"=", b"=bad?group", b"bad\xff", b"bad\xef\xbb\xbfstatus"]
)
def test_list_active_rejects_malformed_status(
    socket_pair: tuple[socket.socket, socket.socket], status: bytes
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"example.group 1 1 "
        + status
        + b"\r\n.\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="status has invalid syntax"):
        connection.list_active()

    connection.close()


def test_list_active_returns_rejection_without_reading_body_or_closing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"503 active list unavailable\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response, groups = connection.list_active()

    assert response == StatusResponse(503, b"active list unavailable")
    assert groups == ()
    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"LIST ACTIVE\r\nDATE\r\n")
    connection.close()


def test_list_active_multiline_failure_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"example.group 1 1 y\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.list_active()

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.list_active()
    assert_received(server, b"LIST ACTIVE\r\n")


def test_group_sends_command_and_parses_realistic_selection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 123 234 567 misc.test group selected\r\n"
    )
    connection = connect("news.example")

    response, selection = connection.group("misc.test")

    expected = GroupSelection(
        name=b"misc.test",
        estimated_count=123,
        low=234,
        high=567,
    )
    assert response == StatusResponse(
        211, b"123 234 567 misc.test group selected"
    )
    assert selection == expected
    assert connection.selected_group == expected
    assert_received(server, b"GROUP misc.test\r\n")
    connection.close()


def test_group_preserves_server_returned_canonical_name_as_bytes(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    requested = "alias.échanges"
    canonical = "canonical.échanges".encode()
    server.sendall(
        b"200 server ready\r\n"
        b"211 10 1 10 "
        + canonical
        + b"\r\n"
    )
    connection = connect("news.example")

    _response, selection = connection.group(requested)

    assert selection == GroupSelection(canonical, 10, 1, 10)
    assert selection.name != requested.encode()
    assert isinstance(selection.name, bytes)
    assert_received(server, b"GROUP " + requested.encode() + b"\r\n")
    connection.close()


@pytest.mark.parametrize(
    ("estimated_count", "low", "high"),
    [
        (0, 4000, 3999),
        (0, 0, 0),
        (0, 4000, 4321),
    ],
)
def test_group_accepts_all_empty_group_representations(
    socket_pair: tuple[socket.socket, socket.socket],
    estimated_count: int,
    low: int,
    high: int,
) -> None:
    _client, server = socket_pair
    server.sendall(
        f"200 server ready\r\n211 {estimated_count} {low} {high} empty.group\r\n".encode()
    )
    connection = connect("news.example")

    _response, selection = connection.group("empty.group")

    assert selection == GroupSelection(b"empty.group", estimated_count, low, high)
    connection.close()


@pytest.mark.parametrize(
    "response_line",
    [
        b"211\r\n",
        b"211 123 234 567\r\n",
        b"211 123  234 567 misc.test\r\n",
        b"211 123\t234 567 misc.test\r\n",
    ],
)
def test_group_malformed_success_response_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket], response_line: bytes
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n" + response_line)
    connection = connect("news.example")

    with pytest.raises(ProtocolError):
        connection.group("misc.test")

    assert connection.selected_group is None
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.group("misc.test")
    assert_received(server, b"GROUP misc.test\r\n")


@pytest.mark.parametrize(
    ("estimated", "low", "high"),
    [
        (b"many", b"1", b"10"),
        (b"1", b"-1", b"10"),
        (b"1", b"1", b"10.0"),
        (b"12345678901234567", b"1", b"12345678901234567"),
    ],
)
def test_group_rejects_malformed_numeric_fields(
    socket_pair: tuple[socket.socket, socket.socket],
    estimated: bytes,
    low: bytes,
    high: bytes,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n211 "
        + estimated
        + b" "
        + low
        + b" "
        + high
        + b" misc.test\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="article number has invalid syntax"):
        connection.group("misc.test")

    assert connection.selected_group is None
    assert client.fileno() == -1


@pytest.mark.parametrize(
    ("estimated", "low", "high", "message"),
    [
        (335, 234, 567, "estimated count exceeds"),
        (1, 4000, 3999, "invalid empty-group values"),
        (0, 4000, 3998, "invalid empty-group values"),
    ],
)
def test_group_rejects_inconsistent_count_and_water_marks(
    socket_pair: tuple[socket.socket, socket.socket],
    estimated: int,
    low: int,
    high: int,
    message: str,
) -> None:
    client, server = socket_pair
    server.sendall(
        f"200 server ready\r\n211 {estimated} {low} {high} misc.test\r\n".encode()
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.group("misc.test")

    assert connection.selected_group is None
    assert client.fileno() == -1


@pytest.mark.parametrize("returned_name", [b"bad!group", b"bad?group", b"bad]group"])
def test_group_rejects_malformed_returned_group_name(
    socket_pair: tuple[socket.socket, socket.socket], returned_name: bytes
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n211 1 1 1 " + returned_name + b"\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="group name has invalid syntax"):
        connection.group("misc.test")

    assert connection.selected_group is None
    assert client.fileno() == -1


@pytest.mark.parametrize(
    "invalid_name",
    [
        "",
        "two groups",
        "bad!group",
        "bad*group",
        "bad,group",
        "bad[group",
        "bad\\group",
        "bad]group",
        "bad\N{ZERO WIDTH NO-BREAK SPACE}group",
        "bad\ud800group",
    ],
)
def test_group_rejects_invalid_requested_name_without_writing_or_changing_state(
    socket_pair: tuple[socket.socket, socket.socket], invalid_name: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 existing.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    _response, existing = connection.group("existing.group")

    with pytest.raises(ValueError, match="newsgroup name"):
        connection.group(invalid_name)

    assert connection.selected_group == existing
    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"GROUP existing.group\r\nDATE\r\n")
    connection.close()


def test_group_rejection_preserves_response_connection_and_prior_selection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 existing.group\r\n"
        b"411 requested.group is unknown\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    _response, existing = connection.group("existing.group")

    response, selection = connection.group("requested.group")

    assert response == StatusResponse(411, b"requested.group is unknown")
    assert selection is None
    assert connection.selected_group == existing
    assert connection.command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(
        server,
        b"GROUP existing.group\r\nGROUP requested.group\r\nDATE\r\n",
    )
    connection.close()


def test_group_malformed_211_clears_prior_selection_and_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 existing.group\r\n"
        b"211 2 1 1 replacement.group\r\n"
    )
    connection = connect("news.example")
    connection.group("existing.group")

    with pytest.raises(ProtocolError, match="estimated count exceeds"):
        connection.group("replacement.group")

    assert connection.selected_group is None
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.group("existing.group")
    assert_received(
        server,
        b"GROUP existing.group\r\nGROUP replacement.group\r\n",
    )


def test_group_transport_failure_clears_selection_and_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n211 1 1 1 existing.group\r\n")
    connection = connect("news.example")
    connection.group("existing.group")
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.group("replacement.group")

    assert connection.selected_group is None
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.group("existing.group")
    assert_received(
        server,
        b"GROUP existing.group\r\nGROUP replacement.group\r\n",
    )


def test_group_framing_failure_clears_selection_and_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 existing.group\r\n"
        b"211 1 1 1 replacement.group\n"
    )
    connection = connect("news.example")
    connection.group("existing.group")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.group("replacement.group")

    assert connection.selected_group is None
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.group("existing.group")


def test_connection_close_clears_selected_group(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n211 1 1 1 misc.test\r\n")
    connection = connect("news.example")
    connection.group("misc.test")

    connection.close()

    assert connection.selected_group is None
