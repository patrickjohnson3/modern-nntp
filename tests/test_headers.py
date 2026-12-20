import socket

import pytest

import nntp._connection as connection_module
from nntp import ArticleIdentity, HeaderValue, ProtocolError, StatusResponse, connect
from tests._socket_helpers import assert_received_exact, use_scripted_socket


def test_hdr_parses_range_values_as_bytes_and_preserves_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 12 example.group\r\n"
        b"223 10 <article.10@example>\r\n"
        b"225 headers follow\r\n"
        b"10 first,second\r\n"
        b"11\r\n"
        b"12 legacy-\xff\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    selection = connection.selected_group
    current = connection.current_article

    response, values = connection.hdr("Newsgroups", (10, 12))

    assert response == StatusResponse(225, b"headers follow")
    assert values == (
        HeaderValue(10, b"first,second"),
        HeaderValue(11, b""),
        HeaderValue(12, b"legacy-\xff"),
    )
    assert connection.selected_group == selection
    assert connection.current_article == current
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\nSTAT 10\r\nHDR Newsgroups 10-12\r\n",
    )


def test_hdr_parses_values_before_receiving_complete_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = b"10 first"
    second = b"11 second"
    remaining = second + b"\r\n.\r\n205 closing\r\n"
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n211 2 10 11 example.group\r\n225 headers follow\r\n"
        + first + b"\r\n",
        remaining,
    )
    parse_value = connection_module._parse_header_value
    parsed_lines: list[bytes] = []

    def observe_parse(line: bytes, **kwargs) -> HeaderValue:
        if not parsed_lines:
            assert scripted._chunks == [remaining]
        parsed_lines.append(line)
        return parse_value(line, **kwargs)

    monkeypatch.setattr(connection_module, "_parse_header_value", observe_parse)
    with connect("news.example") as connection:
        connection.group("example.group")
        response, values = connection.hdr("Subject", (10, 11))

        assert response == StatusResponse(225, b"headers follow")
        assert values == (HeaderValue(10, b"first"), HeaderValue(11, b"second"))
        assert parsed_lines == [first, second]
        assert connection.quit().code == 205
    assert scripted.sent == b"GROUP example.group\r\nHDR Subject 10-11\r\nQUIT\r\n"


@pytest.mark.parametrize(
    ("method_name", "success_code"), [("hdr", 225), ("xhdr", 221)]
)
@pytest.mark.parametrize("last", [109, None], ids=["bounded", "open-ended"])
def test_header_range_normalization_does_not_repeat_for_response_rows(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    success_code: int,
    last: int | None,
) -> None:
    conversions: list[int] = []

    class ArticleNumber(int):
        def __int__(self) -> int:
            value = super().__int__()
            conversions.append(value)
            return value

    _client, server = socket_pair
    numbers = range(10, 110)
    server.sendall(
        b"200 server ready\r\n211 100 10 109 example.group\r\n"
        + f"{success_code} headers follow\r\n".encode()
        + b"".join(f"{number} subject\r\n".encode() for number in numbers)
        + b".\r\n111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, values = getattr(connection, method_name)(
        "Subject", (ArticleNumber(10), None if last is None else ArticleNumber(last))
    )

    assert response.code == success_code
    assert values == tuple(HeaderValue(number, b"subject") for number in numbers)
    # Request preparation should depend on the endpoints, not the number of rows.
    assert conversions == ([10] if last is None else [10, last])
    assert connection._command("DATE").code == 111
    assert connection.closed is False
    connection.close()
    argument = "10-" if last is None else "10-109"
    assert_received_exact(
        server,
        b"GROUP example.group\r\n"
        + f"{method_name.upper()} Subject {argument}\r\nDATE\r\n".encode(),
    )


def test_hdr_message_id_needs_no_group_and_accepts_zero_article_number(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n225 header follows\r\n0 subject value\r\n.\r\n"
    )
    connection = connect("news.example")

    response, values = connection.hdr("Subject", "<article@example>")

    assert response.code == 225
    assert values == (HeaderValue(0, b"subject value"),)
    assert connection.selected_group is None
    assert connection.current_article is None
    connection.close()
    assert_received_exact(server, b"HDR Subject <article@example>\r\n")


def test_hdr_message_id_rejects_article_number_without_selected_group(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"225 header follows\r\n"
        b"42 subject value\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="article number without a group"):
        connection.hdr("Subject", "<article@example>")

    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()


def test_hdr_message_id_rejects_multiple_rows_without_losing_framing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    # RFC 3977 section 8.5.2 permits only one row for a Message-ID request.
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 11 example.group\r\n"
        b"223 10 <article.10@example>\r\n"
        b"225 headers follow\r\n"
        b"10 first subject\r\n"
        b"11 different subject\r\n"
        b".\r\n"
        b"223 10 <article.10@example>\r\n"
    )
    identity = ArticleIdentity(10, "<article.10@example>")

    with connect("news.example") as connection:
        _, selection = connection.group("example.group")
        connection.stat(10)

        with pytest.raises(ProtocolError, match="contains multiple values"):
            connection.hdr("Subject", "<article.10@example>")

        assert connection.closed is False
        assert connection.selected_group == selection
        assert connection.current_article == identity
        assert connection.stat()[1] == identity

    assert_received_exact(
        server,
        b"GROUP example.group\r\nSTAT 10\r\nHDR Subject <article.10@example>\r\nSTAT\r\n",
    )


def test_hdr_current_article_uses_confirmed_group_current_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"225 header follows\r\n"
        b"42 123\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, values = connection.hdr(":bytes")

    assert response.code == 225
    assert values == (HeaderValue(42, b"123"),)
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nHDR :bytes\r\n")


@pytest.mark.parametrize(("method_name", "code"), [("hdr", 225), ("xhdr", 221)])
def test_header_current_after_group_rejects_wrong_article(
    monkeypatch: pytest.MonkeyPatch, method_name: str, code: int,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n",
        b"211 3 10 30 example.group\r\n",
        f"{code} headers follow\r\n17 wrong article\r\n.\r\n".encode(),
        b"223 10 <first@example>\r\n",
    )
    with connect("news.example") as connection:
        connection.group("example.group")
        selected = connection.selected_group
        with pytest.raises(ProtocolError, match="article number is outside the request"):
            getattr(connection, method_name)("Subject")
        assert not connection.closed
        assert connection.current_article is None
        assert connection.selected_group == selected
        assert connection.stat()[1] == ArticleIdentity(10, "<first@example>")
    assert scripted.sent == (
        b"GROUP example.group\r\n" + method_name.upper().encode() + b" Subject\r\nSTAT\r\n"
    )


@pytest.mark.parametrize(
    ("method_name", "success_code"), [("hdr", 225), ("xhdr", 221)]
)
@pytest.mark.parametrize(
    ("target", "argument", "expired"),
    [
        (10, b" 10", False),
        (None, b"", False),
        (None, b"", True),
        ((10, 10), b" 10-10", False),
        ((12, None), b" 12-", False),
        ((12, 10), b" 12-10", False),
    ],
    ids=[
        "single", "confirmed-current", "expired-current", "above-upper", "below-open",
        "reversed",
    ],
)
def test_header_success_for_wrong_article_drains_block_and_preserves_session(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    success_code: int,
    target: int | tuple[int, int | None] | None,
    argument: bytes,
    expired: bool,
) -> None:
    # RFC 3977 section 8.5.2; legacy XHDR follows RFC 2980 section 2.6.
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 12 example.group\r\n"
        b"223 10 <article.10@example>\r\n"
        + (b"423 current article expired\r\n" if expired else b"")
        + f"{success_code} headers follow\r\n".encode()
        + b"11 wrong article\r\n.\r\n"
        b"223 10 <article.10@example>\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    if expired:
        assert connection.stat() == (StatusResponse(423, b"current article expired"), None)
        assert connection.current_article is None
    selection = connection.selected_group
    current = connection.current_article

    with pytest.raises(ProtocolError, match="article number is outside the request"):
        getattr(connection, method_name)("Subject", target)

    assert connection.selected_group == selection
    assert connection.current_article == current
    assert connection.closed is False
    assert client.fileno() != -1
    response, identity = connection.stat()
    assert response.code == 223
    assert identity == ArticleIdentity(10, "<article.10@example>")
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\nSTAT 10\r\n"
        + (b"STAT\r\n" if expired else b"")
        + method_name.upper().encode()
        + b" Subject" + argument + b"\r\nSTAT\r\n",
    )


@pytest.mark.parametrize("status", [423, 500, 501, 503])
def test_hdr_range_rejection_preserves_status_state_and_connection(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 10 10 example.group\r\n"
        b"223 10 <article.10@example>\r\n"
        + f"{status} HDR unavailable with details\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    selection = connection.selected_group
    current = connection.current_article

    response, values = connection.hdr("Subject", (10, 12))

    assert response == StatusResponse(status, b"HDR unavailable with details")
    assert values == ()
    assert connection.selected_group == selection
    assert connection.current_article == current
    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()


def test_hdr_message_id_rejection_preserves_server_information(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"430 exact article is unavailable\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response, values = connection.hdr("Subject", "<missing@example>")

    assert response == StatusResponse(430, b"exact article is unavailable")
    assert values == ()
    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()


def test_hdr_412_clears_stale_selection_but_keeps_connection_usable(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 10 10 example.group\r\n"
        b"223 10 <article.10@example>\r\n"
        b"412 no group selected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)

    response, values = connection.hdr("Subject", (10, 12))

    assert response == StatusResponse(412, b"no group selected")
    assert values == ()
    assert connection.selected_group is None
    assert connection.current_article is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize(
    ("method_name", "success_code"), [("hdr", 225), ("xhdr", 221)]
)
def test_header_current_420_disables_cursor_until_article_is_selected(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    success_code: int,
) -> None:
    # RFC 3977 sections 8.5.2, 6.1.3, and 6.1.4: 420 invalidates the cursor.
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example>\r\n"
        b"420 current article invalid\r\n"
        b"223 10 <article.10@example>\r\n"
        + f"{success_code} headers follow\r\n".encode()
        + b"10 selected subject\r\n.\r\n"
        b"223 20 <article.20@example>\r\n"
        b"223 10 <article.10@example>\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    selection = connection.selected_group
    current = connection.current_article
    header = getattr(connection, method_name)

    response, values = header("Subject")

    assert response == StatusResponse(420, b"current article invalid")
    assert values == ()
    assert connection.selected_group == selection
    assert connection.current_article is None
    assert connection.closed is False
    assert client.fileno() != -1
    for navigate in (connection.next, connection.last):
        with pytest.raises(ValueError, match="no current article is selected"):
            navigate()
    with pytest.raises(ValueError, match="no current article is selected"):
        header("Subject")

    response, identity = connection.stat(10)
    assert response.code == 223
    assert identity == current
    response, values = header("Subject")
    assert response.code == success_code
    assert values == (HeaderValue(10, b"selected subject"),)
    response, identity = connection.next()
    assert response.code == 223
    assert identity == ArticleIdentity(20, "<article.20@example>")
    response, identity = connection.last()
    assert response.code == 223
    assert identity == current
    assert connection.selected_group == selection
    connection.close()
    header_command = method_name.upper().encode() + b" Subject\r\n"
    assert_received_exact(
        server,
        b"GROUP example.group\r\nSTAT 10\r\n"
        + header_command + b"STAT 10\r\n"
        + header_command + b"NEXT\r\nLAST\r\n",
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"not-a-number value\r\n", "invalid syntax"),
        (b"0 value\r\n", "out of range"),
        (b"10 value\twith-tab\r\n", "contains a tab"),
        (b"9 outside\r\n", "outside the request"),
        (b"13 outside\r\n", "outside the request"),
        (b"10 first\r\n10 duplicate\r\n", "duplicate article number"),
        (b"", "contains no values"),
    ],
)
def test_hdr_malformed_success_drains_framing_before_reporting_error(
    socket_pair: tuple[socket.socket, socket.socket], body: bytes, message: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 12 example.group\r\n"
        b"225 headers follow\r\n" + body + b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match=message):
        connection.hdr("Subject", (10, 12))

    assert connection._command("DATE").code == 111
    assert connection.selected_group is not None
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nHDR Subject 10-12\r\nDATE\r\n")


def test_hdr_premature_eof_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 10 10 example.group\r\n"
        b"225 headers follow\r\n"
        b"10 unterminated"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.hdr("Subject", 10)

    assert connection.closed is True
    assert connection.selected_group is None
    assert client.fileno() == -1


@pytest.mark.parametrize("field", ["", "Subject:", ":", "Sub ject", "Sübject"])
def test_hdr_rejects_invalid_field_before_writing(
    socket_pair: tuple[socket.socket, socket.socket], field: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n211 1 10 10 example.group\r\n111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ValueError, match="header field"):
        connection.hdr(field, 10)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nDATE\r\n")


def test_xhdr_compatibility_parses_numeric_range_independently_from_hdr(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 20 21 example.group\r\n"
        b"221 legacy headers follow\r\n"
        b"20   first\tsecond\r\n"
        b"21 legacy-\xff\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, values = connection.xhdr("Subject", (20, 21))

    assert response == StatusResponse(221, b"legacy headers follow")
    assert values == (
        HeaderValue(20, b"first\tsecond"),
        HeaderValue(21, b"legacy-\xff"),
    )
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nXHDR Subject 20-21\r\n")


@pytest.mark.parametrize("body", [b"", b"(none)\r\n"])
@pytest.mark.parametrize(
    ("target", "command"),
    [
        ((20, 21), b"XHDR Newsgroups 20-21\r\n"),
        (20, b"XHDR Newsgroups 20\r\n"),
        (None, b"XHDR Newsgroups\r\n"),
    ],
)
def test_xhdr_accepts_documented_legacy_no_match_responses(
    socket_pair: tuple[socket.socket, socket.socket],
    body: bytes,
    target: int | tuple[int, int | None] | None,
    command: bytes,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"221 no matching headers\r\n" + body + b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    selection = connection.selected_group

    response, values = connection.xhdr("Newsgroups", target)

    assert response == StatusResponse(221, b"no matching headers")
    assert values == ()
    assert connection.selected_group == selection
    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\n" + command + b"DATE\r\n")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"(NONE)\r\n", "invalid syntax"),
        (b"(none) extra\r\n", "invalid syntax"),
        (
            b"(none)\r\n20 value\r\n",
            "no-match marker must be the only response line",
        ),
        (
            b"20 value\r\n(none)\r\n",
            "no-match marker must be the only response line",
        ),
        (
            b"(none)\r\n(none)\r\n",
            "no-match marker must be the only response line",
        ),
    ],
)
def test_xhdr_rejects_malformed_no_match_marker_after_draining_block(
    socket_pair: tuple[socket.socket, socket.socket], body: bytes, message: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"221 legacy headers follow\r\n" + body + b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match=message):
        connection.xhdr("Newsgroups", (20, 21))

    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nXHDR Newsgroups 20-21\r\nDATE\r\n")


@pytest.mark.parametrize("status", [420, 500, 501, 502])
def test_xhdr_range_rejection_preserves_details_and_connection(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"223 20 <article.20@example>\r\n"
        + f"{status} legacy command unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(20)
    selection = connection.selected_group
    current = connection.current_article

    response, values = connection.xhdr("Newsgroups", (20, 21))

    assert response == StatusResponse(status, b"legacy command unavailable")
    assert values == ()
    assert connection.selected_group == selection
    assert connection.current_article == current
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_xhdr_412_clears_stale_selection_but_keeps_connection_usable(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"412 no group selected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, values = connection.xhdr("Newsgroups", (20, 21))

    assert response == StatusResponse(412, b"no group selected")
    assert values == ()
    assert connection.selected_group is None
    assert connection.current_article is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_xhdr_malformed_success_drains_block_and_keeps_connection_usable(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"221 legacy headers follow\r\n"
        b"invalid legacy row\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="invalid syntax"):
        connection.xhdr("Newsgroups", (20, 21))

    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize(
    ("method_name", "success_code"),
    [("hdr", 225), ("xhdr", 221)],
)
def test_header_commands_reject_unexpected_nonfailure_status_and_close(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    success_code: int,
) -> None:
    client, server = socket_pair
    unexpected = 224 if success_code == 225 else 225
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        + f"{unexpected} unexpected response\r\n".encode()
    )
    connection = connect("news.example")
    connection.group("example.group")

    method = getattr(connection, method_name)
    with pytest.raises(
        ProtocolError,
        match=rf"unexpected {method_name.upper()} response status {unexpected}",
    ):
        method("Subject", 20)

    assert connection.closed is True
    assert connection.selected_group is None
    assert client.fileno() == -1


def test_xhdr_premature_eof_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"221 legacy headers follow\r\n"
        b"20 incomplete"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.xhdr("Newsgroups", 20)

    assert connection.closed is True
    assert connection.selected_group is None
    assert client.fileno() == -1


def test_xhdr_rejects_message_id_form_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(TypeError, match="XHDR target"):
        connection.xhdr("Subject", "<article@example>")  # type: ignore[arg-type]

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


def test_xhdr_rejects_standardized_metadata_name_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 20 20 example.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ValueError, match="header field"):
        connection.xhdr(":bytes", 20)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nDATE\r\n")
