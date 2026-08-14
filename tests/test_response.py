import pytest

from nntp import ResponseClass, StatusResponse
from nntp._response import parse_status_line


@pytest.mark.parametrize(
    ("line", "code", "classification"),
    [
        (b"101 Capability list follows\r\n", 101, ResponseClass.INFORMATIONAL),
        (b"200 Service available\r\n", 200, ResponseClass.SUCCESS),
        (b"340 Send article\r\n", 340, ResponseClass.CONTINUATION),
        (b"403 Internal fault\r\n", 403, ResponseClass.COMMAND_FAILURE),
        (b"501 Syntax error\r\n", 501, ResponseClass.COMMAND_ERROR),
    ],
)
def test_parse_status_line_classifies_by_first_digit(
    line: bytes,
    code: int,
    classification: ResponseClass,
) -> None:
    response = parse_status_line(line)

    assert response == StatusResponse(code=code, remainder=line[4:-2])
    assert response.classification is classification


@pytest.mark.parametrize(
    ("line", "expected_remainder"),
    [
        (b"200\r\n", b""),
        (b"200 \r\n", b""),
        (b"200  leading space retained\r\n", b" leading space retained"),
        (
            "200 Prêt à lire\r\n".encode(),
            "Prêt à lire".encode(),
        ),
    ],
)
def test_parse_status_line_preserves_opaque_remainder(
    line: bytes,
    expected_remainder: bytes,
) -> None:
    assert parse_status_line(line).remainder == expected_remainder


def test_parse_status_line_leaves_arguments_and_commentary_opaque() -> None:
    response = parse_status_line(b"211 5 1 20 misc.test group selected\r\n")

    assert response.remainder == b"5 1 20 misc.test group selected"


def test_parse_status_line_accepts_every_ascii_u_char_in_commentary() -> None:
    comment = (
        bytes(range(0x01, 0x09))
        + b"\x09"
        + bytes(range(0x0B, 0x0D))
        + bytes(range(0x0E, 0x7F))
    )

    assert parse_status_line(b"200 " + comment + b"\r\n").remainder == comment


def test_parse_status_line_accepts_utf8_in_commentary() -> None:
    comment = "Prêt à lire \u2060".encode()

    assert parse_status_line(b"200 " + comment + b"\r\n").remainder == comment


def test_parse_status_line_accepts_exactly_512_octets() -> None:
    line = b"200 " + (b"x" * 506) + b"\r\n"

    assert len(line) == 512
    assert parse_status_line(line).remainder == b"x" * 506


@pytest.mark.parametrize("line", [b"", b"200", b"200\n", b"200\r"])
def test_parse_status_line_requires_crlf_framing(line: bytes) -> None:
    with pytest.raises(ValueError, match="must end with CRLF"):
        parse_status_line(line)


@pytest.mark.parametrize("line", [b"20\r\n", b"20A invalid code\r\n"])
def test_parse_status_line_requires_three_ascii_digits(line: bytes) -> None:
    with pytest.raises(ValueError, match="three-digit code"):
        parse_status_line(line)


@pytest.mark.parametrize("line", [b"099 unknown class\r\n", b"600 unknown class\r\n"])
def test_parse_status_line_requires_a_defined_first_digit(line: bytes) -> None:
    with pytest.raises(ValueError, match="unknown classification"):
        parse_status_line(line)


@pytest.mark.parametrize(
    "line",
    [b"200missing separator\r\n", b"200\twrong separator\r\n"],
)
def test_parse_status_line_requires_space_before_remainder(line: bytes) -> None:
    with pytest.raises(ValueError, match="separated by a space"):
        parse_status_line(line)


@pytest.mark.parametrize("octet", [b"\x00", b"\x0a", b"\x0d", b"\x7f"])
def test_parse_status_line_rejects_octets_excluded_from_u_char(octet: bytes) -> None:
    with pytest.raises(ValueError, match="forbidden octet"):
        parse_status_line(b"200 before" + octet + b"after\r\n")


@pytest.mark.parametrize(
    "invalid_utf8",
    [b"\x80", b"\xc0\x80", b"\xed\xa0\x80", b"\xf4\x90\x80\x80", b"\xff"],
)
def test_parse_status_line_rejects_non_utf8_commentary(invalid_utf8: bytes) -> None:
    with pytest.raises(ValueError, match="valid UTF-8"):
        parse_status_line(b"200 " + invalid_utf8 + b"\r\n")


def test_parse_status_line_rejects_bom_anywhere_in_commentary() -> None:
    with pytest.raises(ValueError, match="byte order mark"):
        parse_status_line(b"200 before\xef\xbb\xbfafter\r\n")


def test_parse_status_line_rejects_embedded_crlf() -> None:
    with pytest.raises(ValueError, match="forbidden octet"):
        parse_status_line(b"200 first\r\n200 second\r\n")


@pytest.mark.parametrize("code", [b"199", b"299", b"399", b"499", b"599"])
def test_parse_status_line_classifies_private_use_codes(code: bytes) -> None:
    response = parse_status_line(code + b" Private response\r\n")

    assert response.classification.value == int(code[:1])


def test_parse_status_line_rejects_more_than_512_octets() -> None:
    line = b"200 " + (b"x" * 507) + b"\r\n"

    assert len(line) == 513
    with pytest.raises(ValueError, match="exceeds 512 octets"):
        parse_status_line(line)


@pytest.mark.parametrize("line", ["200 text\r\n", bytearray(b"200 text\r\n"), None])
def test_parse_status_line_requires_bytes(line: object) -> None:
    with pytest.raises(TypeError, match="must be bytes"):
        parse_status_line(line)  # type: ignore[arg-type]
