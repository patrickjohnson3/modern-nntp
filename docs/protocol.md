# Protocol notes

The protocol implementation is based on the published NNTP and Netnews
specifications. CPython's former `nntplib` module is not a specification or a
design source for this project.

## Standards

The normative sources are:

- [RFC 3977](https://www.rfc-editor.org/rfc/rfc3977.html), the base Network
  News Transfer Protocol;
- [RFC 4642](https://www.rfc-editor.org/rfc/rfc4642.html), the NNTP `STARTTLS`
  extension;
- [RFC 8143](https://www.rfc-editor.org/rfc/rfc8143.html), updated TLS security
  requirements for NNTP;
- [RFC 9525](https://www.rfc-editor.org/rfc/rfc9525.html), TLS service identity
  verification, superseding RFC 6125 referenced by RFC 8143;
- [RFC 8996](https://www.rfc-editor.org/rfc/rfc8996.html), which deprecates TLS
  1.0 and TLS 1.1, including for NNTP;
- [RFC 4643](https://www.rfc-editor.org/rfc/rfc4643.html), NNTP
  authentication;
- [RFC 5536](https://www.rfc-editor.org/rfc/rfc5536.html), the Netnews article
  format;
- [RFC 5537](https://www.rfc-editor.org/rfc/rfc5537.html), Netnews architecture
  and protocol semantics; and
- [RFC 6048](https://www.rfc-editor.org/rfc/rfc6048.html), additions to the
  `LIST` command.

Errata attached to these RFCs must be checked when implementing affected
behavior. Older documents such as RFC 977, RFC 1036, and RFC 2980 may explain
deployed behavior, but they do not override the specifications above. Any
compatibility behavior taken from an obsolete or non-standard source must be
isolated, tested, and documented as such.

## Other implementations

[`nntp-rs`](https://docs.rs/nntp-rs/latest/nntp_rs/) is an MIT-licensed Rust
NNTP client that may be useful as a non-normative comparison source when
reviewing command coverage, response handling, interoperability edge cases,
and tests. Its broader feature set and async architecture are not design goals
for this project; behavior in `modern-nntp` remains grounded in the RFCs and
current project requirements rather than compatibility with another client.

## Wire model

NNTP is a command-and-response protocol over a reliable byte stream. The base
service uses TCP port 119. A session starts with the server greeting and ends
with `QUIT` or loss of the connection.

Commands and status responses are lines terminated by CRLF. They are bounded
by the line-length rules in RFC 3977; those limits are octet limits, not Python
character counts. A response begins with a three-digit status code. Its first
digit describes the broad outcome:

- `1`: information;
- `2`: command completed;
- `3`: command accepted so far and more input is required;
- `4`: the command was syntactically correct but failed; and
- `5`: the command was unknown, unsupported, unavailable, or had a syntax
  error.

Some successful responses are followed by multiline data. The data ends with
a line containing a single period. A period at the beginning of an actual data
line is doubled on the wire and must be removed when reading. Sending article
data applies the inverse operation. The terminator and dot-stuffing rules must
be handled at the byte boundary before article parsing or text decoding.

RFC 3977 Section 3.1.1 deliberately specifies no generic multiline data-line
length. That protocol freedom does not require a client to accumulate
unlimited data. `modern-nntp` applies configurable connection-level aggregate
limits to responses that its command APIs materialize: 100,000 logical data
lines and 67,108,864 logical octets by default. Octets are counted after
dot-unstuffing and include each data line's CRLF; the initial status line, extra
stuffing octet, and terminating dot line are excluded. Limit enforcement occurs
while receiving. Since stopping before the terminator loses synchronization, a
limit violation raises `ResponseLimitError` and invalidates the connection.

## Session behavior

The client should discover extensions with `CAPABILITIES` instead of assuming
that a server supports them. Capabilities can change during a session,
including after `MODE READER`, authentication, or TLS negotiation, so cached
capabilities must be refreshed when the RFC requires it.

A `200` greeting permits posting and a `201` greeting is read-only. Group and
article selection are server-side session state; the client must not claim a
selection that the server did not confirm. Status codes are interpreted in the
context of the command, because the presence and format of following data are
command-specific.

RFC 3977 Section 5.4 defines `QUIT` as the orderly session shutdown command and
`205` as its successful response. After `205` over TLS, the client attempts to
send `close_notify` without waiting for the peer's TLS alert, as permitted by
[RFC 5246 Section 7.2.1](https://www.rfc-editor.org/rfc/rfc5246.html#section-7.2.1)
and [RFC 9846 Section 6.1](https://www.rfc-editor.org/rfc/rfc9846.html#section-6.1).
If the transport cannot finish that write immediately, local cleanup still
proceeds and `quit()` returns the confirmed `205` unless `abort()` wins.
Section 3.2.1 requires clients to be prepared for generic failure responses,
which remain inspectable even though a conforming server sends only `205` for
the argument-free command. Every `quit()` outcome closes the local connection;
unexpected non-failure responses raise `ProtocolError`. In contrast, `close()`
and context-manager exit only release the local transport and never send
protocol bytes.

`abort()` is a local, terminal interruption policy, not an NNTP command.
RFC 3977 Section 5.4.2 also requires servers to handle clients that disconnect
without QUIT. Abort shuts down the transport without sending protocol bytes;
the owning thread releases it and never attempts to resume an interrupted
exchange. In particular, an interrupted multiline response cannot count as
normal completion without its terminating dot line (Section 3.1.1). During
STARTTLS, an aborted handshake leaves the connection unusable, consistent with
RFC 4642 Section 2.2.2's requirement to start TLS after `382` and recommendation
to close after negotiation failure. The thread-ownership and completion-race
contract is described in [the design notes](design.md#ownership-and-interruption).

### Expired current articles

RFC 3977 Section 6.2.1.2 requires unsuccessful article retrieval to leave the
current article number unchanged. As an interoperability exception, the client
accepts `423` for an implicit current-article request whose article has expired,
as described by held errata [2004](https://www.rfc-editor.org/errata/eid2004)
and [2037](https://www.rfc-editor.org/errata/eid2037). It clears the known article
identity but preserves the cursor, including its number when known, so `NEXT`
and `LAST` can find the next or previous existing article under Sections 6.1.3
and 6.1.4. In contrast, `420` confirms an invalid current article number and
disables navigation until a new cursor is selected.

## POST failure boundary

RFC 3977 Section 6.3.1 separates POST into an initial command exchange and the
article transfer authorized by a `340` response. Protocol-valid initial and
final responses, including rejection statuses, remain returned results. If the
exchange instead fails during transport or response parsing, `PostError`
reports whether article transmission may have begun. The flag is false for
failures sending `POST` or obtaining a usable initial response, and true from
the first attempted article-data write through receipt and parsing of the final
response. The original exception is retained as the cause.

A true `transmission_may_have_begun` value does not mean that the server
accepted the article. In particular, RFC 3977 notes that a session can be
interrupted after the server accepted an article but before its affirmative
response reaches the client. The flag exposes only the transport boundary and
does not add retry or delivery policy.

Explicit abort during the exchange preserves this boundary: `PostError` chains
`ConnectionAbortedError`, with a false flag if interruption was observed before
the first article-write attempt and a true flag after that attempt. Shutdown
cannot retract bytes already sent or resolve the server-acceptance uncertainty
described by RFC 3977 Section 6.3.1.2.

## Overview data

RFC 3977 Section 8.2 permits `LIST OVERVIEW.FMT` to omit fields whose database
consistency is unknown and requires omission of inconsistent fields. Section
8.3.2 nevertheless returns all stored fields. The advertised optional fields
therefore cannot be treated as a complete positional schema. Nonempty optional
values carry their header or metadata names under Section 9.4.3's
`hdr-n-content` grammar. The client identifies them by those names, including
fields omitted from the advertisement, and retains their wire order. Anonymous
empty optional fields are skipped because their identities cannot reliably be
inferred from the advertisement; absent entries are never synthesized.

RFC 3977 Section 8.3.2 and verified erratum
[1932](https://www.rfc-editor.org/errata/eid1932) require the first eight
`OVER` fields to be present, but the content of a field may be empty. The same
null-field convention applies to legacy `XOVER` under RFC 2980 Section 2.8.
`OverviewRecord.byte_count` and `line_count` are integers when the corresponding
metadata is present and `None` when its mandatory field has no value. A reported
zero remains the integer zero.

For interoperability with RFC 2980 Sections 2.1.7 and 2.8,
`list_overview_format()` also accepts bare optional header descriptors such as
`Reply-To:`. `xover()` uses the advertised position for those value-only columns
and returns the original descriptor and field bytes when present. A format
with bare optional descriptors is rejected by `overview()` before sending
`OVER`.

## Legacy XHDR compatibility

`Connection.xhdr()` is an explicit interoperability operation based on RFC
2980 Section 2.6. It preserves tabs in header values. RFC 3977 Section 8.5.2
requires servers to replace tabs with spaces for standardized `HDR`. In addition
to numeric header rows, XHDR accepts the two documented no-match forms: a 221
response followed immediately by the multiline terminator, or a sole exact
`(none)` line followed by the terminator. Both return an empty value tuple.
The marker is not accepted for `HDR`, mixed with numeric rows, repeated, or
matched case-insensitively.
