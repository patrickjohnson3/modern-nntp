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
