"""Cancellation across authentication, posting, and real TLS transitions."""

import select
import socket
import ssl
import threading
from pathlib import Path

import pytest

import nntp._connection as connection_module
from nntp import Connection, PostError, StatusResponse, connect, connect_tls
from tests._abort_helpers import Pause, Worker
from tests._socket_helpers import (
    TEST_SOCKET_TIMEOUT,
    assert_received_exact,
    assert_received_prefix,
)

# Public, synthetic test certificate and key; no external service is contacted.
TLS_FIXTURES = Path(__file__).with_name("fixtures")
ARTICLE = b"Subject: synthetic cancellation test\r\n\r\nbody\r\n"


def _client_context() -> ssl.SSLContext:
    return ssl.create_default_context(
        cafile=str(TLS_FIXTURES / "starttls-cert.pem")
    )


def _server_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        TLS_FIXTURES / "starttls-cert.pem", TLS_FIXTURES / "starttls-key.pem"
    )
    return context


def _shutdown_peer(peer: socket.socket) -> None:
    # Cleanup must wake a failed test's worker even when it has no timeout.
    try:
        socket.socket.shutdown(peer, socket.SHUT_RDWR)
    except OSError:
        pass


def _pause_after_status(
    monkeypatch: pytest.MonkeyPatch, target: object, method: str, code: int
) -> Pause:
    pause = Pause()
    receive_status = getattr(target, method)

    def receive(*args, **kwargs) -> StatusResponse:
        response = receive_status(*args, **kwargs)
        if response.code == code:
            pause()
        return response

    monkeypatch.setattr(target, method, receive)
    return pause


def _assert_aborted(connection: Connection, client: socket.socket) -> None:
    assert connection.closed
    assert not connection.authenticated
    assert connection.selected_group is None
    assert connection.current_article is None
    assert client.fileno() == -1
    with pytest.raises(ConnectionAbortedError):
        connection.capabilities()


@pytest.mark.parametrize("response_code", [381, 281, 481])
def test_abort_after_user_reply_does_not_send_pass_or_publish_authentication(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
    response_code: int,
) -> None:
    # RFC 4643 section 2.3: only 381 authorizes the next AUTHINFO PASS step.
    client, peer = socket_pair
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    # Pause after the shared command path has accepted the response, so the
    # authentication transition itself must observe the subsequent abort.
    pause = _pause_after_status(monkeypatch, connection, "_send_command_line", response_code)
    aborter = None
    worker = Worker(
        lambda: connection.authenticate(
            "synthetic-user", "synthetic-password", allow_insecure=True
        )
    )
    try:
        assert_received_prefix(peer, b"AUTHINFO USER synthetic-user\r\n")
        peer.sendall(f"{response_code} synthetic response\r\n".encode())
        pause.wait()
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        assert connection.closed
        assert not connection.authenticated
        pause.release.set()
        assert isinstance(worker.error(), ConnectionAbortedError)
        _assert_aborted(connection, client)
        assert_received_exact(peer, b"")
    finally:
        pause.release.set()
        _shutdown_peer(peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


def test_abort_after_pass_success_cannot_publish_authenticated_session(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    pause = _pause_after_status(monkeypatch, connection, "_send_command_line", 281)
    aborter = None
    worker = Worker(
        lambda: connection.authenticate(
            "synthetic-user", "synthetic-password", allow_insecure=True
        )
    )
    try:
        assert_received_prefix(peer, b"AUTHINFO USER synthetic-user\r\n")
        peer.sendall(b"381 continue\r\n")
        assert_received_prefix(peer, b"AUTHINFO PASS synthetic-password\r\n")
        peer.sendall(b"281 accepted\r\n")
        pause.wait()
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        pause.release.set()
        assert isinstance(worker.error(), ConnectionAbortedError)
        _assert_aborted(connection, client)
        assert_received_exact(peer, b"")
    finally:
        pause.release.set()
        _shutdown_peer(peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


@pytest.mark.parametrize("stage", ["initial", "continuation", "final", "completed"])
def test_abort_post_preserves_transmission_uncertainty(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
    stage: str,
) -> None:
    # RFC 3977 section 6.3.1 separates continuation from article transmission;
    # interruption after writing cannot establish whether the peer accepted it.
    client, peer = socket_pair
    client.settimeout(30)
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    pause = None
    if stage == "continuation":
        pause = _pause_after_status(monkeypatch, connection, "_send_command_line", 340)
    elif stage == "completed":
        pause = _pause_after_status(
            monkeypatch, connection_module, "_receive_status_response", 240
        )
    aborter = None
    worker = Worker(lambda: connection.post(ARTICLE))
    try:
        assert_received_prefix(peer, b"POST\r\n")
        if stage != "initial":
            peer.sendall(b"340 continue\r\n")
        if stage in ("final", "completed"):
            assert_received_prefix(peer, ARTICLE + b".\r\n")
        if stage == "completed":
            peer.sendall(b"240 accepted\r\n")
        if pause is not None:
            pause.wait()
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        assert connection.closed
        if pause is not None:
            pause.release.set()
        error = worker.error(timeout=2)
        assert isinstance(error, PostError)
        assert isinstance(error.__cause__, ConnectionAbortedError)
        assert error.transmission_may_have_begun is (stage in ("final", "completed"))
        _assert_aborted(connection, client)
        assert_received_exact(peer, b"")
    finally:
        if pause is not None:
            pause.release.set()
        _shutdown_peer(peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


def test_abort_wakes_post_when_peer_stops_reading_article(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    client.settimeout(None)
    client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    write_blocked = threading.Event()
    sendall = socket.socket.sendall

    def send(sock: socket.socket, data, *args, **kwargs) -> None:
        if sock is client and not select.select([], [sock], [], 0)[1]:
            # The real socket is not writable before this actual write.
            write_blocked.set()
        sendall(sock, data, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "sendall", send)
    article = b"Subject: synthetic blocked post\r\n\r\n" + b"x" * 998 + b"\r\n"
    article += (b"x" * 998 + b"\r\n") * 16384
    aborter = None
    worker = Worker(lambda: connection.post(article))
    try:
        assert_received_prefix(peer, b"POST\r\n")
        peer.sendall(b"340 continue\r\n")
        assert write_blocked.wait(TEST_SOCKET_TIMEOUT)
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        error = worker.error(timeout=2)
        assert isinstance(error, PostError)
        assert isinstance(error.__cause__, ConnectionAbortedError)
        assert error.transmission_may_have_begun
        _assert_aborted(connection, client)
    finally:
        _shutdown_peer(peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


@pytest.mark.parametrize("timeout", [None, 30.0])
def test_abort_wakes_real_tls_read_and_closes_wrapped_transport(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
    timeout: float | None,
) -> None:
    _client, peer = socket_pair
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    server_context = _server_context()

    def negotiate() -> ssl.SSLSocket:
        assert_received_prefix(peer, b"STARTTLS\r\n")
        peer.sendall(b"382 begin TLS\r\n")
        return server_context.wrap_socket(peer, server_side=True)

    server = Worker(negotiate)
    connection.starttls(_client_context())
    tls_peer = server.join()
    tls_client = connection._socket
    assert isinstance(tls_client, ssl.SSLSocket)
    tls_client.settimeout(timeout)
    reading = threading.Event()
    recv = ssl.SSLSocket.recv

    def receive(sock: ssl.SSLSocket, *args, **kwargs) -> bytes:
        if sock is tls_client:
            reading.set()
        return recv(sock, *args, **kwargs)

    def unsafe_shutdown(*args, **kwargs) -> None:
        pytest.fail("abort must not mutate SSLSocket's SSL state via its shutdown")

    monkeypatch.setattr(ssl.SSLSocket, "recv", receive)
    monkeypatch.setattr(tls_client, "shutdown", unsafe_shutdown)
    aborter = None
    worker = Worker(connection.capabilities)
    try:
        assert_received_prefix(tls_peer, b"CAPABILITIES\r\n")
        assert reading.wait(TEST_SOCKET_TIMEOUT)
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        assert isinstance(worker.error(timeout=2), ConnectionAbortedError)
        _assert_aborted(connection, tls_client)
    finally:
        _shutdown_peer(tls_peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        tls_peer.close()
        connection.close()


@pytest.mark.parametrize("timeout", [None, 30.0])
def test_abort_wakes_stalled_starttls_handshake(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
    timeout: float | None,
) -> None:
    client, peer = socket_pair
    client.settimeout(timeout)
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    context = _client_context()
    wrap = context.wrap_socket
    wrapped: list[ssl.SSLSocket] = []

    def wrap_socket(*args, **kwargs) -> ssl.SSLSocket:
        tls_socket = wrap(*args, **kwargs)
        wrapped.append(tls_socket)
        return tls_socket

    monkeypatch.setattr(context, "wrap_socket", wrap_socket)
    aborter = None
    worker = Worker(lambda: connection.starttls(context))
    try:
        assert_received_prefix(peer, b"STARTTLS\r\n")
        peer.sendall(b"382 begin TLS\r\n")
        # ClientHello proves real TLS I/O has begun; the peer supplies no reply.
        assert peer.recv(1)
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        assert isinstance(worker.error(timeout=2), ConnectionAbortedError)
        assert len(wrapped) == 1
        _assert_aborted(connection, wrapped[0])
        assert client.fileno() == -1  # Detached raw socket is not the live owner.
    finally:
        _shutdown_peer(peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


def test_abort_during_starttls_socket_handoff_cannot_miss_live_socket(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    context = _client_context()
    wrap = context.wrap_socket
    wrapped: list[ssl.SSLSocket] = []
    handoff = Pause()
    abort_waiting = threading.Event()
    original_lock = connection._lifecycle_lock
    original_shutdown = socket.socket.shutdown
    shutdowns: list[tuple[socket.socket, int]] = []

    class ObservedLock:
        def __enter__(self) -> None:
            if not original_lock.acquire(blocking=False):
                abort_waiting.set()
                original_lock.acquire()

        def __exit__(self, *exc: object) -> None:
            original_lock.release()

    def wrap_socket(*args, **kwargs) -> ssl.SSLSocket:
        tls_socket = wrap(*args, **kwargs)
        wrapped.append(tls_socket)
        handoff()
        return tls_socket

    def shutdown(sock: socket.socket, how: int) -> None:
        shutdowns.append((sock, how))
        original_shutdown(sock, how)

    monkeypatch.setattr(connection, "_lifecycle_lock", ObservedLock())
    monkeypatch.setattr(context, "wrap_socket", wrap_socket)
    monkeypatch.setattr(socket.socket, "shutdown", shutdown)
    worker = Worker(lambda: connection.starttls(context))
    aborter = None

    try:
        assert_received_prefix(peer, b"STARTTLS\r\n")
        peer.sendall(b"382 begin TLS\r\n")
        handoff.wait()
        assert client.fileno() == -1
        assert wrapped[0].fileno() != -1
        # The controller must reach the contended lock while the raw socket
        # is detached and the owner has not yet published its replacement.
        aborter = Worker(connection.abort)
        assert abort_waiting.wait(TEST_SOCKET_TIMEOUT), "abort did not contend for handoff"
        handoff.release.set()
        aborter.join(timeout=2)
        assert shutdowns == [(wrapped[0], socket.SHUT_RDWR)]
        assert isinstance(worker.error(timeout=2), ConnectionAbortedError)
        _assert_aborted(connection, wrapped[0])
    finally:
        handoff.release.set()
        _shutdown_peer(peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


def test_abort_after_tls_handshake_cannot_publish_usable_connection(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, peer = socket_pair
    peer.sendall(b"200 ready\r\n")
    connection = connect("news.example")
    context = _server_context()
    completed = Pause()
    handshake = ssl.SSLSocket.do_handshake
    wrapped: list[ssl.SSLSocket] = []

    def do_handshake(sock: ssl.SSLSocket, *args, **kwargs) -> None:
        handshake(sock, *args, **kwargs)
        if not sock.server_side:
            wrapped.append(sock)
            completed()

    monkeypatch.setattr(ssl.SSLSocket, "do_handshake", do_handshake)

    def negotiate() -> ssl.SSLSocket:
        assert_received_prefix(peer, b"STARTTLS\r\n")
        peer.sendall(b"382 begin TLS\r\n")
        return context.wrap_socket(peer, server_side=True)

    server = Worker(negotiate)
    aborter = None
    worker = Worker(lambda: connection.starttls(_client_context()))
    tls_peer = None
    try:
        completed.wait()
        tls_peer = server.join()
        aborter = Worker(connection.abort)
        aborter.join(timeout=2)
        assert connection.closed
        completed.release.set()
        assert isinstance(worker.error(), ConnectionAbortedError)
        _assert_aborted(connection, wrapped[0])
        assert not connection._tls_active
    finally:
        completed.release.set()
        _shutdown_peer(tls_peer if tls_peer is not None else peer)
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        server.thread.join(TEST_SOCKET_TIMEOUT)
        if aborter is not None:
            aborter.thread.join(TEST_SOCKET_TIMEOUT)
        if tls_peer is not None:
            tls_peer.close()
        connection.close()


def test_abort_during_tls_quit_shutdown_wins_before_result_publication(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    _client, peer = socket_pair
    server_context = _server_context()

    def negotiate() -> ssl.SSLSocket:
        tls_peer = server_context.wrap_socket(peer, server_side=True)
        tls_peer.sendall(b"200 ready\r\n")
        return tls_peer

    server = Worker(negotiate)
    with connect_tls("news.example", port=119, context=_client_context()) as connection:
        tls_client = connection._socket
        assert isinstance(tls_client, ssl.SSLSocket)
        unwrap = tls_client.unwrap
        shutdown = Pause()

        def paused_unwrap() -> socket.socket:
            shutdown()
            return unwrap()

        monkeypatch.setattr(tls_client, "unwrap", paused_unwrap)
        with server.join() as tls_peer:
            owner = Worker(connection.quit)
            aborter = None
            try:
                assert_received_prefix(tls_peer, b"QUIT\r\n")
                tls_peer.sendall(b"205 closing connection\r\n")
                shutdown.wait()
                aborter = Worker(connection.abort)
                aborter.join(timeout=2)
                assert connection.closed
                shutdown.release.set()
                assert isinstance(owner.error(), ConnectionAbortedError)
                _assert_aborted(connection, tls_client)
            finally:
                shutdown.release.set()
                _shutdown_peer(tls_peer)
                owner.thread.join(TEST_SOCKET_TIMEOUT)
                if aborter is not None:
                    aborter.thread.join(TEST_SOCKET_TIMEOUT)
