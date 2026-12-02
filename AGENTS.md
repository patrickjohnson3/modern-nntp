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
- Keep `project.dependencies` empty and prefer the Python standard library for
  production code. Build-system requirements and optional development tools
  are not runtime dependencies. Add a development tool only for a demonstrated
  check or workflow, and configure that tool in the same change.
- Keep production code and tests compatible with every Python version allowed
  by `project.requires-python` in `pyproject.toml`. Do not use syntax or
  standard-library APIs newer than the declared minimum. Raising that minimum
  requires an explicit metadata and documentation change.
- Add abstractions only when current behavior needs them. Avoid framework-like
  layers, speculative extension systems, and broad compatibility shims.
- Treat names documented as public or exported from the package's documented
  public modules as public API. Every new public name must serve a current use
  case and have documentation and tests; keep implementation helpers private.
  Do not add compatibility aliases or mirror historical `nntplib` names
  without a concrete interoperability need. Update documentation and tests
  with every public API change.

## Protocol safety invariants

- Enable certificate and hostname verification for TLS by default. Sending
  credentials on plaintext connections requires an explicit caller choice.
- Keep real authentication secrets out of logs, representations, exception
  messages, attached exception causes and contexts, and captured transcripts.
  Omit traceback locals when reporting authentication failures.
- Update selected group and article state only after a validated protocol
  outcome or when invalidating the local connection. Keep capabilities
  uncached. Callers query them again after successful `STARTTLS` or
  authentication.
- Treat framing loss, premature EOF, and failed TLS negotiation as fatal to the
  connection. Do not attempt to resynchronize or reuse that byte stream.
- Keep commands, response iteration, and cleanup with the connection owner.
  `abort()` is the only operation supported from another thread while the owner
  is active. See [ownership and interruption](docs/design.md#ownership-and-interruption).

## Working practices

- For every wire-level change, identify the governing RFC section in the test,
  implementation comment, protocol documentation, or change description.
  Place citations near non-obvious limits, state transitions, framing rules,
  interoperability exceptions, and security requirements. Always check the
  RFC Editor's published errata. Label behavior from obsolete or non-standard
  sources as an interoperability exception and document why it is necessary.
- Treat bytes, line endings, response codes, multiline termination, and
  dot-stuffing as protocol concerns rather than incidental string handling.
- Use deterministic transcript or local fake-server tests. Tests must not
  require access to a public NNTP server.
- Cover success, temporary failure, permanent failure, malformed input, and
  connection-loss paths as applicable to each protocol operation. For
  failures, assert the documented response status or exception category, the
  resulting session state, and whether the connection remains reusable.
  Verify that server rejections do not mutate unconfirmed state and that
  framing or transport failures invalidate the connection.
- Keep unrelated changes out of a patch. Update the design or protocol notes
  when a change alters a documented decision.

## Repository hygiene

- Preserve unrelated and pre-existing worktree changes. Do not use destructive
  Git operations to discard changes you did not create.
- Do not commit virtual environments, caches, build artifacts, credentials, or
  transcripts captured from live servers. Test fixtures must contain only
  synthetic, non-secret data.
- Before committing, inspect `git status` and the staged diff; stage only files
  that belong to the current change.

## Validation commands

Run commands from the repository root after
[installing the development extras](README.md#development-installation).
Use the [isolated plan procedure](README.md#validate-an-installation-plan)
when validating an install or build. The canonical checks are:

```console
python -m ruff check .
python -m mypy src
env -u PYTEST_ADDOPTS -u PYTEST_PLUGINS PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -m pytest
python -m build
```

Run Ruff, mypy, and pytest for changes to runtime code or tests. For packaging
changes, including changes to which files a distribution includes, build the
distributions and run the source archive's tests against the installed wheel.
Follow the [release artifact procedure](README.md#verify-release-artifacts).
All applicable checks must pass. If a check cannot run, record the reason in
the handoff.

## Maintaining this guidance

Keep this file limited to enforceable contributor rules and short summaries of
critical invariants. Put protocol explanations in `docs/protocol.md` and design
rationale in `docs/design.md`, then link to those sources instead of copying
them here. Update the authoritative document and any affected link together.
