# Contributor guidance

These instructions apply to the entire repository.

## Sources and precedence

Before implementing behavior, read `docs/design.md`, `docs/protocol.md`, and
the relevant RFC sections. The RFCs are authoritative for wire behavior,
`docs/protocol.md` records the supported standards and interoperability
decisions, `docs/design.md` records architectural decisions, and this file
defines contributor workflow. If these sources conflict, reconcile the
documentation before implementing the behavior.

## Project constraints

- Implement a synchronous Python NNTP client. Do not add asynchronous APIs or
  an async compatibility layer.
- Derive protocol behavior from the RFCs listed in `docs/protocol.md`. Do not
  port, copy, or use CPython's former `nntplib` as the design authority.
- Keep the runtime dependency list empty. Prefer the Python standard library.
- Add abstractions only when current behavior needs them. Avoid framework-like
  layers, speculative extension systems, and broad compatibility shims.
- Keep public API surface area small and intentional.

## Working practices

- Read the relevant RFC sections before changing wire-level behavior, and cite
  them in comments or documentation when the reason for a rule is not obvious.
- Treat bytes, line endings, response codes, multiline termination, and
  dot-stuffing as protocol concerns rather than incidental string handling.
- Use deterministic transcript or local fake-server tests. Tests must not
  require access to a public NNTP server.
- Cover success, temporary failure, permanent failure, malformed input, and
  connection-loss paths for each protocol operation.
- Keep unrelated changes out of a patch. Update the design or protocol notes
  when a change alters a documented decision.

## Before committing

- Run the project's configured tests and checks once they exist.
- Confirm that no runtime dependency or asynchronous code was introduced.
- Confirm that user-visible behavior is documented and backed by an RFC or an
  explicitly documented interoperability decision.
