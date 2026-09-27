# TODO

- [ ] **Deferred: consolidate selection-state mutations.** Revisit when next
  changing selection behavior. `src/nntp/_connection.py` repeats assignments
  that clear the selected group, current article identity, and cursor validity
  across overview, header, article, navigation, TLS, and close paths. Small
  private helpers could keep identical mutations consistent; leave each
  command's response-code decisions local and avoid a general state machine.
  Preserve the [expired-current-article behavior](protocol.md#expired-current-articles):
  `423` on an implicit article request clears the known identity while retaining
  cursor validity, whereas `420` invalidates the cursor. Use the existing
  selection, rejection, navigation, and cleanup tests to verify any future change.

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
  exact framing, and the [POST failure boundary](protocol.md#post-failure-boundary).
  Failure tests should target the relevant protocol write rather than depend on
  an incidental send-call count. Measure the benefit before adding batching policy.

- [ ] **Deferred: validate Python 3.15 support.** Run the repository's canonical
  checks on Python 3.15 before adding it to the validated versions in CI and
  documentation. Its final release is scheduled for October 1, 2026, in
  [PEP 790](https://peps.python.org/pep-0790/).

- [ ] **Deferred: review Python 3.10 support at lifecycle milestones.** Review
  the minimum version at Python 3.10's October 2026 upstream end-of-life
  ([PEP 619](https://peps.python.org/pep-0619/)), then again when Ubuntu 22.04's
  standard security maintenance ends in May 2027
  ([Canonical lifecycle](https://ubuntu.com/about/release-cycle)). Distinguish
  upstream end-of-life from continued vendor security maintenance. Base any
  removal on actual downstream needs and demonstrated maintenance cost; the
  September 2026 review found no justification for an immediate minimum-version
  increase.
