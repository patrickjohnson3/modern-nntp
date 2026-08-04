# modern-nntp

`modern-nntp` is a new synchronous NNTP client for Python. It is implemented
from the protocol specifications, with no dependency on the implementation or
design of CPython's former `nntplib` module.

The project has a deliberately small scope:

- synchronous, blocking I/O;
- zero runtime dependencies;
- protocol behavior derived directly from the RFCs; and
- a compact API built only as concrete use cases require it.

## Status

The project is at the initial design stage. No client library has been
implemented yet, and there is no usable public API.

See [the protocol notes](docs/protocol.md) for the standards that define the
wire behavior and [the design notes](docs/design.md) for implementation
principles and initial scope.

## License

This project is licensed under the [MIT License](LICENSE).
