"""Blocking NNTP connection establishment."""

import socket
from types import TracebackType

from ._response import _MAX_STATUS_LINE_OCTETS, StatusResponse, parse_status_line

_DEFAULT_PORT = 119


class ProtocolError(Exception):
    """The server violated NNTP framing or greeting requirements."""


class GreetingRejected(Exception):
    """The server declined to establish an NNTP session."""

    def __init__(self, response: StatusResponse) -> None:
        super().__init__(f"server rejected connection with status {response.code}")
        self.response = response


class Connection:
    """An established NNTP connection."""

    def __init__(self, sock: socket.socket, greeting: StatusResponse) -> None:
        self._socket: socket.socket | None = sock
        self.greeting = greeting

    @property
    def posting_allowed(self) -> bool:
        """Whether the initial greeting permits posting."""
        return self.greeting.code == 200

    def close(self) -> None:
        """Close the connection; repeated calls have no effect."""
        sock = self._socket
        self._socket = None
        if sock is not None:
            sock.close()

    def __enter__(self) -> "Connection":  # noqa: PYI034 -- Python 3.10 lacks Self.
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def connect(
    host: str, port: int = _DEFAULT_PORT, timeout: float | None = None
) -> Connection:
    """Open a blocking TCP connection and validate its initial greeting."""
    sock = socket.create_connection((host, port), timeout)
    try:
        line = _read_greeting_line(sock)
        try:
            greeting = parse_status_line(line)
        except ValueError as exc:
            raise ProtocolError("invalid initial greeting") from exc

        # RFC 3977 section 5.1 permits only these four greeting codes.
        if greeting.code in (200, 201):
            return Connection(sock, greeting)
        if greeting.code in (400, 502):
            raise GreetingRejected(greeting)
        raise ProtocolError(f"unexpected initial greeting status {greeting.code}")
    except BaseException:
        sock.close()
        raise


def _read_greeting_line(sock: socket.socket) -> bytes:
    # RFC 3977 section 3.1 includes the terminating CRLF in this limit.
    line = bytearray()
    while len(line) < _MAX_STATUS_LINE_OCTETS:
        octet = sock.recv(1)
        if not octet:
            raise ConnectionError("connection closed before initial greeting")
        line.extend(octet)
        if octet == b"\n":
            return bytes(line)

    raise ProtocolError("initial greeting is not terminated within 512 octets")
