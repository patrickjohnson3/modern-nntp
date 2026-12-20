import gc
import socket
import tracemalloc

import pytest

import nntp._connection as connection_module
from nntp import ArticleContent, ArticleIdentity, ProtocolError, StatusResponse, connect
from tests._socket_helpers import assert_received_exact, use_scripted_socket


@pytest.mark.parametrize("boundary", ["identity", "construction"])
def test_article_setup_interruption_invalidates_unread_response(
    monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n",
        b"211 1 10 10 example.group\r\n",
        b"220 10 <article@example>\r\n223 99 <body-data@example>\r\n.\r\n",
    )
    connection = connect("news.example")
    connection.group("example.group")
    interruption = KeyboardInterrupt("synthetic article setup interruption")

    def interrupt(*args, **kwargs):
        raise interruption

    if boundary == "identity":
        monkeypatch.setattr(connection_module, "_parse_article_identity", interrupt)
    else:
        monkeypatch.setattr(ArticleContent, "__init__", interrupt)

    try:
        with pytest.raises(KeyboardInterrupt) as caught:
            connection.article(10)
        assert caught.value is interruption
        assert connection.closed and scripted.closed
        assert connection.current_article is None
        with pytest.raises(ConnectionError):
            connection.stat(99)
        assert scripted.sent == b"GROUP example.group\r\nARTICLE 10\r\n"
    finally:
        connection.close()


def test_article_line_publication_interruption_invalidates_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n",
        b"211 1 10 10 example.group\r\n",
        b"220 10 <article@example>\r\nfirst\r\nsecond\r\n.\r\n",
    )
    with connect("news.example") as connection:
        connection.group("example.group")
        _, _, content = connection.article(10)
        assert content is not None
        interruption = KeyboardInterrupt("synthetic line publication interruption")

        def interrupt():
            raise interruption

        with monkeypatch.context() as patch:
            patch.setattr(connection, "_completion", interrupt)
            with pytest.raises(KeyboardInterrupt) as caught:
                next(content)
        assert caught.value is interruption
        assert connection.closed and scripted.closed
        with pytest.raises(ConnectionError):
            next(content)


def test_stat_current_article_returns_identity_and_confirms_current_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 40 42 example.group\r\n"
        b"223 40 <article.40@example> article exists\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, identity = connection.stat()

    expected = ArticleIdentity(40, "<article.40@example>")
    assert response == StatusResponse(
        223, b"40 <article.40@example> article exists"
    )
    assert identity == expected
    assert connection.current_article == expected
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nSTAT\r\n")


def test_stat_article_number_changes_current_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 40 42 example.group\r\n"
        b"223 42 <article.42@example>\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, identity = connection.stat(42)

    assert identity == ArticleIdentity(42, "<article.42@example>")
    assert connection.current_article == identity
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nSTAT 42\r\n")


def test_stat_current_article_preserves_confirmed_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"211 2 40 41 example.group\r\n",
        b"223 40 <current@example>\r\n",
        b"223 40 <current@example>\r\n",
        b"205 closing connection\r\n",
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(40)
    selected_group = connection.selected_group

    response, identity = connection.stat()

    assert response == StatusResponse(223, b"40 <current@example>")
    assert identity == ArticleIdentity(40, "<current@example>")
    assert connection.current_article == identity
    assert connection.selected_group == selected_group
    assert connection.closed is False
    assert connection.quit().code == 205
    assert scripted.sent == b"GROUP example.group\r\nSTAT 40\r\nSTAT\r\nQUIT\r\n"


def test_stat_message_id_needs_no_group_and_does_not_select_an_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"223 0 <article@example> article exists\r\n"
    )
    connection = connect("news.example")

    _response, identity = connection.stat("<article@example>")

    assert identity == ArticleIdentity(0, "<article@example>")
    assert connection.selected_group is None
    assert connection.current_article is None
    connection.close()
    assert_received_exact(server, b"STAT <article@example>\r\n")


def test_stat_accepts_maximum_length_protocol_message_id(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    message_id = b"<" + b"x" * 248 + b">"
    server.sendall(b"200 server ready\r\n223 0 " + message_id + b"\r\n")
    connection = connect("news.example")

    _response, identity = connection.stat(message_id.decode("ascii"))

    assert identity == ArticleIdentity(0, message_id.decode("ascii"))
    connection.close()
    assert_received_exact(server, b"STAT " + message_id + b"\r\n")


def test_message_id_form_preserves_existing_current_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 40 41 example.group\r\n"
        b"223 40 <current@example>\r\n"
        b"223 41 <other@example>\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(40)
    current = connection.current_article

    _response, identity = connection.stat("<other@example>")

    assert identity == ArticleIdentity(41, "<other@example>")
    assert connection.current_article == current
    connection.close()


@pytest.mark.parametrize(
    ("method_name", "success_code"),
    [("article", 220), ("head", 221), ("body", 222), ("stat", 223)],
)
def test_article_message_id_success_for_wrong_article_invalidates_session(
    monkeypatch: pytest.MonkeyPatch, method_name: str, success_code: int
) -> None:
    # RFC 3977 section 6.2: the success identity belongs to the requested article.
    body = b"unread content\r\n.\r\n" if method_name != "stat" else b""
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"211 2 40 41 example.group\r\n",
        b"223 40 <current@example>\r\n",
        f"{success_code} 41 <other@example>\r\n".encode() + body,
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(40)

    with pytest.raises(ProtocolError, match="message-id does not match the request"):
        getattr(connection, method_name)("<wanted@example>")

    assert connection.closed is True
    assert scripted.closed is True
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.stat(40)
    assert scripted.sent == (
        b"GROUP example.group\r\nSTAT 40\r\n"
        + method_name.upper().encode()
        + b" <wanted@example>\r\n"
    )


@pytest.mark.parametrize(
    ("method_name", "success_code"),
    [("article", 220), ("head", 221), ("body", 222), ("stat", 223)],
)
@pytest.mark.parametrize("expired", [False, True], ids=["current", "expired"])
def test_article_current_success_for_wrong_article_invalidates_session(
    monkeypatch: pytest.MonkeyPatch, method_name: str, success_code: int, expired: bool
) -> None:
    # RFC 3977 sections 6.2.1.2 through 6.2.4: the implicit form uses the
    # current article number and must not change it.
    body = b"unread content\r\n.\r\n" if method_name != "stat" else b""
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"211 2 40 41 example.group\r\n",
        b"223 40 <current@example>\r\n"
        + (b"423 current article expired\r\n" if expired else b""),
        f"{success_code} 41 <other@example>\r\n".encode() + body,
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(40)
    assert connection.current_article == ArticleIdentity(40, "<current@example>")
    if expired:
        assert connection.stat() == (StatusResponse(423, b"current article expired"), None)
        assert connection.current_article is None

    with pytest.raises(ProtocolError, match="does not match the current article"):
        getattr(connection, method_name)()

    assert connection.closed is True
    assert scripted.closed is True
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.stat(40)
    assert scripted.sent == (
        b"GROUP example.group\r\nSTAT 40\r\n"
        + (b"STAT\r\n" if expired else b"")
        + method_name.upper().encode()
        + b"\r\n"
    )


@pytest.mark.parametrize(
    ("method_name", "success_code"),
    [("article", 220), ("head", 221), ("body", 222), ("stat", 223)],
)
@pytest.mark.parametrize("invalidated", [False, True], ids=["group", "after-420"])
def test_initial_current_article_success_must_agree_with_group_cursor(
    monkeypatch: pytest.MonkeyPatch, method_name: str, success_code: int,
    invalidated: bool,
) -> None:
    # RFC 3977 6.1.1 selects the first article; 420 confirms an invalid
    # cursor. Neither permits an implicit success for a different article.
    body = b"unread content\r\n.\r\n" if method_name != "stat" else b""
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n",
        b"211 3 10 30 example.group\r\n"
        + (b"420 current article invalid\r\n" if invalidated else b""),
        f"{success_code} 17 <other@example>\r\n".encode() + body,
    )
    with connect("news.example") as connection:
        connection.group("example.group")
        assert connection.current_article is None
        if invalidated:
            assert connection.stat() == (StatusResponse(420, b"current article invalid"), None)
        with pytest.raises(ProtocolError, match="current article"):
            getattr(connection, method_name)()
        assert connection.closed and scripted.closed
        assert connection.current_article is None
        assert connection.selected_group is None
    assert scripted.sent == (
        b"GROUP example.group\r\n" + (b"STAT\r\n" if invalidated else b"")
        + method_name.upper().encode() + b"\r\n"
    )


@pytest.mark.parametrize(("method_name", "number"), [("next", 10), ("next", 9), ("last", 9)])
def test_navigation_success_must_respect_group_cursor_and_low_water_mark(
    monkeypatch: pytest.MonkeyPatch, method_name: str, number: int,
) -> None:
    # RFC 3977 6.1.3 and 6.1.4: NEXT must advance; no previous article
    # can exist below the low water mark reported at group selection.
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n",
        b"211 3 10 30 example.group\r\n",
        f"223 {number} <other@example>\r\n".encode(),
    )
    with connect("news.example") as connection:
        connection.group("example.group")
        with pytest.raises(ProtocolError):
            getattr(connection, method_name)()
        assert connection.closed and scripted.closed
        assert connection.current_article is None
        assert connection.selected_group is None
    assert scripted.sent == b"GROUP example.group\r\n" + method_name.upper().encode() + b"\r\n"


def test_successful_group_selection_clears_a_confirmed_current_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 40 40 first.group\r\n"
        b"223 40 <current@example>\r\n"
        b"211 1 50 50 second.group\r\n"
        b"223 50 <second@example>\r\n"
    )
    connection = connect("news.example")
    connection.group("first.group")
    connection.stat(40)
    assert connection.current_article is not None

    connection.group("second.group")

    assert connection.current_article is None
    assert connection.stat()[1] == ArticleIdentity(50, "<second@example>")
    connection.close()


def test_group_rejection_preserves_a_confirmed_current_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 40 40 first.group\r\n"
        b"223 40 <current@example>\r\n"
        b"411 no such group\r\n"
    )
    connection = connect("news.example")
    connection.group("first.group")
    connection.stat(40)
    current = connection.current_article

    connection.group("missing.group")

    assert connection.current_article == current
    connection.close()


def test_head_returns_only_dot_unstuffed_header_lines(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"221 7 <article.7@example> headers follow\r\n"
        b"Subject: Example\r\n"
        b"Message-ID: <article.7@example>\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, identity, content = connection.head(7)

    assert response.code == 221
    assert identity == ArticleIdentity(7, "<article.7@example>")
    assert isinstance(content, ArticleContent)
    assert b"".join(content) == (
        b"Subject: Example\r\nMessage-ID: <article.7@example>\r\n"
    )
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nHEAD 7\r\n")


def test_body_preserves_arbitrary_octets_and_dot_unstuffs_lines(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"..leading period\r\n"
        b"....three logical periods\r\n"
        b"legacy-\xff-\x01\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, identity, content = connection.body()

    assert identity == ArticleIdentity(7, "<article.7@example>")
    assert content is not None
    body = b"".join(content)
    assert body == (
        b".leading period\r\n"
        b"...three logical periods\r\n"
        b"legacy-\xff-\x01\r\n"
    )
    with pytest.raises(UnicodeDecodeError):
        body.decode("utf-8")
    connection.close()


def test_article_preserves_headers_separator_and_body(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"220 7 <article.7@example> article follows\r\n"
        b"Subject: Example\r\n"
        b"Message-ID: <article.7@example>\r\n"
        b"\r\n"
        b"article body\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, identity, content = connection.article()

    assert identity == ArticleIdentity(7, "<article.7@example>")
    assert content is not None
    assert b"".join(content) == (
        b"Subject: Example\r\n"
        b"Message-ID: <article.7@example>\r\n"
        b"\r\n"
        b"article body\r\n"
    )
    connection.close()


def test_body_accepts_protocol_valid_empty_body(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, _identity, content = connection.body()

    assert content is not None
    with content:
        assert tuple(content) == ()
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_article_content_streams_large_body_without_accumulating_it(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, _identity, content = connection.body()
    assert content is not None

    payload_line = b"x" * 8192
    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start()
    try:
        for index in range(128):
            server.sendall(payload_line + b"\r\n")
            assert next(content) == payload_line + b"\r\n"
            if index == 15:
                retained_after_warmup = tracemalloc.get_traced_memory()[0]
        retained_after_reads = tracemalloc.get_traced_memory()[0]
    finally:
        if not already_tracing:
            tracemalloc.stop()

    # Measure before EOF so clearing a cache at exhaustion cannot hide retention.
    # Allow 16 lines of overhead while consuming 112 more, without pinning object sizes.
    assert retained_after_reads - retained_after_warmup < 16 * len(payload_line)
    server.sendall(b".\r\n")
    with pytest.raises(StopIteration):
        next(content)
    connection.close()


@pytest.mark.parametrize("close_connection", [False, True])
def test_closed_article_content_releases_last_line(
    monkeypatch: pytest.MonkeyPatch, close_connection: bool
) -> None:
    line_octets = 1024 * 1024

    def read_and_close() -> ArticleContent:
        # Allocate after tracing starts, and release all caller/fixture references
        # except the closed content object before measuring retained memory.
        with monkeypatch.context() as patch:
            scripted = use_scripted_socket(
                patch,
                b"200 server ready\r\n",
                b"222 0 <article@example>\r\n",
                b"x" * line_octets + b"\r\n.\r\n",
            )
            connection = connect("news.example")
            _response, _identity, content = connection.body("<article@example>")
            assert content is not None
            assert len(next(content)) == line_octets + 2
            if close_connection:
                connection.close()
            else:
                content.close()
            assert connection.closed is True
            assert scripted.closed is True
            assert scripted.sent == b"BODY <article@example>\r\n"
            return content

    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start()
    try:
        gc.collect()
        baseline = tracemalloc.get_traced_memory()[0]
        content = read_and_close()
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - baseline
    finally:
        if not already_tracing:
            tracemalloc.stop()

    # Allow generous overhead without permitting even one retained payload copy.
    assert retained < line_octets // 4
    with pytest.raises(ConnectionError, match="stream is closed"):
        next(content)
    content.close()


def test_article_line_limit_accepts_exact_logical_size_and_dot_unstuffs(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"12345\r\n"
        b"..1234\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, _identity, content = connection.body(7, max_line_octets=5)

    assert content is not None
    assert tuple(content) == (b"12345\r\n", b".1234\r\n")
    assert connection.closed is False
    connection.close()


def test_zero_article_line_limit_still_accepts_empty_line_and_terminator(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, _identity, content = connection.body(7, max_line_octets=0)

    assert content is not None
    assert tuple(content) == (b"\r\n",)
    assert connection.closed is False
    connection.close()


def test_oversized_article_line_invalidates_stream_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"220 7 <article.7@example> article follows\r\n"
        b"123456\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.article(7, max_line_octets=5)
    assert content is not None

    with pytest.raises(ProtocolError, match="line exceeds 5 octets"):
        next(content)

    assert connection.closed is True
    assert connection.selected_group is None
    assert connection.current_article is None
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="stream is closed"):
        next(content)


def test_unterminated_article_line_stops_receiving_at_configured_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"211 1 7 7 example.group\r\n",
        b"222 7 <article.7@example> body follows\r\n",
        b"x" * 1_000_000,
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.body(7, max_line_octets=16)
    assert content is not None

    with pytest.raises(ProtocolError, match="line exceeds 16 octets"):
        next(content)

    # The wire allowance is 16 logical octets, one possible dot-stuffing
    # octet, and CRLF. The remaining peer payload is never materialized.
    assert scripted.recv_sizes[-1] == 19
    assert len(scripted._chunks[-1]) == 1_000_000 - 19
    assert scripted.closed is True
    assert connection.closed is True


@pytest.mark.parametrize("method_name", ["article", "head", "body"])
@pytest.mark.parametrize("limit", [-1, True, 1.5])
def test_article_commands_reject_invalid_line_limit_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    limit: object,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    method = getattr(connection, method_name)

    with pytest.raises((TypeError, ValueError), match="max_line_octets"):
        method(7, max_line_octets=limit)

    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nDATE\r\n")


def test_connection_rejects_commands_until_article_content_is_consumed(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"body\r\n.\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.body()
    assert content is not None

    with pytest.raises(RuntimeError, match="fully consumed"):
        connection._command("DATE")

    assert b"".join(content) == b"body\r\n"
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nBODY\r\nDATE\r\n")


def test_closing_unconsumed_article_content_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"unread body\r\n.\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.body()
    assert content is not None

    with content:
        assert next(content) == b"unread body\r\n"
    content.close()

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    with pytest.raises(ConnectionError, match="stream is closed"):
        next(content)


@pytest.mark.parametrize(
    "response_line",
    [
        b"223\r\n",
        b"223 7\r\n",
        b"223 7 invalid-message-id\r\n",
        b"223 0 <article@example>\r\n",
        b"223 8 <article.7@example>\r\n",
    ],
)
def test_malformed_stat_success_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket], response_line: bytes
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        + response_line
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError):
        connection.stat(7)

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.stat(7)


def test_message_id_success_requires_zero_spelled_as_one_zero_without_a_group(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n223 00 <article@example>\r\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="number is out of range"):
        connection.stat("<article@example>")

    assert client.fileno() == -1


def test_unexpected_non_failure_article_status_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> wrong success code\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="unexpected STAT response status 222"):
        connection.stat(7)

    assert client.fileno() == -1
    assert connection.selected_group is None


@pytest.mark.parametrize(
    "message_id",
    [
        "article@example",
        "<>",
        "<bad id@example>",
        "<nonascii-\N{LATIN SMALL LETTER E WITH ACUTE}@example>",
        "<" + "x" * 249 + ">",
    ],
)
def test_article_commands_reject_invalid_requested_message_id_before_writing(
    socket_pair: tuple[socket.socket, socket.socket], message_id: str
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="Message-ID"):
        connection.stat(message_id)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


@pytest.mark.parametrize("article_number", [0, 2_147_483_648, -1, True])
def test_article_commands_reject_invalid_article_number_before_writing(
    socket_pair: tuple[socket.socket, socket.socket], article_number: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises((TypeError, ValueError), match="article"):
        connection.stat(article_number)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nDATE\r\n")


@pytest.mark.parametrize("method_name", ["article", "head", "body", "stat"])
@pytest.mark.parametrize("target", [None, 7])
def test_article_number_and_current_forms_require_selected_group_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    target: int | None,
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    method = getattr(connection, method_name)
    with pytest.raises(ValueError, match="no newsgroup is selected"):
        method(target)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


def test_valid_article_rejection_preserves_connection_and_current_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"223 7 <article.7@example>\r\n"
        b"423 no article with that number\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(7)
    current = connection.current_article

    response, identity, content = connection.article(8)

    assert response == StatusResponse(423, b"no article with that number")
    assert identity is None
    assert content is None
    assert connection.current_article == current
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_article_412_clears_group_and_current_article_but_keeps_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"223 7 <article.7@example>\r\n"
        b"412 no newsgroup selected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(7)

    response, identity, content = connection.head(8)

    assert response.code == 412
    assert identity is None
    assert content is None
    assert connection.selected_group is None
    assert connection.current_article is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize("code", [420, 423])
def test_article_current_failure_clears_identity_but_preserves_selected_group(
    socket_pair: tuple[socket.socket, socket.socket], code: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"223 7 <article.7@example>\r\n"
        + f"{code} current article is unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(7)
    selected_group = connection.selected_group

    response, identity = connection.stat()

    assert response.code == code
    assert identity is None
    assert connection.selected_group == selected_group
    assert connection.current_article is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize("article_method", ["article", "head", "body", "stat"])
@pytest.mark.parametrize(("navigation", "number"), [("next", 30), ("last", 10)])
@pytest.mark.parametrize("code", [420, 423])
def test_navigation_after_current_article_rejection(
    monkeypatch: pytest.MonkeyPatch,
    article_method: str,
    navigation: str,
    number: int,
    code: int,
) -> None:
    # RFC 3977 sections 6.1.3/6.1.4 navigate from the current number.
    # Held errata 2004/2037 distinguish an expired article (423) from an
    # invalid current number (420); unsuccessful retrieval leaves it unchanged.
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n"
        b"211 3 10 30 example.group\r\n"
        b"223 17 <article.17@example>\r\n"
        + f"{code} current article is unavailable\r\n".encode()
        + (
            f"223 {number} <article.{number}@example>\r\n".encode()
            if code == 423 else b""
        )
        + b"205 closing connection\r\n",
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(17)
    selected_group = connection.selected_group

    result = getattr(connection, article_method)()

    assert result[0] == StatusResponse(code, b"current article is unavailable")
    assert all(value is None for value in result[1:])
    assert connection.current_article is None
    assert connection.selected_group == selected_group
    assert connection.closed is False
    expected_wire = (
        b"GROUP example.group\r\nSTAT 17\r\n"
        + article_method.upper().encode() + b"\r\n"
    )
    if code == 423:
        response, identity = getattr(connection, navigation)()
        assert response == StatusResponse(
            223, f"{number} <article.{number}@example>".encode()
        )
        assert identity == ArticleIdentity(number, f"<article.{number}@example>")
        assert connection.current_article == identity
        expected_wire += navigation.upper().encode() + b"\r\n"
    else:
        with pytest.raises(ValueError, match="no current article is selected"):
            getattr(connection, navigation)()
    assert connection.selected_group == selected_group
    assert connection.closed is False
    assert scripted.sent == expected_wire
    assert connection.quit().code == 205
    assert connection.closed is True


def test_article_framing_failure_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"220 7 <article.7@example> article follows\r\n"
        b"Subject: Example\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.article(7)
    assert content is not None

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        tuple(content)

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.article(7)
    with pytest.raises(ConnectionError, match="stream is closed"):
        next(content)


def test_article_transport_failure_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.body(7)
    assert content is not None
    client.close()

    with pytest.raises(OSError):
        next(content)

    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.stat(7)


def test_next_moves_to_server_selected_noncontiguous_article_after_group(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 30 example.group\r\n"
        b"223 17 <article.17@example> article found\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    selected_group = connection.selected_group
    assert connection.current_article is None

    response, identity = connection.next()

    expected = ArticleIdentity(17, "<article.17@example>")
    assert response == StatusResponse(
        223, b"17 <article.17@example> article found"
    )
    assert identity == expected
    assert connection.current_article == expected
    assert connection.selected_group == selected_group
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nNEXT\r\n")


def test_last_moves_to_server_selected_noncontiguous_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 30 example.group\r\n"
        b"223 30 <article.30@example> article exists\r\n"
        b"223 11 <article.11@example> article found\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(30)

    response, identity = connection.last()

    expected = ArticleIdentity(11, "<article.11@example>")
    assert response == StatusResponse(223, b"11 <article.11@example> article found")
    assert identity == expected
    assert connection.current_article == expected
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nSTAT 30\r\nLAST\r\n")


@pytest.mark.parametrize(
    ("method_name", "response_line", "message"),
    [
        ("next", b"223\r\n", "number and message-id"),
        ("next", b"223 not-a-number <article@example>\r\n", "invalid syntax"),
        ("last", b"223 2147483648 <article@example>\r\n", "out of range"),
        ("last", b"223 9 invalid-message-id\r\n", "message-id"),
        ("next", b"223 0 <article@example>\r\n", "out of range"),
    ],
)
def test_navigation_malformed_success_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    response_line: bytes,
    message: str,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 9 9 example.group\r\n"
        + response_line
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match=message):
        getattr(connection, method_name)()

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.next()


@pytest.mark.parametrize(
    ("method_name", "returned_number"),
    [("next", 9), ("next", 10), ("last", 11), ("last", 10)],
)
@pytest.mark.parametrize("expired", [False, True], ids=["current", "expired"])
def test_navigation_rejects_success_that_does_not_move_in_required_direction(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    returned_number: int,
    expired: bool,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 9 11 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
        + (b"423 current article expired\r\n" if expired else b"")
        + f"223 {returned_number} <moved@example> article found\r\n".encode()
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    if expired:
        assert connection.stat() == (StatusResponse(423, b"current article expired"), None)
        assert connection.current_article is None

    with pytest.raises(ProtocolError, match="wrong direction"):
        getattr(connection, method_name)()

    assert client.fileno() == -1
    assert connection.closed
    assert connection.selected_group is None
    assert connection.current_article is None
    assert_received_exact(
        server,
        b"GROUP example.group\r\nSTAT 10\r\n"
        + (b"STAT\r\n" if expired else b"")
        + method_name.upper().encode()
        + b"\r\n",
    )


def test_navigation_unexpected_nonfailure_status_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"220 10 <article.10@example> wrong success code\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="unexpected NEXT response status 220"):
        connection.next()

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None


@pytest.mark.parametrize(
    ("method_name", "code", "comment"),
    [
        ("next", 421, b"no next article"),
        ("last", 422, b"no previous article"),
    ],
)
def test_navigation_boundary_rejection_preserves_state_and_connection(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    code: int,
    comment: bytes,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 30 example.group\r\n"
        b"223 17 <article.17@example> article exists\r\n"
        + str(code).encode()
        + b" "
        + comment
        + b"\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(17)
    selected_group = connection.selected_group
    current_article = connection.current_article

    response, identity = getattr(connection, method_name)()

    assert response == StatusResponse(code, comment)
    assert identity is None
    assert connection.selected_group == selected_group
    assert connection.current_article == current_article
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize(
    ("method_name", "code", "comment"),
    [
        ("next", 412, b"no newsgroup selected"),
        ("last", 412, b"no newsgroup selected"),
        ("next", 420, b"current article number is invalid"),
        ("last", 420, b"current article number is invalid"),
    ],
)
def test_navigation_invalid_state_rejection_clears_stale_cache(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    code: int,
    comment: bytes,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 30 example.group\r\n"
        b"223 17 <article.17@example> article exists\r\n"
        + str(code).encode()
        + b" "
        + comment
        + b"\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(17)
    selected_group = connection.selected_group

    response, identity = getattr(connection, method_name)()

    assert response == StatusResponse(code, comment)
    assert identity is None
    assert connection.selected_group == (None if code == 412 else selected_group)
    assert connection.current_article is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    expected_error = (
        "no newsgroup is selected" if code == 412 else "no current article is selected"
    )
    with pytest.raises(ValueError, match=expected_error):
        getattr(connection, method_name)()
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\n"
        b"STAT 17\r\n"
        + method_name.upper().encode()
        + b"\r\nDATE\r\n",
    )


@pytest.mark.parametrize("method_name", ["next", "last"])
def test_navigation_requires_selected_group_without_writing(
    socket_pair: tuple[socket.socket, socket.socket], method_name: str
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="no newsgroup is selected"):
        getattr(connection, method_name)()

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


@pytest.mark.parametrize("method_name", ["next", "last"])
def test_navigation_rejects_known_empty_group_without_writing(
    socket_pair: tuple[socket.socket, socket.socket], method_name: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 0 10 9 empty.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("empty.group")

    with pytest.raises(ValueError, match="no current article is selected"):
        getattr(connection, method_name)()

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP empty.group\r\nDATE\r\n")


def test_navigation_framing_failure_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 10 10 example.group\r\n"
        b"223 10 <article.10@example> malformed framing\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.next()

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.last()


def test_navigation_transport_failure_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.next()

    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.next()
    assert_received_exact(server, b"GROUP example.group\r\nSTAT 10\r\nNEXT\r\n")
