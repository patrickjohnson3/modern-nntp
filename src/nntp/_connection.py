"""Blocking NNTP connection handling."""

import socket
from types import TracebackType

from ._response import (
    _MAX_STATUS_LINE_OCTETS,
    _UTF8_BOM,
    StatusResponse,
    parse_status_line,
)

_DEFAULT_PORT = 119
_MAX_COMMAND_LINE_OCTETS = 512
_MAX_COMMAND_ARGUMENTS_OCTETS = 497


class ProtocolError(Exception):
    """The server violated NNTP framing or response requirements."""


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

    def command(self, keyword: str, *arguments: str) -> StatusResponse:
        """Send one command and receive its initial response line."""
        command_line = _encode_command(keyword, arguments)
        sock = self._socket
        if sock is None:
            raise ConnectionError("connection is closed")

        try:
            sock.sendall(command_line)
            response = _receive_status_response(sock)
        except BaseException:
            self.close()
            raise

        # RFC 3977 section 3.2.1 requires the server to close after 400.
        if response.code == 400:
            self.close()
        return response

    def read_multiline(self) -> bytes:
        """Read and dot-unstuff one complete multiline response body."""
        sock = self._socket
        if sock is None:
            raise ConnectionError("connection is closed")

        try:
            return _receive_multiline_body(sock)
        except BaseException:
            self.close()
            raise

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
        greeting = _receive_status_response(sock)

        # RFC 3977 section 5.1 permits only these four greeting codes.
        if greeting.code in (200, 201):
            return Connection(sock, greeting)
        if greeting.code in (400, 502):
            raise GreetingRejected(greeting)
        raise ProtocolError(f"unexpected initial greeting status {greeting.code}")
    except BaseException:
        sock.close()
        raise


def _encode_command(keyword: str, arguments: tuple[str, ...]) -> bytes:
    if not isinstance(keyword, str):
        raise TypeError("command keyword must be str")
    try:
        keyword_octets = keyword.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("command keyword must be ASCII") from None

    if (
        len(keyword_octets) < 3
        or not _is_ascii_letter(keyword_octets[0])
        or any(
            not (
                _is_ascii_letter(octet)
                or 0x30 <= octet <= 0x39
                or octet in (0x2D, 0x2E)
            )
            for octet in keyword_octets
        )
    ):
        raise ValueError("command keyword has invalid syntax")

    argument_octets = []
    for argument in arguments:
        if not isinstance(argument, str):
            raise TypeError("command arguments must be str")
        try:
            encoded = argument.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("command argument must be valid UTF-8") from None
        if not encoded:
            raise ValueError("command argument must not be empty")
        if _UTF8_BOM in encoded:
            raise ValueError("command argument must not contain a UTF-8 byte order mark")
        if any(octet <= 0x20 or octet == 0x7F for octet in encoded):
            raise ValueError("command argument contains an invalid octet")
        argument_octets.append(encoded)

    # RFC 3977 section 3.1 limits both the arguments and complete command line.
    encoded_arguments = b" ".join(argument_octets)
    if len(encoded_arguments) > _MAX_COMMAND_ARGUMENTS_OCTETS:
        raise ValueError("command arguments exceed 497 octets")

    command_line = keyword_octets
    if encoded_arguments:
        command_line += b" " + encoded_arguments
    command_line += b"\r\n"
    if len(command_line) > _MAX_COMMAND_LINE_OCTETS:
        raise ValueError("command line exceeds 512 octets")
    return command_line


def _is_ascii_letter(octet: int) -> bool:
    return 0x41 <= octet <= 0x5A or 0x61 <= octet <= 0x7A


def _receive_status_response(sock: socket.socket) -> StatusResponse:
    # RFC 3977 section 3.1 includes CRLF in this 512-octet limit.
    line = _read_line(sock, _MAX_STATUS_LINE_OCTETS)
    try:
        return parse_status_line(line)
    except ValueError as exc:
        raise ProtocolError("invalid response line") from exc


def _receive_multiline_body(sock: socket.socket) -> bytes:
    # RFC 3977 section 3.1.1 defines dot-stuffing and the exact terminator,
    # and explicitly places no generic length limit on multiline data lines.
    body = bytearray()
    while True:
        line = _read_line(sock)
        if not line.endswith(b"\r\n"):
            raise ProtocolError("multiline data line must end with CRLF")

        content = line[:-2]
        if b"\x00" in content or b"\r" in content or b"\n" in content:
            raise ProtocolError("multiline data line contains a forbidden octet")
        if line == b".\r\n":
            return bytes(body)
        if line.startswith(b"."):
            line = line[1:]
        body.extend(line)


def _read_line(sock: socket.socket, max_octets: int | None = None) -> bytes:
    line = bytearray()
    while max_octets is None or len(line) < max_octets:
        octet = sock.recv(1)
        if not octet:
            raise ConnectionError("connection closed before complete response line")
        line.extend(octet)
        if octet == b"\n":
            return bytes(line)

    raise ProtocolError(f"response line is not terminated within {max_octets} octets")
