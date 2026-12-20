"""Blocking NNTP connection handling."""

from __future__ import annotations

import math
import re
import socket
import ssl
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from threading import TIMEOUT_MAX, Lock, Thread
from time import monotonic
from types import TracebackType

from ._response import (
    _MAX_STATUS_LINE_OCTETS,
    _UTF8_BOM,
    ResponseClass,
    StatusResponse,
    parse_status_line,
)

_DEFAULT_PORT = 119
_DEFAULT_TLS_PORT = 563
_RECEIVE_CHUNK_OCTETS = 8192
_MAX_COMMAND_LINE_OCTETS = 512
_MAX_COMMAND_ARGUMENTS_OCTETS = 497
_MAX_ARTICLE_LINE_OCTETS = 998
_MAX_ARTICLE_NUMBER = 2_147_483_647
_DEFAULT_MAX_RESPONSE_LINES = 100_000
_DEFAULT_MAX_RESPONSE_OCTETS = 64 * 1024 * 1024


class PostError(Exception):
    """POST failed without a complete server outcome.

    ``transmission_may_have_begun`` is false only when no article data was
    sent. A true value does not indicate whether the server accepted it.
    """

    def __init__(self, *, transmission_may_have_begun: bool) -> None:
        if transmission_may_have_begun:
            message = "POST failed after article transmission may have begun"
        else:
            message = "POST failed before article transmission began"
        super().__init__(message)
        self.transmission_may_have_begun = transmission_may_have_begun


class ProtocolError(Exception):
    """The response is unusable under NNTP or configured safety requirements."""


class ResponseLimitError(ProtocolError):
    """A configured aggregate multiline-response limit was exceeded."""

    def __init__(self, limit_name: str, limit: int) -> None:
        super().__init__(f"multiline response exceeds configured {limit_name}={limit}")
        self.limit_name = limit_name
        self.limit = limit


class GreetingRejected(Exception):
    """The server declined to establish an NNTP session."""

    def __init__(self, response: StatusResponse) -> None:
        super().__init__(f"server rejected connection with status {response.code}")
        self.response = response


@dataclass(frozen=True, slots=True)
class ActiveGroup:
    """One entry from an NNTP active newsgroup list."""

    name: str
    high: int
    low: int
    status: str


@dataclass(frozen=True, slots=True)
class GroupSelection:
    """Summary returned after successfully selecting a newsgroup."""

    name: str
    estimated_count: int
    low: int
    high: int


@dataclass(frozen=True, slots=True)
class OverviewFormat:
    """The field order advertised by ``LIST OVERVIEW.FMT``."""

    fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OverviewRecord:
    """One article's overview data.

    ``additional`` holds nonempty optional fields in wire order as descriptor
    and complete field bytes pairs. Absent fields are not synthesized.
    """

    article_number: int
    subject: bytes
    from_: bytes
    date: bytes
    message_id: bytes
    references: bytes
    byte_count: int | None
    line_count: int | None
    additional: tuple[tuple[str, bytes], ...]


@dataclass(frozen=True, slots=True)
class ArticleIdentity:
    """Identity returned for a successfully located article."""

    article_number: int
    message_id: str


@dataclass(frozen=True, slots=True)
class HeaderValue:
    """One article-number and field-value pair returned by ``HDR`` or ``XHDR``."""

    article_number: int
    value: bytes


class ArticleContent(Iterator[bytes]):
    """One-shot iterator over an article's dot-unstuffed CRLF-terminated lines."""

    def __init__(
        self,
        connection: Connection,
        sock: socket.socket,
        max_line_octets: int | None = None,
    ) -> None:
        self._connection: Connection | None = connection
        self._lines = _iter_multiline_lines(
            sock,
            connection._receive_buffer,
            max_line_octets=max_line_octets,
            check_interrupted=connection._check_aborted,
        )
        self._complete = False
        self._closed = False
        self._aborted = False

    def __iter__(self) -> ArticleContent:
        return self

    def __next__(self) -> bytes:
        if self._closed:
            if self._complete:
                raise StopIteration
            if self._aborted:
                raise ConnectionAbortedError("connection aborted")
            raise ConnectionError("article content stream is closed")

        connection = self._connection
        if connection is None:  # pragma: no cover - maintained with _closed.
            raise ConnectionError("article content stream is closed")

        try:
            connection._check_aborted()
            line = next(self._lines)
            result = line + b"\r\n"
            with connection._completion():
                return result
        except StopIteration:
            with connection._completion():
                self._complete = True
                self._closed = True
                self._connection = None
                connection._finish_article_content(self)
            raise
        except BaseException as exc:
            connection._close_after_failure(exc)
            raise

    def close(self) -> None:
        """Finish ownership; abandoning unread framing closes the connection."""
        if self._closed:
            return
        connection = self._connection
        if connection is not None:
            connection.close()
        else:
            self._connection_closed()

    def __enter__(self) -> ArticleContent:  # noqa: PYI034 -- Python 3.10 lacks Self.
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _connection_closed(self, *, aborted: bool = False) -> None:
        self._connection = None
        self._closed = True
        self._aborted = aborted
        self._lines = iter(())


class Connection:
    """An established NNTP connection."""

    def __init__(
        self,
        sock: socket.socket,
        greeting: StatusResponse,
        host: str,
        *,
        max_response_lines: int | None = _DEFAULT_MAX_RESPONSE_LINES,
        max_response_octets: int | None = _DEFAULT_MAX_RESPONSE_OCTETS,
    ) -> None:
        self._lifecycle_lock = Lock()
        self._aborted = False
        self._socket: socket.socket | None = sock
        self._receive_buffer = bytearray()
        self._article_content: ArticleContent | None = None
        self._host = host
        self._max_response_lines = _validate_response_limit(
            max_response_lines, "max_response_lines"
        )
        self._max_response_octets = _validate_response_limit(
            max_response_octets, "max_response_octets"
        )
        self._tls_active = False
        self._authenticated = False
        self._greeting = greeting
        self._selected_group: GroupSelection | None = None
        self._current_article: ArticleIdentity | None = None
        self._current_article_number: int | None = None
        self._current_article_valid = False

    @property
    def greeting(self) -> StatusResponse:
        """The server's accepted initial greeting."""
        return self._greeting

    @property
    def greeting_allows_posting(self) -> bool:
        """Whether the initial greeting advertised posting availability."""
        return self._greeting.code == 200

    @property
    def closed(self) -> bool:
        """Whether this connection has been closed or invalidated locally."""
        with self._lifecycle_lock:
            return self._aborted or self._socket is None

    @property
    def selected_group(self) -> GroupSelection | None:
        """The currently selected group, if known."""
        with self._lifecycle_lock:
            return None if self._aborted else self._selected_group

    @property
    def current_article(self) -> ArticleIdentity | None:
        """The server's current article, if known."""
        with self._lifecycle_lock:
            return None if self._aborted else self._current_article

    @property
    def authenticated(self) -> bool:
        """Whether AUTHINFO authentication has succeeded in this session."""
        with self._lifecycle_lock:
            return not self._aborted and self._authenticated

    def abort(self) -> None:
        """Permanently interrupt an established connection from any thread.

        Wake transport I/O without touching protocol or iterator state. The
        owner must still close the connection; this method does not join it.
        """
        with self._lifecycle_lock:
            if self._aborted or self._socket is None:
                return
            self._aborted = True
            try:
                # SSLSocket.shutdown() mutates _sslobj. Only shut down the OS
                # transport here; the owner retains all SSL/parser cleanup.
                socket.socket.shutdown(self._socket, socket.SHUT_RDWR)
            except OSError:
                # The peer may already have disconnected. Invalidation sticks.
                pass

    def _check_aborted(self) -> None:
        """Owner-side checkpoint, including cleanup after an accepted abort."""
        with self._lifecycle_lock:
            aborted = self._aborted
        if aborted:
            self.close()
            raise ConnectionAbortedError("connection aborted")

    @contextmanager
    def _completion(self) -> Iterator[None]:
        """Order a short state/result commit against abort; never block on I/O."""
        try:
            with self._lifecycle_lock:
                if self._aborted:
                    raise ConnectionAbortedError("connection aborted")
                yield
        except ConnectionAbortedError:
            self.close()
            raise

    def _close_after_failure(self, exc: BaseException) -> None:
        self.close()
        if isinstance(exc, (OSError, ProtocolError)):
            self._check_aborted()

    def _command(self, keyword: str, *arguments: str) -> StatusResponse:
        """Send one command and receive its initial response line."""
        self._check_aborted()
        if isinstance(keyword, str) and keyword.upper() == "AUTHINFO":
            raise ValueError("AUTHINFO must be sent with authenticate()")
        if isinstance(keyword, str) and keyword.upper() == "POST":
            raise ValueError("POST must be sent with post()")
        return self._send_command_line(_encode_command(keyword, arguments))

    def post(
        self, article: bytes
    ) -> tuple[StatusResponse, StatusResponse | None]:
        """Submit one already-formed, CRLF-delimited Netnews article.

        Valid server outcomes are returned; execution failures raise
        :class:`PostError` with the article-transmission boundary.
        """
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")
        _validate_post_article(article)

        # RFC 3977 section 6.3.1: POST is a two-stage exchange, and article
        # data must not be sent unless the server explicitly requests it.
        if self._article_content is not None:
            raise RuntimeError("article content has not been fully consumed")
        transmission_started = False
        try:
            initial = self._send_command_line(b"POST\r\n")
            if initial.code != 340 and initial.classification.value not in (4, 5):
                self.close()
                self._check_aborted()
                raise ProtocolError(
                    f"unexpected POST initial response status {initial.code}"
                )
            if initial.code != 340:
                with self._completion():
                    return initial, None

            self._check_aborted()
            sock = self._socket
            if sock is None:  # pragma: no cover - status 340 cannot close it.
                raise ConnectionError("connection is closed")
            transmission_started = True
            _send_post_article(sock, article)
            final = _receive_status_response(
                sock, self._receive_buffer, check_interrupted=self._check_aborted
            )
            if final.code != 240 and final.classification.value not in (4, 5):
                self.close()
                self._check_aborted()
                raise ProtocolError(
                    f"unexpected POST final response status {final.code}"
                )
            self._check_aborted()
            if final.code == 400:
                self.close()
            with self._completion():
                return initial, final
        except Exception as exc:
            # Once any article octet may have been sent, only the final status
            # can re-establish framing. A failed exchange is not recoverable.
            try:
                self._close_after_failure(exc)
            except ConnectionAbortedError as aborted:
                raise PostError(
                    transmission_may_have_begun=transmission_started
                ) from aborted
            raise PostError(
                transmission_may_have_begun=transmission_started
            ) from exc
        except BaseException:
            self.close()
            raise

    def authenticate(
        self,
        username: bytes | str,
        password: bytes | str | None = None,
        *,
        allow_insecure: bool = False,
    ) -> StatusResponse:
        """Authenticate with exact bytes or UTF-8 text, requiring TLS by default."""
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")
        if self._authenticated:
            # RFC 4643 section 2.2 prohibits another AUTHINFO command after
            # successful authentication in the same session.
            raise RuntimeError("connection is already authenticated")
        if not isinstance(allow_insecure, bool):
            raise TypeError("allow_insecure must be bool")
        if not self._tls_active and not allow_insecure:
            raise RuntimeError(
                "authentication requires TLS unless allow_insecure=True"
            )
        if not isinstance(username, (bytes, str)):
            raise TypeError("username must be bytes or str")
        if password is not None and not isinstance(password, (bytes, str)):
            raise TypeError("password must be bytes, str, or None")

        # Validate every supplied credential before starting the non-pipelineable
        # exchange. The password line remains a local temporary and is sent only
        # after 381.
        user_line = _encode_authinfo_command(b"USER", username, "username")
        password_line = (
            None
            if password is None
            else _encode_authinfo_command(b"PASS", password, "password")
        )
        response = self._send_command_line(user_line)

        if response.code == 281:
            result = _redact_authinfo_response(response)
            with self._completion():
                self._authenticated = True
                return result
        if response.code == 381:
            self._check_aborted()
            if password_line is None:
                raise ValueError("server requires a password but none was supplied")
            response = self._send_command_line(password_line)
            if response.code == 281:
                result = _redact_authinfo_response(response)
                with self._completion():
                    self._authenticated = True
                    return result
            if response.code == 381:
                self.close()
                self._check_aborted()
                raise ProtocolError("invalid AUTHINFO PASS response status 381")
            return self._handle_authinfo_failure(response, "PASS")
        return self._handle_authinfo_failure(response, "USER")

    def starttls(
        self, context: ssl.SSLContext | None = None
    ) -> StatusResponse:
        """Upgrade this established plaintext connection to TLS."""
        self._check_aborted()
        sock = self._socket
        if sock is None:
            raise ConnectionError("connection is closed")
        if self._tls_active:
            raise RuntimeError("TLS is already active")
        if self._authenticated:
            # RFC 4642 section 2.2.1 makes STARTTLS invalid after authentication.
            raise RuntimeError("STARTTLS is unavailable after authentication")
        if context is not None and not isinstance(context, ssl.SSLContext):
            raise TypeError("context must be an ssl.SSLContext")

        tls_context = context if context is not None else _default_tls_context()
        response = self._command("STARTTLS")
        if response.code != 382:
            # RFC 4642 section 2.2.1 expressly prohibits these otherwise
            # generic authentication/security responses for STARTTLS.
            if response.code in (480, 483):
                self.close()
                self._check_aborted()
                raise ProtocolError(
                    f"invalid STARTTLS response status {response.code}"
                )
            if response.classification.value not in (4, 5):
                self.close()
                self._check_aborted()
                raise ProtocolError(
                    f"unexpected STARTTLS response status {response.code}"
                )
            with self._completion():
                return response

        # RFC 4642 section 2.2.2 starts TLS with the first octet after the
        # 382 response CRLF. Any buffered octet here is therefore invalid
        # plaintext, not post-handshake NNTP data that may be carried forward.
        if self._receive_buffer:
            self.close()
            self._check_aborted()
            raise ProtocolError("plaintext data follows STARTTLS response")

        try:
            # RFC 8143 sections 3.3 and A.5 require SNI and verification
            # against the hostname originally used to open the connection.
            with self._completion():
                tls_sock = tls_context.wrap_socket(
                    sock, server_hostname=self._host, do_handshake_on_connect=False
                )
                self._socket = tls_sock
            # Publish the actual transport before the blocking handshake, so
            # abort never targets the detached pre-TLS socket.
            self._check_aborted()
            tls_sock.do_handshake()
        except BaseException as exc:
            # After 382, RFC 4642 section 2.2.2 makes a failed handshake fatal;
            # continuing plaintext could expose data to an indeterminate peer.
            self._close_after_failure(exc)
            raise

        self._receive_buffer.clear()
        with self._completion():
            self._tls_active = True
            self._authenticated = False
            # A successful handshake resets NNTP to immediately after greeting.
            self._selected_group = None
            self._reset_current_article()
            return response

    def capabilities(
        self,
    ) -> tuple[StatusResponse, dict[str, tuple[str, ...]]]:
        """Request and parse the server's current capability list."""
        response = self._command("CAPABILITIES")
        if response.code != 101:
            self._require_failure_response(response, "CAPABILITIES")
            with self._completion():
                return response, {}

        body = self._read_multiline()
        try:
            capabilities = _parse_capability_list(body)
        except ProtocolError:
            self._check_aborted()
            raise
        with self._completion():
            return response, capabilities

    def list_active(self) -> tuple[StatusResponse, tuple[ActiveGroup, ...]]:
        """Request and parse the server's active newsgroup list."""
        response = self._command("LIST", "ACTIVE")
        if response.code != 215:
            self._require_failure_response(response, "LIST ACTIVE")
            with self._completion():
                return response, ()

        sock = self._socket
        if sock is None:  # pragma: no cover - a 215 response cannot close it.
            raise ConnectionError("connection is closed")

        groups: list[ActiveGroup] = []
        parse_error: ProtocolError | None = None
        try:
            # RFC 3977 sections 3.1.1 and 7.6.3 make each active-list entry
            # one logical multiline line. Drain through the terminator after
            # a semantic error so the framed connection remains synchronized.
            for line in self._iter_response_lines(sock):
                if parse_error is not None:
                    continue
                try:
                    group = _parse_active_group(line)
                except ProtocolError as exc:
                    parse_error = exc
                    groups.clear()
                else:
                    groups.append(group)
        except BaseException as exc:
            self._close_after_failure(exc)
            raise

        self._check_aborted()
        if parse_error is not None:
            raise parse_error
        result = tuple(groups)
        with self._completion():
            return response, result

    def group(self, name: str) -> tuple[StatusResponse, GroupSelection | None]:
        """Select a newsgroup and return its server-reported summary."""
        self._check_aborted()
        if not isinstance(name, str):
            raise TypeError("newsgroup name must be str")
        try:
            encoded_name = name.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("newsgroup name must be valid UTF-8") from None
        if not _is_newsgroup_name(encoded_name):
            raise ValueError("newsgroup name has invalid syntax")

        response = self._command("GROUP", name)
        if response.code != 211:
            self._require_failure_response(response, "GROUP")
            with self._completion():
                return response, None

        try:
            selection = _parse_group_selection(response.remainder)
        except ProtocolError as exc:
            # RFC 3977 section 6.1.1 says 211 changes server-side selection.
            # An invalid 211 would leave local state unknowably out of sync.
            self._close_after_failure(exc)
            raise

        with self._completion():
            self._selected_group = selection
            # RFC 3977 section 6.1.1 sets the cursor to the first article.
            # A nonzero estimate can also describe an empty group, so keep
            # the reported low mark provisional and accept a subsequent 420.
            self._reset_current_article(cursor_valid=selection.estimated_count != 0)
            if self._current_article_valid:
                self._current_article_number = selection.low
            return response, selection

    def article(
        self,
        target: int | str | None = None,
        *,
        max_line_octets: int | None = None,
    ) -> tuple[StatusResponse, ArticleIdentity | None, ArticleContent | None]:
        """Retrieve an entire article as a synchronous line stream."""
        return self._article_content_command(
            "ARTICLE", 220, target, max_line_octets=max_line_octets
        )

    def head(
        self,
        target: int | str | None = None,
        *,
        max_line_octets: int | None = None,
    ) -> tuple[StatusResponse, ArticleIdentity | None, ArticleContent | None]:
        """Retrieve an article's header block as a synchronous line stream."""
        return self._article_content_command(
            "HEAD", 221, target, max_line_octets=max_line_octets
        )

    def body(
        self,
        target: int | str | None = None,
        *,
        max_line_octets: int | None = None,
    ) -> tuple[StatusResponse, ArticleIdentity | None, ArticleContent | None]:
        """Retrieve an article's body as a synchronous line stream."""
        return self._article_content_command(
            "BODY", 222, target, max_line_octets=max_line_octets
        )

    def stat(
        self, target: int | str | None = None
    ) -> tuple[StatusResponse, ArticleIdentity | None]:
        """Locate an article without retrieving multiline content."""
        return self._article_status_command("STAT", 223, target)

    def next(self) -> tuple[StatusResponse, ArticleIdentity | None]:
        """Select the next existing article in the current newsgroup."""
        return self._navigate_article("NEXT", forward=True)

    def last(self) -> tuple[StatusResponse, ArticleIdentity | None]:
        """Select the previous existing article in the current newsgroup."""
        return self._navigate_article("LAST", forward=False)

    def list_overview_format(
        self,
    ) -> tuple[StatusResponse, OverviewFormat | None]:
        """Request the server's current overview field order."""
        response = self._command("LIST", "OVERVIEW.FMT")
        if response.code != 215:
            self._require_failure_response(response, "LIST OVERVIEW.FMT")
            with self._completion():
                return response, None

        body = self._read_multiline()
        try:
            overview_format = _parse_overview_format(body)
        except ProtocolError:
            self._check_aborted()
            raise
        with self._completion():
            return response, overview_format

    def overview(
        self,
        target: int | tuple[int, int | None],
        overview_format: OverviewFormat,
    ) -> tuple[StatusResponse, tuple[OverviewRecord, ...]]:
        """Request overview records for one article or an article range."""
        return self._overview_command("OVER", target, overview_format)

    def xover(
        self,
        target: int | tuple[int, int | None],
        overview_format: OverviewFormat,
    ) -> tuple[StatusResponse, tuple[OverviewRecord, ...]]:
        """Request overview records using the legacy ``XOVER`` extension."""
        return self._overview_command("XOVER", target, overview_format)

    def hdr(
        self,
        field: str,
        target: int | tuple[int, int | None] | str | None = None,
    ) -> tuple[StatusResponse, tuple[HeaderValue, ...]]:
        """Request one standardized header or metadata field with ``HDR``."""
        return self._header_values_command("HDR", 225, field, target)

    def xhdr(
        self,
        field: str,
        target: int | tuple[int, int | None] | None = None,
    ) -> tuple[StatusResponse, tuple[HeaderValue, ...]]:
        """Request a numeric/current field using the legacy ``XHDR`` extension."""
        return self._header_values_command("XHDR", 221, field, target)

    def _overview_command(
        self,
        keyword: str,
        target: int | tuple[int, int | None],
        overview_format: OverviewFormat,
    ) -> tuple[StatusResponse, tuple[OverviewRecord, ...]]:
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")
        if self._selected_group is None:
            raise ValueError("no newsgroup is selected")
        if not isinstance(overview_format, OverviewFormat):
            raise TypeError("overview format must be OverviewFormat")
        legacy_xover = keyword == "XOVER"
        _validate_overview_format(overview_format, allow_value_only=legacy_xover)

        argument, target = _prepare_overview_target(target)
        additional_descriptors: dict[str, str] = {}
        value_only_fields: dict[int, str] = {}
        for index, field in enumerate(overview_format.fields[7:]):
            if legacy_xover and field.endswith(":"):
                value_only_fields[index] = field
            else:
                additional_descriptors[field.lower()] = field

        response = self._command(keyword, argument)
        if response.code != 224:
            self._require_failure_response(response, keyword)
            # RFC 3977 section 8.3.2: 412 confirms that the server no longer
            # has a valid selected group, even if local state said otherwise.
            with self._completion():
                if response.code == 412:
                    self._selected_group = None
                    self._reset_current_article()
                return response, ()

        sock = self._socket
        if sock is None:  # pragma: no cover - a 224 response cannot close it.
            raise ConnectionError("connection is closed")

        try:
            records: list[OverviewRecord] = []
            record: OverviewRecord | None
            previous_number: int | None = None
            parse_error: ProtocolError | None = None
            # RFC 3977 section 8.3 permits large ranges. Parse each logical
            # line as it arrives so the raw block is not buffered as well as
            # the returned records. Framing is still consumed after a bad
            # record so a semantic error does not desynchronize the stream.
            for line in self._iter_response_lines(sock):
                if parse_error is not None:
                    continue
                try:
                    record = _parse_overview_record(
                        line, additional_descriptors, value_only_fields
                    )
                    if not _overview_target_contains(target, record.article_number):
                        raise ProtocolError(
                            "overview record article number is outside the request"
                        )
                    if (
                        previous_number is not None
                        and record.article_number <= previous_number
                    ):
                        raise ProtocolError(
                            "overview records are not in increasing article order"
                        )
                except ProtocolError as exc:
                    parse_error = exc
                    # The saved exception retains this frame and its locals.
                    records.clear()
                    record = None
                else:
                    records.append(record)
                    previous_number = record.article_number
        except BaseException as exc:
            self._close_after_failure(exc)
            raise

        self._check_aborted()
        if parse_error is not None:
            raise parse_error
        if not records:
            # Standards-based OVER requires 423 and legacy XOVER defines 420
            # when a range has no articles; neither permits an empty success.
            raise ProtocolError(f"successful {keyword} response contains no records")
        result = tuple(records)
        with self._completion():
            return response, result

    def _header_values_command(
        self,
        keyword: str,
        success_code: int,
        field: str,
        target: int | tuple[int, int | None] | str | None,
    ) -> tuple[StatusResponse, tuple[HeaderValue, ...]]:
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")

        field_argument = _format_header_field(
            field, allow_metadata=keyword == "HDR"
        )
        argument, target = _prepare_header_target(
            target, allow_message_id=keyword == "HDR"
        )
        requested_message_id = target if isinstance(target, str) else None
        if requested_message_id is None:
            if self._selected_group is None:
                raise ValueError("no newsgroup is selected")
            if target is None and not self._current_article_valid:
                raise ValueError("no current article is selected")

        response = self._command(
            keyword,
            field_argument,
            *(() if argument is None else (argument,)),
        )
        if response.code != success_code:
            self._require_failure_response(response, keyword)
            with self._completion():
                if response.code == 412:
                    self._selected_group = None
                    self._reset_current_article()
                elif response.code == 420 and target is None:
                    self._reset_current_article()
                return response, ()

        sock = self._socket
        if sock is None:  # pragma: no cover - success cannot close the socket.
            raise ConnectionError("connection is closed")

        values: list[HeaderValue] = []
        seen_numbers: set[int] = set()
        legacy_no_match = False
        parse_error: ProtocolError | None = None
        try:
            # RFC 3977 section 8.5 returns one value per existing article.
            # Parse incrementally and drain after semantic errors so complete
            # framing remains reusable, matching other eager multiline APIs.
            for line in self._iter_response_lines(sock):
                if parse_error is not None:
                    continue
                try:
                    # RFC 2980 section 2.6 documents this legacy XHDR no-match
                    # marker as an alternative to an immediately empty block.
                    if keyword == "XHDR" and line == b"(none)":
                        if values or legacy_no_match:
                            raise ProtocolError(
                                "XHDR no-match marker must be the only response line"
                            )
                        legacy_no_match = True
                        continue
                    if legacy_no_match:
                        raise ProtocolError(
                            "XHDR no-match marker must be the only response line"
                        )
                    value = _parse_header_value(
                        line,
                        allow_zero=requested_message_id is not None,
                        legacy_xhdr=keyword == "XHDR",
                    )
                    if value.article_number in seen_numbers:
                        raise ProtocolError(
                            f"{keyword} response contains a duplicate article number"
                        )
                    if (
                        requested_message_id is not None
                        and self._selected_group is None
                        and value.article_number != 0
                    ):
                        raise ProtocolError(
                            "HDR response returned an article number without a group"
                        )
                    if not _header_target_contains(
                        target,
                        value.article_number,
                        current_article_number=self._current_article_number,
                    ):
                        raise ProtocolError(
                            f"{keyword} response article number is outside the request"
                        )
                except ProtocolError as exc:
                    parse_error = exc
                    values.clear()
                else:
                    values.append(value)
                    seen_numbers.add(value.article_number)
        except BaseException as exc:
            self._close_after_failure(exc)
            raise

        self._check_aborted()
        if parse_error is not None:
            raise parse_error
        if not values:
            # RFC 2980 section 2.6 also records deployed XHDR servers that
            # return 221 followed immediately by the multiline terminator.
            if keyword == "XHDR":
                with self._completion():
                    return response, ()
            raise ProtocolError(f"successful {keyword} response contains no values")
        if not isinstance(target, tuple) and len(values) != 1:
            raise ProtocolError(
                f"successful {keyword} response contains multiple values"
            )
        result = tuple(values)
        with self._completion():
            return response, result

    def _read_multiline(self) -> bytes:
        """Read and dot-unstuff one complete multiline response body."""
        self._check_aborted()
        sock = self._socket
        if sock is None:
            raise ConnectionError("connection is closed")
        if self._article_content is not None:
            raise RuntimeError("article content has not been fully consumed")

        try:
            return _receive_multiline_body(
                sock,
                self._receive_buffer,
                max_response_lines=self._max_response_lines,
                max_response_octets=self._max_response_octets,
                check_interrupted=self._check_aborted,
            )
        except BaseException as exc:
            self._close_after_failure(exc)
            raise

    def _iter_response_lines(self, sock: socket.socket) -> Iterator[bytes]:
        return _iter_multiline_lines(
            sock,
            self._receive_buffer,
            max_response_lines=self._max_response_lines,
            max_response_octets=self._max_response_octets,
            check_interrupted=self._check_aborted,
        )

    def quit(self) -> StatusResponse:
        """Request an orderly server shutdown and close the connection."""
        try:
            # RFC 3977 section 5.4 defines 205 as the successful response.
            # Generic failures remain inspectable, but no response makes the
            # connection reusable after the shutdown attempt.
            response = self._command("QUIT")
            sock = self._socket
            if response.code != 205:
                self._require_failure_response(response, "QUIT")
            elif isinstance(sock, ssl.SSLSocket):
                self._check_aborted()
                # RFC 5246 section 7.2.1 and RFC 9846 section 6.1 require
                # close_notify. The complete 205 lets us close without waiting
                # for the peer's TLS alert. Keep the socket published for abort.
                try:
                    sock.setblocking(False)
                    raw_socket = sock.unwrap()
                    if raw_socket is not sock:
                        raw_socket.close()
                except OSError:
                    # TLS may need another I/O step or the peer may be gone.
                    # That does not change the completed NNTP exchange.
                    pass
            with self._completion():
                return response
        finally:
            self.close()

    def close(self) -> None:
        """Close the local transport; repeated calls have no effect."""
        # Detach under the same lock used for abort's shutdown. Actual close
        # and all parser cleanup belong to the owner and need no shared lock.
        with self._lifecycle_lock:
            sock = self._socket
            self._socket = None
            aborted = self._aborted
        self._receive_buffer.clear()
        self._tls_active = False
        self._authenticated = False
        self._selected_group = None
        self._reset_current_article()
        article_content = self._article_content
        self._article_content = None
        if article_content is not None:
            article_content._connection_closed(aborted=aborted)
        if sock is not None:
            sock.close()

    def _send_command_line(self, command_line: bytes) -> StatusResponse:
        self._check_aborted()
        sock = self._socket
        if sock is None:
            raise ConnectionError("connection is closed")
        if self._article_content is not None:
            raise RuntimeError("article content has not been fully consumed")

        try:
            sock.sendall(command_line)
            response = _receive_status_response(
                sock, self._receive_buffer, check_interrupted=self._check_aborted
            )
        except BaseException as exc:
            self._close_after_failure(exc)
            raise

        # RFC 3977 section 3.2.1 requires the server to close after 400.
        self._check_aborted()
        if response.code == 400:
            self.close()
        with self._completion():
            return response

    def _require_failure_response(
        self, response: StatusResponse, command: str
    ) -> None:
        self._check_aborted()
        # RFC 3977 section 3.2 fixes response framing by status code. Once a
        # command's expected success code has been excluded, only a complete
        # 4xx/5xx failure can be returned without guessing at further framing.
        if response.classification in (
            ResponseClass.COMMAND_FAILURE,
            ResponseClass.COMMAND_ERROR,
        ):
            return
        self.close()
        self._check_aborted()
        raise ProtocolError(
            f"unexpected {command} response status {response.code}"
        )

    def _handle_authinfo_failure(
        self, response: StatusResponse, variant: str
    ) -> StatusResponse:
        self._check_aborted()
        # RFC 4643 sections 2.2 and 2.3 prohibit 480 for every AUTHINFO
        # command. Other complete 4xx/5xx replies reject this attempt without
        # making an otherwise usable session invalid.
        if response.code == 480:
            self.close()
            self._check_aborted()
            raise ProtocolError(
                f"invalid AUTHINFO {variant} response status {response.code}"
            )
        if response.classification.value not in (4, 5):
            self.close()
            self._check_aborted()
            raise ProtocolError(
                f"unexpected AUTHINFO {variant} response status {response.code}"
            )
        result = _redact_authinfo_response(response)
        with self._completion():
            return result

    def _article_content_command(
        self,
        keyword: str,
        success_code: int,
        target: int | str | None,
        *,
        max_line_octets: int | None,
    ) -> tuple[StatusResponse, ArticleIdentity | None, ArticleContent | None]:
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")
        max_line_octets = _validate_article_line_limit(max_line_octets)
        response, identity = self._article_status_command(
            keyword, success_code, target
        )
        try:
            if identity is None:
                with self._completion():
                    return response, None, None

            sock = self._socket
            if sock is None:  # pragma: no cover - success cannot close the socket.
                raise ConnectionError("connection is closed")
            content = ArticleContent(self, sock, max_line_octets)
            with self._completion():
                self._article_content = content
                return response, identity, content
        except BaseException as exc:
            # A successful article status leaves the block unread until the
            # content iterator takes ownership (RFC 3977 section 3.1.1).
            self._close_after_failure(exc)
            raise

    def _article_status_command(
        self, keyword: str, success_code: int, target: int | str | None
    ) -> tuple[StatusResponse, ArticleIdentity | None]:
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")

        argument, requested_message_id = _format_article_target(target)
        if requested_message_id is None and self._selected_group is None:
            raise ValueError("no newsgroup is selected")

        response = self._command(keyword, *(() if argument is None else (argument,)))
        if response.code != success_code:
            if response.classification.value not in (4, 5):
                self.close()
                self._check_aborted()
                raise ProtocolError(
                    f"unexpected {keyword} response status {response.code}"
                )
            with self._completion():
                self._apply_article_rejection(response, target)
                return response, None

        try:
            identity = _parse_article_identity(
                response.remainder, allow_zero=requested_message_id is not None
            )
            if isinstance(target, int) and identity.article_number != target:
                raise ProtocolError(
                    f"{keyword} response article number does not match the request"
                )
            if target is None and not self._current_article_valid:
                raise ProtocolError(
                    f"{keyword} response reports success without a valid current article"
                )
            if (
                target is None
                and self._current_article_number is not None
                and identity.article_number != self._current_article_number
            ):
                raise ProtocolError(
                    f"{keyword} response article number does not match "
                    "the current article"
                )
            if (
                requested_message_id is not None
                and identity.message_id != requested_message_id
            ):
                raise ProtocolError(
                    f"{keyword} response message-id does not match the request"
                )
            if (
                requested_message_id is not None
                and self._selected_group is None
                and identity.article_number != 0
            ):
                raise ProtocolError(
                    f"{keyword} response returned an article number without a group"
                )
            # RFC 3977 section 6.2.1: numeric forms change the current article;
            # Message-ID forms never do, even when the server returns a number.
            with self._completion():
                if requested_message_id is None:
                    self._confirm_current_article(identity)
                return response, identity
        except BaseException as exc:
            # An invalid success leaves selection uncertain, and a multiline
            # success leaves unread framing.
            self._close_after_failure(exc)
            raise

    def _navigate_article(
        self, keyword: str, *, forward: bool
    ) -> tuple[StatusResponse, ArticleIdentity | None]:
        self._check_aborted()
        if self._socket is None:
            raise ConnectionError("connection is closed")

        selection = self._selected_group
        if selection is None:
            raise ValueError("no newsgroup is selected")
        previous_number = self._current_article_number
        if not self._current_article_valid:
            raise ValueError("no current article is selected")

        response = self._command(keyword)
        if response.code != 223:
            if response.classification.value not in (4, 5):
                self.close()
                self._check_aborted()
                raise ProtocolError(
                    f"unexpected {keyword} response status {response.code}"
                )
            # RFC 3977 sections 6.1.3 and 6.1.4 say the rejection does not
            # change server state. Status 412 or 420 nevertheless proves that
            # the corresponding locally cached belief was already stale.
            with self._completion():
                if response.code == 412:
                    self._selected_group = None
                    self._reset_current_article()
                elif response.code == 420:
                    self._reset_current_article()
                return response, None

        try:
            identity = _parse_article_identity(response.remainder, allow_zero=False)
            if previous_number is not None and (
                (forward and identity.article_number <= previous_number)
                or (not forward and identity.article_number >= previous_number)
            ):
                raise ProtocolError(
                    f"{keyword} response article number moved in the wrong direction"
                )
            # RFC 3977 sections 6.1.1.2 and 6.1.3.2: the reported low mark
            # cannot decrease, and no previous article exists below it.
            if identity.article_number < selection.low:
                raise ProtocolError(
                    f"{keyword} response article number is below the reported low water mark"
                )
        except ProtocolError as exc:
            # RFC 3977 sections 6.1.3 and 6.1.4 say a valid 223 changes
            # the server's current article. A malformed 223 leaves local
            # state unknowably out of sync, so the stream cannot be reused.
            self._close_after_failure(exc)
            raise

        with self._completion():
            self._confirm_current_article(identity)
            return response, identity

    def _reset_current_article(self, *, cursor_valid: bool = False) -> None:
        self._current_article = None
        self._current_article_number = None
        self._current_article_valid = cursor_valid

    def _confirm_current_article(self, identity: ArticleIdentity) -> None:
        self._current_article = identity
        self._current_article_number = identity.article_number
        self._current_article_valid = True

    def _apply_article_rejection(
        self, response: StatusResponse, target: int | str | None
    ) -> None:
        # RFC 3977 sections 6.2.1 through 6.2.4 define 412 and 420 state.
        # Held errata 2004 and 2037 document deployed 423 handling when an
        # implicit current number no longer refers to an article.
        if response.code == 412:
            self._selected_group = None
            self._reset_current_article()
        elif response.code == 420:
            self._reset_current_article()
        elif response.code == 423 and target is None:
            # The article disappeared, but the server retains its current
            # number for NEXT/LAST (RFC 3977 section 6.2.1.2, held errata above).
            self._current_article = None

    def _finish_article_content(self, content: ArticleContent) -> None:
        if self._article_content is content:
            self._article_content = None

    def __enter__(self) -> Connection:  # noqa: PYI034 -- Python 3.10 lacks Self.
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def connect(
    host: str,
    port: int = _DEFAULT_PORT,
    timeout: float | None = None,
    *,
    establishment_timeout: float | None = None,
    max_response_lines: int | None = _DEFAULT_MAX_RESPONSE_LINES,
    max_response_octets: int | None = _DEFAULT_MAX_RESPONSE_OCTETS,
) -> Connection:
    """Open TCP and validate the greeting, optionally within one deadline."""
    max_response_lines = _validate_response_limit(
        max_response_lines, "max_response_lines"
    )
    max_response_octets = _validate_response_limit(
        max_response_octets, "max_response_octets"
    )
    deadline = _establishment_deadline(establishment_timeout)
    sock = _connect_socket(host, port, timeout, deadline)
    try:
        return _receive_greeting(
            sock,
            host,
            tls_active=False,
            deadline=deadline,
            timeout=timeout,
            max_response_lines=max_response_lines,
            max_response_octets=max_response_octets,
        )
    except BaseException:
        sock.close()
        raise


def connect_tls(
    host: str,
    port: int = _DEFAULT_TLS_PORT,
    timeout: float | None = None,
    context: ssl.SSLContext | None = None,
    *,
    establishment_timeout: float | None = None,
    max_response_lines: int | None = _DEFAULT_MAX_RESPONSE_LINES,
    max_response_octets: int | None = _DEFAULT_MAX_RESPONSE_OCTETS,
) -> Connection:
    """Open implicit TLS and validate the greeting within an optional deadline."""
    if context is not None and not isinstance(context, ssl.SSLContext):
        raise TypeError("context must be an ssl.SSLContext")
    max_response_lines = _validate_response_limit(
        max_response_lines, "max_response_lines"
    )
    max_response_octets = _validate_response_limit(
        max_response_octets, "max_response_octets"
    )

    tls_context = context if context is not None else _default_tls_context()
    deadline = _establishment_deadline(establishment_timeout)
    sock = _connect_socket(host, port, timeout, deadline)
    try:
        # RFC 8143 sections 3.3, A.2, and A.5 require immediate TLS on the
        # dedicated service, SNI, and identity verification for the host.
        if deadline is None:
            tls_sock = tls_context.wrap_socket(sock, server_hostname=host)
        else:
            tls_sock = tls_context.wrap_socket(
                sock, server_hostname=host, do_handshake_on_connect=False
            )
    except BaseException:
        sock.close()
        raise

    try:
        if deadline is not None:
            _set_establishment_timeout(tls_sock, timeout, deadline)
            tls_sock.do_handshake()
        return _receive_greeting(
            tls_sock,
            host,
            tls_active=True,
            deadline=deadline,
            timeout=timeout,
            max_response_lines=max_response_lines,
            max_response_octets=max_response_octets,
        )
    except BaseException:
        tls_sock.close()
        raise


def _establishment_deadline(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        raise TypeError("establishment_timeout must be a number or None")
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("establishment_timeout must be finite and non-negative")
    if timeout > TIMEOUT_MAX:
        raise OverflowError("establishment_timeout exceeds platform timeout limit")
    return monotonic() + timeout


def _remaining_establishment_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("connection establishment deadline expired")
    return remaining


def _set_establishment_timeout(
    sock: socket.socket, timeout: float | None, deadline: float
) -> None:
    remaining = _remaining_establishment_time(deadline)
    sock.settimeout(remaining if timeout is None else min(timeout, remaining))


def _connect_socket(
    host: str, port: int, timeout: float | None, deadline: float | None
) -> socket.socket:
    if deadline is None:
        return socket.create_connection((host, port), timeout)

    # getaddrinfo has no portable timeout or cancellation API. Only this
    # lookup may outlive the caller, and it owns no NNTP transport. A daemon
    # resolver cannot delay interpreter shutdown after the deadline expires.
    addresses: Sequence[tuple[int, int, int, str, tuple[object, ...]]] = ()
    resolution_error: BaseException | None = None

    def resolve() -> None:
        nonlocal addresses, resolution_error
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as exc:  # noqa: BLE001 -- relay to the waiting caller.
            resolution_error = exc

    _remaining_establishment_time(deadline)
    resolver = Thread(target=resolve, daemon=True)
    resolver.start()
    resolver.join(_remaining_establishment_time(deadline))
    if resolver.is_alive():
        raise TimeoutError("connection establishment deadline expired")
    _remaining_establishment_time(deadline)
    if resolution_error is not None:
        raise resolution_error

    # Preserve resolver order and try each TCP address with the same deadline,
    # without resolving again or granting a fresh budget to another address.
    last_error: OSError | None = None
    for family, kind, protocol, _, address in addresses:
        _remaining_establishment_time(deadline)
        sock = None
        try:
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(timeout)
            _set_establishment_timeout(sock, timeout, deadline)
            sock.connect(address)
            _remaining_establishment_time(deadline)
            return sock
        except BaseException as exc:
            if sock is not None:
                sock.close()
            if not isinstance(exc, OSError):
                raise
            _remaining_establishment_time(deadline)
            last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("getaddrinfo returned no addresses")


def _default_tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # RFC 9525 section 2 excludes the subject Common Name as a service identity.
    context.hostname_checks_common_name = False
    return context


def _receive_greeting(
    sock: socket.socket,
    host: str,
    *,
    tls_active: bool,
    deadline: float | None,
    timeout: float | None,
    max_response_lines: int | None,
    max_response_octets: int | None,
) -> Connection:
    receive_buffer = bytearray()
    if deadline is None:
        greeting = _receive_status_response(sock, receive_buffer)
    else:

        def check_deadline() -> None:
            _set_establishment_timeout(sock, timeout, deadline)

        greeting = _receive_status_response(
            sock, receive_buffer, check_interrupted=check_deadline
        )
        _remaining_establishment_time(deadline)

    # RFC 3977 section 5.1 permits only these four greeting codes, including
    # after RFC 8143 implicit TLS negotiation has completed.
    if greeting.code in (200, 201):
        connection = Connection(
            sock,
            greeting,
            host,
            max_response_lines=max_response_lines,
            max_response_octets=max_response_octets,
        )
        connection._receive_buffer = receive_buffer
        connection._tls_active = tls_active
        if deadline is not None:
            sock.settimeout(timeout)
            _remaining_establishment_time(deadline)
        return connection
    if greeting.code in (400, 502):
        raise GreetingRejected(greeting)
    raise ProtocolError(f"unexpected initial greeting status {greeting.code}")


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


def _encode_authinfo_command(
    variant: bytes, credential: bytes | str, credential_name: str
) -> bytes:
    try:
        credential_octets: bytes | None = (
            credential if isinstance(credential, bytes) else credential.encode("utf-8")
        )
    except UnicodeEncodeError:
        credential_octets = None
    if credential_octets is None:
        # The encoding exception holds the input, even if its display is suppressed.
        raise ValueError(f"{credential_name} must be valid UTF-8")
    if not credential_octets:
        raise ValueError(f"{credential_name} must not be empty")

    # Verified RFC 4643 erratum 1787 corrects user-pass-char to CTRL /
    # %x21-FF: NUL, TAB, LF, CR, and SP are excluded, while the other control
    # octets and DEL are legal. The optional whitespace extension is omitted.
    if any(octet in (0x00, 0x09, 0x0A, 0x0D, 0x20) for octet in credential_octets):
        raise ValueError(f"{credential_name} contains an invalid octet")

    encoded_arguments = variant + b" " + credential_octets
    if len(encoded_arguments) > _MAX_COMMAND_ARGUMENTS_OCTETS:
        raise ValueError("AUTHINFO arguments exceed 497 octets")

    command_line = b"AUTHINFO " + encoded_arguments + b"\r\n"
    if len(command_line) > _MAX_COMMAND_LINE_OCTETS:
        raise ValueError("AUTHINFO command line exceeds 512 octets")
    return command_line


def _validate_post_article(article: bytes) -> None:
    if not isinstance(article, bytes):
        raise TypeError("article must be bytes")
    if not article:
        raise ValueError("article must not be empty")
    if b"\x00" in article:
        raise ValueError("article must not contain NUL")

    # RFC 3977 section 3.6 requires canonical CRLF separation, at least one
    # header line, a header/body separator, and a final CRLF. RFC 5536 section
    # 2 and its RFC 5322/MIME base limit generated physical lines to 998
    # octets, excluding CRLF. Dot-stuffing is transport syntax and is not
    # included in this logical article-line limit.
    start = 0
    header_body_separator: int | None = None
    while start < len(article):
        lf = article.find(b"\n", start)
        if lf < 0 or lf == start or article[lf - 1] != 0x0D:
            raise ValueError("article lines must end with CRLF")
        content_end = lf - 1
        if article.find(b"\r", start, content_end) != -1:
            raise ValueError("article contains CR outside a CRLF pair")
        if content_end - start > _MAX_ARTICLE_LINE_OCTETS:
            raise ValueError("article line exceeds 998 octets")
        if header_body_separator is None and content_end == start:
            if start == 0:
                raise ValueError("article must contain at least one header line")
            header_body_separator = start
        start = lf + 1

    if header_body_separator is None:
        raise ValueError("article must contain a header/body separator")


def _send_post_article(sock: socket.socket, article: bytes) -> None:
    # RFC 3977 sections 3.1.1 and 6.3.1 require one extra leading dot on
    # logical dot-leading lines, followed by the exact multiline terminator.
    view = memoryview(article)
    start = 0
    while start < len(article):
        end = article.find(b"\r\n", start) + 2
        if article[start] == 0x2E:
            sock.sendall(b".")
        sock.sendall(view[start:end])
        start = end
    sock.sendall(b".\r\n")


def _redact_authinfo_response(response: StatusResponse) -> StatusResponse:
    # A non-conforming server could echo credentials in trailing commentary.
    # Retain the actionable status while preventing that text from escaping in
    # a returned representation.
    return StatusResponse(response.code, b"")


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


def _parse_capability_list(body: bytes) -> dict[str, tuple[str, ...]]:
    # RFC 3977 sections 3.3.1, 5.2.2, 9.4.3, 9.5, and 9.8 define this
    # grammar. Both names and arguments are valid UTF-8 tokens; names are
    # normalized because capability matching is case-insensitive.
    capabilities: dict[str, tuple[str, ...]] = {}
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

        # Coalesce runs of the two allowed separators without allocating an
        # empty token for each space or tab (RFC 3977 section 3.3.1).
        label, *arguments = re.split(rb"[ \t]+", line)
        if not _is_keyword(label):
            raise ProtocolError("capability label has invalid syntax")
        if any(not _is_token(argument) for argument in arguments):
            raise ProtocolError("capability argument has invalid syntax")

        normalized_label = label.upper()
        normalized_name = normalized_label.decode("ascii")
        if not capabilities and normalized_label != b"VERSION":
            raise ProtocolError("VERSION must be the first capability")
        if normalized_name in capabilities:
            raise ProtocolError("capability list contains a duplicate label")
        if normalized_label == b"VERSION" and not _are_version_arguments(arguments):
            raise ProtocolError("VERSION capability has invalid arguments")

        capabilities[normalized_name] = tuple(
            argument.decode("utf-8") for argument in arguments
        )

    if "VERSION" not in capabilities:
        raise ProtocolError("capability list does not contain VERSION")
    return capabilities


def _parse_active_group(line: bytes) -> ActiveGroup:
    # RFC 3977 sections 6.1.1, 7.6.3, and 9.8 define the four fields,
    # water-mark constraints, and grammar. RFC 6048 section 3.1 adds x, j,
    # and =newsgroup-name statuses.
    if not line or line[0] == 0x20 or line[-1] == 0x20:
        raise ProtocolError("active-list line has invalid field separation")
    if b"\t" in line:
        raise ProtocolError("active-list fields must be separated by spaces")

    fields = re.split(rb" +", line, maxsplit=4)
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

    return ActiveGroup(
        name=name.decode("utf-8"),
        high=high,
        low=low,
        status=status.decode("utf-8"),
    )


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
        name=name.decode("utf-8"),
        estimated_count=estimated_count,
        low=low,
        high=high,
    )


def _parse_overview_format(body: bytes) -> OverviewFormat:
    # RFC 3977 sections 8.4 and 9.6 fix the first seven entries and define
    # later fields for OVER. RFC 2980 section 2.1.7 permits bare header
    # descriptors in this same response for legacy XOVER.
    fields = () if not body else tuple(body[:-2].split(b"\r\n"))
    try:
        _validate_overview_format_fields(fields, allow_value_only=True)
    except ValueError as exc:
        raise ProtocolError(str(exc)) from exc
    return OverviewFormat(tuple(field.decode("ascii") for field in fields))


def _validate_overview_format(
    overview_format: OverviewFormat, *, allow_value_only: bool
) -> None:
    fields = overview_format.fields
    if not isinstance(fields, tuple) or any(
        not isinstance(field, str) for field in fields
    ):
        raise ValueError("overview format fields must be a tuple of strings")
    try:
        encoded_fields = tuple(field.encode("ascii") for field in fields)
    except UnicodeEncodeError:
        raise ValueError("overview format fields must be ASCII") from None
    _validate_overview_format_fields(encoded_fields, allow_value_only=allow_value_only)


def _validate_overview_format_fields(
    fields: tuple[bytes, ...], *, allow_value_only: bool
) -> None:
    if len(fields) < 7:
        raise ValueError("overview format is missing mandatory fields")

    normalized = tuple(field.lower() for field in fields[:7])
    if normalized[:5] != (
        b"subject:",
        b"from:",
        b"date:",
        b"message-id:",
        b"references:",
    ):
        raise ValueError("overview format has invalid mandatory headers")
    if normalized[5:] not in (
        (b":bytes", b":lines"),
        (b"bytes:", b"lines:"),
    ):
        raise ValueError("overview format has invalid mandatory metadata")

    if any(
        not _is_overview_additional_field(field, allow_value_only=allow_value_only)
        for field in fields[7:]
    ):
        raise ValueError("overview format has an invalid additional field")

    identities = {
        ("header", field[:-1]) for field in normalized[:5]
    } | {("metadata", b":bytes"), ("metadata", b":lines")}
    for field in fields[7:]:
        normalized_field = field.lower()
        identity = (
            ("metadata", normalized_field)
            if normalized_field.startswith(b":")
            else ("header", normalized_field.partition(b":")[0])
        )
        if identity in identities:
            raise ValueError("overview format contains a duplicate field")
        identities.add(identity)


def _parse_overview_record(
    line: bytes, additional_descriptors: dict[str, str], value_only_fields: dict[int, str]
) -> OverviewRecord:
    # RFC 3977 section 8.3 and verified erratum 1932 require all seven
    # mandatory fields after the article number, even when their values are empty.
    values = line.split(b"\t", 8)
    if len(values) < 8:
        raise ProtocolError("overview record is missing mandatory fields")

    article_number = _parse_overview_article_number(values[0])
    byte_count = _parse_overview_count(values[6], b":bytes")
    line_count = _parse_overview_count(values[7], b":lines")

    # RFC 3977 section 8.2 permits LIST OVERVIEW.FMT to omit database fields.
    # OVER fields identify themselves. Only bare legacy XOVER columns use the
    # advertised position (RFC 2980 sections 2.1.7 and 2.8).
    additional = []
    if len(values) == 9:
        # Visit only nonempty optional fields, advancing the positional index
        # across runs of tabs for legacy value-only XOVER columns.
        index = 0
        previous_end = 0
        for match in re.finditer(rb"[^\t]+", values[8]):
            index += match.start() - previous_end
            previous_end = match.end()
            value = match.group()
            descriptor = value_only_fields.get(index)
            if descriptor is None:
                descriptor = _parse_overview_additional_descriptor(value)
                descriptor = additional_descriptors.get(descriptor.lower(), descriptor)
            additional.append((descriptor, value))

    return OverviewRecord(
        article_number=article_number,
        subject=values[1],
        from_=values[2],
        date=values[3],
        message_id=values[4],
        references=values[5],
        byte_count=byte_count,
        line_count=line_count,
        additional=tuple(additional),
    )


def _format_header_field(field: str, *, allow_metadata: bool) -> str:
    if not isinstance(field, str):
        raise TypeError("header field must be str")
    try:
        encoded = field.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("header field must be ASCII") from None
    if not (
        _is_header_name(encoded)
        or (allow_metadata and _is_metadata_name(encoded))
    ):
        raise ValueError("header field has invalid syntax")
    return field


def _prepare_header_target(
    target: int | tuple[int, int | None] | str | None,
    *,
    allow_message_id: bool,
) -> tuple[str | None, int | tuple[int, int | None] | str | None]:
    if target is None:
        return None, None
    if isinstance(target, str):
        if not allow_message_id:
            raise TypeError(
                "XHDR target must be an article number, a two-item range, or None"
            )
        argument, message_id = _format_article_target(target)
        return argument, message_id
    return _prepare_overview_target(target)


def _parse_header_value(
    line: bytes, *, allow_zero: bool, legacy_xhdr: bool
) -> HeaderValue:
    number_octets, separator, value = line.partition(b" ")
    article_number = _parse_article_number(number_octets)
    if article_number > _MAX_ARTICLE_NUMBER or (
        article_number == 0 and (not allow_zero or number_octets != b"0")
    ):
        raise ProtocolError("header value article number is out of range")
    # RFC 3977 section 8.5.2 requires HDR servers to replace tabs.
    if not legacy_xhdr and b"\t" in value:
        raise ProtocolError("header value contains a tab")
    if not separator:
        value = b""
    elif legacy_xhdr:
        # RFC 2980 section 2.6 permits one or more separating spaces.
        value = value.lstrip(b" ")
    return HeaderValue(article_number=article_number, value=value)


def _header_target_contains(
    target: int | tuple[int, int | None] | str | None,
    article_number: int,
    *,
    current_article_number: int | None,
) -> bool:
    if isinstance(target, str):
        return True
    if isinstance(target, tuple):
        return _overview_target_contains(target, article_number)
    if isinstance(target, int) and not isinstance(target, bool):
        return article_number == target
    return current_article_number is None or article_number == current_article_number


def _format_article_target(target: int | str | None) -> tuple[str | None, str | None]:
    if target is None:
        return None, None
    if isinstance(target, int) and not isinstance(target, bool):
        return str(_validate_requested_article_number(target)), None
    if not isinstance(target, str):
        raise TypeError("article target must be an article number or Message-ID")

    try:
        message_id = target.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("Message-ID must be ASCII") from None
    if not _is_message_id(message_id):
        raise ValueError("Message-ID has invalid syntax")
    return target, target


def _parse_article_identity(remainder: bytes, *, allow_zero: bool) -> ArticleIdentity:
    # RFC 3977 sections 6.2 and 9.4.2 require an article number and
    # Message-ID before any optional trailing commentary.
    fields = remainder.split(b" ", 2)
    if len(fields) < 2:
        raise ProtocolError("article response must contain number and message-id")

    article_number = _parse_article_number(fields[0])
    if (
        article_number > _MAX_ARTICLE_NUMBER
        or (article_number == 0 and (not allow_zero or fields[0] != b"0"))
    ):
        raise ProtocolError("article response number is out of range")
    message_id = fields[1]
    if not _is_message_id(message_id):
        raise ProtocolError("article response message-id has invalid syntax")
    return ArticleIdentity(
        article_number=article_number,
        message_id=message_id.decode("ascii"),
    )


def _parse_overview_article_number(value: bytes) -> int:
    number = _parse_article_number(value)
    if not 1 <= number <= _MAX_ARTICLE_NUMBER:
        raise ProtocolError("overview article number is out of range")
    return number


def _parse_overview_count(value: bytes, name: bytes) -> int | None:
    # RFC 3977 section 8.3.2 requires an empty field when the corresponding
    # metadata item is absent or unavailable in the overview database.
    if not value:
        return None
    if not all(0x30 <= octet <= 0x39 for octet in value):
        raise ProtocolError(f"overview {name.decode()} value is not a decimal integer")
    try:
        return int(value)
    except ValueError:
        # Python may impose an implementation limit on decimal conversion.
        raise ProtocolError(f"overview {name.decode()} value is too large") from None


def _is_overview_additional_field(value: bytes, *, allow_value_only: bool) -> bool:
    if value.startswith(b":"):
        return _is_metadata_name(value)
    if allow_value_only and value.endswith(b":"):
        return _is_header_name(value[:-1])
    return value.lower().endswith(b":full") and _is_header_name(value[:-5])


def _parse_overview_additional_descriptor(value: bytes) -> str:
    # RFC 3977 section 9.4.3: a nonempty hdr-n-content begins with either
    # header-name ":" SP or metadata-name SP, followed by uninterpreted bytes.
    separator = value.find(b" ")
    if separator >= 0:
        name = value[:separator]
        if _is_metadata_name(name):
            return name.decode("ascii")
        if name.endswith(b":") and _is_header_name(name[:-1]):
            return name.decode("ascii") + "full"
    raise ProtocolError("overview record has an invalid additional field value")


def _is_header_name(value: bytes) -> bool:
    return bool(value) and all(
        0x21 <= octet <= 0x39 or 0x3B <= octet <= 0x7E for octet in value
    )


def _is_metadata_name(value: bytes) -> bool:
    return value.startswith(b":") and _is_header_name(value[1:])


def _prepare_overview_target(
    target: int | tuple[int, int | None],
) -> tuple[str, int | tuple[int, int | None]]:
    """Format the command argument and retain normalized numbers for row checks."""
    if isinstance(target, int) and not isinstance(target, bool):
        number = _validate_requested_article_number(target)
        return str(number), number
    if not isinstance(target, tuple) or len(target) != 2:
        raise TypeError(
            "overview target must be an article number or a two-item range"
        )

    first, last = target
    first = _validate_requested_article_number(first)
    if last is None:
        return f"{first}-", (first, None)
    last = _validate_requested_article_number(last)
    return f"{first}-{last}", (first, last)


def _validate_requested_article_number(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("article number must be int")
    if not 1 <= value <= _MAX_ARTICLE_NUMBER:
        raise ValueError("article number must be between 1 and 2147483647")
    return int(value)


def _validate_article_line_limit(value: int | None) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("max_line_octets must be int or None")
    if value < 0:
        raise ValueError("max_line_octets must not be negative")
    return value


def _validate_response_limit(value: int | None, name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be int or None")
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


def _overview_target_contains(
    target: int | tuple[int, int | None], article_number: int
) -> bool:
    if isinstance(target, int):
        return article_number == target
    first, last = target
    return article_number >= first and (last is None or article_number <= last)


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


def _is_message_id(value: bytes) -> bool:
    # RFC 3977 section 9.8 defines the protocol argument syntax. RFC 5536's
    # stricter article-header grammar is not imposed on NNTP response tokens.
    return (
        3 <= len(value) <= 250
        and value.startswith(b"<")
        and value.endswith(b">")
        and all(
            0x21 <= octet <= 0x3D or 0x3F <= octet <= 0x7E
            for octet in value[1:-1]
        )
    )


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


def _are_version_arguments(arguments: list[bytes]) -> bool:
    return bool(arguments) and all(
        1 <= len(argument) <= 6
        and argument[0] != 0x30
        and all(0x30 <= octet <= 0x39 for octet in argument)
        for argument in arguments
    )


def _receive_status_response(
    sock: socket.socket,
    receive_buffer: bytearray,
    *,
    check_interrupted: Callable[[], None] | None = None,
) -> StatusResponse:
    # RFC 3977 section 3.1 includes CRLF in this 512-octet limit.
    line = _read_line(
        sock, receive_buffer, _MAX_STATUS_LINE_OCTETS, check_interrupted=check_interrupted
    )
    try:
        return parse_status_line(line)
    except ValueError as exc:
        raise ProtocolError("invalid response line") from exc


def _receive_multiline_body(
    sock: socket.socket,
    receive_buffer: bytearray,
    *,
    max_response_lines: int | None = None,
    max_response_octets: int | None = None,
    check_interrupted: Callable[[], None] | None = None,
) -> bytes:
    # RFC 3977 section 3.1.1 defines dot-stuffing and the exact terminator,
    # and explicitly places no generic length limit on multiline data lines.
    body = bytearray()
    for content in _iter_multiline_lines(
        sock,
        receive_buffer,
        max_response_lines=max_response_lines,
        max_response_octets=max_response_octets,
        check_interrupted=check_interrupted,
    ):
        body.extend(content)
        body.extend(b"\r\n")
    return bytes(body)


def _iter_multiline_lines(
    sock: socket.socket,
    receive_buffer: bytearray,
    *,
    max_line_octets: int | None = None,
    max_response_lines: int | None = None,
    max_response_octets: int | None = None,
    check_interrupted: Callable[[], None] | None = None,
) -> Iterator[bytes]:
    response_lines = 0
    response_octets = 0
    while True:
        # A bounded logical line can require one additional wire octet for
        # dot-stuffing, plus CRLF. Limiting the read at that boundary prevents
        # an unterminated peer line from growing the receive buffer without
        # bound. RFC 3977 section 3.1.1 otherwise defines no generic limit.
        read_limits: list[tuple[int, str]] = []
        if max_response_lines is not None and response_lines >= max_response_lines:
            # Three octets are enough to recognize the terminating dot line.
            read_limits.append((3, "max_response_lines"))
        if max_response_octets is not None:
            remaining_octets = max_response_octets - response_octets
            # A logical line includes CRLF and can require one extra wire
            # octet for dot-stuffing. Preserve room for the three-octet
            # terminator even when the logical response budget is exhausted.
            read_limits.append((max(3, remaining_octets + 1), "max_response_octets"))
        if max_line_octets is not None:
            read_limits.append((max_line_octets + 3, "max_line_octets"))

        read_limit = (
            None if not read_limits else min(read_limits, key=lambda item: item[0])
        )
        try:
            line = _read_line(
                sock,
                receive_buffer,
                None if read_limit is None else read_limit[0],
                check_interrupted=check_interrupted,
            )
        except ProtocolError as exc:
            if read_limit is None:
                raise
            if read_limit[1] == "max_response_lines":
                assert max_response_lines is not None
                raise ResponseLimitError(
                    "max_response_lines", max_response_lines
                ) from exc
            if read_limit[1] == "max_response_octets":
                assert max_response_octets is not None
                raise ResponseLimitError(
                    "max_response_octets", max_response_octets
                ) from exc
            assert max_line_octets is not None
            raise ProtocolError(
                f"multiline data line exceeds {max_line_octets} octets"
            ) from exc
        if not line.endswith(b"\r\n"):
            raise ProtocolError("multiline data line must end with CRLF")

        content = line[:-2]
        if b"\x00" in content or b"\r" in content or b"\n" in content:
            raise ProtocolError("multiline data line contains a forbidden octet")
        if line == b".\r\n":
            return
        if content.startswith(b"."):
            content = content[1:]
        if max_line_octets is not None and len(content) > max_line_octets:
            raise ProtocolError(
                f"multiline data line exceeds {max_line_octets} octets"
            )
        if max_response_lines is not None and response_lines >= max_response_lines:
            raise ResponseLimitError("max_response_lines", max_response_lines)
        line_octets = len(content) + 2
        if max_response_octets is not None and line_octets > (
            max_response_octets - response_octets
        ):
            raise ResponseLimitError("max_response_octets", max_response_octets)
        response_lines += 1
        response_octets += line_octets
        yield content


def _read_line(
    sock: socket.socket,
    receive_buffer: bytearray,
    max_octets: int | None = None,
    *,
    check_interrupted: Callable[[], None] | None = None,
) -> bytes:
    search_start = 0
    while True:
        if check_interrupted is not None:
            check_interrupted()
        newline = receive_buffer.find(b"\n", search_start)
        if newline >= 0:
            line_end = newline + 1
            if max_octets is not None and line_end > max_octets:
                break
            line = bytes(receive_buffer[:line_end])
            del receive_buffer[:line_end]
            return line

        if max_octets is not None and len(receive_buffer) >= max_octets:
            break

        receive_octets = _RECEIVE_CHUNK_OCTETS
        if max_octets is not None:
            receive_octets = min(
                receive_octets, max_octets - len(receive_buffer)
            )
        # Previously scanned octets contain no LF. Search only new data so
        # long multiline lines (RFC 3977 section 3.1.1) take linear work.
        search_start = len(receive_buffer)
        chunk = sock.recv(receive_octets)
        if not chunk:
            raise ConnectionError("connection closed before complete response line")
        receive_buffer.extend(chunk)

    raise ProtocolError(f"response line is not terminated within {max_octets} octets")
