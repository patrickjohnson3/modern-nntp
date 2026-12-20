"""Exercise the optional deadline across connection-establishment stages."""

import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import nntp._connection as connection_module
from nntp import Connection, StatusResponse, connect, connect_tls
from tests._abort_helpers import Pause, Worker
from tests._socket_helpers import TEST_SOCKET_TIMEOUT, assert_received_exact


@pytest.fixture
def listener(monkeypatch: pytest.MonkeyPatch) -> Iterator[socket.socket]:
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(TEST_SOCKET_TIMEOUT)

        def resolve(host, port, *args, **kwargs):
            assert host in ("news.example", "wrong.example")
            assert port == server.getsockname()[1]
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", server.getsockname())]

        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        yield server


@pytest.fixture
def tls_peer_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ssl.SSLContext:
    fixtures = Path(__file__).with_name("fixtures")
    certificate = fixtures / "starttls-cert.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, fixtures / "starttls-key.pem")
    return context


@pytest.mark.parametrize("factory", [connect, connect_tls])
@pytest.mark.parametrize(
    ("value", "error"),
    [
        (True, TypeError),
        ("1", TypeError),
        (-1, ValueError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
        (1e100, OverflowError),
        (0, TimeoutError),
    ],
)
def test_invalid_or_expired_deadline_does_not_resolve(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[..., Connection],
    value: object,
    error: type[Exception],
) -> None:
    def unexpected_resolution(*args, **kwargs):
        pytest.fail("invalid or expired deadline attempted name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_resolution)
    with pytest.raises(error):
        factory("news.example", establishment_timeout=value)


@pytest.mark.parametrize("factory", [connect, connect_tls])
def test_deadline_returns_while_dns_is_still_blocked(
    monkeypatch: pytest.MonkeyPatch, factory: Callable[..., Connection]
) -> None:
    blocked = Pause()
    resolvers: list[threading.Thread] = []
    attempts: list[object] = []

    def resolve(*args, **kwargs):
        resolvers.append(threading.current_thread())
        blocked()
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 119))]

    def attempt(sock, address):
        attempts.append(address)
        raise OSError("unexpected connection attempt")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", attempt)
    worker = Worker(lambda: factory("news.example", establishment_timeout=0.5))
    try:
        blocked.wait()
        assert isinstance(worker.error(), TimeoutError)
        assert resolvers[0].daemon
        assert resolvers[0].is_alive()
    finally:
        blocked.release.set()
        worker.thread.join(TEST_SOCKET_TIMEOUT)
        for resolver in resolvers:
            resolver.join(TEST_SOCKET_TIMEOUT)
    assert not worker.thread.is_alive()
    assert all(not resolver.is_alive() for resolver in resolvers)
    assert attempts == []


def test_deadline_preserves_dns_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = socket.gaierror("synthetic resolver failure")

    def resolve(*args, **kwargs):
        raise failure

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(socket.gaierror) as caught:
        connect("news.example", establishment_timeout=2)
    assert caught.value is failure


def test_abandoned_dns_lookup_does_not_keep_python_process_alive() -> None:
    # Use the same package as this test, including when validating an installed
    # wheel from an extracted source archive. Leave the resolver blocked forever.
    source = """
import socket
import sys
import threading

sys.path.insert(0, sys.argv[1])
from nntp import connect

entered = threading.Event()

def resolve(*args, **kwargs):
    entered.set()
    threading.Event().wait()

socket.getaddrinfo = resolve
try:
    connect("news.example", establishment_timeout=0.5)
except TimeoutError:
    assert entered.is_set()
else:
    raise AssertionError("deadline unexpectedly succeeded")
"""
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            source,
            str(Path(connection_module.__file__).parents[1]),
        ],
        check=True,
        timeout=TEST_SOCKET_TIMEOUT,
    )


def test_tcp_address_attempts_share_dns_and_tcp_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    attempts: list[tuple[socket.socket, float | None]] = []

    def resolve(*args, **kwargs):
        nonlocal now
        now += 2
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))
            for port in (119, 120, 121)
        ]

    def attempt(sock, address):
        nonlocal now
        attempts.append((sock, sock.gettimeout()))
        now += 3 if len(attempts) == 1 else 5
        raise OSError("synthetic connection failure")

    monkeypatch.setattr(connection_module, "monotonic", lambda: now)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", attempt)
    with pytest.raises(TimeoutError):
        connect("news.example", timeout=6, establishment_timeout=10)

    # DNS consumes two seconds. Each attempt is limited by both the original
    # timeout and the remaining deadline; the third never gets a fresh budget.
    assert [timeout for _, timeout in attempts] == [6, 5]
    assert all(sock.fileno() == -1 for sock, _ in attempts)


@pytest.mark.parametrize(("timeout", "expected"), [(None, [4, 2]), (3, [3, 2])])
def test_fragmented_greeting_cannot_extend_deadline(
    monkeypatch: pytest.MonkeyPatch,
    timeout: float | None,
    expected: list[int],
) -> None:
    now = 100.0
    sockets: list[socket.socket] = []
    timeouts: list[float | None] = []
    fragments = iter((b"200 ", b"ready\r\n"))

    def resolve(*args, **kwargs):
        nonlocal now
        now += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 119))]

    def attempt(sock, address):
        nonlocal now
        sockets.append(sock)
        now += 1

    def receive(sock, size):
        nonlocal now
        timeouts.append(sock.gettimeout())
        now += 2
        return next(fragments)

    monkeypatch.setattr(connection_module, "monotonic", lambda: now)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", attempt)
    monkeypatch.setattr(socket.socket, "recv", receive)

    # The final fragment completes at the deadline. No accepted Connection
    # may escape, even though all the greeting bytes are now buffered.
    with pytest.raises(TimeoutError):
        connect("news.example", timeout=timeout, establishment_timeout=6)
    assert timeouts == expected
    assert len(sockets) == 1 and sockets[0].fileno() == -1


@pytest.mark.parametrize("timeout", [None, 4.0])
def test_deadline_restores_timeout_after_success(
    listener: socket.socket,
    timeout: float | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = socket.getaddrinfo
    tcp_connect = socket.socket.connect
    refused: list[socket.socket] = []

    def resolve_with_fallback(*args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))
        ] + resolve(*args, **kwargs)

    def attempt(sock, address):
        if address[1] == 0:
            refused.append(sock)
            raise ConnectionRefusedError("synthetic first-address rejection")
        tcp_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", resolve_with_fallback)
    monkeypatch.setattr(socket.socket, "connect", attempt)
    worker = Worker(
        lambda: connect(
            "news.example",
            listener.getsockname()[1],
            timeout=timeout,
            establishment_timeout=2,
        )
    )
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(TEST_SOCKET_TIMEOUT)
        peer.sendall(b"200 ready\r\n101 capabilities follow\r\nVERSION 2\r\n.\r\n")
        with worker.join() as connection:
            assert connection.greeting == StatusResponse(200, b"ready")
            assert connection._socket is not None
            assert connection._socket.gettimeout() == timeout
            response, capabilities = connection.capabilities()
            assert response.code == 101
            assert capabilities == {"VERSION": ("2",)}
        assert_received_exact(peer, b"CAPABILITIES\r\n")
    assert len(refused) == 1 and refused[0].fileno() == -1


def test_deadline_closes_connection_waiting_for_plaintext_greeting(
    listener: socket.socket,
) -> None:
    worker = Worker(
        lambda: connect(
            "news.example",
            listener.getsockname()[1],
            establishment_timeout=1,
        )
    )
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(TEST_SOCKET_TIMEOUT)
        peer.sendall(b"200 incomplete")
        assert isinstance(worker.error(), TimeoutError)
        assert peer.recv(1) == b""


def test_deadline_closes_transport_stalled_in_implicit_tls_handshake(
    listener: socket.socket,
) -> None:
    worker = Worker(
        lambda: connect_tls(
            "news.example",
            listener.getsockname()[1],
            establishment_timeout=1,
        )
    )
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(TEST_SOCKET_TIMEOUT)
        # The client has started TLS. Send no TLS handshake response.
        assert peer.recv(1)
        assert isinstance(worker.error(), TimeoutError)
        while peer.recv(8192):
            pass


def test_deadline_closes_implicit_tls_transport_waiting_for_greeting(
    listener: socket.socket,
    tls_peer_context: ssl.SSLContext,
) -> None:
    worker = Worker(
        lambda: connect_tls(
            "news.example",
            listener.getsockname()[1],
            establishment_timeout=1,
        )
    )
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(TEST_SOCKET_TIMEOUT)
        with tls_peer_context.wrap_socket(peer, server_side=True) as tls_peer:
            tls_peer.sendall(b"200 incomplete")
            assert isinstance(worker.error(), TimeoutError)
            assert tls_peer.recv(1) == b""


def test_deadline_tls_success_retains_original_hostname_and_timeout(
    listener: socket.socket,
    tls_peer_context: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    names: list[str | None] = []
    timeouts: list[float | None] = []
    resolve = socket.getaddrinfo
    handshake = ssl.SSLSocket.do_handshake
    receive = ssl.SSLSocket.recv

    def resolve_with_elapsed_time(*args, **kwargs):
        nonlocal now
        now += 2
        return resolve(*args, **kwargs)

    def handshake_with_elapsed_time(sock, *args, **kwargs):
        nonlocal now
        if not sock.server_side:
            timeouts.append(sock.gettimeout())
        handshake(sock, *args, **kwargs)
        if not sock.server_side:
            now += 1

    def receive_with_timeout(sock, *args, **kwargs):
        if not sock.server_side:
            timeouts.append(sock.gettimeout())
        return receive(sock, *args, **kwargs)

    monkeypatch.setattr(connection_module, "monotonic", lambda: now)
    monkeypatch.setattr(socket, "getaddrinfo", resolve_with_elapsed_time)
    monkeypatch.setattr(ssl.SSLSocket, "do_handshake", handshake_with_elapsed_time)
    monkeypatch.setattr(ssl.SSLSocket, "recv", receive_with_timeout)
    tls_peer_context.set_servername_callback(
        lambda _sock, name, _context: names.append(name)
    )
    worker = Worker(
        lambda: connect_tls(
            "news.example",
            listener.getsockname()[1],
            timeout=4,
            establishment_timeout=5,
        )
    )
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(TEST_SOCKET_TIMEOUT)
        with tls_peer_context.wrap_socket(peer, server_side=True) as tls_peer:
            tls_peer.sendall(b"200 ready\r\n")
            with worker.join() as connection:
                assert connection.greeting.code == 200
                assert connection._socket is not None
                assert connection._socket.gettimeout() == 4
            assert tls_peer.recv(1) == b""
    assert names == ["news.example"]
    assert timeouts == [3, 2]


@pytest.mark.parametrize("wrong_hostname", [True, False], ids=["hostname", "trust"])
def test_deadline_tls_still_rejects_invalid_server_identity(
    listener: socket.socket,
    tls_peer_context: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    recorded_client_tls_sockets: list[ssl.SSLSocket],
    wrong_hostname: bool,
) -> None:
    host = "wrong.example" if wrong_hostname else "news.example"
    if not wrong_hostname:
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "absent.pem"))
    worker = Worker(
        lambda: connect_tls(
            host,
            listener.getsockname()[1],
            establishment_timeout=2,
        )
    )
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(TEST_SOCKET_TIMEOUT)
        with pytest.raises(OSError):
            tls_peer_context.wrap_socket(peer, server_side=True)
        assert isinstance(worker.error(), ssl.SSLCertVerificationError)
        assert len(recorded_client_tls_sockets) == 1
        assert recorded_client_tls_sockets[0].fileno() == -1
