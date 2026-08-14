import socket

import pytest

import nntp._connection as connection_module
from nntp import ProtocolError, StatusResponse, connect
from tests._socket_helpers import assert_received


def test_post_sends_exact_command_and_framed_article_bytes(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"340 send article\r\n"
        b"240 article received\r\n"
    )
    article = (
        b"Subject: synthetic post\r\n"
        b"Newsgroups: example.test\r\n"
        b"\r\n"
        b"first line\r\n"
        b"\r\n"
        b".\r\n"
        b".one leading period\r\n"
        b"..two leading periods\r\n"
        b"non-ASCII: \xff\r\n"
    )
    connection = connect("news.example")

    initial, final = connection.post(article)

    assert initial == StatusResponse(340, b"send article")
    assert final == StatusResponse(240, b"article received")
    assert_received(
        server,
        b"POST\r\n"
        b"Subject: synthetic post\r\n"
        b"Newsgroups: example.test\r\n"
        b"\r\n"
        b"first line\r\n"
        b"\r\n"
        b"..\r\n"
        b"..one leading period\r\n"
        b"...two leading periods\r\n"
        b"non-ASCII: \xff\r\n"
        b".\r\n",
    )
    assert all(value is not article for value in vars(connection).values())
    connection.close()


def test_post_accepts_empty_body_and_sends_exact_terminator(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n340 continue\r\n240 accepted\r\n")
    connection = connect("news.example")

    initial, final = connection.post(b"Subject: empty body\r\n\r\n")

    assert initial.code == 340
    assert final is not None
    assert final.code == 240
    assert_received(server, b"POST\r\nSubject: empty body\r\n\r\n.\r\n")
    connection.close()


def test_post_initial_rejection_sends_no_article_and_preserves_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"201 server ready, no posting\r\n"
        b"440 posting not permitted\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    initial, final = connection.post(b"Subject: not sent\r\n\r\nbody\r\n")

    assert initial == StatusResponse(440, b"posting not permitted")
    assert final is None
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"POST\r\nDATE\r\n")
    connection.close()


def test_post_final_rejection_preserves_connection_and_selection_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"223 7 <article.7@example> article exists\r\n"
        b"340 send article\r\n"
        b"441 posting failed\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(7)
    selected_group = connection.selected_group
    current_article = connection.current_article
    article = b"Subject: rejected\r\n\r\nbody\r\n"

    initial, final = connection.post(article)

    assert initial.code == 340
    assert final == StatusResponse(441, b"posting failed")
    assert connection.selected_group == selected_group
    assert connection.current_article == current_article
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(
        server,
        b"GROUP example.group\r\n"
        b"STAT 7\r\n"
        b"POST\r\n"
        + article
        + b".\r\n"
        b"DATE\r\n",
    )
    connection.close()


def test_post_final_400_returns_status_and_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"340 send article\r\n"
        b"400 service discontinued\r\n"
    )
    article = b"Subject: closing response\r\n\r\n"
    connection = connect("news.example")

    initial, final = connection.post(article)

    assert initial.code == 340
    assert final == StatusResponse(400, b"service discontinued")
    assert client.fileno() == -1
    assert_received(server, b"POST\r\n" + article + b".\r\n")
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


def test_post_accepts_maximum_logical_line_before_dot_stuffing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n340 continue\r\n240 accepted\r\n")
    maximum_line = b"." + b"x" * 997
    article = b"Subject: boundary\r\n\r\n" + maximum_line + b"\r\n"
    connection = connect("news.example")

    _initial, final = connection.post(article)

    assert final is not None
    assert final.code == 240
    assert_received(
        server,
        b"POST\r\nSubject: boundary\r\n\r\n."
        + maximum_line
        + b"\r\n.\r\n",
    )
    connection.close()


def test_post_rejects_oversized_line_before_sending_post(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    article = b"Subject: boundary\r\n\r\n" + b"x" * 999 + b"\r\n"
    connection = connect("news.example")

    with pytest.raises(ValueError, match="exceeds 998 octets"):
        connection.post(article)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


@pytest.mark.parametrize(
    ("article", "message"),
    [
        (b"", "must not be empty"),
        (b"\r\n", "at least one header"),
        (b"Subject: no separator\r\nbody\r\n", "header/body separator"),
        (b"Subject: bare LF\n\nbody\n", "end with CRLF"),
        (b"Subject: bare CR\rbody\r\n\r\n", "CR outside"),
        (b"Subject: unfinished\r\n\r\nbody", "end with CRLF"),
        (b"Subject: NUL\x00\r\n\r\n", "must not contain NUL"),
    ],
)
def test_post_rejects_malformed_article_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
    article: bytes,
    message: str,
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match=message):
        connection.post(article)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


@pytest.mark.parametrize("article", ["Subject: text\r\n\r\n", bytearray(b"X: y\r\n\r\n")])
def test_post_requires_bytes_article(
    socket_pair: tuple[socket.socket, socket.socket], article: object
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(TypeError, match="article must be bytes"):
        connection.post(article)  # type: ignore[arg-type]

    assert connection._command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_generic_command_cannot_enter_post_continuation_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match=r"POST must be sent with post\(\)"):
        connection._command("post")

    assert connection._command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_post_eof_while_waiting_for_initial_response_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.post(b"Subject: initial EOF\r\n\r\n")

    assert client.fileno() == -1
    assert_received(server, b"POST\r\n")
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.post(b"Subject: retry\r\n\r\n")


def test_post_eof_after_article_transmission_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n340 send article\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_WR)
    article = b"Subject: final EOF\r\n\r\nbody\r\n"

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.post(article)

    assert client.fileno() == -1
    assert_received(server, b"POST\r\n" + article + b".\r\n")
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


def test_post_malformed_final_response_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n340 continue\r\n240 malformed LF\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.post(b"Subject: malformed final\r\n\r\n")

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


@pytest.mark.parametrize(
    ("responses", "message"),
    [
        (b"200 wrong initial success\r\n", "initial response status 200"),
        (
            b"340 continue\r\n340 wrong final continuation\r\n",
            "final response status 340",
        ),
    ],
)
def test_post_unexpected_nonfailure_response_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
    responses: bytes,
    message: str,
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n" + responses)
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=message):
        connection.post(b"Subject: wrong status\r\n\r\n")

    assert client.fileno() == -1


def test_post_partial_article_send_failure_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, server = socket_pair

    class PartialSendSocket:
        def __init__(self, sock: socket.socket) -> None:
            self.sock = sock
            self.send_calls = 0

        def recv(self, size: int) -> bytes:
            return self.sock.recv(size)

        def sendall(self, data: bytes | memoryview) -> None:
            self.send_calls += 1
            octets = bytes(data)
            if self.send_calls == 2:
                self.sock.sendall(octets[:4])
                raise OSError("synthetic partial article send failure")
            self.sock.sendall(octets)

        def close(self) -> None:
            self.sock.close()

    partial_socket = PartialSendSocket(client)

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("news.example", 119)
        assert timeout is None
        return partial_socket  # type: ignore[return-value]

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    server.sendall(b"200 server ready\r\n340 send article\r\n")
    connection = connect("news.example")

    with pytest.raises(OSError, match="partial article send failure"):
        connection.post(b"Subject: partial\r\n\r\nbody\r\n")

    assert client.fileno() == -1
    assert_received(server, b"POST\r\nSubj")
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
