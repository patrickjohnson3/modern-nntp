# Protocol notes

The protocol implementation is based on the published NNTP and Netnews
specifications. CPython's former `nntplib` module is not a specification or a
design source for this project.

## Standards

The initial normative sources are:

- [RFC 3977](https://www.rfc-editor.org/rfc/rfc3977.html), the base Network
  News Transfer Protocol;
- [RFC 4642](https://www.rfc-editor.org/rfc/rfc4642.html), the NNTP `STARTTLS`
  extension;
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

`STARTTLS` upgrades the existing connection as specified by RFC 4642. After a
successful upgrade, knowledge obtained from the plaintext session must be
discarded and capabilities discovered again. Authentication secrets must not
be sent over an unprotected connection unless the caller has made that choice
explicitly. Secrets must never appear in diagnostics or logs.

## Article data

Transport framing and article syntax are separate concerns. RFC 3977 defines
how articles cross the NNTP connection; RFC 5536 defines article syntax and
headers, with RFC 5537 supplying the wider Netnews semantics.

The lowest protocol layer should preserve received octets. Higher-level
decoding must be explicit and must not change line endings, silently replace
invalid data, or confuse NNTP framing with article content. Posting must
validate protocol line limits before any bytes are written.

## Initial scope boundaries

The client is for reader and posting workflows. Server implementation,
server-to-server transit, streaming feeds, local spool management, and an
article object model are outside the initial scope. Extensions will be added
only for a demonstrated client use case and a supporting specification.
