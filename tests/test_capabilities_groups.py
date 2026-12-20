import socket

import pytest

import nntp._connection as connection_module
from nntp import ActiveGroup, GroupSelection, ProtocolError, StatusResponse, connect
from tests._socket_helpers import assert_received_exact, use_scripted_socket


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
        "VERSION": ("2",),
        "READER": (),
        "POST": (),
    }
    connection.close()
    assert_received_exact(server, b"CAPABILITIES\r\n")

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

    assert capabilities["VERSION"] == ("2", "3")
    assert capabilities["LIST"] == ("ACTIVE", "NEWSGROUPS")
    assert capabilities["IMPLEMENTATION"] == (implementation.decode(),)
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
        "VERSION": ("2",),
        "READER": (),
        "LIST": ("active", "NeWsGrOuPs"),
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

    assert capabilities == {"VERSION": ("2",), "READER": ()}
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

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"CAPABILITIES\r\nDATE\r\n")


@pytest.mark.parametrize(
    ("malformed_line", "message"),
    [
        (b"BAD_LABEL argument", "label has invalid syntax"),
        (b"XY argument", "label has invalid syntax"),
        (b"READER ", "trailing whitespace"),
        (b"XUTF8 \xff", "argument has invalid syntax"),
        (b"XEMPTY\t", "trailing whitespace"),
        (b"LIST ACTIVE\vNEWSGROUPS", "argument has invalid syntax"),
        (b"LIST ACTIVE\fNEWSGROUPS", "argument has invalid syntax"),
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

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"CAPABILITIES\r\nDATE\r\n")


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

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize("status", [403, 503])
def test_capabilities_returns_rejection_without_reading_multiline_body(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        + f"{status} capability lookup unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response, capabilities = connection.capabilities()

    assert response == StatusResponse(status, b"capability lookup unavailable")
    assert capabilities == {}
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"CAPABILITIES\r\nDATE\r\n")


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
    assert_received_exact(server, b"CAPABILITIES\r\n")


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

    assert "READER" in first
    assert "STARTTLS" not in first
    assert "STARTTLS" in second
    assert "READER" not in second
    connection.close()
    assert_received_exact(server, b"CAPABILITIES\r\nCAPABILITIES\r\n")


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
        ActiveGroup("comp.lang.python", 123, 100, "y"),
        ActiveGroup("example.moderated", 9, 10, "m"),
    )
    connection.close()
    assert_received_exact(server, b"LIST ACTIVE\r\n")


def test_list_active_parses_lines_before_receiving_complete_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"first.group 2 1 y\r\n",
        b"second.group 4 3 n\r\n.\r\n",
    )
    parse_active_group = connection_module._parse_active_group
    parsed_lines: list[bytes] = []

    def observe_parse(line: bytes) -> ActiveGroup:
        if not parsed_lines:
            assert len(scripted.recv_sizes) == 1
        parsed_lines.append(line)
        return parse_active_group(line)

    monkeypatch.setattr(connection_module, "_parse_active_group", observe_parse)
    connection = connect("news.example")

    _response, groups = connection.list_active()

    assert parsed_lines == [b"first.group 2 1 y", b"second.group 4 3 n"]
    assert groups == (
        ActiveGroup("first.group", 2, 1, "y"),
        ActiveGroup("second.group", 4, 3, "n"),
    )
    assert scripted.sent == b"LIST ACTIVE\r\n"
    connection.close()


def test_list_active_parses_large_list_in_server_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group_count = 40_000
    body = b"".join(
        f"example.group.{number:05d} {number} {number} y\r\n".encode("ascii")
        for number in range(1, group_count + 1)
    )
    use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n215 list of newsgroups follows\r\n" + body + b".\r\n",
    )
    connection = connect("news.example")

    response, groups = connection.list_active()

    assert response.code == 215
    assert isinstance(groups, tuple)
    assert len(groups) == group_count
    assert groups[0] == ActiveGroup("example.group.00001", 1, 1, "y")
    assert groups[19_999] == ActiveGroup("example.group.20000", 20_000, 20_000, "y")
    assert groups[-1] == ActiveGroup("example.group.40000", 40_000, 40_000, "y")
    connection.close()


def test_list_active_decodes_one_utf8_group_name(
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

    assert groups == (ActiveGroup(group_name.decode(), 42, 1, "n"),)
    assert isinstance(groups[0].name, str)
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

    assert groups == (ActiveGroup("example.group", 1, 1, status.decode()),)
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
        ActiveGroup("zero.group", 0, 0, "y"),
        ActiveGroup("maximum.group", 9_999_999_999_999_999, 1, "n"),
        ActiveGroup("empty.group", 7, 8, "m"),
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

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"LIST ACTIVE\r\nDATE\r\n")


def test_list_active_drains_remainder_after_late_semantic_error(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"215 list of newsgroups follows\r\n"
        b"first.group 2 1 y\r\n"
        b"second.group 4 3 n\r\n"
        b"malformed.group not-a-number 5 y\r\n"
        b"remaining.group 6 6 m\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="article number has invalid syntax"):
        connection.list_active()

    assert connection.closed is False
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"LIST ACTIVE\r\nDATE\r\n")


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
        (b"example.group 1\v1 y", "four fields"),
        (b"example.group 1\f1 y", "four fields"),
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


@pytest.mark.parametrize("status", [403, 503])
def test_list_active_returns_rejection_without_reading_body_or_closing(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        + f"{status} active list unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response, groups = connection.list_active()

    assert response == StatusResponse(status, b"active list unavailable")
    assert groups == ()
    assert connection.closed is False
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"LIST ACTIVE\r\nDATE\r\n")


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

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.list_active()
    assert_received_exact(server, b"LIST ACTIVE\r\n")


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
        name="misc.test",
        estimated_count=123,
        low=234,
        high=567,
    )
    assert response == StatusResponse(
        211, b"123 234 567 misc.test group selected"
    )
    assert selection == expected
    assert connection.selected_group == expected
    connection.close()
    assert_received_exact(server, b"GROUP misc.test\r\n")


def test_group_decodes_server_returned_canonical_name(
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

    assert selection == GroupSelection(canonical.decode(), 10, 1, 10)
    assert selection.name != requested
    assert isinstance(selection.name, str)
    connection.close()
    assert_received_exact(server, b"GROUP " + requested.encode() + b"\r\n")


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

    assert selection == GroupSelection("empty.group", estimated_count, low, high)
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
    assert_received_exact(server, b"GROUP misc.test\r\n")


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
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"GROUP existing.group\r\nDATE\r\n")


@pytest.mark.parametrize("status", [411, 503])
def test_group_rejection_preserves_response_connection_and_prior_selection(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 existing.group\r\n"
        + f"{status} requested.group is unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    _response, existing = connection.group("existing.group")

    response, selection = connection.group("requested.group")

    assert response == StatusResponse(status, b"requested.group is unavailable")
    assert selection is None
    assert connection.selected_group == existing
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(
        server,
        b"GROUP existing.group\r\nGROUP requested.group\r\nDATE\r\n",
    )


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
    assert_received_exact(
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
    assert_received_exact(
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


def test_capabilities_preserves_overview_advertisements_for_feature_checks(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"101 Capability list follows\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b"LIST ACTIVE OVERVIEW.FMT\r\n"
        b"OVER MSGID\r\n"
        b".\r\n"
    )
    connection = connect("news.example")

    _response, capabilities = connection.capabilities()

    assert capabilities["OVER"] == ("MSGID",)
    assert "OVERVIEW.FMT" in capabilities["LIST"]
    connection.close()
