import gc
import socket
import threading
import weakref
from collections.abc import Iterator

import pytest

import nntp._connection as connection_module
from nntp import Connection, GroupSelection, StatusResponse, connect
from tests._abort_helpers import Pause, Worker
from tests._socket_helpers import (
    TEST_SOCKET_TIMEOUT,
    assert_received_exact,
    assert_received_prefix,
    make_socket_pair,
)


def _release_worker(
    worker: Worker[object],
    connection: Connection,
    peer: socket.socket,
    controller: Worker[None] | None = None,
) -> None:
    # A broken abort must not strand a non-daemon worker, even with timeout=None.
    try:
        peer.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    worker.thread.join(TEST_SOCKET_TIMEOUT)
    if controller is not None:
        controller.thread.join(TEST_SOCKET_TIMEOUT)
        assert not controller.thread.is_alive(), "abort survived peer shutdown"
    connection.close()
    assert not worker.thread.is_alive(), "worker survived peer shutdown"


@pytest.fixture(params=["socketpair", "tcp"])
def abort_transport(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[socket.socket, socket.socket]]:
    if request.param == "socketpair":
        client, peer = make_socket_pair()
    else:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            client = socket.create_connection(
                listener.getsockname(), timeout=TEST_SOCKET_TIMEOUT
            )
            peer, _address = listener.accept()
            peer.settimeout(TEST_SOCKET_TIMEOUT)

    def create_connection(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        assert address == ("news.example", 119)
        assert timeout is None
        return client

    monkeypatch.setattr(connection_module.socket, "create_connection", create_connection)
    try:
        yield client, peer
    finally:
        client.close()
        peer.close()


def _observe_next_recv(
    monkeypatch: pytest.MonkeyPatch, client: socket.socket
) -> threading.Event:
    receiving = threading.Event()
    original_recv = socket.socket.recv

    def recv(sock: socket.socket, size: int, flags: int = 0) -> bytes:
        if sock is client:
            receiving.set()
        # This is the actual blocking syscall, with no cancellation shortcut.
        return original_recv(sock, size, flags)

    monkeypatch.setattr(socket.socket, "recv", recv)
    return receiving


def _coalesce_queued_response(
    monkeypatch: pytest.MonkeyPatch, client: socket.socket, octets: int
) -> None:
    """Make the test's preloaded response available as one read when it fits."""
    original_recv = socket.socket.recv
    remaining = octets

    def recv(sock: socket.socket, size: int, flags: int = 0) -> bytes:
        nonlocal remaining
        if sock is not client or not remaining:
            return original_recv(sock, size, flags)

        wanted = min(size, remaining)
        data = bytearray()
        while len(data) < wanted:
            chunk = original_recv(sock, wanted - len(data), flags)
            if not chunk:
                break
            data.extend(chunk)
        remaining -= len(data)
        return bytes(data)

    monkeypatch.setattr(socket.socket, "recv", recv)


@pytest.mark.parametrize("timeout", [None, 30.0])
@pytest.mark.parametrize("command", ["group", "quit"])
def test_abort_wakes_real_plaintext_read_and_owner_releases_socket(
    abort_transport: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    timeout: float | None,
    command: str,
) -> None:
    client, peer = abort_transport
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    client.settimeout(timeout)
    receiving = _observe_next_recv(monkeypatch, client)
    operation = (
        (lambda: connection.group("example.group"))
        if command == "group"
        else connection.quit
    )
    worker = Worker(operation)
    controller: Worker[None] | None = None
    try:
        expected = b"GROUP example.group\r\n" if command == "group" else b"QUIT\r\n"
        assert_received_prefix(peer, expected)
        assert receiving.wait(TEST_SOCKET_TIMEOUT)

        controller = Worker(connection.abort)
        assert controller.join(timeout=2.0) is None

        assert connection.closed is True
        # Five seconds is deliberately far below the configured 30-second
        # timeout, and also bounds the test with an unlimited socket timeout.
        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.selected_group is None
        assert connection.current_article is None
        assert client.fileno() == -1
        with pytest.raises(ConnectionAbortedError):
            connection.capabilities()
        assert_received_exact(peer, b"")
    finally:
        _release_worker(worker, connection, peer, controller)


def test_abort_is_terminal_and_idempotent_without_performing_owner_cleanup(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(
        b"200 server ready\r\n"
        b"281 authenticated\r\n"
        b"211 1 7 7 example.group\r\n"
    )
    connection = connect("news.example")
    assert connection.authenticate(b"synthetic-user", allow_insecure=True).code == 281
    assert connection.authenticated is True
    connection.group("example.group")
    selection = connection._selected_group

    Worker(connection.abort).join()
    assert connection.authenticated is False
    connection.abort()

    assert connection.closed is True
    assert connection.selected_group is None
    assert connection.current_article is None
    assert connection.authenticated is False

    # The controller hides stale state but leaves cleanup to the owner.
    assert connection._selected_group is selection
    assert client.fileno() != -1
    connection.close()
    connection.close()
    connection.abort()
    assert client.fileno() == -1
    assert connection._selected_group is None
    assert_received_exact(
        peer, b"AUTHINFO USER synthetic-user\r\nGROUP example.group\r\n"
    )


def test_abort_after_normal_close_is_harmless(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    connection.close()

    Worker(connection.abort).join()
    connection.abort()

    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionError):
        connection.capabilities()
    assert_received_exact(peer, b"")


@pytest.mark.parametrize("partial_line", [b"", b"unfinished line"])
def test_abort_during_article_read_never_returns_a_successful_prefix(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    partial_line: bytes,
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    peer.sendall(b"222 0 <article@example>\r\nfirst line\r\n" + partial_line)
    _response, _identity, content = connection.body("<article@example>")
    assert content is not None
    assert next(content) == b"first line\r\n"
    receiving = _observe_next_recv(monkeypatch, client)
    worker = Worker(lambda: tuple(content))
    controller: Worker[None] | None = None
    try:
        assert receiving.wait(TEST_SOCKET_TIMEOUT)

        controller = Worker(connection.abort)
        controller.join(timeout=2.0)

        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.closed is True
        assert client.fileno() == -1
        for _ in range(2):
            with pytest.raises(ConnectionAbortedError):
                next(content)
        assert_received_exact(peer, b"BODY <article@example>\r\n")
    finally:
        _release_worker(worker, connection, peer, controller)


@pytest.mark.parametrize("consumed_lines", [0, 1, 2])
def test_abort_preserves_parser_ownership_and_rejects_buffered_article_completion(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    consumed_lines: int,
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    response = b"222 0 <article@example>\r\nfirst\r\nsecond\r\n.\r\n"
    peer.sendall(response)
    _coalesce_queued_response(monkeypatch, client, len(response))
    _response, _identity, content = connection.body("<article@example>")
    assert content is not None
    for _ in range(consumed_lines):
        next(content)
    parser = content._lines
    buffered = bytes(connection._receive_buffer)
    assert buffered.endswith(b".\r\n")

    Worker(connection.abort).join()

    # Only the owning thread may touch parser/generator state. A terminator
    # already in memory does not let unfinished content report normal EOF.
    assert content._lines is parser
    assert content._complete is False
    assert connection._article_content is content
    assert bytes(connection._receive_buffer) == buffered
    assert client.fileno() != -1
    with pytest.raises(ConnectionAbortedError):
        next(content)
    assert connection.closed is True
    assert client.fileno() == -1
    with pytest.raises(ConnectionAbortedError):
        next(content)
    assert_received_exact(peer, b"BODY <article@example>\r\n")


def test_completed_article_keeps_normal_exhaustion_after_abort(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    peer.sendall(b"222 0 <article@example>\r\nline\r\n.\r\n")
    _response, _identity, content = connection.body("<article@example>")
    assert content is not None
    assert tuple(content) == (b"line\r\n",)

    Worker(connection.abort).join()

    with pytest.raises(StopIteration):
        next(content)
    connection.close()
    assert client.fileno() == -1
    assert_received_exact(peer, b"BODY <article@example>\r\n")


@pytest.mark.parametrize("boundary", ["line", "terminator"])
def test_abort_between_framing_and_article_publication_cannot_yield_or_finish(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    framed = Pause()
    original_lines = connection_module._iter_multiline_lines

    def lines(
        sock: socket.socket, receive_buffer: bytearray, **limits: int | None
    ) -> Iterator[bytes]:
        for line in original_lines(sock, receive_buffer, **limits):
            if boundary == "line":
                framed()
            yield line
        if boundary == "terminator":
            framed()

    monkeypatch.setattr(connection_module, "_iter_multiline_lines", lines)
    peer.sendall(b"222 0 <article@example>\r\nline\r\n")
    if boundary == "terminator":
        peer.sendall(b".\r\n")
    _response, _identity, content = connection.body("<article@example>")
    assert content is not None
    if boundary == "terminator":
        assert next(content) == b"line\r\n"
    worker = Worker(lambda: next(content))
    controller: Worker[None] | None = None
    try:
        framed.wait()

        controller = Worker(connection.abort)
        controller.join(timeout=2.0)
        framed.release.set()

        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.closed is True
        assert client.fileno() == -1
        with pytest.raises(ConnectionAbortedError):
            next(content)
        assert_received_exact(peer, b"BODY <article@example>\r\n")
    finally:
        framed.release.set()
        _release_worker(worker, connection, peer, controller)


def test_abort_before_group_commit_cannot_publish_selection_or_success(
    socket_pair: tuple[socket.socket, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    peer.sendall(b"211 1 7 7 example.group\r\n")
    parsed = Pause()
    original_parse = connection_module._parse_group_selection

    def parse_group(remainder: bytes) -> GroupSelection:
        selection = original_parse(remainder)
        parsed()
        return selection

    monkeypatch.setattr(connection_module, "_parse_group_selection", parse_group)
    worker = Worker(lambda: connection.group("example.group"))
    controller: Worker[None] | None = None
    try:
        parsed.wait()

        controller = Worker(connection.abort)
        controller.join(timeout=2.0)
        assert connection.closed is True
        parsed.release.set()

        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.selected_group is None
        assert connection._selected_group is None
        assert connection.current_article is None
        assert client.fileno() == -1
        assert_received_exact(peer, b"GROUP example.group\r\n")
    finally:
        parsed.release.set()
        _release_worker(worker, connection, peer, controller)


def test_successful_completion_before_abort_keeps_its_result(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n211 1 7 7 example.group\r\n")
    connection = connect("news.example")
    worker = Worker(lambda: connection.group("example.group"))
    response, selection = worker.join()

    connection.abort()

    assert response == StatusResponse(211, b"1 7 7 example.group")
    assert selection == GroupSelection("example.group", 1, 7, 7)
    assert connection.closed is True
    assert connection.selected_group is None
    connection.close()
    assert client.fileno() == -1
    assert_received_exact(peer, b"GROUP example.group\r\n")


def test_abort_during_eager_parse_rejects_accumulated_and_buffered_results(
    socket_pair: tuple[socket.socket, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    response = b"215 active groups\r\none.group 7 1 y\r\ntwo.group 8 1 n\r\n.\r\n"
    peer.sendall(response)
    _coalesce_queued_response(monkeypatch, client, len(response))
    second_row = Pause()
    original_parse = connection_module._parse_active_group

    def parse_group(line: bytes) -> connection_module.ActiveGroup:
        group = original_parse(line)
        if group.name == "two.group":
            second_row()
        return group

    monkeypatch.setattr(connection_module, "_parse_active_group", parse_group)
    worker = Worker(connection.list_active)
    controller: Worker[None] | None = None
    try:
        second_row.wait()
        assert bytes(connection._receive_buffer) == b".\r\n"

        controller = Worker(connection.abort)
        controller.join(timeout=2.0)
        second_row.release.set()

        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.closed is True
        assert client.fileno() == -1
        assert_received_exact(peer, b"LIST ACTIVE\r\n")
    finally:
        second_row.release.set()
        _release_worker(worker, connection, peer, controller)


@pytest.mark.parametrize("operation", ["close", "quit"])
def test_abort_during_owner_close_does_not_shutdown_a_detached_socket(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    if operation == "quit":
        peer.sendall(b"205 closing connection\r\n")
    closing = Pause()
    original_close = socket.socket.close
    original_shutdown = socket.socket.shutdown
    shutdowns: list[socket.socket] = []

    def close(sock: socket.socket) -> None:
        if sock is client:
            closing()
        original_close(sock)

    def shutdown(sock: socket.socket, how: int) -> None:
        shutdowns.append(sock)
        original_shutdown(sock, how)

    monkeypatch.setattr(socket.socket, "close", close)
    monkeypatch.setattr(socket.socket, "shutdown", shutdown)
    owner = Worker(connection.close if operation == "close" else connection.quit)
    controller: Worker[None] | None = None
    try:
        closing.wait()

        controller = Worker(connection.abort)
        controller.join()

        assert connection.closed is True
        assert shutdowns == []
        closing.release.set()
        result = owner.join()
        if operation == "quit":
            assert result == StatusResponse(205, b"closing connection")
        else:
            assert result is None
        assert client.fileno() == -1
        assert_received_exact(peer, b"QUIT\r\n" if operation == "quit" else b"")
    finally:
        closing.release.set()
        owner.thread.join(TEST_SOCKET_TIMEOUT)
        if controller is not None:
            controller.thread.join(TEST_SOCKET_TIMEOUT)
        connection.close()


def test_owner_close_after_abort_keeps_unfinished_stream_interrupted(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    peer.sendall(b"222 0 <article@example>\r\nline\r\n.\r\n")
    _response, _identity, content = connection.body("<article@example>")
    assert content is not None
    assert next(content) == b"line\r\n"
    parser = weakref.ref(content._lines)

    Worker(connection.abort).join()
    content.close()

    assert connection.closed is True
    assert client.fileno() == -1
    gc.collect()
    assert parser() is None
    with pytest.raises(ConnectionAbortedError):
        next(content)
    assert_received_exact(peer, b"BODY <article@example>\r\n")


def test_abort_during_valid_target_preparation_is_not_reported_as_caller_misuse(
    socket_pair: tuple[socket.socket, socket.socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n211 1 7 7 example.group\r\n")
    connection = connect("news.example")
    connection.group("example.group")
    prepared = Pause()
    original_format = connection_module._format_article_target

    def format_target(target: int | str | None) -> tuple[str | None, str | None]:
        result = original_format(target)
        prepared()
        return result

    monkeypatch.setattr(connection_module, "_format_article_target", format_target)
    worker = Worker(lambda: connection.stat(7))
    controller: Worker[None] | None = None
    try:
        prepared.wait()

        controller = Worker(connection.abort)
        controller.join(timeout=2.0)
        prepared.release.set()

        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.closed is True
        assert client.fileno() == -1
        assert_received_exact(peer, b"GROUP example.group\r\n")
    finally:
        prepared.release.set()
        _release_worker(worker, connection, peer, controller)


@pytest.mark.parametrize(
    ("operation", "parser", "status", "command"),
    [
        ("capabilities", "_parse_capability_list", b"101 capabilities\r\n", b"CAPABILITIES\r\n"),
        ("list_overview_format", "_parse_overview_format", b"215 format\r\n", b"LIST OVERVIEW.FMT\r\n"),
    ],
)
def test_abort_during_materialized_parse_normalizes_failure_and_closes_transport(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    parser: str,
    status: bytes,
    command: bytes,
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    peer.sendall(status + b"invalid\r\n.\r\n")
    parsing = Pause()
    original_parse = getattr(connection_module, parser)

    def parse(body: bytes) -> object:
        parsing()
        return original_parse(body)

    monkeypatch.setattr(connection_module, parser, parse)
    worker = Worker(getattr(connection, operation))
    controller: Worker[None] | None = None
    try:
        parsing.wait()

        controller = Worker(connection.abort)
        controller.join(timeout=2.0)
        parsing.release.set()

        assert isinstance(worker.error(), ConnectionAbortedError)
        assert connection.closed is True
        assert client.fileno() == -1
        assert_received_exact(peer, command)
    finally:
        parsing.release.set()
        _release_worker(worker, connection, peer, controller)


@pytest.mark.parametrize("interruption", [KeyboardInterrupt(), SystemExit()])
def test_abort_does_not_replace_an_independent_base_exception(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
    interruption: BaseException,
) -> None:
    client, peer = socket_pair
    peer.sendall(b"200 server ready\r\n")
    connection = connect("news.example")
    receiving = Pause()
    original_recv = socket.socket.recv

    def recv(sock: socket.socket, size: int, flags: int = 0) -> bytes:
        if sock is client:
            receiving()
            raise interruption
        return original_recv(sock, size, flags)

    monkeypatch.setattr(socket.socket, "recv", recv)
    worker = Worker(lambda: connection.group("example.group"))
    controller: Worker[None] | None = None
    try:
        receiving.wait()
        controller = Worker(connection.abort)
        controller.join(timeout=2.0)
        receiving.release.set()

        assert worker.error() is interruption
        assert connection.closed is True
        assert client.fileno() == -1
        assert_received_exact(peer, b"GROUP example.group\r\n")
    finally:
        receiving.release.set()
        _release_worker(worker, connection, peer, controller)
