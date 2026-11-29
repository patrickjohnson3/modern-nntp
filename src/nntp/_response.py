"""NNTP initial response-line parsing."""

from dataclasses import dataclass
from enum import Enum

_MAX_STATUS_LINE_OCTETS = 512
_FORBIDDEN_REMAINDER_OCTETS = frozenset((0x00, 0x0A, 0x0D, 0x7F))
_UTF8_BOM = b"\xef\xbb\xbf"


class ResponseClass(Enum):
    """Broad result indicated by the first digit of an NNTP response code."""

    INFORMATIONAL = 1
    SUCCESS = 2
    CONTINUATION = 3
    COMMAND_FAILURE = 4
    COMMAND_ERROR = 5


@dataclass(frozen=True, slots=True)
class StatusResponse:
    """A parsed NNTP initial response line.

    ``remainder`` is the uninterpreted portion after the status code's
    separating space. Response-specific parsing can later distinguish fixed
    arguments from optional trailing commentary.
    """

    code: int
    remainder: bytes

    @property
    def classification(self) -> ResponseClass:
        """Return the broad result encoded by the response's first digit."""

        return ResponseClass(self.code // 100)


def parse_status_line(line: bytes) -> StatusResponse:
    """Parse one complete NNTP initial response line.

    The framing, length, and generic syntax rules come from RFC 3977
    Sections 3.1, 3.2, 9.4.1, and 9.8.
    """

    if not isinstance(line, bytes):
        raise TypeError("status line must be bytes")
    if len(line) > _MAX_STATUS_LINE_OCTETS:
        raise ValueError("status line exceeds 512 octets")
    if not line.endswith(b"\r\n"):
        raise ValueError("status line must end with CRLF")

    content = line[:-2]
    if len(content) < 3:
        raise ValueError("status line must begin with a three-digit code")

    code_octets = content[:3]
    if not all(0x30 <= octet <= 0x39 for octet in code_octets):
        raise ValueError("status line must begin with a three-digit code")

    code = int(code_octets)
    try:
        ResponseClass(code // 100)
    except ValueError:
        raise ValueError("response code has an unknown classification") from None

    if len(content) == 3:
        remainder = b""
    else:
        if content[3] != 0x20:
            raise ValueError("response content must be separated by a space")
        remainder = content[4:]

    if any(octet in _FORBIDDEN_REMAINDER_OCTETS for octet in remainder):
        raise ValueError("status line contains a forbidden octet")
    if _UTF8_BOM in remainder:
        raise ValueError("status line must not contain a UTF-8 byte order mark")
    try:
        remainder.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        return StatusResponse(code=code, remainder=remainder)

    # The decoder exception holds the response bytes, which may echo credentials.
    raise ValueError("status line must be valid UTF-8")
