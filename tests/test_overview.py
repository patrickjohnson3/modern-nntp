import gc
import socket
import weakref

import pytest

import nntp._connection as connection_module
from nntp import OverviewFormat, OverviewRecord, ProtocolError, StatusResponse, connect
from tests._socket_helpers import assert_received_exact, use_scripted_socket

OVERVIEW_FIELDS = (
    "Subject:",
    "From:",
    "Date:",
    "Message-ID:",
    "References:",
    ":bytes",
    ":lines",
)
OVERVIEW_FORMAT = OverviewFormat(OVERVIEW_FIELDS)


def test_overview_descriptor_preparation_failure_precedes_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Descriptor(str):
        def lower(self) -> str:
            raise RuntimeError("synthetic descriptor preparation failure")

    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n",
        b"211 1 10 10 example.group\r\n",
        b"223 10 <article@example>\r\n",
    )
    with connect("news.example") as connection:
        connection.group("example.group")
        overview_format = OverviewFormat(OVERVIEW_FIELDS + (Descriptor("Xref:full"),))
        with pytest.raises(RuntimeError, match="synthetic descriptor preparation failure"):
            connection.overview(10, overview_format)
        assert not connection.closed
        assert connection.stat(10)[0].code == 223
    assert scripted.sent == b"GROUP example.group\r\nSTAT 10\r\n"


def encode_overview_format(fields: tuple[str, ...]) -> bytes:
    return b"\r\n".join(field.encode("ascii") for field in fields) + b"\r\n"


OVERVIEW_FORMAT_BODY = encode_overview_format(OVERVIEW_FIELDS)


def test_list_overview_format_discovers_required_and_additional_fields(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    fields = OVERVIEW_FIELDS + ("Xref:full", ":x-score")
    server.sendall(
        b"200 server ready\r\n"
        b"215 Overview format follows\r\n"
        + encode_overview_format(fields)
        + b".\r\n"
    )
    connection = connect("news.example")

    response, overview_format = connection.list_overview_format()

    assert response == StatusResponse(215, b"Overview format follows")
    assert overview_format == OverviewFormat(fields)
    connection.close()
    assert_received_exact(server, b"LIST OVERVIEW.FMT\r\n")


def test_list_overview_format_accepts_case_and_legacy_metadata_names(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    fields = (
        "subject:",
        "FROM:",
        "Date:",
        "message-id:",
        "References:",
        "Bytes:",
        "Lines:",
        "Xref:FULL",
    )
    server.sendall(
        b"200 server ready\r\n215 format follows\r\n"
        + encode_overview_format(fields)
        + b".\r\n"
    )
    connection = connect("news.example")

    _response, overview_format = connection.list_overview_format()

    assert overview_format == OverviewFormat(fields)
    connection.close()


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"Subject:\r\nFrom:\r\n", "missing mandatory fields"),
        (
            (
                b"From:\r\nSubject:\r\nDate:\r\nMessage-ID:\r\n"
                b"References:\r\n:bytes\r\n:lines\r\n"
            ),
            "invalid mandatory headers",
        ),
        (
            (
                b"Subject:\r\nFrom:\r\nDate:\r\nMessage-ID:\r\n"
                b"References:\r\n:bytes\r\nLines:\r\n"
            ),
            "invalid mandatory metadata",
        ),
        (
            OVERVIEW_FORMAT_BODY + b"Xref:unknown\r\n",
            "invalid additional field",
        ),
        (
            OVERVIEW_FORMAT_BODY + b":bad:name\r\n",
            "invalid additional field",
        ),
        (
            OVERVIEW_FORMAT_BODY + b"Xref:full\r\nxref:FULL\r\n",
            "duplicate field",
        ),
        (
            OVERVIEW_FORMAT_BODY + b"Xref:\r\nxref:FULL\r\n",
            "duplicate field",
        ),
        (
            OVERVIEW_FORMAT_BODY + b"Subject:full\r\n",
            "duplicate field",
        ),
    ],
)
def test_list_overview_format_rejects_malformed_format_after_consuming_body(
    socket_pair: tuple[socket.socket, socket.socket], body: bytes, message: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 format follows\r\n"
        + body
        + b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.list_overview_format()

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"LIST OVERVIEW.FMT\r\nDATE\r\n")


@pytest.mark.parametrize("status", [403, 503])
def test_list_overview_format_returns_rejection_without_reading_a_body(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        + f"{status} overview database unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response, overview_format = connection.list_overview_format()

    assert response == StatusResponse(status, b"overview database unavailable")
    assert overview_format is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"LIST OVERVIEW.FMT\r\nDATE\r\n")


def test_list_overview_format_is_discovered_afresh_on_each_call(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 first format\r\n"
        + OVERVIEW_FORMAT_BODY
        + b".\r\n"
        b"215 changed format\r\n"
        + OVERVIEW_FORMAT_BODY
        + b"Xref:full\r\n.\r\n"
    )
    connection = connect("news.example")

    _first_response, first = connection.list_overview_format()
    _second_response, second = connection.list_overview_format()

    assert first == OVERVIEW_FORMAT
    assert second == OverviewFormat(OVERVIEW_FIELDS + ("Xref:full",))
    connection.close()
    assert_received_exact(server, b"LIST OVERVIEW.FMT\r\nLIST OVERVIEW.FMT\r\n")


def test_overview_discovers_format_then_parses_multiple_range_records(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    fields = OVERVIEW_FIELDS + ("Xref:full", ":x-score")
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 12 example.group\r\n"
        b"215 format follows\r\n"
        + encode_overview_format(fields)
        + b".\r\n"
        b"224 overview follows\r\n"
        b"10\tFirst subject\tAlice <alice@example>\t1 Jan 2026 00:00:00 +0000\t"
        b"<first@example>\t\t123\t4\tXref: news.example example.group:10\t"
        b":x-score 9\r\n"
        b"12\tRe: First subject\tBob <bob@example>\t2 Jan 2026 00:00:00 +0000\t"
        b"<second@example>\t<first@example>\t456\t8\t"
        b"Xref: news.example example.group:12\t:x-score 7\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _format_response, overview_format = connection.list_overview_format()
    assert overview_format is not None

    response, records = connection.overview((10, 12), overview_format)

    assert response == StatusResponse(224, b"overview follows")
    assert records == (
        OverviewRecord(
            article_number=10,
            subject=b"First subject",
            from_=b"Alice <alice@example>",
            date=b"1 Jan 2026 00:00:00 +0000",
            message_id=b"<first@example>",
            references=b"",
            byte_count=123,
            line_count=4,
            additional=(
                ("Xref:full", b"Xref: news.example example.group:10"),
                (":x-score", b":x-score 9"),
            ),
        ),
        OverviewRecord(
            article_number=12,
            subject=b"Re: First subject",
            from_=b"Bob <bob@example>",
            date=b"2 Jan 2026 00:00:00 +0000",
            message_id=b"<second@example>",
            references=b"<first@example>",
            byte_count=456,
            line_count=8,
            additional=(
                ("Xref:full", b"Xref: news.example example.group:12"),
                (":x-score", b":x-score 7"),
            ),
        ),
    )
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\nLIST OVERVIEW.FMT\r\nOVER 10-12\r\n",
    )


def test_overview_parses_records_before_receiving_complete_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = b"10\tFirst\tFrom\tDate\t<10@example>\t\t10\t1"
    second = b"11\tSecond\tFrom\tDate\t<11@example>\t\t20\t2"
    remaining = second + b"\r\n.\r\n205 closing\r\n"
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 ready\r\n211 2 10 11 example.group\r\n224 overview follows\r\n"
        + first + b"\r\n",
        remaining,
    )
    parse_record = connection_module._parse_overview_record
    parsed_lines: list[bytes] = []

    def observe_parse(line: bytes, *args, **kwargs) -> OverviewRecord:
        if not parsed_lines:
            assert scripted._chunks == [remaining]
        parsed_lines.append(line)
        return parse_record(line, *args, **kwargs)

    monkeypatch.setattr(connection_module, "_parse_overview_record", observe_parse)
    with connect("news.example") as connection:
        connection.group("example.group")
        response, records = connection.overview((10, 11), OVERVIEW_FORMAT)

        assert response == StatusResponse(224, b"overview follows")
        assert records == (
            OverviewRecord(10, b"First", b"From", b"Date", b"<10@example>", b"", 10, 1, ()),
            OverviewRecord(11, b"Second", b"From", b"Date", b"<11@example>", b"", 20, 2, ()),
        )
        assert parsed_lines == [first, second]
        assert connection.quit().code == 205
    assert scripted.sent == b"GROUP example.group\r\nOVER 10-11\r\nQUIT\r\n"


def test_overview_sends_single_article_number(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"224 overview follows\r\n"
        b"42\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, records = connection.overview(42, OVERVIEW_FORMAT)

    assert records[0].article_number == 42
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nOVER 42\r\n")


def test_overview_accepts_caller_created_legacy_format(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    overview_format = OverviewFormat(
        (
            "subject:",
            "FROM:",
            "Date:",
            "message-id:",
            "References:",
            "Bytes:",
            "Lines:",
            "Xref:full",
        )
    )
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"224 overview follows\r\n"
        b"42\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\t"
        b"Xref: news.example example.group:42\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, records = connection.overview(42, overview_format)

    assert records[0].additional == (
        ("Xref:full", b"Xref: news.example example.group:42"),
    )
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nOVER 42\r\n")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (OVERVIEW_FIELDS[:-1], "missing mandatory fields"),
        (
            (OVERVIEW_FIELDS[1], OVERVIEW_FIELDS[0], *OVERVIEW_FIELDS[2:]),
            "invalid mandatory headers",
        ),
        (
            OVERVIEW_FIELDS[:5] + (":bytes", "Lines:"),
            "invalid mandatory metadata",
        ),
        (OVERVIEW_FIELDS + ("Xref:",), "invalid additional field"),
        (OVERVIEW_FIELDS + (":bad:name",), "invalid additional field"),
        (OVERVIEW_FIELDS + ("Xr\xe9f:full",), "must be ASCII"),
        (
            OVERVIEW_FIELDS + ("Xref:full", "xref:FULL"),
            "duplicate field",
        ),
        (OVERVIEW_FIELDS + ("Subject:full",), "duplicate field"),
    ],
)
def test_overview_rejects_invalid_caller_format_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
    fields: tuple[str, ...],
    message: str,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"223 1 <id@example>\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(1)
    selected_group = connection.selected_group
    current_article = connection.current_article

    with pytest.raises(ValueError, match=message):
        connection.overview(1, OverviewFormat(fields))

    assert connection.selected_group == selected_group
    assert connection.current_article == current_article
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nSTAT 1\r\nDATE\r\n")


def test_overview_rejects_non_string_format_field_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    overview_format = OverviewFormat(
        OVERVIEW_FIELDS + (b"Xref:full",)  # type: ignore[operator]
    )

    with pytest.raises(ValueError, match="tuple of strings"):
        connection.overview(1, overview_format)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nDATE\r\n")


@pytest.mark.parametrize("method_name", ["overview", "xover"])
def test_overview_sends_open_ended_range(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"224 overview follows\r\n"
        b"42\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, records = getattr(connection, method_name)((42, None), OVERVIEW_FORMAT)

    assert records[0].article_number == 42
    connection.close()
    keyword = b"OVER" if method_name == "overview" else b"XOVER"
    assert_received_exact(server, b"GROUP example.group\r\n" + keyword + b" 42-\r\n")


def test_overview_omits_absent_additional_fields(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    overview_format = OverviewFormat(
        OVERVIEW_FIELDS + ("Xref:full", ":x-score")
    )
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\t\t\t\t\t\t0\t0\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, records = connection.overview(1, overview_format)

    assert records == (
        OverviewRecord(
            article_number=1,
            subject=b"",
            from_=b"",
            date=b"",
            message_id=b"",
            references=b"",
            byte_count=0,
            line_count=0,
            additional=(),
        ),
    )
    connection.close()


@pytest.mark.parametrize("method_name", ["overview", "xover"])
@pytest.mark.parametrize("advertised", [(), ("XREF:FULL", ":X-SCORE")])
def test_overview_identifies_optional_fields_by_name(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    advertised: tuple[str, ...],
) -> None:
    # RFC 3977 sections 8.2/8.3 allow fields omitted from LIST OVERVIEW.FMT
    # before and after advertised fields; nonempty optional values name themselves.
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"215 format follows\r\n"
        + encode_overview_format(OVERVIEW_FIELDS + advertised)
        + b".\r\n224 overview follows\r\n"
        b"1\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\t"
        b"X-New: legacy-\xff\t\t:x-before 8\t"
        b"xref: news.example example.group:1\t:x-score 9\t"
        b"X-After: \t:x-empty \t\t\r\n.\r\n205 closing\r\n",
    )
    connection = connect("news.example")
    connection.group("example.group")
    selected_group = connection.selected_group
    _, overview_format = connection.list_overview_format()
    assert overview_format is not None

    response, records = getattr(connection, method_name)(1, overview_format)

    assert response == StatusResponse(224, b"overview follows")
    assert records == (
        OverviewRecord(
            article_number=1,
            subject=b"Subject",
            from_=b"From",
            date=b"Date",
            message_id=b"<id@example>",
            references=b"",
            byte_count=10,
            line_count=1,
            additional=(
                ("X-New:full", b"X-New: legacy-\xff"),
                (":x-before", b":x-before 8"),
                (
                    advertised[0] if advertised else "xref:full",
                    b"xref: news.example example.group:1",
                ),
                (advertised[1] if advertised else ":x-score", b":x-score 9"),
                ("X-After:full", b"X-After: "),
                (":x-empty", b":x-empty "),
            ),
        ),
    )
    assert connection.selected_group == selected_group
    assert connection.closed is False
    assert scripted.sent == (
        b"GROUP example.group\r\nLIST OVERVIEW.FMT\r\n"
        + (b"OVER" if method_name == "overview" else b"XOVER") + b" 1\r\n"
    )
    assert connection.quit().code == 205


@pytest.mark.parametrize("method_name", ["overview", "xover"])
def test_overview_does_not_expand_missing_fields_across_records(
    monkeypatch: pytest.MonkeyPatch, method_name: str,
) -> None:
    fields = OVERVIEW_FIELDS + tuple(f"X-Field-{i}:full" for i in range(1000))
    rows = b"".join(
        f"{i}\tS\tF\tD\t<id@example>\t\t1\t1\r\n".encode()
        for i in range(1, 101)
    )
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n211 100 1 100 example.group\r\n"
        b"215 format follows\r\n"
        + encode_overview_format(fields)
        + b".\r\n224 overview follows\r\n" + rows
        + b".\r\n205 closing\r\n",
    )
    connection = connect("news.example")
    connection.group("example.group")
    _, overview_format = connection.list_overview_format()
    assert overview_format is not None

    response, records = getattr(connection, method_name)((1, 100), overview_format)

    assert response.code == 224
    assert [record.article_number for record in records] == list(range(1, 101))
    assert all(record.additional == () for record in records)
    assert connection.closed is False
    assert connection.quit().code == 205
    assert scripted.closed is True


@pytest.mark.parametrize(
    ("method_name", "command"),
    [("overview", b"OVER 1-3\r\n"), ("xover", b"XOVER 1-3\r\n")],
)
def test_overview_accepts_empty_mandatory_metadata_without_conflating_zero(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    command: bytes,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 1 3 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\tSubject\tFrom\tDate\t<one@example>\t\t\t\r\n"
        b"2\tSubject\tFrom\tDate\t<two@example>\t\t123\t\r\n"
        b"3\tSubject\tFrom\tDate\t<three@example>\t\t\t0\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    method = getattr(connection, method_name)
    _response, records = method((1, 3), OVERVIEW_FORMAT)

    assert [(record.byte_count, record.line_count) for record in records] == [
        (None, None),
        (123, None),
        (None, 0),
    ]
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\n" + command)


def test_overview_preserves_legacy_encoded_and_legal_control_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    subject = b"legacy-\xff-\x7f-\x01"
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\t"
        + subject
        + b"\tFrom\tDate\t<id@example>\t\t10\t1\r\n.\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    _response, records = connection.overview(1, OVERVIEW_FORMAT)

    assert records[0].subject == subject
    with pytest.raises(UnicodeDecodeError):
        records[0].subject.decode("utf-8")
    connection.close()


@pytest.mark.parametrize(
    "target",
    [0, 2_147_483_648, True, "1", (1,), (1, 2, 3), (1, "2"), (-1, None)],
)
def test_overview_rejects_invalid_target_before_writing(
    socket_pair: tuple[socket.socket, socket.socket], target: object
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises((TypeError, ValueError), match="article|target|range"):
        connection.overview(target, OVERVIEW_FORMAT)  # type: ignore[arg-type]

    assert connection._command("DATE").code == 111
    assert connection.selected_group is not None
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nDATE\r\n")


def test_overview_requires_a_selected_group_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="no newsgroup is selected"):
        connection.overview(1, OVERVIEW_FORMAT)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (
            b"1\tSubject\tFrom\tDate\t<id@example>\tReferences\t10",
            "missing mandatory fields",
        ),
        (
            b"not-a-number\tSubject\tFrom\tDate\t<id@example>\t\t10\t1",
            "article number has invalid syntax",
        ),
        (
            b"2147483648\tSubject\tFrom\tDate\t<id@example>\t\t10\t1",
            "article number is out of range",
        ),
        (
            b"1\tSubject\tFrom\tDate\t<id@example>\t\tten\t1",
            ":bytes value is not a decimal integer",
        ),
        (
            b"1\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\textra",
            "invalid additional field value",
        ),
    ],
)
def test_overview_rejects_malformed_record_after_consuming_block(
    socket_pair: tuple[socket.socket, socket.socket], record: bytes, message: str
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        + record
        + b"\r\n.\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match=message):
        connection.overview(1, OVERVIEW_FORMAT)

    assert connection._command("DATE").code == 111
    assert connection.selected_group is not None
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nOVER 1\r\nDATE\r\n")


def test_overview_error_does_not_keep_discarded_records_alive(
    socket_pair: tuple[socket.socket, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    records: list[weakref.ReferenceType[OverviewRecord]] = []

    class TrackedRecord(OverviewRecord):
        def __init__(self, **fields) -> None:
            super().__init__(**fields)
            records.append(weakref.ref(self))

    # Observe record lifetimes while exercising the real parser and framing.
    monkeypatch.setattr(connection_module, "OverviewRecord", TrackedRecord)
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 4 1 4 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\tSubject\tFrom\tDate\t<one@example>\t\t10\t1\r\n"
        b"2\tSubject\tFrom\tDate\t<two@example>\t\t10\t1\r\n"
        b"3\tincomplete\r\n"
        b"4\tSubject\tFrom\tDate\t<four@example>\t\t10\t1\r\n"
        b".\r\n"
        b"205 closing connection\r\n"
    )
    with connect("news.example") as connection:
        connection.group("example.group")

        with pytest.raises(ProtocolError, match="missing mandatory fields") as caught:
            connection.overview((1, 4), OVERVIEW_FORMAT)

        gc.collect()
        assert len(records) == 2
        assert all(record() is None for record in records)
        assert caught.value.__traceback__ is not None
        assert connection.selected_group is not None
        assert not connection.closed
        assert connection.quit().code == 205

    assert client.fileno() == -1
    assert_received_exact(server, b"GROUP example.group\r\nOVER 1-4\r\nQUIT\r\n")


@pytest.mark.parametrize("method_name", ["overview", "xover"])
@pytest.mark.parametrize(
    "value",
    [
        b"Xref:value", b"Xref:", b"Bad:Name: value", b"X-\xff: value",
        b":x-score", b":bad:name value", b": value", b"missing-name",
    ],
)
def test_overview_rejects_malformed_additional_value(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    value: bytes,
) -> None:
    client, server = socket_pair
    overview_format = OverviewFormat(OVERVIEW_FIELDS + ("Xref:full",))
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\t"
        + value + b"\r\n.\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="invalid additional field value"):
        getattr(connection, method_name)(1, overview_format)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize("method_name", ["overview", "xover"])
@pytest.mark.parametrize(
    ("target", "argument", "records", "message"),
    [
        (
            (10, 12),
            b"10-12",
            b"13\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n",
            "outside the request",
        ),
        (
            (10, 12),
            b"10-12",
            b"9\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n",
            "outside the request",
        ),
        (
            (10, None),
            b"10-",
            b"9\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n",
            "outside the request",
        ),
        (
            (12, 10),
            b"12-10",
            b"10\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n",
            "outside the request",
        ),
        (
            (10, 12),
            b"10-12",
            (
                b"11\tSubject\tFrom\tDate\t<a@example>\t\t10\t1\r\n"
                b"10\tSubject\tFrom\tDate\t<b@example>\t\t10\t1\r\n"
            ),
            "not in increasing article order",
        ),
    ],
)
def test_overview_rejects_records_inconsistent_with_requested_range(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    target: tuple[int, int | None],
    argument: bytes,
    records: bytes,
    message: str,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 12 example.group\r\n"
        b"223 10 <id@example>\r\n"
        b"224 overview follows\r\n"
        + records
        + b".\r\n"
        b"223 10 <id@example>\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    selection = connection.selected_group
    current = connection.current_article

    with pytest.raises(ProtocolError, match=message):
        getattr(connection, method_name)(target, OVERVIEW_FORMAT)

    assert connection.selected_group == selection
    assert connection.current_article == current
    assert connection.closed is False
    response, identity = connection.stat()
    assert response.code == 223
    assert identity == current
    connection.close()
    keyword = b"OVER" if method_name == "overview" else b"XOVER"
    assert_received_exact(
        server,
        b"GROUP example.group\r\nSTAT 10\r\n"
        + keyword + b" " + argument + b"\r\nSTAT\r\n",
    )


@pytest.mark.parametrize("status", [423, 503])
def test_overview_returns_failure_without_invalidating_connection(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        + f"{status} overview unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    selected = connection.selected_group

    response, records = connection.overview((99, 100), OVERVIEW_FORMAT)

    assert response == StatusResponse(status, b"overview unavailable")
    assert records == ()
    assert connection.selected_group == selected
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nOVER 99-100\r\nDATE\r\n")


def test_overview_rejects_empty_success_block_without_losing_framing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="contains no records"):
        connection.overview((99, 100), OVERVIEW_FORMAT)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_overview_412_clears_stale_group_but_keeps_connection_usable(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"412 no newsgroup selected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, records = connection.overview(1, OVERVIEW_FORMAT)

    assert response == StatusResponse(412, b"no newsgroup selected")
    assert records == ()
    assert connection.selected_group is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_overview_multiline_framing_failure_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.overview(1, OVERVIEW_FORMAT)

    assert client.fileno() == -1
    assert connection.selected_group is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.overview(1, OVERVIEW_FORMAT)
    assert_received_exact(server, b"GROUP example.group\r\nOVER 1\r\n")


def test_xover_compatibility_reuses_overview_result_model_without_fallback(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"224 legacy overview follows\r\n"
        b"42\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, records = connection.xover(42, OVERVIEW_FORMAT)

    assert response == StatusResponse(224, b"legacy overview follows")
    assert records == (
        OverviewRecord(
            article_number=42,
            subject=b"Subject",
            from_=b"From",
            date=b"Date",
            message_id=b"<id@example>",
            references=b"",
            byte_count=10,
            line_count=1,
            additional=(),
        ),
    )
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nXOVER 42\r\n")


def test_xover_reads_legacy_value_only_headers_at_advertised_positions(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    # RFC 2980 sections 2.1.7 and 2.8 define value-only columns by position.
    _client, server = socket_pair
    fields = OVERVIEW_FIELDS[:5] + (
        "Bytes:", "Lines:", "Reply-To:", "X-Note:", "Xref:FULL"
    )
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 42 43 example.group\r\n"
        b"215 format follows\r\n"
        + encode_overview_format(fields)
        + b".\r\n"
        b"224 overview follows\r\n"
        b"42\tSubject\tFrom\tDate\t<first@example>\t\t10\t1\treply@example\t\t"
        b"Xref: news.example example.group:42\r\n"
        b"43\tSubject\tFrom\tDate\t<second@example>\t\t11\t2\t\t"
        b"X-Looks-Like-A-Header: value\tXref: news.example example.group:43\r\n"
        b".\r\n"
    )
    with connect("news.example") as connection:
        connection.group("example.group")
        format_response, overview_format = connection.list_overview_format()
        assert format_response == StatusResponse(215, b"format follows")
        assert overview_format == OverviewFormat(fields)
        response, records = connection.xover((42, 43), overview_format)

    assert response == StatusResponse(224, b"overview follows")
    assert [record.article_number for record in records] == [42, 43]
    assert [record.additional for record in records] == [
        (
            ("Reply-To:", b"reply@example"),
            ("Xref:FULL", b"Xref: news.example example.group:42"),
        ),
        (
            ("X-Note:", b"X-Looks-Like-A-Header: value"),
            ("Xref:FULL", b"Xref: news.example example.group:43"),
        ),
    ]
    assert_received_exact(
        server, b"GROUP example.group\r\nLIST OVERVIEW.FMT\r\nXOVER 42-43\r\n"
    )


@pytest.mark.parametrize("status", [420, 500, 501, 502])
def test_xover_rejection_preserves_details_state_and_connection(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"223 42 <id@example>\r\n"
        + f"{status} XOVER unavailable with details\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(42)
    selection = connection.selected_group
    current = connection.current_article

    response, records = connection.xover((42, 43), OVERVIEW_FORMAT)

    assert response == StatusResponse(status, b"XOVER unavailable with details")
    assert records == ()
    assert connection.selected_group == selection
    assert connection.current_article == current
    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()


def test_xover_412_clears_stale_selection_but_keeps_connection_usable(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"412 no group selected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, records = connection.xover(42, OVERVIEW_FORMAT)

    assert response == StatusResponse(412, b"no group selected")
    assert records == ()
    assert connection.selected_group is None
    assert connection.current_article is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


def test_xover_malformed_record_drains_block_before_reporting_error(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"224 legacy overview follows\r\n"
        b"42\tincomplete\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="missing mandatory fields"):
        connection.xover(42, OVERVIEW_FORMAT)

    assert connection._command("DATE").code == 111
    assert connection.selected_group is not None
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nXOVER 42\r\nDATE\r\n")


def test_xover_rejects_unexpected_nonfailure_status_and_closes(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"225 unexpected header response\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="unexpected XOVER response status 225"):
        connection.xover(42, OVERVIEW_FORMAT)

    assert connection.closed is True
    assert connection.selected_group is None
    assert client.fileno() == -1


def test_xover_premature_eof_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"224 legacy overview follows\r\n"
        b"42\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n"
    )
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.xover(42, OVERVIEW_FORMAT)

    assert connection.closed is True
    assert connection.selected_group is None
    assert client.fileno() == -1


def test_overview_rejection_does_not_silently_send_xover_fallback(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 42 42 example.group\r\n"
        b"500 OVER unsupported\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    response, records = connection.overview(42, OVERVIEW_FORMAT)

    assert response == StatusResponse(500, b"OVER unsupported")
    assert records == ()
    assert connection._command("DATE").code == 111
    assert connection.closed is False
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP example.group\r\nOVER 42\r\nDATE\r\n")
