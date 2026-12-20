# Design notes

## Goals

The project provides a small, synchronous Python client for ordinary NNTP
reader and posting operations. Correct wire behavior, clear failure modes, and
easy auditing against the RFCs matter more than matching historical APIs.

The library:

- use blocking sockets and the Python standard library;
- have zero runtime dependencies;
- expose protocol results without hiding meaningful NNTP status information;
- support secure connections and authentication without unsafe defaults; and
- remain straightforward to test using recorded protocol transcripts and
  local fake servers.

## Non-goals

The project will not provide an asynchronous API, emulate `nntplib`, implement
an NNTP server, manage a local news spool, or become a general email/Netnews
message framework. It will not add an extension mechanism before multiple real
extensions demonstrate a common need.

## Implementation shape

Use the smallest code that can maintain one session correctly. Keep the
public client, response handling, and protocol exceptions close together until
their boundaries are demonstrated by working behavior. Split modules only when
they have distinct responsibilities and tests.

The implementation should have one clear path for each of these operations:

1. connect over plaintext or implicit TLS and validate the greeting;
2. encode and send one command;
3. read and validate one status line;
4. read a multiline block when that command and status require it;
5. upgrade the connection to TLS when requested;
6. authenticate directly with `AUTHINFO USER` / `AUTHINFO PASS`; and
7. post one caller-formed article with direct outbound multiline framing; and
8. request orderly shutdown with `QUIT` or invalidate it after I/O failure or
   an explicit abort.

Protocol state belongs to the session. Validated protocol outcomes can update
or invalidate the group and article selection. Closing the connection clears
the local selection. Each `capabilities()` call queries the server. Once framing
is lost, the client invalidates the connection and reports the failure.

## Data and API boundaries

Wire handling is byte-oriented. Command syntax is ASCII, line limits are
measured in octets, and multiline dot processing happens before data is
returned to higher layers. The public API decodes only grammar-defined text:
capability tokens and newsgroup names are validated UTF-8, while protocol
Message-IDs and overview format descriptors are validated ASCII. Status-line
commentary, header-derived overview values, and article content remain bytes
because their text encoding is not reliably determined at this boundary.

`LIST ACTIVE` returns an eager immutable tuple because applications need the
parsed group catalog, but each logical multiline line is parsed as it arrives;
the complete raw response is not retained. Memory use remains proportional to
the final `ActiveGroup` values plus the bounded receive buffer and wire line,
subject to the connection's aggregate multiline-response limits.
After a semantic entry error, framing is drained through the terminator before
the error is reported so the connection remains synchronized.

The advertised overview format is explicit input and is not cached: RFC 3977
permits `LIST OVERVIEW.FMT` to return different results within one session.
Callers can therefore choose when to rediscover it without hidden stale state.
A caller-created format remains a simple immutable value. Each overview
command validates the format before sending the request. For `OVER`, only the
eight mandatory response fields have fixed positions. Optional fields
identify themselves because the advertised format can omit database fields.
`OverviewRecord.additional` contains received, named optional fields in wire
order, including unadvertised fields. Known descriptors retain the spelling
from the supplied format; other descriptors use the received name with `:full`
for headers. Values retain their complete bytes, including the field name.
Anonymous empty slots and omitted fields produce no entries; named fields with
empty values are retained. This replaces padding every record to the advertised
format, which could multiply a small response into many absent-field tuples.
The descriptor lookup is built once per command, and result allocations depend
on received fields rather than the product of format size and record count.
Overview records are accumulated eagerly into an immutable tuple, but
each logical multiline line is parsed as it arrives so the complete raw block
is not also retained. Memory use remains proportional to the requested records
plus the bounded receive buffer and wire line, subject to the same aggregate
limits; callers should still use bounded ranges when response size matters.
Mandatory byte and line metadata are integers when present and `None` when the
server supplies the required field position without a value. Overview itself
does not expose a stream because its bounded-range use and immutable record
result do not require one.

The explicit legacy `XOVER` interoperability method shares the overview
result path. It also accepts bare optional header descriptors from RFC 2980
and uses their advertised positions to identify value-only columns. `HDR`
field results are accumulated eagerly into immutable `HeaderValue` records
while each multiline row is parsed. Header-derived values remain bytes. The
narrowly scoped
legacy `XHDR` method uses the same result model for numeric ranges and the
current article; its Message-ID form is omitted because that obsolete form
changes the row identifier from an article number to a Message-ID and is not
needed by the current integration. Its successful result may be empty because
RFC 2980 documents two deployed no-match encodings for the extension.

Article retrieval is that first streaming use case. `ARTICLE`, `HEAD`, and
`BODY` return a synchronous, one-shot iterator of dot-unstuffed lines with
their CRLF endings preserved. The connection cannot issue another command
until the iterator reaches the multiline terminator. Exhausting it restores
normal command use; calling `close()` or leaving its context manager before
exhaustion closes the connection because unread data cannot be distinguished
safely from a later response. This keeps memory use proportional to the
longest received line rather than the complete article. Callers may also set
`max_line_octets` on each retrieval; the optional bound is enforced while
receiving a line, before an arbitrarily large logical line is materialized.
Closing the stream or connection releases its backing iterator and retained
line data even if the caller keeps the closed `ArticleContent` object.
`STAT` shares article identity and targeting rules but has no content stream.

Each connection owns a receive buffer and reads the socket in fixed-size
chunks. A line read consumes through one CRLF and retains later octets for the
next protocol line. After an incomplete line, delimiter searches examine only
newly received octets so long lines require linear search work.
RFC 3977 imposes no generic maximum on multiline data lines
or blocks, so materializing commands use library safety policy rather than a
protocol limit. By default, one eager response can contain at most 100,000
logical data lines and 67,108,864 logical octets. `connect()` and
`connect_tls()` accept `max_response_lines` and `max_response_octets` to lower,
raise, or explicitly disable either connection-level limit. Logical octets are
counted after dot-unstuffing, include each line's CRLF, and exclude the initial
status line, stuffing octet, and terminating dot line.

The shared multiline iterator constrains each socket read to the remaining
octet budget, with only the small allowance needed to distinguish dot-stuffing
and the terminator. It also restricts the next read to the terminator size once
the line limit is reached. A response therefore cannot first materialize an
arbitrarily large logical line and only then be rejected. Crossing either limit
raises `ResponseLimitError` without returning a partial result and closes the
connection because the unread block leaves protocol framing unsynchronized.

Article retrieval uses the same framing iterator without these aggregate
limits because `ArticleContent` never accumulates the complete response.
Article callers that need resource policy can set the per-logical-line
`max_line_octets` bound and enforce aggregate byte or line policy while
consuming the stream. Crossing the line bound is fatal; closing or invalidating
the connection discards all buffered octets.

Posting accepts one complete immutable `bytes` value in canonical NNTP article
form. This deliberately keeps article composition and semantic validation out
of the connection while allowing every line and separator to be validated
before the server is asked to enter the `POST` continuation state. Transmission
walks that input incrementally and allocates no second fully framed article;
the caller still bears the memory cost of holding the complete input.

Valid initial and final POST statuses remain ordinary return values, including
server rejections. An execution failure raises the single public `PostError`
and chains the original transport or protocol exception. Its only additional
fact is `transmission_may_have_begun`: false before article writing starts and
conservatively true from the first article write through final-response
parsing. The flag does not claim server acceptance. Both failure paths retain
their existing connection invalidation, and the library adds no retry or
delivery policy. A future incremental input API would need a demonstrated
ownership and failure model and is not implied by this method.

The connection records a current `ArticleIdentity` only after a successful
numeric or implicit-current article command returns both its number and
Message-ID. Selecting a group clears that confirmed identity because `GROUP`
does not return a Message-ID. A nonzero estimate establishes the reported
low water mark as a provisional current number under RFC 3977 Section 6.1.1.
An empty group can also have a nonzero estimate, so the server may still
return `420` to invalidate the cursor. A `None` identity means unknown or invalid.
An implicit-current success must match the current number and the cursor must
be valid (RFC 3977 Section 6.2.1.2). A contradiction closes the connection
before content is exposed because session selection can no longer be trusted.

`NEXT` and `LAST` reuse `ArticleIdentity` and the single-line command path.
They may be sent after a successful non-empty `GROUP` even while the local
identity is unknown, because `GROUP` sets the server's current article without
returning its Message-ID. A successful navigation response replaces the local
identity only after its complete `223` arguments have been validated. The
server chooses the next or previous existing article; the client checks the
direction of movement and the reported low water mark without imposing an
upper bound that could exclude newly arrived articles.
An implicit article retrieval rejected with `423` clears the known identity
but preserves the navigation cursor: the article can disappear while its
number remains current. The client retains that number when known and uses it
to validate navigation and implicit-current article and header replies. A `420`
response instead invalidates that cursor.

The supported API is exported explicitly from the `nntp` package root. Public
operations correspond to NNTP concepts rather than raw command or multiline
framing operations; modules and names beginning with an underscore remain
implementation details. Greeting, selected-group, and current-article state is
read-only to callers and changes only after validated protocol transitions.
Callers retain access to status codes and byte commentary when these affect
policy or recovery. Valid server rejections are returned as status results;
exceptions distinguish caller misuse, protocol violations, rejected initial
greetings, transport failure, and unusable connections without a response
class hierarchy.

`Connection` and `ArticleContent` have internal constructors despite being
public types. Applications obtain connections through `connect()` or
`connect_tls()`, and content streams through `article()`, `head()`, or `body()`.
These entry points establish transport state and stream ownership before
returning the objects; direct construction is outside the supported API.

Connection ownership must be explicit. A client that opens a socket closes it,
supports deterministic cleanup through a context manager, and remains safe to
close more than once. `quit()` is the explicit protocol operation for orderly
shutdown. A successful TLS `QUIT` attempts to send `close_notify` with a
nonblocking shutdown before committing the result against abort. `close()`
and context-manager cleanup send no NNTP command. The connection's
read-only `closed` property reports local unusability, including abort before
the owner has released the socket. It does not test remote-peer liveness.

## Ownership and interruption

Ordinary commands, response iteration, `close()`, and `quit()` have one owner
at a time. `Connection.abort() -> None` is the sole operation supported from
another thread while that owner is active. It permanently abandons an
established connection, including any active STARTTLS negotiation, and wakes
blocked transport I/O. It does not cancel only one command, resynchronize the
stream, or permit reuse. Repeated calls and calls after close are harmless.

Abort sets a persistent lifecycle flag and shuts down the published socket
under a short lifecycle lock. The aborting thread never clears the receive
buffer, changes protocol state, replaces response generators, or marks an
article complete. Transport shutdown uses the base socket operation even for
TLS, avoiding `SSLSocket.shutdown()`'s mutation of its SSL object during a
worker's SSL call. Socket handoff, abort acceptance, and operation completion
are synchronized; blocking reads, writes, handshakes, and worker joins run
outside the lock.

Logical invalidation is immediate: `closed` is true and authentication and
selection properties no longer describe a live session. Physical descriptor,
buffer, iterator, and protocol-state cleanup remains with the owner. Its
failure path closes the transport. An idle connection or suspended article
stream still needs owner-side `close()`; shutdown alone does not release its
descriptor. Applications should retain `finally: client.close()` or equivalent
context-manager ownership, and coordinate worker termination themselves.

The worker checks for abort at I/O and protocol-transition boundaries and
before committing results, session state, yielded lines, or normal stream
exhaustion. Checks apply to already-buffered responses as well as socket reads.
If abort wins the synchronized completion race, the operation raises built-in
`ConnectionAbortedError`. If completion wins, the completed outcome may still
return after abort; the connection is nevertheless unusable. An unfinished
`ArticleContent` retains its interrupted outcome on later `next()` calls,
rather than converting interruption to `StopIteration`. A stream that already
completed stays exhausted, and previously returned bytes remain with callers.

An interrupted POST exchange retains its `PostError` contract, with
`ConnectionAbortedError` as the cause. Calling `post()` on an already-aborted
connection raises `ConnectionAbortedError` directly at its precondition, before
an exchange begins. An abort observed before the first article-write attempt leaves
`transmission_may_have_begun` false; after that attempt it remains conservatively
true. No cancellation result establishes whether the server accepted an
article. Transport interruption is normalized independently of platform errno;
the built-in exception may also denote an operating-system connection abort,
so applications retain their own cancellation intent. Caller errors and
process-control exceptions are not recategorized as cancellation.

The factories expose no connection until DNS, TCP setup, implicit TLS when
requested, and greeting validation finish. Both accept an optional
`establishment_timeout` in finite non-negative seconds. A single monotonic
deadline starts after argument validation and TLS context preparation and
covers address resolution, all TCP address attempts, the TLS handshake, and
receipt and validation of the greeting. The remaining budget caps each
blocking socket operation in addition to the ordinary socket timeout.
Exhaustion raises `TimeoutError` and the owner closes any partial transport.
On success the ordinary socket timeout is restored. Omitting the deadline
keeps the usual blocking connection establishment behavior.

The standard-library system resolver has no interruptible deadline API. A
deadline-enabled factory resolves addresses in one daemon thread and waits
only for the remaining budget. A timed-out lookup may continue until the
system resolver returns, but it cannot open an NNTP connection or delay
Python process exit. Repeated timed-out attempts can leave outstanding
lookups; retry policy belongs to the application. TCP setup, TLS, greeting
parsing, and cleanup remain with the factory's caller. No background worker
owns a connection or a response iterator. Applications decide how to close
connections that become stale after establishment. Abort applies to established
connections and does not promise immediate interruption of CPU-bound work.

## Security

TLS uses `ssl.SSLContext` with certificate and hostname verification enabled by
default. Library-created contexts match the server identity against the
certificate's Subject Alternative Name under RFC 9525. `connect_tls()` wraps
the newly opened socket before reading the normal NNTP greeting. `STARTTLS`
wraps without an automatic handshake and
publishes the wrapped transport under lifecycle synchronization before
handshaking outside it. TLS success is committed only if abort has not won;
an aborted handshake cannot resurrect a usable connection. Neither introduces
a separate transport layer. A caller-supplied context is accepted as an explicit
TLS-policy choice. Implicit-TLS handshake or greeting failure deterministically
closes the owned transport. After a server accepts STARTTLS, any negotiation
failure closes the connection, and a successful negotiation clears selected
group/article state. Capabilities and overview formats remain uncached, so
callers choose when to rediscover them.
Authentication uses caller-provided credentials. Validation errors omit their
values and discard the underlying UTF-8 encoding error, which holds the input.
USER/PASS requires TLS unless the caller supplies an explicit keyword-only
insecure override. The session tracks whether authentication has succeeded
and preserves selected group/article state because this mechanism installs no
protocol security layer. Authentication discards response commentary that
could echo credentials through a returned value. Traceback locals can still
contain credentials and temporary encoded command lines. Omit traceback locals
when reporting authentication failures. Python cannot securely erase these
immutable values. The connection stores no credentials in session state.
A password is optional because a server may authenticate from `AUTHINFO USER`
alone. It is required locally only if the server responds with 381.

## Testing

Tests should drive the client with exact byte transcripts or a deterministic
local fake server. Every command needs coverage for valid single-line and
multiline replies as applicable, relevant 4xx and 5xx replies, malformed or
oversized input, premature EOF, and state changes. Public network services are
unsuitable for the test suite because their capabilities, policy, and content
are not deterministic.

TLS and authentication integration tests use a locally controlled peer and
remain deterministic. Public-server smoke tests are manual checks and do not
belong in the normal test suite.

Interruption tests use real local sockets to prove that transport shutdown
wakes blocked plaintext and TLS I/O. Events or barriers select races at
protocol transitions, response completion, and TLS handoff; mocks must not
replace the I/O whose wakeup is being tested. Tests assert normalized exception
categories, terminal session state, incomplete-stream failure, and eventual
owner-side resource release without requiring an operating-system errno.

## Decision rule

When a feature creates a new abstraction, dependency, compatibility behavior,
or public type, require a current use case first. Prefer a small direct
implementation that can be replaced over a flexible design whose needs are
only predicted.
