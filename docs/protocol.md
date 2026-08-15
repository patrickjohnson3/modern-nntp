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
`205` as its successful response. The server then closes its side; the client
does not wait for a second EOF indication before releasing its transport.
Section 3.2.1 requires clients to be prepared for generic failure responses,
which remain inspectable even though a conforming server sends only `205` for
the argument-free command. Every `quit()` outcome closes the local connection;
unexpected non-failure responses raise `ProtocolError`. In contrast, `close()`
and context-manager exit only release the local transport and never send
protocol bytes.

## Overview data

RFC 3977 standardizes `OVER` and `LIST OVERVIEW.FMT`. The older `XOVER`
command from RFC 2980 is available only through an explicit compatibility
method and is never used as a hidden fallback. Both operations share the same
`OverviewFormat` validation, byte-preserving parser, and `OverviewRecord`
result. Standards-based `OVER` remains the primary operation. The `OVER`
capability advertises both modern commands, while the `LIST` capability
independently lists `OVERVIEW.FMT` among the available `LIST` variants.
Capability discovery is advisory for clients: a server must not require a
prior `CAPABILITIES` command before accepting an advertised operation.

Overview records are interpreted using a recently obtained `LIST
OVERVIEW.FMT` response rather than a fixed local field order. The response's
first seven entries are the five mandatory headers followed by `:bytes` and
`:lines`; RFC 3977 explicitly permits the legacy spellings `Bytes:` and
`Lines:` in this format response. [Verified RFC 3977 erratum
1932](https://www.rfc-editor.org/errata/eid1932) clarifies that all seven
corresponding fields are mandatory in each `OVER` record. Additional
advertised field descriptors retain their order and exact ASCII spelling,
while their record values remain bytes. RFC 3977 Section 8.4 and the Section
9.6 grammar require one case-insensitive descriptor per field: additional
entries are either metadata names beginning with `:` or header names ending in
`:full`. A malformed, non-ASCII, contradictory, or duplicate caller-provided
format is rejected before `OVER` is sent.

Numeric and range forms of `OVER` require a selected group. A range with no
existing articles is represented by status 423, not by an empty successful
224 data block. Header-derived overview values remain bytes because RFC 3977
requires clients to accept values that are not UTF-8. Article numbers and the
two mandatory decimal metadata values are converted to integers only after
their wire syntax has been validated.

The compatibility `XOVER` method supports the same numeric and range target
forms needed by reader integrations. RFC 2980 uses status 420 rather than 423
when a requested range has no articles. Valid legacy and generic rejection
responses remain inspectable, and an empty successful 224 block is malformed.
Callers decide whether and when to retry a rejected `OVER` with `XOVER`.

## Header field retrieval

RFC 3977 Section 8.5 standardizes `HDR` for a named header or metadata field.
`Connection.hdr()` accepts a current article, an article number, a numeric
range, or a Message-ID. Numeric/current forms require a selected group, and the
current form follows the same confirmed-current validation used elsewhere.
Field names are validated as ASCII header names without a colon or metadata
names with a leading colon before any command is sent.

A successful 225 response is parsed incrementally into immutable
`HeaderValue(article_number, value)` records. Article numbers are validated
against the requested target; values remain bytes. Empty field contents are
preserved. Semantic row failures are reported only after the multiline block
has been drained, while framing loss invalidates the connection. Status 412
clears stale group/article state, and a 420 response to the current form clears
stale current-article state. Other complete 4xx/5xx responses, including 423,
430, and 503, retain their code and commentary without consuming a body.

`Connection.xhdr()` is a narrowly scoped RFC 2980 Section 2.6 compatibility
operation for numeric ranges, individual article numbers, and the current
article. It accepts header names, not RFC 3977 metadata names, expects the
legacy 221 success status, and accepts the extension's one-or-more-space row
separator. It deliberately omits the obsolete Message-ID form, whose response
replaces the numeric row key with a Message-ID and is not needed by the reader
integration. `HDR` remains the standards-based primary operation; callers
select `XHDR` explicitly when server interoperability requires it.

## Implicit TLS

RFC 8143 Sections 2 and A.2 define implicit TLS as negotiating TLS immediately
after opening the connection, before any NNTP greeting or command, normally on
TCP port 563. `connect_tls()` implements that sequence and then passes the
protected socket through the same greeting parsing and validation path as a
plaintext connection.

The default context comes from `ssl.create_default_context()`, using system
trust with certificate and hostname verification. The connection hostname is
passed as `server_hostname` for both SNI and identity checking. The ordinary
connection timeout also governs the TLS handshake and later socket I/O. A
caller-supplied `ssl.SSLContext` is an explicit policy choice. Handshake,
certificate, hostname, malformed-greeting, rejected-greeting, and premature-EOF
failures all close the owned transport deterministically.

## STARTTLS

RFC 4642 Section 2.2 defines `STARTTLS` as a non-pipelineable command. Status
382 begins TLS negotiation with the octet immediately following the response
CRLF. Statuses 502 and 580 reject the upgrade; generic 4xx/5xx failures are
preserved for callers, but RFC 4642 expressly prohibits 480 and 483 responses
to this command. A rejection leaves the plaintext session usable unless status
400 has closed it. After 382, handshake, certificate, hostname, and socket
failures are fatal because the stream cannot safely return to plaintext.

Because chunked socket reads can retain later octets, the receive buffer must
be empty after the 382 response. Retained plaintext at that boundary is a
protocol error and is never discarded or interpreted as TLS or post-TLS data.
The empty buffer is reset again after a successful handshake.

The default client context comes from `ssl.create_default_context()`. The
hostname used to open the connection is supplied for both SNI and certificate
identity checking, as required by RFC 8143 Sections 3.3 and A.5. TLS versions,
ciphers, and trust roots follow Python and system security policy; in
particular, this code does not reproduce RFC 4642's obsolete cipher guidance.
A caller may instead supply an `ssl.SSLContext` directly and is responsible for
its policy.

After a successful handshake, RFC 4642 Section 2.2.2 resets the NNTP protocol
to the state immediately after the initial greeting without sending another
greeting. Selected group and current article are therefore discarded. The
implementation does not cache capabilities or overview formats, so it has no
such cache to clear; callers must issue `CAPABILITIES` again before relying on
extension knowledge from the plaintext session. Capabilities are not
rediscovered automatically.

Authentication secrets must not be sent over an unprotected connection unless
the caller has made that choice explicitly. Secrets must never appear in
diagnostics or logs.

## AUTHINFO USER/PASS

RFC 4643 Sections 2.2 and 2.3 define the non-pipelineable `AUTHINFO USER` /
`AUTHINFO PASS` exchange. A `281` response to `USER` completes authentication
without a password. Only `381` requests the immediately following `PASS`;
every other response ends the attempt, and `PASS` itself must not receive
`381`. Complete 4xx/5xx rejections are returned without invalidating an
otherwise usable session, except for the generic closing status 400. Status
480 is expressly prohibited for AUTHINFO, and an impossible continuation or
success status is treated as a protocol violation.

Verified RFC 4643 [erratum
1787](https://www.rfc-editor.org/errata/eid1787) corrects the baseline
credential grammar to `CTRL / %x21-FF`. Accordingly, generated usernames and
passwords may contain the protocol's legal control octets and DEL but may not
contain NUL, tab, CR, LF, or space. The optional, ambiguous server extension
for whitespace credentials is deliberately unsupported. Credentials are
accepted as exact `bytes` or as `str` values encoded strictly as UTF-8 without
canonicalization. Empty credentials are rejected by the grammar; UTF-8 BOM
octets have no special meaning and are permitted. Every supplied credential is
validated against RFC 3977's command argument and line limits before `USER` is
written.

The public password argument is optional because `USER` can itself receive
281. If `USER` receives 381 and no password was supplied, the client raises a
local error without sending `PASS`; the complete 381 response leaves protocol
framing intact, so the unauthenticated connection remains usable.

Cleartext USER/PASS is protected by TLS by default. Plaintext use requires the
explicit keyword-only `allow_insecure=True` override; capability advertisement
alone does not weaken that policy. The internal command path reserves the
`AUTHINFO` keyword so it cannot bypass this check or the credential-redaction
rules. After success, the connection rejects another authentication attempt
and, as required by RFC 4642, does not permit a later STARTTLS upgrade.
USER/PASS does not itself install a security layer or reset selected
group/current article state. Capabilities are not cached, so callers must issue
`CAPABILITIES` again before relying on pre-authentication knowledge that RFC
4643 says may have changed.

The returned status retains only the response code. AUTHINFO trailing
commentary is discarded because a non-conforming server could echo a username
or password into it. Credentials are never retained on the connection. Python
`str` and `bytes` values and the temporary encoded command bytes are immutable
and cannot be securely erased, so callers should avoid retaining credentials
longer than their own policy requires.

## Article data

Transport framing and article syntax are separate concerns. RFC 3977 defines
how articles cross the NNTP connection; RFC 5536 defines article syntax and
headers, with RFC 5537 supplying the wider Netnews semantics.

`ARTICLE`, `HEAD`, `BODY`, and `STAT` accept the current article, an article
number, or a Message-ID as specified by RFC 3977 Sections 6.2.1 through 6.2.4.
The current and numeric forms require a selected group. A successful numeric
form changes the current article; a Message-ID form never does, even when the
server returns a nonzero article number. Successful responses preserve the
returned article number and Message-ID, including the permitted zero article
number for Message-ID lookup. The NNTP protocol Message-ID grammar in RFC 3977
Section 9.8 governs command arguments and response identities; RFC 5536's
stricter Message-ID header grammar is not used to reject an otherwise valid
protocol response.

Status 412 confirms that the selected group is invalid, while 420 confirms an
invalid current article number. Held RFC 3977 [erratum
2004](https://www.rfc-editor.org/errata/eid2004) and [erratum
2037](https://www.rfc-editor.org/errata/eid2037) record the ambiguity between
420 and 423 when an implicit current number no longer refers to an article.
The client preserves either response and discards any locally confirmed
current-article identity; an explicit numeric 423 leaves the prior current
article unchanged.

`HEAD` excludes the empty line separating headers and body, `BODY` excludes
that separator and may be empty, and `ARTICLE` includes the headers, separator,
and body. Their multiline content is exposed as received CRLF-terminated lines
after NNTP dot-unstuffing. Content must be consumed completely before another
command is sent. Closing content before exhaustion invalidates the connection
rather than attempting to resynchronize it. `STAT` returns only the
status-line identity. Valid 4xx and 5xx command responses do not consume a
multiline block.
No article, header, MIME, or charset validation occurs at this boundary;
non-conformant stored articles remain opaque bytes for higher layers to handle.

`article()`, `head()`, and `body()` accept an optional keyword-only
`max_line_octets`. `None` preserves RFC 3977's unbounded multiline-line
behavior. A non-negative integer limits each logical content line after
dot-unstuffing and excluding its CRLF; zero therefore permits only empty
content lines. The receiver allows at most that logical size plus one possible
wire dot-stuffing octet and CRLF for a content-line read, and limits each such
socket read to the remaining allowance. Any content already read together with
the preceding status line is independently bounded by that status line's
512-octet read. An oversized or unterminated line is therefore rejected before
an arbitrarily large line is materialized, and the connection is closed because
unread multiline framing cannot be reused. The option is a per-line safety
bound, not a total article byte or line-count limit; callers can enforce total
policy incrementally while consuming the stream.

## Article posting

RFC 3977 Section 6.3.1 defines `POST` as a non-pipelineable two-stage exchange.
The client sends article data only after status 340, then waits for status 240
or a failure response after the terminating line. An initial rejection sends no
article octets. Either initial or final valid 4xx/5xx status is preserved; a
generic 400 still closes the session. Loss of transport or framing after the
server requests the article is fatal, and a missing final response leaves the
posting outcome unknown as described by RFC 3977.

`post()` accepts a complete `bytes` proto-article. It must contain at least one
header line, an empty CRLF header/body separator, and canonical CRLF-delimited
lines, and it must end in CRLF. NUL and bare CR or LF are rejected. Physical
logical lines are limited to 998 octets excluding CRLF by RFC 5536 Section 2.2
and its RFC 5322/MIME base; the extra transport dot is not counted. The method
does not decode content or validate header fields, MIME, mandatory Netnews
headers, moderation policy, or Message-ID semantics. RFC 5537 makes those
proto-article and injection concerns rather than NNTP framing transformations.

Outbound framing preserves every supplied article octet, doubles one leading
period on each dot-leading logical line, and appends the exact `.` CRLF
terminator. The internal command path reserves `POST`, preventing the posting
operation from entering its continuation state without completing the article
exchange.

## Article navigation

RFC 3977 Sections 6.1.3 and 6.1.4 define `LAST` and `NEXT` as no-argument
commands that move the server's current article to the highest existing lower
number or lowest existing higher number, respectively. Article numbers need
not be contiguous, and the client does not infer either result from the
selected group's water marks. A successful `223` response uses the same
article-number and Message-ID representation as `STAT`.

A selected group and a valid server-side current article are required. After a
successful `GROUP`, the server has selected the first article when the group is
non-empty even though the client cannot yet construct an `ArticleIdentity`
because the `211` response contains no Message-ID. Consequently, an unknown
local identity alone does not prevent navigation. A selection whose zero
estimate proves it was empty does prevent navigation until another command has
established an article.

Responses `421` and `422` report that no next or previous existing article is
available. Held RFC 3977 [erratum
2003](https://www.rfc-editor.org/errata/eid2003) clarifies that these responses
are not limited to reaching the reported high or low water mark and records
the precedence of `412`, `420`, and `421`/`422`. Responses `421` and `422`
preserve the selected group and current-article identity. Although `412` and
`420` do not themselves change server state, they prove that the client's
cached selection or current-article identity was already stale: `412` clears
both values locally, while `420` preserves the selected group and clears the
current article. Each valid rejection leaves the connection usable; the
generic `400` response still closes the session. A malformed `223` or a result
that does not move in the command's required direction makes the local and
server state unknowably different and invalidates the connection.

The lowest protocol layer should preserve received octets. Higher-level
decoding must be explicit and must not change line endings, silently replace
invalid data, or confuse NNTP framing with article content. Posting must
validate protocol line limits before any bytes are written.

## Scope boundaries

The client is for reader and posting workflows. Server implementation,
server-to-server transit, streaming feeds, local spool management, and an
article object model are outside the scope. Extensions will be added
only for a demonstrated client use case and a supporting specification.
