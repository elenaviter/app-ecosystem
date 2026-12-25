# Documentation

Everything in this repository is documented here, one folder per
component:

- [`connection-hub/`](connection-hub/README.md) — the Connection Hub Python
  package, KDCube application, authority architecture, integration recipes,
  and planned standalone host.
- [`foundations/`](foundations/README.md) — extraction ownership, dependency
  direction, the neutral MCP client, and the generic host-relay runtime.
- [Releases](releases.md) - version, product record, source tag, package
  verification, and trusted-publishing contract for every releasable piece in
  this repository.
- [Tests](testing.md) - what a pull request runs, and how to run everything by
  hand.

Each component folder carries its own structure; this page only routes.
Documentation lives beside the code it describes and changes in the same
pull request as the behavior it documents.
