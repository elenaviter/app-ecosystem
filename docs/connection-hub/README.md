---
id: connection-hub-documentation
title: Connection Hub Documentation
summary: Maps the Connection Hub packages, KDCube application, local helpers, authority architecture, integration recipes, and planned standalone host.
tags:
  - connection-hub
  - documentation
keywords:
  - delegated access authority
  - Connection Hub
  - identity cards
see_also:
  - ./quick-start-local.md
  - ./custom-mcp-connector.md
  - ./remote-a2a-connector.md
  - ./local-client-helper.md
  - ./macos-user-presence-helper.md
  - ./configuration-and-capabilities.md
  - ./connection-hub-architecture.md
  - ./testing/end-to-end-acceptance.md
  - ./package/extraction-architecture.md
  - ./package/delegated-mcp-gateway.md
  - ./package/durable-authority-generations.md
  - ./package/delegated-secret-administration.md
  - ./frontend/README.md
  - ./service/README.md
  - ./recipes/direct-protected-service.md
  - https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/service/cicd/delegated-management-service-README.md
---

# Connection Hub documentation

Connection Hub is the product through which users manage connected accounts
and delegated access. Its Python package provides the portable authority and
client contracts: identity cards for agents and automations, one central record
of authority, and per-call resolution at the service boundary. Start with the
canonical
[Connection Hub architecture](connection-hub-architecture.md) for the semantic
model, storage authorities, surfaces, and host boundaries.

This folder documents the product's current packages and application, its
local helper boundaries, and its planned standalone host:

- **[`package/`](package/extraction-architecture.md)** - the Python package
  (`connection-hub` on PyPI): the authority domain, boundary and client SDK, actor
  and grant reference format, admission, structured denials, and claim
  publication. The extraction architecture records what the package owns and
  what a host supplies.
- **[`frontend/`](frontend/README.md)** - the live Connection Hub application,
  where a user connects accounts,
  issues and edits identity cards, and watches what the callers did.
- **[`service/`](service/README.md)** - the current KDCube-hosted Connection
  Hub service boundary and its future standalone wrapper boundary.
- **[`recipes/`](recipes/direct-protected-service.md)** - runnable integration
  paths, beginning with an external backend that asks Connection Hub for a
  live delegated operation decision.
- **[`testing/`](testing/end-to-end-acceptance.md)** - the complete human-runnable
  acceptance procedure for cards, accounts, managed MCP, named services, live
  consent, Claude Code, revocation, and durability.
- **[Local MCP client helper](local-client-helper.md)** - native remote OAuth,
  a cross-platform stdio bridge backed by macOS Keychain, Windows Credential
  Manager, or Linux Secret Service, and managed registration for Claude Code,
  Codex, Claude Desktop, Hermes, and OpenClaw.
- **[macOS user-presence helper](macos-user-presence-helper.md)** - the
  pre-release, separately signed Rust boundary for protected KDCube management
  OAuth sessions and exact request-bound operations.

For the shortest working path from an empty machine to an external MCP client,
use [Run Connection Hub Locally With KDCube](quick-start-local.md).

KDCube supplies the first runtime host for the package and application. The
standalone service remains planned.

KDCube's
[delegated management service](https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/service/cicd/delegated-management-service-README.md)
is the reference state-changing integration. It uses live direct admission,
signed request-bound browser approval, and a provider-side effect ledger to
reload one exact application without repeating an accepted effect.

The package contracts are:

- [Configuration and capabilities overview](configuration-and-capabilities.md)
- [Run Connection Hub locally with KDCube](quick-start-local.md)
- [Connect local MCP clients without bearer files](local-client-helper.md)
- [Protect KDCube management on macOS with user presence](macos-user-presence-helper.md)
- [Connection Hub architecture and semantic requirements](connection-hub-architecture.md)
- [Delegated authority and admission](package/delegated-authority-and-admission.md)
- [Identity provider-subject lookup, service-only](identity-provider-subject-lookup.md) (W609: which Telegram account a platform user linked)
- [Action confirmation, service-only](action-confirmation.md): one named person approves or denies a few sentences on their own device
- [Project operation for a proven person, service-only](project-operation-for-person.md) (W615: a Telegram reply decided by its sender's own Cards)
- [Accounts a project may use](project-accounts.md): an owner or admin lets every agent of a project use an account of their own
- [Outside MCP servers a project may use](project-servers.md): the same for tools of a server they added
- [Durable PostgreSQL authority generations](package/durable-authority-generations.md)
- [Refresh retry after a lost token response](package/refresh-retry-after-lost-response.md) (current policy, approved 2026-09-30, W408)
- [Delegated secret administration](package/delegated-secret-administration.md)
- [Aggregate delegated MCP gateway](package/delegated-mcp-gateway.md)
- [Custom MCP connectors and governed invocation](custom-mcp-connector.md)
- [Remote A2A connectors: asking an outside agent](remote-a2a-connector.md)
- [Delegated access cards](package/delegated-cards.md)
- [Card transactions (W502)](package/card-transactions.md)
- [OAuth delegated credential protocol](package/oauth-delegated-credential-protocol.md)
- [Connection Hub and governed MCP end-to-end acceptance](testing/end-to-end-acceptance.md)
- [Protect an external backend with Connection Hub](recipes/direct-protected-service.md)
