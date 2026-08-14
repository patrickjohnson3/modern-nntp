"""Blocking NNTP connection handling."""

import socket
from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class ActiveGroup:
    """One entry from an NNTP active newsgroup list."""

    name: bytes
    high: int
    low: int
    status: bytes


@dataclass(frozen=True, slots=True)
class GroupSelection:
    """Summary returned after successfully selecting a newsgroup."""

    name: bytes
    estimated_count: int
    low: int
    high: int


class Connection:
    """An established NNTP connection."""

    def __init__(self, sock: socket.socket, greeting: StatusResponse) -> None:
        self._socket: socket.socket | None = sock
        self.greeting = greeting
        self.selected_group: GroupSelection | None = None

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

    def capabilities(
        self,
    ) -> tuple[StatusResponse, dict[bytes, tuple[bytes, ...]]]:
        """Request and parse the server's current capability list."""
        response = self.command("CAPABILITIES")
        if response.code != 101:
            return response, {}

        body = self.read_multiline()
        return response, _parse_capability_list(body)

    def list_active(self) -> tuple[StatusResponse, tuple[ActiveGroup, ...]]:
        """Request and parse the server's active newsgroup list."""
        response = self.command("LIST", "ACTIVE")
        if response.code != 215:
            return response, ()

        body = self.read_multiline()
        return response, _parse_active_group_list(body)

    def group(self, name: str) -> tuple[StatusResponse, GroupSelection | None]:
        """Select a newsgroup and return its server-reported summary."""
        if not isinstance(name, str):
            raise TypeError("newsgroup name must be str")
        try:
            encoded_name = name.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("newsgroup name must be valid UTF-8") from None
        if not _is_newsgroup_name(encoded_name):
            raise ValueError("newsgroup name has invalid syntax")

        response = self.command("GROUP", name)
        if response.code != 211:
            return response, None

        try:
            selection = _parse_group_selection(response.remainder)
        except ProtocolError:
            # RFC 3977 section 6.1.1 says 211 changes server-side selection.
            # An invalid 211 would leave local state unknowably out of sync.
            self.close()
            raise

        self.selected_group = selection
        return response, selection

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
        self.selected_group = None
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

    if not _is_keyword(keyword_octets):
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


def _is_keyword(value: bytes) -> bool:
    return (
        len(value) >= 3
        and _is_ascii_letter(value[0])
        and all(
            _is_ascii_letter(octet)
            or 0x30 <= octet <= 0x39
            or octet in (0x2D, 0x2E)
            for octet in value
        )
    )


def _parse_capability_list(body: bytes) -> dict[bytes, tuple[bytes, ...]]:
    # RFC 3977 sections 3.3.1, 5.2.2, 9.4.3, 9.5, and 9.8 define this
    # grammar. Names are keywords; argument tokens remain opaque bytes.
    capabilities: dict[bytes, tuple[bytes, ...]] = {}
    lines = () if not body else body[:-2].split(b"\r\n")

    for line in lines:
        if not line:
            raise ProtocolError("capability list contains an empty line")

        # Non-letter prefixes are reserved for future specifications. Clients
        # must ignore lines they do not understand (RFC 3977 section 3.3.1).
        if not _is_ascii_letter(line[0]):
            continue
        if line[-1] in (0x20, 0x09):
            raise ProtocolError("capability line has trailing whitespace")

        tokens = tuple(
            token for token in line.replace(b"\t", b" ").split(b" ") if token
        )
        label = tokens[0]
        arguments = tokens[1:]
        if not _is_keyword(label):
            raise ProtocolError("capability label has invalid syntax")
        if any(not _is_token(argument) for argument in arguments):
            raise ProtocolError("capability argument has invalid syntax")

        normalized_label = label.upper()
        if not capabilities and normalized_label != b"VERSION":
            raise ProtocolError("VERSION must be the first capability")
        if normalized_label in capabilities:
            raise ProtocolError("capability list contains a duplicate label")
        if normalized_label == b"VERSION" and not _are_version_arguments(arguments):
            raise ProtocolError("VERSION capability has invalid arguments")

        capabilities[normalized_label] = arguments

    if b"VERSION" not in capabilities:
        raise ProtocolError("capability list does not contain VERSION")
    return capabilities


def _parse_active_group_list(body: bytes) -> tuple[ActiveGroup, ...]:
    # RFC 3977 sections 6.1.1, 7.6.3, and 9.8 define the four fields,
    # water-mark constraints, and grammar. RFC 6048 section 3.1 adds x, j,
    # and =newsgroup-name statuses.
    groups: list[ActiveGroup] = []
    lines = () if not body else body[:-2].split(b"\r\n")

    for line in lines:
        if not line or line[0] == 0x20 or line[-1] == 0x20:
            raise ProtocolError("active-list line has invalid field separation")
        if b"\t" in line:
            raise ProtocolError("active-list fields must be separated by spaces")

        fields = tuple(field for field in line.split(b" ") if field)
        if len(fields) != 4:
            raise ProtocolError("active-list line must contain four fields")
        name, high_octets, low_octets, status = fields

        if not _is_newsgroup_name(name):
            raise ProtocolError("active-list group name has invalid syntax")
        high = _parse_article_number(high_octets)
        low = _parse_article_number(low_octets)
        if high < low and high + 1 != low:
            raise ProtocolError("active-list water marks have invalid ordering")
        if not _is_token(status) or (
            status.startswith(b"=") and not _is_newsgroup_name(status[1:])
        ):
            raise ProtocolError("active-list status has invalid syntax")

        groups.append(ActiveGroup(name=name, high=high, low=low, status=status))

    return tuple(groups)


def _parse_group_selection(remainder: bytes) -> GroupSelection:
    # RFC 3977 sections 6.1.1 and 9.4.2 require four response arguments.
    # Anything after the fourth separating space is trailing commentary.
    fields = remainder.split(b" ", 4)
    if len(fields) < 4:
        raise ProtocolError("GROUP response must contain four arguments")

    estimated_octets, low_octets, high_octets, name = fields[:4]
    estimated_count = _parse_article_number(estimated_octets)
    low = _parse_article_number(low_octets)
    high = _parse_article_number(high_octets)
    if not _is_newsgroup_name(name):
        raise ProtocolError("GROUP response group name has invalid syntax")

    if high < low:
        if estimated_count != 0 or high + 1 != low:
            raise ProtocolError("GROUP response has invalid empty-group values")
    elif estimated_count > high - low + 1:
        raise ProtocolError("GROUP estimated count exceeds its water-mark range")

    return GroupSelection(
        name=name,
        estimated_count=estimated_count,
        low=low,
        high=high,
    )


def _parse_article_number(value: bytes) -> int:
    if not 1 <= len(value) <= 16 or not all(
        0x30 <= octet <= 0x39 for octet in value
    ):
        raise ProtocolError("article number has invalid syntax")
    return int(value)


def _is_newsgroup_name(value: bytes) -> bool:
    if not value or _UTF8_BOM in value:
        return False
    if any(
        octet < 0x80
        and not (
            0x22 <= octet <= 0x29
            or octet == 0x2B
            or 0x2D <= octet <= 0x3E
            or 0x40 <= octet <= 0x5A
            or 0x5E <= octet <= 0x7E
        )
        for octet in value
    ):
        return False
    try:
        value.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _is_token(token: bytes) -> bool:
    if (
        not token
        or _UTF8_BOM in token
        or any(octet <= 0x20 or octet == 0x7F for octet in token)
    ):
        return False
    try:
        token.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _are_version_arguments(arguments: tuple[bytes, ...]) -> bool:
    return bool(arguments) and all(
        1 <= len(argument) <= 6
        and argument[0] != 0x30
        and all(0x30 <= octet <= 0x39 for octet in argument)
        for argument in arguments
    )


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
