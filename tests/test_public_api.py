import socket

import pytest

import nntp
from nntp import (
    ActiveGroup,
    ArticleContent,
    ArticleIdentity,
    Connection,
    GreetingRejected,
    GroupSelection,
    HeaderValue,
    OverviewFormat,
    OverviewRecord,
    PostError,
    ProtocolError,
    ResponseClass,
    ResponseLimitError,
    StatusResponse,
    connect,
    connect_tls,
)
from tests._socket_helpers import assert_received_exact, make_socket_pair


def test_package_root_defines_the_supported_api() -> None:
    assert nntp.__all__ == (
        "ActiveGroup",
        "ArticleContent",
        "ArticleIdentity",
        "Connection",
        "GreetingRejected",
        "GroupSelection",
        "HeaderValue",
        "OverviewFormat",
        "OverviewRecord",
        "PostError",
        "ProtocolError",
        "ResponseClass",
        "ResponseLimitError",
        "StatusResponse",
        "connect",
        "connect_tls",
    )
    assert not hasattr(nntp, "parse_status_line")
    assert not hasattr(Connection, "command")
    assert not hasattr(Connection, "read_multiline")

    # Keep every supported import exercised without prescribing constructors
    # for objects normally returned by the connection.
    assert ActiveGroup is nntp.ActiveGroup
    assert ArticleContent is nntp.ArticleContent
    assert ArticleIdentity is nntp.ArticleIdentity
    assert GreetingRejected is nntp.GreetingRejected
    assert GroupSelection is nntp.GroupSelection
    assert HeaderValue is nntp.HeaderValue
    assert OverviewFormat is nntp.OverviewFormat
    assert OverviewRecord is nntp.OverviewRecord
    assert PostError is nntp.PostError
    assert ProtocolError is nntp.ProtocolError
    assert ResponseClass is nntp.ResponseClass
    assert ResponseLimitError is nntp.ResponseLimitError
    assert issubclass(ResponseLimitError, ProtocolError)
    assert StatusResponse is nntp.StatusResponse
    assert connect is nntp.connect
    assert connect_tls is nntp.connect_tls


def test_public_reader_workflow_uses_only_package_root_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_socket, server_socket = make_socket_pair()

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("news.example", 119)
        assert timeout == 5
        return client_socket

    monkeypatch.setattr(socket, "create_connection", create_connection)
    server_socket.sendall(
        b"200 server ready\r\n"
        b"101 capabilities follow\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b"LIST ACTIVE OVERVIEW.FMT\r\n"
        b"OVER\r\n"
        b".\r\n"
        b"215 active groups follow\r\n"
        b"example.group 10 10 y\r\n"
        b".\r\n"
        b"211 1 10 10 example.group\r\n"
        b"215 overview format follows\r\n"
        b"Subject:\r\n"
        b"From:\r\n"
        b"Date:\r\n"
        b"Message-ID:\r\n"
        b"References:\r\n"
        b":bytes\r\n"
        b":lines\r\n"
        b".\r\n"
        b"224 overview follows\r\n"
        b"10\tSubject\tFrom\tDate\t<article@example>\t\t42\t1\r\n"
        b".\r\n"
        b"220 10 <article@example> article follows\r\n"
        b"Subject: Example\r\n"
        b"\r\n"
        b"body\r\n"
        b".\r\n"
        b"205 closing connection\r\n"
    )

    expected_wire = (
        b"CAPABILITIES\r\n"
        b"LIST ACTIVE\r\n"
        b"GROUP example.group\r\n"
        b"LIST OVERVIEW.FMT\r\n"
        b"OVER 10\r\n"
        b"ARTICLE 10\r\n"
        b"QUIT\r\n"
    )

    try:
        with connect("news.example", timeout=5) as connection:
            assert connection.closed is False
            assert connection.greeting == StatusResponse(200, b"server ready")
            assert connection.greeting_allows_posting

            response, capabilities = connection.capabilities()
            assert response.code == 101
            assert capabilities["LIST"] == ("ACTIVE", "OVERVIEW.FMT")

            response, groups = connection.list_active()
            assert response.code == 215
            assert groups == (ActiveGroup("example.group", 10, 10, "y"),)

            response, selection = connection.group(groups[0].name)
            assert response.code == 211
            assert selection == GroupSelection("example.group", 1, 10, 10)

            response, overview_format = connection.list_overview_format()
            assert response.code == 215
            assert overview_format is not None
            assert overview_format.fields[0] == "Subject:"

            response, records = connection.overview(10, overview_format)
            assert response.code == 224
            assert records[0].subject == b"Subject"

            response, identity, content = connection.article(10)
            assert response.code == 220
            assert identity == ArticleIdentity(10, "<article@example>")
            assert content is not None
            with content:
                assert b"".join(content) == b"Subject: Example\r\n\r\nbody\r\n"

            with pytest.raises(AttributeError):
                connection.selected_group = None
            with pytest.raises(AttributeError):
                connection.closed = False

            response = connection.quit()
            assert response.code == 205
            assert connection.closed is True

        assert connection.closed is True
        assert client_socket.fileno() == -1
        assert_received_exact(server_socket, expected_wire)
    finally:
        client_socket.close()
        server_socket.close()
