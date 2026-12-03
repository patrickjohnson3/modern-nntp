import socket
import ssl
import threading
import traceback
from collections.abc import Iterator
from pathlib import Path

import pytest

import nntp._connection as connection_module
from nntp import (
    GreetingRejected,
    ProtocolError,
    ResponseLimitError,
    StatusResponse,
    connect,
    connect_tls,
)
from tests._abort_helpers import Worker
from tests._socket_helpers import (
    TEST_SOCKET_TIMEOUT,
    assert_received_exact,
    assert_received_prefix,
    make_socket_pair,
    use_scripted_socket,
)

# These certificates and their shared key are synthetic, public test fixtures.
TLS_CERTIFICATE = Path(__file__).with_name("fixtures") / "starttls-cert.pem"
TLS_PRIVATE_KEY = Path(__file__).with_name("fixtures") / "starttls-key.pem"
CN_ONLY_CERTIFICATE = TLS_CERTIFICATE.with_name("cn-only-cert.pem")


def receive_test_line(sock: socket.socket) -> bytes:
    line = bytearray()
    while not line.endswith(b"\n"):
        octet = sock.recv(1)
        if not octet:
            raise AssertionError("test peer reached EOF before a complete line")
        line.extend(octet)
    return bytes(line)


def start_tls_peer(
    server: socket.socket,
    post_tls_responses: tuple[bytes, ...] | None,
    *,
    certificate: Path = TLS_CERTIFICATE,
) -> tuple[threading.Thread, list[bytes], list[str | None], list[BaseException]]:
    """Start one narrowly scoped TLS peer for a STARTTLS exchange."""
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, TLS_PRIVATE_KEY)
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


def start_implicit_tls_peer(
    server: socket.socket,
    greeting: bytes | None,
    command_responses: tuple[bytes, ...] = (),
    *,
    certificate: Path = TLS_CERTIFICATE,
) -> tuple[threading.Thread, list[bytes], list[str | None], list[BaseException]]:
    """Start one narrowly scoped peer that negotiates TLS before NNTP."""
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, TLS_PRIVATE_KEY)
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
            tls_server = server_context.wrap_socket(server, server_side=True)
            if greeting is None:
                # Send close_notify (RFC 8446 section 6.1) to exercise EOF.
                try:
                    tls_server.unwrap().close()
                except ssl.SSLEOFError:
                    # The client closes the transport after the missing greeting.
                    pass
                return
            tls_server.sendall(greeting)
            for response in command_responses:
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


@pytest.fixture
def empty_default_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the real default context with an empty trust store."""
    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", lambda _self, _purpose: None)


@pytest.fixture
def recorded_tls_context(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[ssl.SSLContext, list[ssl.SSLSocket]]]:
    context = trusted_test_context()
    wrapped: list[ssl.SSLSocket] = []
    original_wrap = context.wrap_socket

    def wrap_socket(
        sock: socket.socket,
        *,
        server_hostname: str,
        do_handshake_on_connect: bool = True,
    ) -> ssl.SSLSocket:
        tls_sock = original_wrap(
            sock,
            server_hostname=server_hostname,
            do_handshake_on_connect=do_handshake_on_connect,
        )
        wrapped.append(tls_sock)
        return tls_sock

    monkeypatch.setattr(context, "wrap_socket", wrap_socket)
    try:
        yield context, wrapped
    finally:
        for tls_sock in wrapped:
            tls_sock.close()


def test_connect_tls_negotiates_before_greeting_uses_sni_and_preserves_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Use the real default trust loader with fixture trust, not the host store.
    monkeypatch.setenv("SSL_CERT_FILE", str(TLS_CERTIFICATE))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    client, server = make_socket_pair()
    addresses: list[tuple[tuple[str, int], float | None]] = []

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        addresses.append((address, timeout))
        return client

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    thread, received, server_names, errors = start_implicit_tls_peer(
        server,
        b"200 implicit TLS ready\r\n",
        (b"281 authenticated\r\n",),
    )

    connection = connect_tls("news.example", timeout=4.5)

    assert connection.greeting == StatusResponse(200, b"implicit TLS ready")
    assert connection.greeting_allows_posting is True
    assert connection.authenticate("test-user").code == 281
    assert connection.closed is False
    connection.close()
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert addresses == [(("news.example", 563), 4.5)]
    assert received == [b"AUTHINFO USER test-user\r\n"]
    assert server_names == ["news.example"]
    assert errors == []


def test_connect_tls_enforces_configured_response_octet_limit(
    monkeypatch: pytest.MonkeyPatch,
    recorded_tls_context: tuple[ssl.SSLContext, list[ssl.SSLSocket]],
) -> None:
    context, wrapped = recorded_tls_context
    client, server = make_socket_pair()
    monkeypatch.setattr(
        connection_module.socket, "create_connection", lambda address, timeout=None: client
    )
    thread, received, _server_names, errors = start_implicit_tls_peer(
        server,
        b"200 implicit TLS ready\r\n",
        (b"101 capabilities follow\r\nVERSION 2\r\nREADER\r\n.\r\n",),
    )

    try:
        # The data lines total 19 logical octets, including their CRLFs.
        with connect_tls(
            "news.example", context=context, max_response_octets=18
        ) as connection:
            with pytest.raises(ResponseLimitError) as caught:
                connection.capabilities()

            assert caught.value.limit_name == "max_response_octets"
            assert caught.value.limit == 18
            assert connection.closed is True
            assert len(wrapped) == 1
            assert wrapped[0].fileno() == -1
    finally:
        client.close()
        thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert received == [b"CAPABILITIES\r\n"]
    assert errors == []


@pytest.mark.usefixtures("empty_default_trust")
def test_connect_tls_default_context_verifies_certificates_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, server = make_socket_pair()
    monkeypatch.setattr(
        connection_module.socket, "create_connection", lambda address, timeout=None: client
    )
    thread, _received, server_names, _errors = start_implicit_tls_peer(
        server, b"200 should not be trusted\r\n"
    )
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
        connect_tls("news.example")

    assert len(contexts) == 1
    assert contexts[0].verify_mode == ssl.CERT_REQUIRED
    assert contexts[0].check_hostname is True
    assert client.fileno() == -1
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert server_names == ["news.example"]


def test_connect_tls_verifies_hostname_and_closes_failed_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, server = make_socket_pair()
    monkeypatch.setattr(
        connection_module.socket, "create_connection", lambda address, timeout=None: client
    )
    thread, _received, server_names, _errors = start_implicit_tls_peer(
        server, b"200 wrong host\r\n"
    )

    with pytest.raises(ssl.SSLCertVerificationError):
        connect_tls("other.example", context=trusted_test_context())

    assert client.fileno() == -1
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert server_names == ["other.example"]


@pytest.mark.parametrize("implicit_tls", [True, False], ids=["implicit", "starttls"])
def test_default_tls_rejects_server_identity_present_only_in_common_name(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    implicit_tls: bool,
) -> None:
    # RFC 9525 section 2 requires a service identifier outside the subject CN.
    client, server = socket_pair
    standard_create_default_context = ssl.create_default_context
    monkeypatch.setattr(
        connection_module.ssl,
        "create_default_context",
        lambda: standard_create_default_context(cafile=str(CN_ONLY_CERTIFICATE)),
    )
    if implicit_tls:
        thread, received, server_names, _ = start_implicit_tls_peer(
            server, b"200 ready\r\n", certificate=CN_ONLY_CERTIFICATE
        )
    else:
        server.sendall(b"200 ready\r\n")
        thread, received, server_names, _ = start_tls_peer(
            server, None, certificate=CN_ONLY_CERTIFICATE
        )

    connection = None
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            if implicit_tls:
                with connect_tls("news.example", port=119):
                    pass
            else:
                connection = connect("news.example")
                connection.starttls()
        if connection is not None:
            assert connection.closed
        assert client.fileno() == -1
    finally:
        if connection is not None:
            connection.close()
        client.close()
        thread.join(timeout=TEST_SOCKET_TIMEOUT)

    assert not thread.is_alive()
    assert server_names == ["news.example"]
    assert received == ([] if implicit_tls else [b"STARTTLS\r\n"])


@pytest.mark.parametrize(
    "version",
    [
        ssl.TLSVersion.TLSv1_2,
        pytest.param(
            ssl.TLSVersion.TLSv1_3,
            marks=pytest.mark.skipif(not ssl.HAS_TLSv1_3, reason="TLS 1.3 unavailable"),
        ),
    ],
)
def test_tls_quit_sends_close_notify_without_waiting_for_peer_alert(
    socket_pair: tuple[socket.socket, socket.socket],
    recorded_tls_context: tuple[ssl.SSLContext, list[ssl.SSLSocket]],
    version: ssl.TLSVersion,
) -> None:
    client, server = socket_pair
    client.settimeout(None)
    context, wrapped = recorded_tls_context
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(TLS_CERTIFICATE, TLS_PRIVATE_KEY)
    server_context.minimum_version = version
    server_context.maximum_version = version
    release_peer = threading.Event()

    def serve() -> None:
        with server_context.wrap_socket(
            server, server_side=True, suppress_ragged_eofs=False
        ) as peer:
            peer.sendall(b"200 ready\r\n")
            assert receive_test_line(peer) == b"QUIT\r\n"
            peer.sendall(b"205 closing connection\r\n")
            # With strict EOF handling, a bare TCP close raises SSLEOFError.
            assert peer.recv(1) == b""
            assert release_peer.wait(TEST_SOCKET_TIMEOUT * 2)

    peer = Worker(serve)
    owner = None
    try:
        connection = connect_tls("news.example", port=119, context=context)
        owner = Worker(connection.quit)
        assert owner.join() == StatusResponse(205, b"closing connection")
        assert connection.closed
        assert len(wrapped) == 1
        assert wrapped[0].fileno() == -1
    finally:
        release_peer.set()
        try:
            peer.join()
        finally:
            if owner is not None:
                owner.thread.join(TEST_SOCKET_TIMEOUT)


@pytest.mark.parametrize("code", [400, 502])
def test_connect_tls_preserves_greeting_rejection_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    recorded_tls_context: tuple[ssl.SSLContext, list[ssl.SSLSocket]],
    code: int,
) -> None:
    context, wrapped = recorded_tls_context
    client, server = make_socket_pair()
    monkeypatch.setattr(
        connection_module.socket, "create_connection", lambda address, timeout=None: client
    )
    thread, _received, _server_names, errors = start_implicit_tls_peer(
        server, f"{code} unavailable\r\n".encode()
    )

    with pytest.raises(GreetingRejected) as caught:
        connect_tls("news.example", context=context)

    assert caught.value.response == StatusResponse(code, b"unavailable")
    assert len(wrapped) == 1
    assert wrapped[0].fileno() == -1
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert errors == []


@pytest.mark.parametrize(
    ("greeting", "exception", "message"),
    [
        (b"20A malformed\r\n", ProtocolError, "invalid response line"),
        (b"205 unexpected\r\n", ProtocolError, "unexpected initial greeting"),
        (None, ConnectionError, "closed before complete response line"),
    ],
)
def test_connect_tls_greeting_failure_closes_transport(
    monkeypatch: pytest.MonkeyPatch,
    recorded_tls_context: tuple[ssl.SSLContext, list[ssl.SSLSocket]],
    greeting: bytes | None,
    exception: type[BaseException],
    message: str,
) -> None:
    context, wrapped = recorded_tls_context
    client, server = make_socket_pair()
    monkeypatch.setattr(
        connection_module.socket, "create_connection", lambda address, timeout=None: client
    )
    thread, _received, _server_names, errors = start_implicit_tls_peer(server, greeting)

    with pytest.raises(exception, match=message):
        connect_tls("news.example", context=context)

    assert len(wrapped) == 1
    assert wrapped[0].fileno() == -1
    thread.join(timeout=TEST_SOCKET_TIMEOUT)
    assert not thread.is_alive()
    assert errors == []


def test_connect_tls_rejects_invalid_context_before_opening_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = False

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        nonlocal opened
        opened = True
        raise AssertionError((address, timeout))

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)

    with pytest.raises(TypeError, match="context must be an ssl.SSLContext"):
        connect_tls("news.example", context=object())  # type: ignore[arg-type]

    assert opened is False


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
    assert_received_prefix(server, b"GROUP example.group\r\nSTAT 10\r\n")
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


@pytest.mark.usefixtures("empty_default_trust")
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
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"STARTTLS\r\n"
        b"DATE\r\n",
    )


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
    assert_received_exact(server, b"STARTTLS\r\n")


def test_starttls_rejects_unexpected_success_status(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    server.sendall(b"200 server ready\r\n200 not a STARTTLS success\r\n")
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="unexpected STARTTLS response status 200"):
        connection.starttls(trusted_test_context())

    assert client.fileno() == -1
    assert_received_exact(server, b"STARTTLS\r\n")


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
    assert_received_exact(server, b"STARTTLS\r\n")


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
    assert_received_exact(server, b"STARTTLS\r\n")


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
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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

    username, password = "test-only-user", "test-only-passphrase"
    response = connection.authenticate(username, password)

    assert response == StatusResponse(281, b"")
    assert connection.authenticated is True
    assert connection.selected_group == selection
    assert connection.current_article == identity
    # An ordinary object repr would not reveal a saved credential or command.
    markers = (username.encode(), password.encode())
    for value in vars(connection).values():
        if isinstance(value, str):
            value = value.encode()
        if isinstance(value, (bytes, bytearray, memoryview)):
            octets = bytes(value)
            assert not any(marker in octets for marker in markers), (
                "credential retained in live connection state"
            )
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
    connection.close()
    assert_received_exact(server, b"AUTHINFO USER test-only-user\r\nDATE\r\n")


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
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"AUTHINFO USER test-only-user\r\n"
        b"DATE\r\n",
    )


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
    connection.close()
    assert_received_exact(
        server,
        b"AUTHINFO USER first-test-user\r\n"
        b"AUTHINFO USER second-test-user\r\n",
    )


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
    connection.close()
    assert_received_exact(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"AUTHINFO USER test-only-user\r\n"
        b"AUTHINFO PASS test-only-password\r\n"
        b"DATE\r\n",
    )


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
    connection.close()
    assert_received_exact(
        server,
        b"AUTHINFO USER test-only-user\r\n"
        b"CAPABILITIES\r\n",
    )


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
    connection.close()
    assert_received_exact(server, b"AUTHINFO USER test-only-user\r\nDATE\r\n")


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
    connection.close()
    assert_received_exact(
        server,
        b"AUTHINFO USER test\x01-user\x7f-caf\xc3\xa9\xef\xbb\xbf\r\n"
        b"AUTHINFO PASS test\x0b-password\r\n",
    )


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
    username = b"synthetic-user-marker-\xff-\xef\xbb\xbf"
    password = b"synthetic-password-marker-\xfe-\x01\x7f"

    response = connection.authenticate(
        username, password, allow_insecure=True
    )

    assert response == StatusResponse(281, b"")
    assert connection.authenticated is True
    for marker in ("synthetic-user-marker", "synthetic-password-marker"):
        assert marker not in str(response)
        assert marker not in repr(response)
        assert marker not in repr(connection)
    connection.close()
    assert_received_exact(
        server,
        b"AUTHINFO USER " + username + b"\r\n"
        b"AUTHINFO PASS " + password + b"\r\n",
    )


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("", "synthetic-password-marker"),
        (b"", b"synthetic-password-marker"),
        ("synthetic-user-marker with space", "synthetic-password-marker"),
        (b"synthetic-user-marker with space", b"synthetic-password-marker"),
        ("synthetic-user-marker\t", "synthetic-password-marker"),
        ("synthetic-user-marker\r\nDATE", "synthetic-password-marker"),
        ("synthetic-user-marker\x00", "synthetic-password-marker"),
        ("synthetic-user-marker\ud800", "synthetic-password-marker"),
        ("synthetic-user-marker", "synthetic-password-marker\ud800"),
        ("synthetic-user-marker", "synthetic-password-marker with space"),
        ("synthetic-user-marker", "synthetic-password-marker\r\nDATE"),
        ("synthetic-user-marker", ""),
        (b"synthetic-user-marker", b""),
        (b"synthetic-user-marker", b"synthetic-password-marker\x00"),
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

    # UnicodeEncodeError would retain the original credential in its object.
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    diagnostics = (
        str(caught.value),
        repr(caught.value),
        "".join(traceback.format_exception(caught.value)),
    )
    for marker in ("synthetic-user-marker", "synthetic-password-marker"):
        for diagnostic in diagnostics:
            assert marker not in diagnostic
    assert connection.authenticated is False
    assert connection._command("DATE").code == 111
    assert client.fileno() != -1
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
    connection.close()
    assert_received_exact(server, b"AUTHINFO USER synthetic-user\r\nDATE\r\n")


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
    connection.close()
    assert_received_exact(server, b"DATE\r\n")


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
    connection.close()
    assert_received_exact(server, b"AUTHINFO USER " + b"u" * 492 + b"\r\n")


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
    assert_received_exact(server, b"AUTHINFO USER test-only-user\r\n")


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
    assert_received_exact(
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
    assert_received_exact(server, b"AUTHINFO USER test-only-user\r\n")


def test_authenticate_malformed_pass_reply_drops_echo_from_exception_chain(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    password = b"synthetic-password-marker\xff"
    server.sendall(
        b"200 server ready\r\n381 password required\r\n481 " + password + b"\r\n"
    )
    connection = connect("news.example")

    with pytest.raises(ProtocolError, match="invalid response line") as caught:
        connection.authenticate("test-only-user", password, allow_insecure=True)

    parse_error = caught.value.__cause__
    assert isinstance(parse_error, ValueError)
    assert str(parse_error) == "status line must be valid UTF-8"
    # UnicodeDecodeError.object would retain the entire echoed credential.
    assert parse_error.__context__ is None
    assert parse_error.__cause__ is None
    assert connection.closed
    assert not connection.authenticated
    assert client.fileno() == -1
    assert_received_exact(
        server, b"AUTHINFO USER test-only-user\r\nAUTHINFO PASS " + password + b"\r\n"
    )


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
    assert_received_exact(server, b"AUTHINFO USER test-only-user\r\n")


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
    assert_received_exact(
        server,
        b"GROUP example.group\r\n"
        b"STAT 10\r\n"
        b"AUTHINFO USER test-only-user\r\n"
        b"AUTHINFO PASS test-only-password\r\n",
    )
