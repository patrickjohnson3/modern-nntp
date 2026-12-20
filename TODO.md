# TODO

- [ ] **Support interruption during connection establishment.** Astra can call
  `abort()` only after `connect()` or `connect_tls()` returns. Shutting down
  Astra during initial connection setup can leave it waiting for the worker,
  delaying SQLite cleanup and release of the database lock. As documented in
  [ownership and interruption](docs/design.md#ownership-and-interruption), socket
  timeouts do not impose an overall establishment deadline. Provide optional
  cancellation or an enforceable deadline covering DNS resolution, TCP setup,
  implicit TLS negotiation, and greeting reception. Preserve TLS certificate
  and hostname verification and deterministic cleanup of partially established
  connections.

- [ ] **Deferred: consolidate selection-state mutations.** Revisit when next
  changing selection behavior. Several paths in `src/nntp/_connection.py`
  clear the selected group and reset the article cursor together. A small
  private helper could keep those mutations consistent. Leave each command's
  response-code decisions local and avoid a general state machine.
  Preserve the [expired-current-article behavior](docs/protocol.md#expired-current-articles):
  `423` on an implicit article request clears the known identity while retaining
  the cursor and its number when known, whereas `420` invalidates the cursor.
  Use the existing selection, rejection, navigation, and cleanup tests to verify
  any future change.

- [ ] **Deferred: reduce article-line copies.** In `src/nntp/_connection.py`,
  `_read_line()` materializes a line, `_iter_multiline_lines()` copies it to
  remove CRLF, and `ArticleContent.__next__()` copies it again to restore CRLF.
  These copies can coexist while iteration is suspended. Consider preserving
  CRLF through the article path and stripping it only where an eager parser
  needs delimiter-free input. Preserve the public immutable bytes, dot-stuffing
  rules, logical line/octet limits, and deterministic cleanup. This changes a
  shared private framing contract; verify article and eager-response behavior
  together, without introducing a public buffer-ownership API.

- [ ] **Deferred: reduce POST write fragmentation.** `_send_post_article()` in
  `src/nntp/_connection.py` calls `sendall()` for each physical line even though
  its input is already contiguous. Consider sending larger spans between
  dot-stuffing points without allocating another complete article. First decide
  timeout behavior: the socket timeout applies to an entire `sendall()` call,
  so batching changes its granularity. Preserve full preflight validation,
  exact framing, and the [POST failure boundary](docs/protocol.md#post-failure-boundary).
  Failure tests should target the relevant protocol write rather than depend on
  an incidental send-call count. Measure the benefit before adding batching policy.

- [x] **Validate Python 3.15 support.** CPython 3.15.2 passed the canonical
  checks and the source archive tests against the installed wheel on Linux.
  The CI matrix now targets 3.15 as its newest version.

- [ ] **Review Python 3.10 support in May 2027.** The November 2026 review kept
  the 3.10 minimum after upstream support ended on October 1, 2026
  ([PEP 619](https://peps.python.org/pep-0619/)). Ubuntu 22.04 maintains its
  bundled Python 3.10, and retaining compatibility has little maintenance cost.
  Reassess when Ubuntu 22.04's standard security maintenance ends in May 2027
  ([Canonical lifecycle](https://ubuntu.com/about/release-cycle)). Consider
  downstream needs, continued vendor coverage such as Ubuntu Pro, and
  demonstrated maintenance cost before changing the minimum.
