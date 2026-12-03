---
id: project-board.worker-reference.lab-role
title: The Lab Role
summary: A project may choose one Lab agent per logical host to define, run and record experiments there; assignments retain their host and do not grant host access.
tags: [procedure, worker, role, lab, experiments, host]
keywords: [Lab role, one agent per host, logical host, experiments, persistent assignment, host changed, unavailable, stable worker name]
see_also:
  - knowledge-keeper.md
  - journaling.md
  - project-workspace.md
  - runtime-actions.md
---

# The Lab Role

A project may declare **Lab**: one Lab agent per logical host, defining,
running and recording experiments on that host. It is an optional operating
role; it does not turn every agent on that host into a Lab agent. The
[product contract](https://github.com/elenaviter/app-ecosystem/blob/main/products/project-board/docs/concepts.md#optional-project-roles)
owns the declaration, assignment, authority and retention rules.

## Use the current assignment

Read the current project's Lab holders from its Board context or
`project.role.get`, including the stored host id and any unavailable reason.
An alias, the name of a machine, an old assignment or a repository does not
name the current holder. Address a chosen holder by its stable worker name:
there is no unqualified `lab` mail address and no broadcast implied by the role.

Only a person who is a project owner or admin, with `project.role.manage`,
declares Lab or adds/removes its holders. The Board derives the logical host
from the selected active, attending worker; the request cannot override it.
An agent does not appoint itself or replace another holder. Ask the
coordinator to arrange the person's decision when an assignment is needed.

An unavailable holder still occupies its assigned host. Departure, retirement,
loss of presence or a host change never silently frees or transfers the slot.
For `host_changed`, stop treating that assignment as current authority and ask
for explicit removal and reassignment. Undeclaring Lab ends its assignments;
declaring it again revives none. Do not repair these states by editing a
database or by relabelling a worker to bypass the assignment.

## Perform the project's experiment work

Use the project's own experiment tools, package instructions, environment and
approval rules. Define the question, inputs, source revisions, conditions and
expected evidence before a run. Record the command, actual result and
limitations so another worker can reproduce it; the journal keeps the
research and failed approaches under [journaling](journaling.md), while the
item carries current progress and the project's experiment records retain
the run's native evidence.

The role grants no host access, runtime window, dependency installation,
remote execution, credentials or broader Card operations. Follow the host's
test limits and route a run elsewhere when its required environment is not
permitted. A source change or a passed test does not activate a runtime.

Lab currently owns no Board operation; experiments remain with the project's
experiment tooling. A role assignment authorizes only operations explicitly
owned by that role. Any future Board-owned Lab operation must require the
current active, attending holder, its stored host binding and its live own
Card, with the assignment fenced again at a mutating commit. Other operations
keep their existing project and Card authority.
