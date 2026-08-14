import socket
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import nntp._connection as connection_module
from nntp import (
    ActiveGroup,
    ArticleContent,
    ArticleIdentity,
    Connection,
    GreetingRejected,
    GroupSelection,
    OverviewFormat,
    OverviewRecord,
    ProtocolError,
    StatusResponse,
    connect,
)
from tests._socket_helpers import (
    TEST_SOCKET_TIMEOUT,
    assert_received,
    make_socket_pair,
)

# This certificate and private key are synthetic, public test fixtures only.
TLS_CERTIFICATE = Path(__file__).with_name("fixtures") / "starttls-cert.pem"
TLS_PRIVATE_KEY = Path(__file__).with_name("fixtures") / "starttls-key.pem"


class ScriptedReceiveSocket:
    """Minimal socket double whose recv chunks are fixed by the test."""

    def __init__(self, *chunks: bytes | BaseException) -> None:
        self._chunks = list(chunks)
        self.sent = bytearray()
        self.recv_sizes: list[int] = []
        self.closed = False

    def recv(self, size: int) -> bytes:
        self.recv_sizes.append(size)
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        if len(chunk) <= size:
            return chunk
        self._chunks.insert(0, chunk[size:])
        return chunk[:size]

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def close(self) -> None:
        self.closed = True


def use_scripted_socket(
    monkeypatch: pytest.MonkeyPatch, *chunks: bytes | BaseException
) -> ScriptedReceiveSocket:
    scripted = ScriptedReceiveSocket(*chunks)

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("news.example", 119)
        assert timeout is None
        return scripted  # type: ignore[return-value]

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    return scripted


@pytest.fixture
def socket_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[socket.socket, socket.socket]]:
    client, server = make_socket_pair()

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

def receive_test_line(sock: socket.socket) -> bytes:
    line = bytearray()
    while not line.endswith(b"\n"):
        octet = sock.recv(1)
        if not octet:
            raise AssertionError("test peer reached EOF before a complete line")
        line.extend(octet)
    return bytes(line)


def start_tls_peer(
    server: socket.socket, post_tls_responses: tuple[bytes, ...] | None
) -> tuple[threading.Thread, list[bytes], list[str | None], list[BaseException]]:
    """Start one narrowly scoped TLS peer for a STARTTLS exchange."""
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(TLS_CERTIFICATE, TLS_PRIVATE_KEY)
    received: list[bytes] = []
    server_names: list[str | None] = []
    errors: list[BaseException] = []

    def record_server_name(
        tls_socket: ssl.SSLSocket,
        server_name: str | None,
        context: ssl.SSLContext,
    ) -> None:
        del tls_socket, context
        server_names.append(server_name)

    server_context.set_servername_callback(record_server_name)

    def serve() -> None:
        tls_server: ssl.SSLSocket | None = None
        server.settimeout(TEST_SOCKET_TIMEOUT)
        try:
            received.append(receive_test_line(server))
            server.sendall(b"382 Continue with TLS negotiation\r\n")
            tls_server = server_context.wrap_socket(server, server_side=True)
            if post_tls_responses is not None:
                for response in post_tls_responses:
                    received.append(receive_test_line(tls_server))
                    tls_server.sendall(response)
        except (AssertionError, OSError) as exc:
            errors.append(exc)
        finally:
            if tls_server is not None:
                tls_server.close()
            else:
                server.close()

    thread = threading.Thread(target=serve)
    thread.start()
    return thread, received, server_names, errors


def trusted_test_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(TLS_CERTIFICATE))


def begin_multiline(
    socket_pair: tuple[socket.socket, socket.socket], wire_body: bytes
) -> Connection:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n190 data follows\r\n" + wire_body)
    connection = connect("news.example")
    assert connection._command("XBLOCK") == StatusResponse(190, b"data follows")
    return connection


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


def encode_overview_format(fields: tuple[str, ...]) -> bytes:
    return b"\r\n".join(field.encode("ascii") for field in fields) + b"\r\n"


OVERVIEW_FORMAT_BODY = encode_overview_format(OVERVIEW_FIELDS)


@pytest.mark.parametrize(
    ("line", "code", "greeting_allows_posting"),
    [
        (b"200 server ready - posting allowed\r\n", 200, True),
        (b"201 server ready - posting prohibited\r\n", 201, False),
    ],
)
def test_connect_accepts_service_available_greeting(
    socket_pair: tuple[socket.socket, socket.socket],
    line: bytes,
    code: int,
    greeting_allows_posting: bool,
) -> None:
    client, server = socket_pair
    server.sendall(line)

    connection = connect("news.example")

    assert connection.greeting == StatusResponse(code, line[4:-2])
    assert connection.greeting_allows_posting is greeting_allows_posting
    assert connection.closed is False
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

    assert connection.closed is False
    connection.close()
    assert connection.closed is True
    connection.close()

    assert connection.closed is True
    assert client.fileno() == -1
    assert server.recv(1) == b""


def test_connection_context_manager_closes_socket(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"201 server ready\r\n")

    with connect("news.example") as connection:
        assert isinstance(connection, Connection)
        assert connection.closed is False
        assert client.fileno() != -1

    assert connection.closed is True
    assert client.fileno() == -1


def test_quit_sends_exact_command_returns_205_and_clears_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"223 7 <article.7@example> article exists\r\n"
        b"205 closing connection\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(7)

    response = connection.quit()

    assert response == StatusResponse(205, b"closing connection")
    assert connection.closed is True
    assert connection.selected_group is None
    assert connection.current_article is None
    assert client.fileno() == -1
    assert_received(server, b"GROUP example.group\r\nSTAT 7\r\nQUIT\r\n")


@pytest.mark.parametrize("status", [403, 502])
def test_quit_returns_generic_failure_and_still_closes(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        + f"{status} shutdown rejected\r\n".encode()
    )
    connection = connect("news.example")

    response = connection.quit()

    assert response == StatusResponse(status, b"shutdown rejected")
    assert connection.closed is True
    assert client.fileno() == -1
    assert_received(server, b"QUIT\r\n")


@pytest.mark.parametrize("status", [101, 200, 340])
def test_quit_rejects_unexpected_nonfailure_response_and_closes(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n" + f"{status} unexpected\r\n".encode())
    connection = connect("news.example")

    with pytest.raises(
        ProtocolError, match=f"unexpected QUIT response status {status}"
    ):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    assert_received(server, b"QUIT\r\n")


def test_quit_malformed_response_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n205 malformed framing\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    assert_received(server, b"QUIT\r\n")


def test_quit_premature_eof_closes_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    assert_received(server, b"QUIT\r\n")


def test_quit_receive_failure_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n",
        OSError("synthetic QUIT receive failure"),
    )
    connection = connect("news.example")

    with pytest.raises(OSError, match="synthetic QUIT receive failure"):
        connection.quit()

    assert connection.closed is True
    assert scripted.closed is True
    assert scripted.sent == b"QUIT\r\n"


def test_quit_with_unconsumed_article_closes_without_sending_command(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 7 7 example.group\r\n"
        b"222 7 <article.7@example> body follows\r\n"
        b"unread body\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    _response, _identity, content = connection.body(7)
    assert content is not None

    with pytest.raises(RuntimeError, match="article content has not been fully consumed"):
        connection.quit()

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="article content stream is closed"):
        next(content)
    assert_received(server, b"GROUP example.group\r\nBODY 7\r\n")


def test_starttls_upgrades_connection_resets_state_and_remains_usable(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    assert_received(server, b"GROUP example.group\r\nSTAT 10\r\n")
    thread, received, server_names, errors = start_tls_peer(
        server, (b"111 20260814120000\r\n",)
    )

    response = connection.starttls(trusted_test_context())

    assert response == StatusResponse(382, b"Continue with TLS negotiation")
    assert connection.closed is False
    assert connection._receive_buffer == bytearray()
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(RuntimeError, match="TLS is already active"):
        connection.starttls(trusted_test_context())
    assert connection._command("DATE") == StatusResponse(111, b"20260814120000")
    connection.close()
    connection.close()
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert received == [b"STARTTLS\r\n", b"DATE\r\n"]
    assert server_names == ["news.example"]
    assert errors == []


def test_starttls_default_context_verifies_certificates(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    thread, received, server_names, _errors = start_tls_peer(server, None)
    standard_create_default_context = ssl.create_default_context
    contexts: list[ssl.SSLContext] = []

    def create_default_context() -> ssl.SSLContext:
        context = standard_create_default_context()
        contexts.append(context)
        return context

    monkeypatch.setattr(
        connection_module.ssl, "create_default_context", create_default_context
    )

    with pytest.raises(ssl.SSLCertVerificationError):
        connection.starttls()

    assert len(contexts) == 1
    assert contexts[0].verify_mode == ssl.CERT_REQUIRED
    assert contexts[0].check_hostname is True
    assert connection.closed is True
    assert client.fileno() == -1
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert received == [b"STARTTLS\r\n"]
    assert server_names == ["news.example"]


def test_starttls_verifies_original_connection_hostname(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, server = socket_pair

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("other.example", 119)
        assert timeout is None
        return client

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    server.sendall(b"200 server ready\r\n")
    connection = connect("other.example")
    thread, received, server_names, _errors = start_tls_peer(server, None)

    with pytest.raises(ssl.SSLCertVerificationError):
        connection.starttls(trusted_test_context())

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert received == [b"STARTTLS\r\n"]
    assert server_names == ["other.example"]


@pytest.mark.parametrize("code", [502, 580])
def test_starttls_rejection_preserves_plaintext_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket], code: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
        + f"{code} TLS unavailable\r\n".encode()
        + b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    _, selection = connection.group("example.group")
    _, identity = connection.stat(10)

    response = connection.starttls(trusted_test_context())

    assert response == StatusResponse(code, b"TLS unavailable")
    assert connection.closed is False
    assert connection.selected_group == selection
    assert connection.current_article == identity
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"STARTTLS\r\n"
        b"DATE\r\n",
    )
    connection.close()


@pytest.mark.parametrize("code", [480, 483])
def test_starttls_rejects_prohibited_response_status(
    socket_pair: tuple[socket.socket, socket.socket], code: int
) -> None:
    client, server = socket_pair
    server.sendall(f"200 server ready\r\n{code} invalid response\r\n".encode())
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match=f"invalid STARTTLS response status {code}"):
        connection.starttls(trusted_test_context())

    assert client.fileno() == -1
    assert_received(server, b"STARTTLS\r\n")


def test_starttls_rejects_unexpected_success_status(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n200 not a STARTTLS success\r\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="unexpected STARTTLS response status 200"):
        connection.starttls(trusted_test_context())

    assert client.fileno() == -1
    assert_received(server, b"STARTTLS\r\n")


def test_starttls_malformed_response_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n382 malformed framing\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.starttls(trusted_test_context())

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received(server, b"STARTTLS\r\n")


def test_starttls_premature_eof_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.starttls(trusted_test_context())

    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received(server, b"STARTTLS\r\n")


def test_starttls_rejects_buffered_plaintext_after_382(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = use_scripted_socket(
        monkeypatch,
        b"200 server ready\r\n"
        b"382 Continue with TLS negotiation\r\n"
        b"unexpected plaintext"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="plaintext data follows STARTTLS"):
        connection.starttls(trusted_test_context())

    assert scripted.sent == b"STARTTLS\r\n"
    assert scripted.closed is True
    assert connection._receive_buffer == bytearray()
    assert connection.selected_group is None
    assert connection.current_article is None
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")


def test_starttls_rejects_invalid_context_without_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(TypeError, match="context must be an ssl.SSLContext"):
        connection.starttls(object())  # type: ignore[arg-type]

    assert connection.closed is False
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_authenticate_user_pass_over_tls_preserves_selected_article_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    thread, received, server_names, errors = start_tls_peer(
        server,
        (
            b"211 2 10 20 example.group\r\n",
            b"223 10 <article.10@example> article exists\r\n",
            b"381 password required\r\n",
            b"281 test-only-passphrase accepted\r\n",
            b"111 20260814120000\r\n",
        ),
    )
    connection.starttls(trusted_test_context())
    _, selection = connection.group("example.group")
    _, identity = connection.stat(10)

    response = connection.authenticate("test-only-user", "test-only-passphrase")

    assert response == StatusResponse(281, b"")
    assert connection.authenticated is True
    assert connection.selected_group == selection
    assert connection.current_article == identity
    assert connection._command("DATE").code == 111
    assert "test-only-user" not in repr(response)
    assert "test-only-passphrase" not in repr(response)
    assert "test-only-user" not in repr(connection)
    assert "test-only-passphrase" not in repr(connection)
    connection.close()
    connection.close()
    assert connection.authenticated is False
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert received == [
        b"STARTTLS\r\n",
        b"GROUP example.group\r\n",
        b"STAT 10\r\n",
        b"AUTHINFO USER test-only-user\r\n",
        b"AUTHINFO PASS test-only-passphrase\r\n",
        b"DATE\r\n",
    ]
    assert server_names == ["news.example"]
    assert errors == []


def test_authenticate_user_can_complete_without_sending_pass(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"281 test-only-user accepted\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    response = connection.authenticate("test-only-user", allow_insecure=True)

    assert response == StatusResponse(281, b"")
    assert connection.authenticated is True
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"AUTHINFO USER test-only-user\r\nDATE\r\n")
    connection.close()


def test_authenticate_refuses_plaintext_by_default_without_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(RuntimeError, match="authentication requires TLS"):
        connection.authenticate("test-only-user")

    assert connection.authenticated is False
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_generic_command_cannot_bypass_authentication_security_policy(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match=r"AUTHINFO must be sent with authenticate\(\)"):
        connection._command("authinfo", "PASS", "test-only-password")

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_authenticate_requires_boolean_insecure_override_without_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(TypeError, match="allow_insecure must be bool"):
        connection.authenticate(
            "test-only-user",
            "test-only-password",
            allow_insecure=1,  # type: ignore[arg-type]
        )

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_authenticate_user_rejection_preserves_session_and_selection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
        b"481 test-only-user rejected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    _, selection = connection.group("example.group")
    _, identity = connection.stat(10)

    response = connection.authenticate(
        "test-only-user", "test-only-password", allow_insecure=True
    )

    assert response == StatusResponse(481, b"")
    assert connection.authenticated is False
    assert connection.selected_group == selection
    assert connection.current_article == identity
    assert "test-only-user" not in repr(response)
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"AUTHINFO USER test-only-user\r\n"
        b"DATE\r\n",
    )
    connection.close()


def test_authenticate_may_retry_after_rejection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"481 authentication rejected\r\n"
        b"281 authentication accepted\r\n"
    )
    connection = connect("news.example")

    rejected = connection.authenticate(
        "first-test-user", "first-test-password", allow_insecure=True
    )
    accepted = connection.authenticate(
        "second-test-user", "second-test-password", allow_insecure=True
    )

    assert rejected.code == 481
    assert accepted.code == 281
    assert connection.authenticated is True
    assert client.fileno() != -1
    assert_received(
        server,
        b"AUTHINFO USER first-test-user\r\n"
        b"AUTHINFO USER second-test-user\r\n",
    )
    connection.close()


def test_authenticate_pass_rejection_preserves_session_and_selection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
        b"381 password required\r\n"
        b"481 test-only-password rejected\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    _, selection = connection.group("example.group")
    _, identity = connection.stat(10)

    response = connection.authenticate(
        "test-only-user", "test-only-password", allow_insecure=True
    )

    assert response == StatusResponse(481, b"")
    assert connection.authenticated is False
    assert connection.selected_group == selection
    assert connection.current_article == identity
    assert "test-only-password" not in repr(response)
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"AUTHINFO USER test-only-user\r\n"
        b"AUTHINFO PASS test-only-password\r\n"
        b"DATE\r\n",
    )
    connection.close()


def test_authenticate_allows_fresh_capability_discovery_after_success(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"281 authentication accepted\r\n"
        b"101 capabilities follow\r\n"
        b"VERSION 2\r\n"
        b"READER\r\n"
        b".\r\n"
    )
    connection = connect("news.example")
    connection.authenticate(
        "test-only-user", "test-only-password", allow_insecure=True
    )

    response, capabilities = connection.capabilities()

    assert response.code == 101
    assert capabilities == {"VERSION": ("2",), "READER": ()}
    assert_received(
        server,
        b"AUTHINFO USER test-only-user\r\n"
        b"CAPABILITIES\r\n",
    )
    connection.close()


def test_authenticate_success_prevents_reauthentication_and_later_starttls(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"281 authentication accepted\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.authenticate(
        "test-only-user", "test-only-password", allow_insecure=True
    )

    with pytest.raises(RuntimeError, match="already authenticated"):
        connection.authenticate(
            "other-test-user", "other-test-password", allow_insecure=True
        )
    with pytest.raises(RuntimeError, match="STARTTLS is unavailable"):
        connection.starttls(trusted_test_context())

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"AUTHINFO USER test-only-user\r\nDATE\r\n")
    connection.close()


def test_authenticate_accepts_corrected_rfc_credential_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"381 password required\r\n"
        b"281 authentication accepted\r\n"
    )
    connection = connect("news.example")

    response = connection.authenticate(
        "test\x01-user\x7f-caf\N{LATIN SMALL LETTER E WITH ACUTE}\ufeff",
        "test\x0b-password",
        allow_insecure=True,
    )

    assert response.code == 281
    assert_received(
        server,
        b"AUTHINFO USER test\x01-user\x7f-caf\xc3\xa9\xef\xbb\xbf\r\n"
        b"AUTHINFO PASS test\x0b-password\r\n",
    )
    connection.close()


def test_authenticate_preserves_exact_non_utf8_byte_credentials(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"381 password required\r\n"
        b"281 authentication accepted\r\n"
    )
    connection = connect("news.example")
    username = b"synthetic-\xff-user-\xef\xbb\xbf"
    password = b"synthetic-\xfe-pass-\x01\x7f"

    response = connection.authenticate(
        username, password, allow_insecure=True
    )

    assert response == StatusResponse(281, b"")
    assert connection.authenticated is True
    assert repr(username) not in repr(response)
    assert repr(password) not in repr(response)
    assert repr(password) not in repr(connection)
    assert_received(
        server,
        b"AUTHINFO USER " + username + b"\r\n"
        b"AUTHINFO PASS " + password + b"\r\n",
    )
    connection.close()


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("", "test-only-password"),
        (b"", b"test-only-password"),
        ("test only user", "test-only-password"),
        (b"test only user", b"test-only-password"),
        ("test\tuser", "test-only-password"),
        ("test\r\nDATE", "test-only-password"),
        ("test\x00user", "test-only-password"),
        ("test\ud800user", "test-only-password"),
        ("test-only-user", "test only password"),
        ("test-only-user", "test\r\nDATE"),
        ("test-only-user", ""),
        (b"test-only-user", b""),
        (b"test-only-user", b"test\x00password"),
    ],
)
def test_authenticate_rejects_invalid_credentials_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
    username: bytes | str,
    password: bytes | str,
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError) as caught:
        connection.authenticate(username, password, allow_insecure=True)

    assert repr(username) not in repr(caught.value)
    assert repr(password) not in repr(caught.value)
    assert connection.authenticated is False
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_authenticate_password_required_without_password_sends_no_pass(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"381 password required\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(
        ValueError, match="server requires a password but none was supplied"
    ) as caught:
        connection.authenticate(b"synthetic-user", allow_insecure=True)

    assert "synthetic-user" not in repr(caught.value)
    assert connection.authenticated is False
    assert connection._command("DATE") == StatusResponse(111, b"20260814120000")
    assert client.fileno() != -1
    assert_received(server, b"AUTHINFO USER synthetic-user\r\nDATE\r\n")
    connection.close()


def test_authenticate_enforces_authinfo_argument_octet_limit_before_writing(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n111 20260814120000\r\n")
    connection = connect("news.example")

    with pytest.raises(ValueError, match="AUTHINFO arguments exceed 497 octets"):
        connection.authenticate("u" * 493, "test-only-password", allow_insecure=True)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_authenticate_accepts_exactly_497_authinfo_argument_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n281 authentication accepted\r\n")
    connection = connect("news.example")

    response = connection.authenticate(
        "u" * 492, "test-only-password", allow_insecure=True
    )

    assert response.code == 281
    assert_received(server, b"AUTHINFO USER " + b"u" * 492 + b"\r\n")
    connection.close()


@pytest.mark.parametrize("status", [200, 480])
def test_authenticate_invalid_user_status_invalidates_connection_without_pass(
    socket_pair: tuple[socket.socket, socket.socket], status: int
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        + f"{status} test-only-user unexpected\r\n".encode()
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError) as caught:
        connection.authenticate(
            "test-only-user", "test-only-password", allow_insecure=True
        )

    assert "test-only-user" not in repr(caught.value)
    assert "test-only-password" not in repr(caught.value)
    assert connection.authenticated is False
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection.authenticate(
            "test-only-user", "test-only-password", allow_insecure=True
        )
    assert_received(server, b"AUTHINFO USER test-only-user\r\n")


def test_authenticate_rejects_second_password_continuation_and_closes(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"381 password required\r\n"
        b"381 test-only-password requested again\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid AUTHINFO PASS response status 381"):
        connection.authenticate(
            "test-only-user", "test-only-password", allow_insecure=True
        )

    assert client.fileno() == -1
    assert connection.authenticated is False
    assert_received(
        server,
        b"AUTHINFO USER test-only-user\r\n"
        b"AUTHINFO PASS test-only-password\r\n",
    )


def test_authenticate_malformed_user_response_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n281 malformed framing\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid response line"):
        connection.authenticate(
            "test-only-user", "test-only-password", allow_insecure=True
        )

    assert client.fileno() == -1
    assert connection.authenticated is False
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received(server, b"AUTHINFO USER test-only-user\r\n")


def test_authenticate_user_eof_invalidates_connection(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n")
    server.shutdown(socket.SHUT_WR)
    connection = connect("news.example")

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.authenticate(
            "test-only-user", "test-only-password", allow_insecure=True
        )

    assert client.fileno() == -1
    assert connection.authenticated is False
    assert_received(server, b"AUTHINFO USER test-only-user\r\n")


def test_authenticate_pass_eof_invalidates_connection_and_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 20 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
        b"381 password required\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)
    server.shutdown(socket.SHUT_WR)

    with pytest.raises(ConnectionError, match="closed before complete response line"):
        connection.authenticate(
            "test-only-user", "test-only-password", allow_insecure=True
        )

    assert client.fileno() == -1
    assert connection.authenticated is False
    assert connection.selected_group is None
    assert connection.current_article is None
    assert_received(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"AUTHINFO USER test-only-user\r\n"
        b"AUTHINFO PASS test-only-password\r\n",
    )


def test_command_writes_crlf_terminated_utf8_and_returns_response(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 extension succeeded\r\n")
    connection = connect("news.example")

    response = connection._command("XTEST", "first", "caf\N{LATIN SMALL LETTER E WITH ACUTE}")

    assert_received(server, b"XTEST first caf\xc3\xa9\r\n")
    assert response == StatusResponse(290, b"extension succeeded")
    connection.close()


def test_command_without_arguments_writes_keyword_and_crlf(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"201 server ready\r\n111 20260813120000\r\n")
    connection = connect("news.example")

    response = connection._command("DATE")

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
        connection._command(keyword)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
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
        connection._command("XTEST", argument)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_command_accepts_exactly_497_argument_octets(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 accepted\r\n")
    connection = connect("news.example")

    response = connection._command("XAA", "x" * 497)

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
        connection._command("XAA", argument)

    assert client.fileno() != -1
    assert connection._command("DATE").code == 111
    assert_received(server, b"DATE\r\n")
    connection.close()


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
    assert_received(server, b"DATE\r\n")
    connection.close()


def test_command_accepts_exactly_512_octet_line(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(b"200 server ready\r\n290 accepted\r\n")
    connection = connect("news.example")
    keyword = "X" * 510

    response = connection._command(keyword)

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

    rejected = connection._command("XUNKNOWN")
    next_response = connection._command("DATE")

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

    response = connection._command("XTEST")

    assert response == StatusResponse(400, b"service discontinued")
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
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
        connection._command("XTEST")

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError, match="connection is closed"):
        connection._command("DATE")
    assert_received(server, b"XTEST\r\n")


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
    assert_received(server, b"XTEST\r\n")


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
    assert scripted.recv_sizes == [8192]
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
    assert_received(server, b"XBLOCK\r\nDATE\r\n")
    connection.close()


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

    assert connection._read_multiline() == expected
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
    assert scripted.recv_sizes == [8192, 8192, 8192, 8192]
    assert scripted.sent == b"XBLOCK\r\n"
    connection.close()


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
    assert_received(server, b"XBLOCK\r\n")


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
    assert_received(server, expected_wire)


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

    assert connection._command("DATE").code == 111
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

    assert "READER" in first
    assert "STARTTLS" not in first
    assert "STARTTLS" in second
    assert "READER" not in second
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
        ActiveGroup("comp.lang.python", 123, 100, "y"),
        ActiveGroup("example.moderated", 9, 10, "m"),
    )
    assert_received(server, b"LIST ACTIVE\r\n")
    connection.close()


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
    assert_received(server, b"LIST ACTIVE\r\nDATE\r\n")
    connection.close()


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

    assert connection.closed is True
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
    assert_received(server, b"GROUP misc.test\r\n")
    connection.close()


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
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    assert_received(server, b"GROUP existing.group\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"LIST OVERVIEW.FMT\r\n")
    connection.close()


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
            OVERVIEW_FORMAT_BODY + b"Xref:\r\n",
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
    assert_received(server, b"LIST OVERVIEW.FMT\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"LIST OVERVIEW.FMT\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"LIST OVERVIEW.FMT\r\nLIST OVERVIEW.FMT\r\n")
    connection.close()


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
    assert_received(
        server,
        b"GROUP example.group\r\nLIST OVERVIEW.FMT\r\nOVER 10-12\r\n",
    )
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nOVER 42\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nOVER 42\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nSTAT 1\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nDATE\r\n")
    connection.close()


def test_overview_sends_open_ended_range(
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

    _response, records = connection.overview((42, None), OVERVIEW_FORMAT)

    assert records[0].article_number == 42
    assert_received(server, b"GROUP example.group\r\nOVER 42-\r\n")
    connection.close()


def test_overview_pads_omitted_trailing_additional_fields(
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
            additional=(("Xref:full", b""), (":x-score", b"")),
        ),
    )
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"DATE\r\n")
    connection.close()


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
            "more fields than advertised",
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
    assert_received(server, b"GROUP example.group\r\nOVER 1\r\nDATE\r\n")
    connection.close()


def test_overview_rejects_additional_value_that_does_not_match_format(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    overview_format = OverviewFormat(OVERVIEW_FIELDS + ("Xref:full",))
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 1 1 example.group\r\n"
        b"224 overview follows\r\n"
        b"1\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\t"
        b"Path: not-an-xref\r\n"
        b".\r\n"
        b"111 20260814120000\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match="invalid additional field value"):
        connection.overview(1, overview_format)

    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()


@pytest.mark.parametrize(
    ("target", "records", "message"),
    [
        (
            (10, 12),
            b"13\tSubject\tFrom\tDate\t<id@example>\t\t10\t1\r\n",
            "outside the request",
        ),
        (
            (10, 12),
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
    target: tuple[int, int | None],
    records: bytes,
    message: str,
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 2 10 12 example.group\r\n"
        b"224 overview follows\r\n"
        + records
        + b".\r\n"
    )
    connection = connect("news.example")
    connection.group("example.group")

    with pytest.raises(ProtocolError, match=message):
        connection.overview(target, OVERVIEW_FORMAT)

    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nOVER 99-100\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nOVER 1\r\n")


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
    assert_received(server, b"GROUP example.group\r\nSTAT\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nSTAT 42\r\n")
    connection.close()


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
    assert_received(server, b"STAT <article@example>\r\n")
    connection.close()


def test_stat_accepts_maximum_length_protocol_message_id(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    message_id = b"<" + b"x" * 248 + b">"
    server.sendall(b"200 server ready\r\n223 0 " + message_id + b"\r\n")
    connection = connect("news.example")

    _response, identity = connection.stat(message_id.decode("ascii"))

    assert identity == ArticleIdentity(0, message_id.decode("ascii"))
    assert_received(server, b"STAT " + message_id + b"\r\n")
    connection.close()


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


def test_successful_group_selection_clears_a_confirmed_current_article(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 1 40 40 first.group\r\n"
        b"223 40 <current@example>\r\n"
        b"211 1 50 50 second.group\r\n"
    )
    connection = connect("news.example")
    connection.group("first.group")
    connection.stat(40)
    assert connection.current_article is not None

    connection.group("second.group")

    assert connection.current_article is None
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
    assert_received(server, b"GROUP example.group\r\nHEAD 7\r\n")
    connection.close()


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
    for _ in range(128):
        server.sendall(payload_line + b"\r\n")
        assert next(content) == payload_line + b"\r\n"
    server.sendall(b".\r\n")
    with pytest.raises(StopIteration):
        next(content)
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nBODY\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"DATE\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"DATE\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nNEXT\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nSTAT 30\r\nLAST\r\n")
    connection.close()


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
def test_navigation_rejects_success_that_does_not_move_in_required_direction(
    socket_pair: tuple[socket.socket, socket.socket],
    method_name: str,
    returned_number: int,
) -> None:
    client, server = socket_pair
    server.sendall(
        b"200 server ready\r\n"
        b"211 3 9 11 example.group\r\n"
        b"223 10 <article.10@example> article exists\r\n"
        + f"223 {returned_number} <moved@example> article found\r\n".encode()
    )
    connection = connect("news.example")
    connection.group("example.group")
    connection.stat(10)

    with pytest.raises(ProtocolError, match="wrong direction"):
        getattr(connection, method_name)()

    assert client.fileno() == -1
    assert connection.current_article is None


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
    assert_received(
        server,
        b"GROUP example.group\r\n"
        b"STAT 17\r\n"
        + method_name.upper().encode()
        + b"\r\nDATE\r\n",
    )
    connection.close()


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
    assert_received(server, b"DATE\r\n")
    connection.close()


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
    assert_received(server, b"GROUP empty.group\r\nDATE\r\n")
    connection.close()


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
    assert_received(server, b"GROUP example.group\r\nSTAT 10\r\nNEXT\r\n")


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
