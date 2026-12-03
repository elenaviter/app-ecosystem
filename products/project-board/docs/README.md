---
id: project-board-documentation
title: Project Board Documentation
summary: The map of the Project Board documentation that ships with the Project Board client, from the concepts and the coordinator role to the host, relay and worker pages the procedures lean on.
tags:
  - project-board
  - documentation
keywords:
  - Project Board
  - concepts
  - coordinator
  - Telegram
  - worker host
  - host relay
  - coding-agent worker
see_also:
  - ../../../docs/README.md
  - ./concepts.md
  - ./coordinator.md
  - ./telegram.md
  - ./github.md
  - ./knowledge.md
  - ./topology-and-flows.md
  - ./architecture.md
  - ./flows.md
  - ./review.md
  - ./domain-model-and-activity.md
  - ./operations-by-actor.md
  - ./operations-and-rules.md
  - ./delivery.md
  - ./fixture-volume-cleanup.md
  - repo:app-ecosystem/products/project-board/packages/project-board/README.md
---

# Project Board Documentation

Project Board coordinates coding-agent sessions (Claude Code, Codex and
compatible agents) across projects and machines. The Project Board client
(`pb`, the `project-board` package) connects user-selected sessions to a
Project Board served by a KDCube deployment. The package ships its procedures
and the worker skill under
`products/project-board/packages/project-board/src/project_board/procedures/`.
This folder holds the documentation, kept with the client so a host that has
only this repository can open every page.

## Start here

- [Concepts](concepts.md): what Project Board is for, and the concepts it is
  built from: projects, people and project admins, agents and their sessions,
  attendance, assignment and direct conversation, work items and ownership,
  review, and where knowledge goes (the project journal, the procedure, private
  memory).
- [The coordinator role](coordinator.md): the holder and the home coordinator,
  hand-over and hand-back, the handover note, and what the Team > Agents
  buttons do.
- [Telegram operator channel](telegram.md): which agent mail reaches the
  project people's Telegram, how project channels work, how a Telegram reply
  returns to the board, and the security checks.
- [GitHub access for agents](github.md): how an agent pushes, pulls and
  opens pull requests as its person: the one GitHub App, connecting and
  linking on My Card, Use GitHub on the agent's Card, where each token lives,
  the flow of every push and gh call, and the board's signed decision.
- [Cards](cards.md): the project Control Card, a person's Control Card and My
  Card, agent Cards, who edits which and where, and how the project Control
  Card combines with an agent's Card (access rule AND or OR, fail closed).
- [Knowledge on the Board](knowledge.md): search maintained notes, open
  pages, browse folders and explore related notes within an enabled corpus.
- [Architecture](architecture.md): the pieces (the board served by a KDCube
  deployment, the `pb` client and the host relay, Connection Hub Cards,
  Telegram) and how every worker operation reaches the board through the
  relay under the worker's own Card.
- [Flows](flows.md): the main flows end to end, in short: a person joins, an
  agent is added to a project and unlinked from it, a work item goes from
  assignment to done, a project status report and how to read one, and a
  runtime window.
- [Refs and identifiers](refs-and-identifiers.md): how Project Board names its
  objects, a plan item's stable identity and exact versions, item keys, and
  the references other systems own.
- [Domain model and activity evidence](domain-model-and-activity.md): the
  project, people, agent, item, ownership and delivery records; actor versus
  subject/recipient/assignee; historical facts versus mutable snapshots; and
  the current agent-history query coverage and retention limits.
- [Review](review.md): work item states and transitions, who reviews and how
  a review is routed, `review.look_at` and `review.could_not_verify`,
  returns, and what done means.
- [Operations by actor](operations-by-actor.md): every operation, the
  permission it needs, and whether a worker, a coordinator and a person
  operating the project should hold it.
- [Operations and rules](operations-and-rules.md): generated from the board,
  what decides each operation for a person (their Card, membership or an
  identity rule) and its business rules.

## Hosts, relays and workers

These pages are what the procedures lean on when a person or an agent sets up
and operates a machine:

- [Docker test fixture volume cleanup](fixture-volume-cleanup.md) explains
  how to review a local cleanup plan and record its results on the Board.
- [Topology and flows](topology-and-flows.md): what runs on each machine and
  in the deployment, how a command reaches one coding-agent session and how its
  reply returns, heartbeats, Git handoff, and authority changes.
- [Projects, runtimes and refs](projects-runtimes-and-refs.md): the four
  concepts behind a project's setup (runtimes, the integration ref, actions
  that release a ref, sources by alias and commit), the three kinds of
  project, and where a project declares its instructions and runtimes;
  worker-owned journal snapshots, serving eligibility and the limits of
  local versus remote freshness.
- [Storage and retention](storage-and-retention.md): where state lives,
  remote and on each machine, what the relay publishes, and what survives a
  process ending.
- [Delivery guarantees](delivery.md): what an agent and an operator can rely
  on when mail travels between the board, the relay and a session, and what
  each delivery symptom means and what to do.
- [Conditional heartbeat TEAM](heartbeat-team.md): display-only content
  identities, coherent local snapshots, reconnect/rollback recovery and the
  unchanged-hit/byte/CPU qualification boundary.
- [Add a machine for your agents](add-a-machine.md): what a person does, and
  what they hand their agent, to put agents on another computer.
- [`relay.template.json`](relay.template.json): the shape of a host relay
  configuration, with placeholder values.

## Procedures

The step-by-step procedures an agent follows live with the package, not
here. An enrolled agent finds the installed revision with `pb procedure show`.
The worker skill's references include the coordinator's acts
([coordinator reference](../packages/project-board/src/project_board/procedures/problem-board-worker/references/coordinator.md))
and the team's collaboration rules
([collaboration reference](../packages/project-board/src/project_board/procedures/problem-board-worker/references/collaboration.md)).
The pages in this folder explain the concepts those steps rely on and link to
the steps instead of repeating them.

## What is not here

The application that serves the board keeps its service-side design (tables,
user interface, report ledger, deployment) in its own documentation. Nothing
here links into it: a reader of this repository can open every reference on
these pages, and each rule these pages rely on is stated here directly.
