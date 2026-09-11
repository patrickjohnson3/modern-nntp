import socket

import pytest

from tests._socket_helpers import assert_received_exact, assert_received_prefix


@pytest.mark.parametrize("suffix", [b"", b".\r\n"])
def test_exact_transcript_rejects_trailing_bytes(
    socket_pair: tuple[socket.socket, socket.socket], suffix: bytes
) -> None:
    client, server = socket_pair
    client.sendall(b"POST\r\n" + suffix)
    client.close()

    if suffix:
        with pytest.raises(AssertionError, match="unexpected trailing protocol bytes"):
            assert_received_exact(server, b"POST\r\n")
    else:
        assert_received_exact(server, b"POST\r\n")


def test_prefix_transcript_leaves_the_next_protocol_step_unread(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    client, server = socket_pair
    client.sendall(b"POST\r\nSubject: example\r\n")

    assert_received_prefix(server, b"POST\r\n")

    client.close()
    assert_received_exact(server, b"Subject: example\r\n")
