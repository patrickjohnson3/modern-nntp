# modern-nntp

`modern-nntp` is a small synchronous NNTP client for Python, implemented from
the protocol specifications rather than CPython's former `nntplib` module. It
uses blocking standard-library sockets, keeps protocol payloads byte-oriented,
and has zero runtime dependencies.

## Status

The first tagged release is `0.1.0`. The project is usable for core reader and
posting workflows. Its public API remains alpha and may change in later
releases.

## Development installation

```console
python -m venv .venv
.venv/bin/python -m pip --require-virtualenv install -e ".[dev]"
source .venv/bin/activate
```

Python 3.10 or newer is required. CI runs the test suite on CPython 3.10 and
3.15 on Ubuntu (`ubuntu-latest`). Linting, type checking, and distribution
checks run on Python 3.15. Mypy targets the declared minimum version.

Library compatibility does not provide security updates for the Python
interpreter. Use an interpreter receiving security maintenance from upstream
Python or your environment's vendor.

We review supported Python versions at upstream end-of-life, considering
continued vendor security maintenance, actual downstream needs, and
demonstrated maintenance cost before changing the minimum. Upstream end-of-life
does not automatically end library compatibility or raise the minimum version.

## Minimal usage

Use implicit TLS to encrypt the connection and verify the server's certificate
and hostname before reading its greeting. Replace `news.example` with your
server's hostname. The example counts article octets one line at a time.

```python
from nntp import connect_tls

with connect_tls("news.example", timeout=10) as client:
    print(client.greeting.code, client.greeting.remainder)
    print(client.greeting_allows_posting)

    response, capabilities = client.capabilities()

    # Authenticate when the server requires it; TLS is already active.
    # Credentials may be exact bytes or strings encoded strictly as UTF-8:
    # if client.authenticate("username", "password").code == 281:
    #     response, capabilities = client.capabilities()

    response, groups = client.list_active()
    if response.code != 215:
        raise RuntimeError(f"LIST ACTIVE rejected with status {response.code}")
    if not groups:
        raise RuntimeError("server returned a successful empty active-group list")
    response, selected = client.group(groups[0].name)
    response, overview_format = client.list_overview_format()
    if (
        selected is not None
        and selected.estimated_count > 0
        and overview_format is not None
    ):
        first = max(selected.low, 1)
        last = min(selected.high, first + 9)
        response, records = client.overview((first, last), overview_format)
        if records:
            response, identity, content = client.article(
                records[0].article_number,
                max_line_octets=5 * 1024 * 1024,
            )
            if content is not None:
                with content:
                    article_octets = sum(len(line) for line in content)
                print(f"Read {article_octets} article octets")

    response = client.quit()
    if response.code != 205:
        raise RuntimeError(f"QUIT rejected with status {response.code}")
```

Valid server rejections are normally returned as status results. Malformed
protocol input and transport failures raise exceptions. Status commentary,
overview values, and article content remain `bytes`; RFC-defined identifiers
such as group names, capability tokens, and article Message-IDs are `str`.
After catching an error, callers can inspect the read-only `Connection.closed`
property to learn whether the client closed, invalidated, or aborted the
connection. It does not predict an undetected remote disconnect.

### Upgrade an existing connection

For servers using STARTTLS on port 119, upgrade the plaintext connection before
reader operations. Attempt the upgrade even if STARTTLS was not advertised,
as recommended by [RFC 8143 Section 3.4](https://www.rfc-editor.org/rfc/rfc8143.html#section-3.4).

```python
from nntp import connect

with connect("news.example", timeout=10) as client:
    response = client.starttls()  # system trust and hostname verification
    if response.code != 382:
        raise RuntimeError(f"STARTTLS rejected with status {response.code}")

    response, capabilities = client.capabilities()
    # Continue reader operations over TLS here.
```

If STARTTLS is unavailable, skipped, or rejected and you continue using an open
connection, subsequent unauthenticated traffic remains in plaintext. This
example stops on rejection. A failed TLS handshake or malformed response instead
closes the connection. Authentication still requires TLS unless you explicitly
pass `allow_insecure=True`.

### Interrupt an established connection

`Connection.abort() -> None` permanently invalidates an established connection
and wakes blocked transport I/O. It is the only operation intended to be called
from another thread while the owning thread uses the connection. Commands,
article iteration, `close()`, and `quit()` remain single-owner operations.

An interrupted operation raises built-in `ConnectionAbortedError`, a subclass
of `ConnectionError`. An interrupted POST exchange instead raises `PostError`
with `ConnectionAbortedError` as its cause and preserves
`transmission_may_have_begun`. Calling `post()` on an already-aborted connection
raises `ConnectionAbortedError` directly, before an exchange begins, like its
existing closed-connection precondition. The exception type can also describe an
operating-system connection abort; it does not uniquely identify application
cancellation. An unfinished article stream raises on interruption rather than
ending normally with truncated content, including on later calls to `next()`.

For an application that already runs work in a thread, keep cleanup in that
worker and call `abort()` from the controller:

```python
from nntp import Connection


def read_article(client: Connection, message_id: str) -> bytes:
    # Run in the owning worker; propagate success or failure to the application.
    try:
        response, identity, content = client.article(message_id)
        if content is None:
            raise RuntimeError(f"ARTICLE rejected with status {response.code}")
        with content:
            return b"".join(content)
    finally:
        client.close()


# In the controller, when cancelling an already-running worker:
client.abort()
worker.join()  # The application owns this worker and its result/error handling.
```

After `abort()` returns, `closed` is true and the connection cannot be reused.
Abort does not send `QUIT`, wait for the worker, or close the descriptor itself.
The owner performs physical cleanup; if no operation is running, or an article
stream is suspended, its owner must still call `close()`. Repeated abort and
abort after close are harmless. Do not call `close()` or `quit()` concurrently
to attempt cancellation.

Completion and abort have a synchronized ordering point. A result, yielded
line, or normal stream exhaustion that completed before abort was accepted may
still reach the caller. If abort wins, the operation raises instead of
publishing success. Bytes already yielded cannot be retracted, and abort does
not undo server-side effects or imply that a posted article was not accepted.

The `abort()` guarantee starts after `connect()` or `connect_tls()` returns.
Abort also does not immediately interrupt CPU-bound work such as validation of
caller-provided article bytes.

### Bound connection establishment

Both factories accept a keyword-only `establishment_timeout` in seconds to
bound the whole network establishment operation independently of `timeout`.
This allows up to five seconds per socket operation and fifteen seconds for
establishment.

```python
from nntp import connect_tls

with connect_tls("news.example", timeout=5, establishment_timeout=15) as client:
    response, capabilities = client.capabilities()
```

The deadline covers name resolution, all TCP address attempts, implicit TLS
negotiation, and receipt and validation of the greeting. It starts after local
argument validation and TLS context preparation. Each TCP, TLS, and greeting
I/O wait uses the smaller of the ordinary socket timeout and the remaining
budget. Expiration raises built-in `TimeoutError` and closes any partially
established transport. After success, the ordinary socket timeout applies to later
operations. Omit `establishment_timeout` or pass `None` for the usual blocking
establishment behavior. Acceptable values are finite non-negative seconds
within the platform's timeout range, and zero expires immediately.

The operating system's DNS lookup may continue in a daemon resolver thread
after the factory returns with a timeout. It cannot open a connection or keep
the Python process alive. Repeated retries can leave multiple pending DNS
lookups. Applications choose their retry policy and close any successfully
established connection that has become stale.

## Public API

Applications should import from `nntp`. `connect()` returns the central
`Connection`; `connect_tls()` opens implicit TLS on port 563 by default before
reading the same validated greeting. Obtain `ArticleContent` instances from
`Connection.article()`, `Connection.head()`, or `Connection.body()`.
`Connection` and `ArticleContent` are public types for using returned objects
and for type annotations; their constructors are implementation details.
Direct construction of these two types is not part of the supported API.

`StatusResponse` and `ResponseClass` expose server outcomes.
`ActiveGroup`, `GroupSelection`, `OverviewFormat`, `OverviewRecord`, and
`ArticleIdentity` are immutable command results. `HeaderValue` is the immutable
numeric row/value result for `HDR` and numeric/current `XHDR` requests.
`OverviewRecord` exposes byte and line metadata as integers when available and
as `None` when the server returns a mandatory field without a value.
Its `additional` tuple contains received, named optional fields in wire order,
including fields omitted from `LIST OVERVIEW.FMT`. Each pair contains a
descriptor (`Header:full` or `:metadata`) and the complete field bytes.
Legacy `XOVER` also returns advertised value-only columns as `Header:`
descriptors paired with the original value bytes.
Advertised descriptor spelling is preserved; unadvertised descriptors use the
received name. Absent fields and anonymous empty slots produce no entries;
named empty values such as `Xref: ` remain present. Callers should look up fields
by descriptor rather than assume a tuple position or padding to the format.
`ArticleContent` is the one-shot line iterator returned by article commands.
`GreetingRejected` reports a valid server refusal during connection setup,
`PostError` reports a POST exchange that ended without a usable final outcome,
and `ProtocolError` reports an unusable protocol response.
`ResponseLimitError`, a `ProtocolError` subclass, reports that an eager
multiline response crossed a configured aggregate safety limit; its
`limit_name` and `limit` attributes identify that limit. Underscore-prefixed
modules and names are implementation details. `OverviewFormat` may also be
constructed by callers;
`Connection.overview()` and `Connection.xover()` validate its ASCII field
grammar before sending a command. Bare optional header descriptors are valid
for `xover()` only.

## Supported operations

- greeting validation, optional establishment deadline, orderly `QUIT`,
  deterministic close, context-manager ownership, and terminal cross-thread
  `abort()`;
- `CAPABILITIES`, `LIST ACTIVE`, `GROUP`, `LIST OVERVIEW.FMT`, and `OVER`;
- standardized `HDR`, plus explicit `XHDR` and `XOVER` compatibility methods;
- `STAT`, `HEAD`, `BODY`, `ARTICLE`, `NEXT`, and `LAST`;
- verified implicit TLS, `STARTTLS`, and `AUTHINFO USER` / `AUTHINFO PASS`; and
- `POST` for caller-formed canonical CRLF-delimited article bytes.

`post()` returns protocol-valid server outcomes, including initial and final
rejections. If transport or protocol execution fails instead, it raises
`PostError` and preserves the underlying exception as its cause.
`transmission_may_have_begun` is `False` only when `post()` knows that article
data transmission did not start. It is conservatively `True` for failures from
the first article-data write through final-response parsing. A true flag does
not mean that the server accepted the article; it means only that non-delivery
cannot be inferred from the exception.

`connect_tls()` and `STARTTLS` use system trust, certificate verification,
hostname verification, and SNI by default. Default identity verification
requires a matching Subject Alternative Name. A caller-supplied TLS context
sets its own certificate and identity policy. Authentication refuses to send
credentials over plaintext unless the caller explicitly passes
`allow_insecure=True`.
`authenticate()` accepts exact `bytes` credentials or UTF-8 `str` values; its
password is optional for servers that authenticate from `AUTHINFO USER` alone.
Capabilities must be queried again after STARTTLS or successful authentication.
`quit()` requests an orderly protocol shutdown and always closes the connection.
After a successful TLS `QUIT`, it attempts to send `close_notify` without
waiting for a reply.
`close()` and context-manager exit perform local cleanup only and send no command.
`connect()` and `connect_tls()` limit eager multiline responses to 100,000
logical data lines and 67,108,864 logical response octets by default. The limits
cover `CAPABILITIES`, `LIST ACTIVE`, `LIST OVERVIEW.FMT`, `OVER`, `XOVER`, `HDR`,
and `XHDR`. Octet accounting occurs after dot-unstuffing, includes each data
line's CRLF, and excludes the initial status line, dot-stuffing octet, and final
dot terminator. Exactly-at-limit responses succeed. Callers can supply smaller
non-negative values or explicitly use `None` to disable either limit. Crossing
a limit raises `ResponseLimitError`, returns no partial result, and closes the
connection because its unread response cannot be safely reused. These limits
count protocol data. Temporary parser collections and Python result objects
can use substantially more memory than the response byte budget.
`ARTICLE`, `HEAD`, and `BODY` optionally accept `max_line_octets`, measured on
each dot-unstuffed logical line without CRLF. `None` keeps the RFC's unbounded
line behavior. The aggregate connection limits do not apply to `ArticleContent`,
which the library never materializes as a complete response; callers can combine
a finite line bound with incremental total byte and line-count policy while
consuming it.

For servers without `OVER`, callers may explicitly retry with `xover()`; no
automatic fallback occurs. `hdr()` supports current, numeric, range, and
Message-ID targets. The legacy `xhdr()` compatibility method is intentionally
limited to header fields and current or numeric/range targets, which keeps its
result keyed by article number. Its successful value tuple is empty when a
legacy server uses either RFC 2980 no-match response form.

### Bound a reader operation

Choose limits that fit the responses you expect. Use a finite socket timeout
for individual I/O waits. For an elapsed time budget across commands, start a
timer once connected and call `abort()` when it expires. The timer covers
established I/O, including a response that arrives steadily, with the
[interruption limits described above](#interrupt-an-established-connection).

```python
from threading import Timer

from nntp import connect_tls

with connect_tls(
    "news.example",
    timeout=5,
    max_response_lines=10_000,
    max_response_octets=4 * 1024 * 1024,
) as client:
    deadline = Timer(15, client.abort)
    deadline.start()
    try:
        client.capabilities()  # Eager response, subject to both connection limits.
        response, _, content = client.article(
            "<article@example>", max_line_octets=1024 * 1024
        )
        if content is None:
            raise RuntimeError(f"ARTICLE rejected with status {response.code}")
        with content:
            received_octets = sum(len(line) for line in content)
    finally:
        deadline.cancel()
```

## Deliberate non-goals

There is no async API, `nntplib` compatibility layer, SASL, automatic reconnect,
article/MIME decoding, worker-thread management, subscription or unread state,
persistence, posting queue, server implementation, or feed protocol.

## Development checks

```console
python -m ruff check .
python -m mypy src
env -u PYTEST_ADDOPTS -u PYTEST_PLUGINS PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -m pytest
python -m build
```

For disposable validation, use a clean environment and run these checks from
the scratch checkout so the default tool caches stay with that copy.

See [the protocol notes](docs/protocol.md) for standards decisions and
[the design notes](docs/design.md) for architecture and resource behavior.

### Validate an installation plan

For install or build validation, use a disposable checkout and venv in an
environment with a scratch home directory. Pip can inherit your normal
package index, cache, credentials, and install target even inside a venv.

For a resolution-only check, run this from the disposable checkout:

```console
plan_dir=$(mktemp -d)
env -i PATH=/usr/bin:/bin PIP_CONFIG_FILE=/dev/null NETRC=/dev/null \
  PIP_KEYRING_PROVIDER=disabled PIP_NO_CACHE_DIR=1 \
  PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_INDEX_URL=https://pypi.org/simple \
  .venv/bin/python -m pip --require-virtualenv install --dry-run \
  --ignore-installed --report "$plan_dir/install-plan.json" -e ".[dev]"
```

This resolves from public PyPI and writes the plan to a temporary directory.
For offline validation, replace `PIP_INDEX_URL` with `PIP_NO_INDEX=1` and
`PIP_FIND_LINKS=/path/to/approved-wheelhouse`. Pip may still run build hooks to
obtain metadata, so use the disposable checkout even for a dry run.

## Verify release artifacts

Choose a new version for each release. Start from a fresh checkout of the
release commit and confirm that `pyproject.toml` contains the intended version.
Use the [disposable environment and package source above](#validate-an-installation-plan)
for dependency setup, the build, and wheel installation. Build into a new
directory to keep earlier builds separate.

```console
release_dist=$(mktemp -d)
python -m build --outdir "$release_dist"
```

Confirm that both archives carry the intended version. As in
[CI's distribution check][distribution-check], install the new wheel in
the disposable environment, extract the source archive into a separate
directory, and run the pytest command above with `python -I` from the extracted
source. Tag the same commit when publishing the verified artifacts from
`"$release_dist"`.

[distribution-check]: https://github.com/patrickjohnson3/modern-nntp/blob/master/.github/workflows/ci.yml

## License

This project is licensed under the [MIT License](LICENSE).
