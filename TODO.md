# TODO

1. **Review Python 3.10 support in May 2027.** The November 2026 review kept
   the 3.10 minimum after upstream support ended on October 1, 2026
   ([PEP 619](https://peps.python.org/pep-0619/)). Ubuntu 22.04 maintains its
   bundled Python 3.10, and retaining compatibility has little maintenance cost.
   Reassess when Ubuntu 22.04's standard security maintenance ends in May 2027
   ([Canonical lifecycle](https://ubuntu.com/about/release-cycle)). Consider
   downstream needs, continued vendor coverage such as Ubuntu Pro, and
   demonstrated maintenance cost before changing the minimum.

2. **Deferred: bound outstanding DNS lookups.** A deadline-enabled connection
   can leave its daemon resolver running after a timeout, as documented in
   [ownership and interruption](docs/design.md#ownership-and-interruption).
   Eight sequential attempts against a blocked resolver left eight helpers
   running until the resolver was released. Revisit when downstream retry
   patterns justify bounding outstanding lookups. Consider deadline-aware
   admission with a fixed capacity, including the wait for capacity in the
   establishment deadline. Preserve daemon-thread shutdown behavior and weigh
   contention between independent connection attempts.

3. **Deferred: consolidate selection-state mutations.** Revisit when next
   changing selection behavior. Several paths in `src/nntp/_connection.py`
   clear the selected group and reset the article cursor together. A small
   private helper could keep those mutations consistent. Leave each command's
   response-code decisions local and avoid a general state machine.
   Preserve the [expired-current-article behavior](docs/protocol.md#expired-current-articles):
   `423` on an implicit article request clears the known identity while retaining
   the cursor and its number when known, whereas `420` invalidates the cursor.
   Use the existing selection, rejection, navigation, and cleanup tests to verify
   any future change.

4. **Deferred: reduce article-line copies.** In `src/nntp/_connection.py`,
   `_read_line()` materializes a line, `_iter_multiline_lines()` copies it to
   remove CRLF, and `ArticleContent.__next__()` copies it again to restore CRLF.
   These copies can coexist while iteration is suspended. Consider preserving
   CRLF through the article path and stripping it only where an eager parser
   needs delimiter-free input. Preserve the public immutable bytes, dot-stuffing
   rules, logical line/octet limits, and deterministic cleanup. This changes a
   shared private framing contract; verify article and eager-response behavior
   together, without introducing a public buffer-ownership API.

5. **Deferred: reduce POST write fragmentation.** `_send_post_article()` in
   `src/nntp/_connection.py` calls `sendall()` for each physical line even though
   its input is already contiguous. Consider sending larger spans between
   dot-stuffing points without allocating another complete article. First decide
   timeout behavior: the socket timeout applies to an entire `sendall()` call,
   so batching changes its granularity. Preserve full preflight validation,
   exact framing, and the [POST failure boundary](docs/protocol.md#post-failure-boundary).
   Failure tests should target the relevant protocol write rather than depend on
   an incidental send-call count. Measure the benefit before adding batching policy.

6. **Comparative NNTP protocol audit against Scout.** Compare this library with
   [Scout's NNTP implementation](https://github.com/yodabytz/Scout/tree/main/src/nntp).
   Record exact revisions and evaluate both against RFC 3977, RFC 4642, RFC 4643,
   RFC 8143, and other applicable standards. Distinguish mandatory behavior,
   optional extensions, and deliberate scope exclusions.
   - Review command negotiation, authentication, TLS verification, response
     codes, multiline framing, dot-stuffing, and protocol state transitions.
   - Exercise malformed, truncated, oversized, fragmented, and unexpected
     responses, timeouts, and disconnects using deterministic local scripted
     servers.
   - Compare connection recovery, session/group state restoration, retry
     boundaries, and queued requests where applicable. Distinguish library
     guarantees from application-owned recovery policy.
   - Verify POST framing, rejection, final `240` acceptance, ambiguous delivery,
     and retry safety before and after article transmission.
   - Record RFC sections, source locations, reproducible tests, severity, and
     actionable findings; track justified fixes in the owning repository.
     Do not copy Scout code or send unsolicited live posts. Coordinate
     application-level findings with the
     [Usenet1 backlog](https://github.com/patrickjohnson3/usenet1_client/blob/master/TODO.md).
