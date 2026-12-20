import socket
import tracemalloc
from collections.abc import Callable

import pytest

import nntp._connection as connection_module
from nntp import (
    ActiveGroup,
    Connection,
    OverviewFormat,
    OverviewRecord,
    ResponseLimitError,
    StatusResponse,
    connect,
    connect_tls,
)
from tests._socket_helpers import assert_received_exact, use_scripted_socket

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


@pytest.mark.parametrize("kind", ["capabilities", "active", "overview"])
def test_empty_separator_runs_do_not_amplify_parser_allocations(kind: str) -> None:
    # Measure the parser, excluding the already allocated wire bytes. A long
    # run of legal delimiters represents a small result in all three formats.
    # Keep the allowance proportional to the input and wide enough for whole
    # line copies; allocating a pointer for every empty token exceeds it.
    size = 1024 * 1024
    if kind == "capabilities":
        wire = b"VERSION" + b" \t" * (size // 2) + b"2\r\n"
        parse = connection_module._parse_capability_list
        arguments = (wire,)
        expected = {"VERSION": ("2",)}
    elif kind == "active":
        wire = b"example.group" + b" " * size + b"1 1 y"
        parse = connection_module._parse_active_group
        arguments = (wire,)
        expected = ActiveGroup("example.group", 1, 1, "y")
    else:
        wire = (
            b"1\tSubject\tFrom\tDate\t<article@example>\t\t42\t1\t"
            b"reply@example\t\tXref: news.example example.group:1"
            + b"\t" * size + b"X-After: value\t\t"
        )
        parse = connection_module._parse_overview_record
        arguments = (wire, {"xref:full": "Xref:FULL"}, {0: "Reply-To:", 1: "X-Note:"})
        expected = OverviewRecord(
            1, b"Subject", b"From", b"Date", b"<article@example>", b"", 42, 1,
            (("Reply-To:", b"reply@example"),
             ("Xref:FULL", b"Xref: news.example example.group:1"),
             ("X-After:full", b"X-After: value")),
        )

    already_tracing = tracemalloc.is_tracing()
    if not already_tracing:
        tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = parse(*arguments)
        peak = tracemalloc.get_traced_memory()[1] - baseline
    finally:
        if not already_tracing:
            tracemalloc.stop()

    assert result == expected
    assert peak < 4 * len(wire)


def begin_multiline(
    socket_pair: tuple[socket.socket, socket.socket],
    wire_body: bytes,
    *,
    max_response_lines: int | None,
    max_response_octets: int | None,
) -> Connection:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n190 data follows\r\n" + wire_body)
    connection = connect(
        "news.example",
        max_response_lines=max_response_lines,
        max_response_octets=max_response_octets,
    )
    assert connection._command("XBLOCK") == StatusResponse(190, b"data follows")
    return connection


def assert_limit_failure(
    connection: Connection,
    operation: Callable[[], object],
    *,
    limit_name: str,
    limit: int,
) -> None:
    with pytest.raises(ResponseLimitError) as caught:
        operation()

    assert caught.value.limit_name == limit_name
    assert caught.value.limit == limit
    assert str(caught.value) == (
        f"multiline response exceeds configured {limit_name}={limit}"
    )
    assert connection.closed is True
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.capabilities()


def test_multiline_response_below_both_limits_succeeds(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"one\r\ntwo\r\n.\r\n",
        max_response_lines=3,
        max_response_octets=11,
    )

    assert connection._read_multiline() == b"one\r\ntwo\r\n"
    connection.close()


def test_multiline_response_exactly_at_line_limit_succeeds(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"one\r\ntwo\r\n.\r\n",
        max_response_lines=2,
        max_response_octets=100,
    )

    assert connection._read_multiline() == b"one\r\ntwo\r\n"
    connection.close()


def test_multiline_response_first_line_beyond_limit_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, _server = socket_pair
    connection = begin_multiline(
        socket_pair,
        b"one\r\ntwo\r\nthree\r\n.\r\n",
        max_response_lines=2,
        max_response_octets=100,
    )

    assert_limit_failure(
        connection,
        connection._read_multiline,
        limit_name="max_response_lines",
        limit=2,
    )
    assert client.fileno() == -1


def test_multiline_response_exactly_at_octet_limit_succeeds(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"one\r\ntwo\r\n.\r\n",
        max_response_lines=10,
        max_response_octets=10,
    )

    assert connection._read_multiline() == b"one\r\ntwo\r\n"
    connection.close()


def test_zero_multiline_limits_accept_immediate_terminator(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b".\r\n",
        max_response_lines=0,
        max_response_octets=0,
    )

    assert connection._read_multiline() == b""
    connection.close()


def test_multiline_response_first_octet_beyond_limit_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"abc\r\n.\r\n",
        max_response_lines=10,
        max_response_octets=4,
    )

    assert_limit_failure(
        connection,
        connection._read_multiline,
        limit_name="max_response_octets",
        limit=4,
    )


def test_multiline_response_many_short_lines_is_bounded(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"\r\n" * 20 + b".\r\n",
        max_response_lines=4,
        max_response_octets=100,
    )

    assert_limit_failure(
        connection,
        connection._read_multiline,
        limit_name="max_response_lines",
        limit=4,
    )


def test_multiline_octet_limit_bounds_receive_before_large_line_is_materialized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"190 data follows\r\n",
        b"x" * 100 + b"\r\n.\r\n",
    )
    connection = connect("news.example", max_response_lines=10, max_response_octets=8)
    assert connection._command("XBLOCK").code == 190

    assert_limit_failure(
        connection,
        connection._read_multiline,
        limit_name="max_response_octets",
        limit=8,
    )

    assert scripted.recv_sizes == [512, 512, 9]
    assert scripted.closed is True


def test_reached_line_limit_bounds_receive_before_next_line_is_materialized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"190 data follows\r\n",
        b"x" * 100 + b"\r\n.\r\n",
    )
    connection = connect(
        "news.example", max_response_lines=0, max_response_octets=None
    )
    assert connection._command("XBLOCK").code == 190

    assert_limit_failure(
        connection,
        connection._read_multiline,
        limit_name="max_response_lines",
        limit=0,
    )

    assert scripted.recv_sizes == [512, 512, 3]
    assert scripted.closed is True


def test_exhausted_line_budget_overrides_remaining_octet_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized_line = b"x" * 10_000
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"101 capabilities follow\r\n",
        b"VERSION 2\r\n",
        oversized_line,
    )
    connection = connect(
        "news.example", max_response_lines=1, max_response_octets=1024
    )

    assert_limit_failure(
        connection,
        connection.capabilities,
        limit_name="max_response_lines",
        limit=1,
    )

    # Only RFC 3977 section 3.1.1's three-octet terminator can still fit.
    assert scripted.recv_sizes[-1] == 3
    assert scripted._chunks == [oversized_line[3:]]
    assert scripted.closed is True
    assert scripted.sent == b"CAPABILITIES\r\n"


@pytest.mark.parametrize(
    ("max_response_octets", "succeeds"),
    [(4, True), (3, False)],
)
def test_multiline_octet_limit_counts_dot_unstuffed_data_and_crlf(
    socket_pair: tuple[socket.socket, socket.socket],
    max_response_octets: int,
    succeeds: bool,
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"..a\r\n.\r\n",
        max_response_lines=1,
        max_response_octets=max_response_octets,
    )

    if succeeds:
        assert connection._read_multiline() == b".a\r\n"
        connection.close()
    else:
        assert_limit_failure(
            connection,
            connection._read_multiline,
            limit_name="max_response_octets",
            limit=max_response_octets,
        )


def test_multiline_limits_can_be_explicitly_disabled(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    connection = begin_multiline(
        socket_pair,
        b"one\r\ntwo\r\nthree\r\n.\r\n",
        max_response_lines=None,
        max_response_octets=None,
    )

    assert connection._read_multiline() == b"one\r\ntwo\r\nthree\r\n"
    connection.close()


@pytest.mark.parametrize("connector", [connect, connect_tls])
@pytest.mark.parametrize(
    ("limit_name", "value", "exception"),
    [
        ("max_response_lines", -1, ValueError),
        ("max_response_lines", True, TypeError),
        ("max_response_octets", -1, ValueError),
        ("max_response_octets", 1.5, TypeError),
    ],
)
def test_connectors_reject_invalid_multiline_limits_before_opening_socket(
    monkeypatch: pytest.MonkeyPatch,
    connector: Callable[..., Connection],
    limit_name: str,
    value: object,
    exception: type[BaseException],
) -> None:
    opened = False

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        nonlocal opened
        opened = True
        raise AssertionError((address, timeout))

    monkeypatch.setattr(socket, "create_connection", create_connection)

    with pytest.raises(exception, match=limit_name):
        connector("news.example", **{limit_name: value})

    assert opened is False


@pytest.mark.parametrize(
    ("method_name", "response", "command"),
    [
        (
            "capabilities",
            b"101 capabilities follow\r\nVERSION 2\r\nREADER\r\n.\r\n",
            b"CAPABILITIES\r\n",
        ),
        (
            "list_active",
            b"215 active groups follow\r\none.group 1 1 y\r\ntwo.group 1 1 y\r\n.\r\n",
            b"LIST ACTIVE\r\n",
        ),
        (
            "list_overview_format",
            b"215 overview format follows\r\nSubject:\r\nFrom:\r\n.\r\n",
            b"LIST OVERVIEW.FMT\r\n",
        ),
    ],
)
def test_materializing_session_and_list_commands_obey_line_limit(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    response: bytes,
    command: bytes,
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n" + response)
    connection = connect("news.example", max_response_lines=1, max_response_octets=1024)

    assert_limit_failure(
        connection,
        getattr(connection, method_name),
        limit_name="max_response_lines",
        limit=1,
    )
    assert_received_exact(server, command)


def test_list_active_obeys_response_octet_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = b"one.group 1 1 y\r\ntwo.group 1 1 y\r\n"
    limit = len(rows) - 1
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        b"215 active groups follow\r\n",
        rows + b".\r\n",
    )

    with connect(
        "news.example", max_response_lines=10, max_response_octets=limit
    ) as connection:
        assert_limit_failure(
            connection,
            connection.list_active,
            limit_name="max_response_octets",
            limit=limit,
        )
        assert scripted.closed is True

    assert scripted.sent == b"LIST ACTIVE\r\n"


@pytest.mark.parametrize(
    ("method_name", "keyword"), [("overview", b"OVER"), ("xover", b"XOVER")]
)
def test_overview_commands_obey_line_limit(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    keyword: bytes,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 11 example.group\r\n"
        b"224 overview follows\r\n"
        b"10\tSubject 10\tFrom\tDate\t<10@example>\t\t10\t1\r\n"
        b"11\tSubject 11\tFrom\tDate\t<11@example>\t\t10\t1\r\n"
        b".\r\n"
    )
    connection = connect("news.example", max_response_lines=1, max_response_octets=1024)
    connection.group("example.group")

    assert_limit_failure(
        connection,
        lambda: getattr(connection, method_name)((10, 11), OVERVIEW_FORMAT),
        limit_name="max_response_lines",
        limit=1,
    )
    assert connection.selected_group is None
    assert_received_exact(server, b"GROUP example.group\r\n" + keyword + b" 10-11\r\n")


@pytest.mark.parametrize(
    ("method_name", "success_code", "keyword"),
    [("hdr", 225, b"HDR"), ("xhdr", 221, b"XHDR")],
)
def test_header_commands_obey_line_limit(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    success_code: int,
    keyword: bytes,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 11 example.group\r\n"
        + f"{success_code} values follow\r\n".encode()
        + b"10 first\r\n"
        + b"11 second\r\n"
        + b".\r\n"
    )
    connection = connect("news.example", max_response_lines=1, max_response_octets=1024)
    connection.group("example.group")

    assert_limit_failure(
        connection,
        lambda: getattr(connection, method_name)("Subject", (10, 11)),
        limit_name="max_response_lines",
        limit=1,
    )
    assert connection.selected_group is None
    assert_received_exact(
        server, b"GROUP example.group\r\n" + keyword + b" Subject 10-11\r\n"
    )


@pytest.mark.parametrize(
    ("method_name", "arguments", "response", "command"),
    [
        pytest.param(
            "list_active", (), b"215 groups follow\r\nexample.group 12 10 y\r\n",
            b"LIST ACTIVE\r\n", id="active",
        ),
        pytest.param(
            "overview", ((10, 12), OVERVIEW_FORMAT),
            b"224 overview follows\r\n10\tSubject\tFrom\tDate\t<10@example>\t\t10\t1\r\n",
            b"OVER 10-12\r\n", id="overview",
        ),
        pytest.param(
            "hdr", ("Subject", (10, 12)), b"225 values follow\r\n10 first\r\n",
            b"HDR Subject 10-12\r\n", id="header",
        ),
    ],
)
@pytest.mark.parametrize("failure", ["eof", "line-limit"])
def test_fatal_drain_failure_takes_precedence_over_malformed_record(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    arguments: tuple[object, ...],
    response: bytes,
    command: bytes,
    failure: str,
) -> None:
    client, server = socket_pair
    # The first row is valid, the second is semantically malformed, and the
    # remaining framing cannot be consumed within the normal response policy.
    tail = b"unfinished" if failure == "eof" else b"extra\r\n.\r\n"
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 10 12 example.group\r\n"
        b"223 10 <10@example>\r\n"
        + response + b"invalid\r\n" + tail
    )
    server.shutdown(socket.SHUT_WR)
    with connect(
        "news.example", max_response_lines=2 if failure == "line-limit" else None
    ) as connection:
        assert connection.group("example.group")[1] is not None
        assert connection.stat(10)[1] is not None

        if failure == "line-limit":
            assert_limit_failure(
                connection,
                lambda: getattr(connection, method_name)(*arguments),
                limit_name="max_response_lines",
                limit=2,
            )
        else:
            with pytest.raises(ConnectionError, match="closed before complete response line"):
                getattr(connection, method_name)(*arguments)
            with pytest.raises(ConnectionError, match="connection is closed"):
                connection.capabilities()

        assert connection.closed is True
        assert connection.selected_group is None
        assert connection.current_article is None
        assert client.fileno() == -1

    assert_received_exact(server, b"GROUP example.group\r\nSTAT 10\r\n" + command)


def test_article_stream_uses_its_separate_caller_controlled_bounds(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 10 10 example.group\r\n"
        b"222 10 <article@example> body follows\r\n"
        b"first\r\n"
        b"second\r\n"
        b".\r\n"
    )
    connection = connect("news.example", max_response_lines=0, max_response_octets=0)
    connection.group("example.group")

    _response, _identity, content = connection.body(10, max_line_octets=6)

    assert content is not None
    assert tuple(content) == (b"first\r\n", b"second\r\n")
    assert connection.closed is False
    connection.close()
