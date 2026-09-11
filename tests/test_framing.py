import socket

import pytest

from nntp import Connection, OverviewFormat, ProtocolError, StatusResponse, connect
from tests._socket_helpers import assert_received_exact, use_scripted_socket


def begin_multiline(
    socket_pair: tuple[socket.socket, socket.socket], wire_body: bytes
) -> Connection:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n190 data follows\r\n" + wire_body)
    connection = connect("news.example")
    assert connection._command("XBLOCK") == StatusResponse(190, b"data follows")
    return connection


OVERVIEW_FORMAT = OverviewFormat(
    (
        "Subject:",
        "From:",
        "Date:",
        "Message-ID:",
        "References:",
        ":bytes",
        ":lines",
    )
)


def test_command_writes_crlf_terminated_utf8_and_returns_response(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 extension succeeded\r\n")
    connection = connect("news.example")

    response = connection._command("XTEST", "first", "caf\N{LATIN SMALL LETTER E WITH ACUTE}")

    assert response == StatusResponse(290, b"extension succeeded")
    connection.close()
    assert_received_exact(server, b"XTEST first caf\xc3\xa9\r\n")


def test_command_without_arguments_writes_keyword_and_crlf(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"201 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    response = connection._command("DATE")

    assert response == StatusResponse(111, b"20260813120000")
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
        connection._command(keyword)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
        connection._command("XTEST", argument)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


def test_command_accepts_exactly_497_argument_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 accepted\r\n")
    connection = connect("news.example")

    response = connection._command("XAA", "x" * 497)

    assert response.code == 290
    connection.close()
    assert_received_exact(server, b"XAA " + b"x" * 497 + b"\r\n")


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
        connection._command("XAA", argument)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


def test_command_rejects_line_longer_than_512_octets_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="command line exceeds 512 octets"):
        connection._command("X" * 511)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


def test_command_accepts_exactly_512_octet_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 accepted\r\n")
    connection = connect("news.example")
    keyword = "X" * 510

    response = connection._command(keyword)

    assert response.code == 290
    connection.close()
    assert_received_exact(server, keyword.encode() + b"\r\n")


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

    rejected = connection._command("XUNKNOWN")
    next_response = connection._command("DATE")

    assert rejected == StatusResponse(500, b"unknown command")
    assert next_response.code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"XUNKNOWN\r\nDATE\r\n")


def test_command_returns_400_and_invalidates_session(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n400 service discontinued\r\n")
    connection = connect("news.example")

    response = connection._command("XTEST")

    assert response == StatusResponse(400, b"service discontinued")
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received_exact(server, b"XTEST\r\n")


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
    monkeypatch: pytest.MonkeyPatch, response: bytes, message: str
) -> None:
    scripted = use_scripted_socket(monkeypatch, b"200 server ready\r\n", response)
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection._command("XTEST")

    assert connection.closed is True
    assert scripted.closed is True
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert scripted.sent == b"XTEST\r\n"


def test_command_premature_eof_invalidates_session_after_complete_write(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection._command("XTEST")

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received_exact(server, b"XTEST\r\n")


def test_receive_buffer_retains_later_protocol_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n"
        b"111 20260814120000\r\n"
        b"111 20260814120001\r\n",
    )
    connection = connect("news.example")

    first = connection._command("DATE")
    second = connection._command("DATE")

    assert first == StatusResponse(111, b"20260814120000")
    assert second == StatusResponse(111, b"20260814120001")
    assert scripted.recv_sizes == [512]
    assert scripted.sent == b"DATE\r\nDATE\r\n"
    connection.close()


def test_command_send_failure_invalidates_session(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_RDWR)
    server.close()

    with pytest.raises(OSError):
        connection._command("XTEST")

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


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

    initial = connection._command("XBLOCK")
    body = connection._read_multiline()
    following = connection._command("DATE")

    assert initial == StatusResponse(190, b"data follows")
    assert body == b"first line\r\nsecond line\r\n"
    assert following == StatusResponse(111, b"20260814120000")
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"XBLOCK\r\nDATE\r\n")


def test_read_multiline_accepts_immediate_terminator(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b".\r\n")

    assert connection._read_multiline() == b""
    connection.close()


def test_read_multiline_preserves_empty_data_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b"\r\n.\r\n")

    assert connection._read_multiline() == b"\r\n"
    connection.close()


@pytest.mark.parametrize(
    ("wire_body", "expected"),
    [
        (b"..\r\n.\r\n", b".\r\n"),
        (b"..leading\r\n.\r\n", b".leading\r\n"),
        (b"....leading\r\n.\r\n", b"...leading\r\n"),
        (b"..\r\n...\r\n....\r\n.\r\n", b".\r\n..\r\n...\r\n"),
    ],
)
def test_read_multiline_removes_exactly_one_leading_period(
    socket_pair: tuple[socket.socket, socket.socket],
    wire_body: bytes,
    expected: bytes,
) -> None:
    connection = begin_multiline(socket_pair, wire_body)

    assert connection._read_multiline() == expected
    connection.close()


def test_read_multiline_preserves_periods_away_from_line_start(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b"middle.period\r\nend.\r\n.\r\n")

    assert connection._read_multiline() == b"middle.period\r\nend.\r\n"
    connection.close()


def test_read_multiline_recognizes_only_exact_terminator_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(socket_pair, b".not the terminator\r\n.\r\n")

    assert connection._read_multiline() == b"not the terminator\r\n"
    connection.close()


def test_read_multiline_handles_partial_socket_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r",
        b"\n190 data follows\r\na line split across reads\r",
        b"\n.\r",
        b"\n",
    )
    connection = connect("news.example")

    assert connection._command("XBLOCK") == StatusResponse(190, b"data follows")
    assert connection._read_multiline() == b"a line split across reads\r\n"
    assert scripted.recv_sizes == [512, 495, 8192, 8192]
    assert scripted.sent == b"XBLOCK\r\n"
    connection.close()


def test_long_article_line_requires_only_linear_search_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CountedBuffer(bytearray):
        searched_octets = 0

        def find(
            self, sub: bytes, start: int = 0, end: int | None = None
        ) -> int:
            result = super().find(sub, start, end)
            stop = len(self) if end is None else min(end, len(self))
            if result >= 0:
                stop = result + len(sub)
            self.searched_octets += max(0, stop - start)
            return result

    # RFC 3977 section 3.1.1 permits long multiline lines. Count the search
    # ranges to bound work without timing assumptions or prescribing offsets.
    chunks = [b"x" * 8192] * 32
    payload = b"".join(chunks)
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"222 0 <article@example> body follows\r\n",
        *chunks,
        b"\r",
        b"\n..next\r\n.\r\n205 closing\r\n",
    )
    connection = connect("news.example")
    receive_buffer = CountedBuffer(connection._receive_buffer)
    connection._receive_buffer = receive_buffer

    _response, _identity, content = connection.body("<article@example>")
    assert content is not None
    assert tuple(content) == (payload + b"\r\n", b".next\r\n")
    assert connection.closed is False
    assert connection.quit() == StatusResponse(205, b"closing")
    assert scripted.sent == b"BODY <article@example>\r\nQUIT\r\n"
    assert 0 < receive_buffer.searched_octets <= 2 * len(payload)


def test_read_multiline_eof_discards_partial_receive_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n190 data follows\r\npartial data line",
    )
    connection = connect("news.example")
    assert connection._command("XBLOCK").code == 190

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection._read_multiline()

    assert scripted.closed is True
    assert connection._receive_buffer == bytearray()
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


def test_read_multiline_receive_error_discards_partial_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n190 data follows\r\npartial data line",
        OSError("synthetic receive failure"),
    )
    connection = connect("news.example")
    assert connection._command("XBLOCK").code == 190

    with pytest.raises(OSError, match="synthetic receive failure"):
        connection._read_multiline()

    assert scripted.closed is True
    assert connection._receive_buffer == bytearray()
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


def test_read_multiline_data_line_is_not_limited_to_512_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    payload = b"x" * 4096
    connection = begin_multiline(socket_pair, payload + b"\r\n.\r\n")

    assert connection._read_multiline() == payload + b"\r\n"
    connection.close()


def test_read_multiline_preserves_arbitrary_legal_payload_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    payload = bytes(octet for octet in range(1, 256) if octet not in (0x0A, 0x0D))
    connection = begin_multiline(socket_pair, payload + b"\r\n.\r\n")

    body = connection._read_multiline()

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
        connection._read_multiline()

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._read_multiline()
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


def test_read_multiline_eof_before_terminator_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n190 data follows\r\nunterminated body\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    assert connection._command("XBLOCK").code == 190

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection._read_multiline()

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._read_multiline()
    assert_received_exact(server, b"XBLOCK\r\n")


def test_read_multiline_transport_failure_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, _server = socket_pair
    connection = begin_multiline(socket_pair, b"")
    client.close()

    with pytest.raises(OSError):
        connection._read_multiline()

    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._read_multiline()


@pytest.mark.parametrize(
    "classification_index",
    [0, 1, 2],
    ids=["informational", "success", "continuation"],
)
@pytest.mark.parametrize(
    ("method_name", "arguments", "command_name", "command_wire", "statuses"),
    [
        (
            "capabilities",
            (),
            "CAPABILITIES",
            b"CAPABILITIES\r\n",
            (199, 215, 340),
        ),
        (
            "list_active",
            (),
            "LIST ACTIVE",
            b"LIST ACTIVE\r\n",
            (101, 224, 340),
        ),
        (
            "group",
            ("example.group",),
            "GROUP",
            b"GROUP example.group\r\n",
            (101, 215, 340),
        ),
        (
            "list_overview_format",
            (),
            "LIST OVERVIEW.FMT",
            b"LIST OVERVIEW.FMT\r\n",
            (101, 224, 340),
        ),
        (
            "overview",
            (1, OVERVIEW_FORMAT),
            "OVER",
            b"OVER 1\r\n",
            (101, 215, 340),
        ),
    ],
)
def test_command_specific_methods_reject_unexpected_nonfailure_status(
    socket_pair: tuple[socket.socket, socket.socket],
    classification_index: int,
    method_name: str,
    arguments: tuple[object, ...],
    command_name: str,
    command_wire: bytes,
    statuses: tuple[int, int, int],
) -> None:
    client, server = socket_pair
    status = statuses[classification_index]
    setup_response = (
        b"211 1 1 1 example.group\r\n" if method_name == "overview" else b""
    )
    multiline_body = (
        b"200 unread body line\r\n.\r\n"
        if status in (101, 215, 224)
        else b""
    )
    server.sendall(
        b"200 server ready\r\n"
        + setup_response
        + f"{status} unexpected response\r\n".encode()
        + multiline_body
    )
    connection = connect("news.example")
    expected_wire = command_wire
    if method_name == "overview":
        connection.group("example.group")
        expected_wire = b"GROUP example.group\r\n" + expected_wire

    method = getattr(connection, method_name)
    with pytest.raises(
        ProtocolError,
        match=rf"unexpected {command_name} response status {status}",
    ):
        method(*arguments)

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received_exact(server, expected_wire)
