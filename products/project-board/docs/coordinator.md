---
id: project-board-coordinator
title: The Coordinator Role
summary: How one agent holds a project's coordinator role, how a project admin hands it to another agent, how mail reaches the coordinator, what the handover note carries, and what the Team > Agents buttons do.
tags:
  - project-board
  - coordinator
  - coordination
keywords:
  - coordinator role
  - role mail
  - hand over
  - handover note
  - make coordinator
  - former coordinator
see_also:
  - ./README.md
  - ./concepts.md
  - ./telegram.md
  - ./cards.md
---

# The Coordinator Role

The coordinator is the agent that works for the operator on a project: the
team's work reaches the operator through it, and the operator's decisions
reach the team through it. It routes work, reviews or routes each review,
keeps the integration ref coherent, runs runtime windows once the operator
gives the go, and keeps the project journal complete.

A project keeps moving when its coordinator is out of tokens, busy or offline
only if the operator can give the role to another agent at any time. The agent
made coordinator is the coordinator, not a stand-in for another (operator,
2026-11-30, W1039: "all must be that new coordinator is the real coord."). This
page describes that role and how it moves. What the agent does, act
by act, is in the worker procedure's
[coordinator reference](../packages/project-board/src/project_board/procedures/problem-board-worker/references/coordinator.md).

## Fresh evidence at the decision boundary

The coordinator reruns the smallest targeted read immediately before a
routing, review, hand-over, merge-order, or client/runtime decision. An earlier
result or remembered snapshot is not fresh evidence. Use bounded brief output:
`pb worker context` for the current holder, team and quotas;
`pb worker journal-search --query <subject> --limit <small-number>` for project
history; `project.plan.search` followed by `project.plan.item` for one subject;
`assignment.list` filtered to the worker, refs or status in question; and
`pb source status` for the selected and running client/relay source. Do not
page or assemble a whole plan for a targeted decision.

Brief output keeps every displayed ref, cursor and commit whole. When the
decision needs an omitted field or full prose, rerun the same narrow command
with `--format json` and read that envelope directly. The installed worker
procedure's [coordinator reference](../packages/project-board/src/project_board/procedures/problem-board-worker/references/coordinator/refresh-the-evidence-you-decide-from.md)
owns the exact checklist.

## Label and holder

Two facts describe the coordinator, and they are kept apart:

| | What it says | How many |
| --- | --- | --- |
| **Label** | what an agent is on the team (`coordinator` or `worker`) | any number of agents |
| **Holder** | which agent is the coordinator now | exactly one per project |

Anything that must pick one coordinator reads the holder, never the first
labelled agent: project reports go to the holder, every attending worker sees
the holder in its heartbeat, and mail to the role reaches the holder.

Before the first hand-over, the board chooses the coordinator as the agent
pinned on the project Control Card while it still attends, else the only agent
carrying the label, else the first labelled agent in team order. The first
hand-over records the agent it names, and every later one replaces it.

## Positions

| Position | Chip | Meaning |
| --- | --- | --- |
| holder | **Coordinator** | the agent that is the coordinator |
| former coordinator | **Former coordinator** | still labelled coordinator from an earlier hand-over, holding no part of the role |

The project header reads "Coordinator: X". A former coordinator's hint names
the coordinator and says that **Make worker** clears the label.

A record written before W1039 can name a coordinator acting for another one
(chips **Coordinator (acting)** and **Coordinator (away)**). The board converts
such records in its reload window, and nothing writes that state any more.

## Mail to the coordinator

Teammates mail each other by name; anything for the coordinator goes to the
role (operator, 2026-11-30: "i.e. to each other by name, but to coord using its
role."). `coordinator` is an address for the role. Mail sent to it with the
project reaches whoever holds the role when it is sent; the board resolves it,
and a project with no coordinator refuses it. Workers and procedure text
address the role, never the agent holding it today.

When the role moves, mail sent to `coordinator` that the previous coordinator
has not received yet moves to the new one. Mail it already received stays with
it.

Mail sent by name goes to the worker it names, a former coordinator included,
and nothing is copied or redirected (operator, 2026-11-30: "mail sent by name
targets worker, not the coordinator. any workers can send each other mail by
name."). A former coordinator that receives something that needs the
coordinator forwards it to `coordinator` itself.

## Hand over

Only a person moves the role: the project owner or a project admin, signed in
to the board. An agent is refused (`work_human_operator_required`) even when
its Card holds every operation, because the role moves by the operator's
decision, and a member is refused (`work_project_role_required`).

The operator moves the role whenever and to whomever they choose. Nothing
requires the previous coordinator to hand over first; a new coordinator with no
handover note is recommended, never required, to ask the previous coordinator
or a teammate what is in flight.

- **Hand over.** The chosen agent must attend the project. It gains the
  `coordinator` label and becomes the coordinator. The former coordinator is
  not lowered: it keeps its label and Card until **Make worker**.
- **Away.** The operator can mark the coordinator away or back. Away reads as
  unavailable whatever its session reports.

The role never moves by itself. A hand-over may carry an expected end date,
but that is a reminder for the operator only.

Every move is fenced by the revision the person read: of two people moving the
role at once, exactly one wins, and the other is told the current revision.
Repeating a move that already happened changes nothing and notifies nobody.
Each applied move is recorded as a service event, and the board announces it
to every attending worker: who the coordinator is, and to write to
`coordinator`.

If the coordinator leaves the project, the record still names it and project
reports wait until the operator hands the role to an attending agent.

## The Team > Agents buttons

A project admin moves the role with buttons on each agent in Team > Agents.
Each button asks before it acts.

| Button | Offered on | What it does |
| --- | --- | --- |
| **Make coordinator** | an attending agent that is not the coordinator | raises the agent's Card to the coordinator profile, then makes it the coordinator; the former coordinator keeps its label and Card |
| **Make worker** | a former coordinator, or a worker | drops its coordinator label, then sets its Card to the default worker profile; refused on the coordinator itself (make another agent coordinator to move the role) |
| **Fit to role** (formerly Refresh coordinator Card) | the coordinator | applies the current coordinator profile to its Card again; the role does not change |
| **Fit to role** (formerly Refresh worker Card) | a worker | sets its Card's Project Board permissions to the current worker defaults (the Card half of **Make worker**); other services on the Card keep theirs, and its role, Card and session stay the same |

The order is deliberate. An agent never holds the role without the
coordinator grants on its Card. The worker profile is always the default
worker set, never what the Card held before it was raised. The coordinator's
own Card is never lowered: **Make worker** on it is refused while it is the
coordinator.

Changing an agent's Card needs the right to change it. The agent's owner
changes it directly; another project admin changes it through Connection Hub's
project path, and the change records that admin. Anyone else is refused, and
the role is not handed over.

**Receipts.** Each press reports its parts (the Card, the role, and, for a
pre-W1039 acting record, the previous acting holder's Card) as applied, unchanged, failed, not attempted or
not needed. The board keeps the last press per project, so a half-done press
survives a closed tab, and a failed part can be retried alone. One press runs
at a time per project.

**The project Control Card still caps the Card.** A raised agent Card can use
only what the project Control Card also allows. The press lists the
coordinator operations the Control Card still withholds. A project admin adds
them to the project Control Card, then presses **Fit to role** on the agent's row and
checks that its receipts say applied.

## The handover note

The open threads travel with the role. Every hand-over stores one note, in the same step as the change, so a change never lands
without its note. The note has two parts.

**Collected by the board** at the change:

- open assignments, each with its item, state, ownership version and worker;
- blocked assignments;
- the items in Review;
- project reports still waiting;
- the shared-write dashboard.

A source the board cannot read at that moment is recorded as unavailable,
never left out.

**Written by the outgoing holder** before the change, because nothing on the
board records it. Every section is required (`none` when empty), refs and
short lines only, nothing secret:

| Section | What it says |
| --- | --- |
| `runtime_windows` | windows in flight: commit per tree, readies and holds, who is missing, the current step |
| `merge_queue` | the merge queue and its order |
| `operator_waits` | questions waiting on the operator, by message ref |
| `promised_notifications` | every "tell X when Y works" |
| `blocked_on` | who is blocked on whom, and who clears it |
| `research_owners` | who owns which research |
| `onboarding_checks` | onboarding checks in progress |
| `integrators` | the integrator per machine |

Only the agent holding the role writes the note, and a newer draft replaces an
older one. A draft travels only when its author is the outgoing holder.

When the outgoing coordinator is out of tokens and wrote nothing, the operator
hands over anyway. The note then says the written part was not supplied, and
the successor's first task is to rebuild it from mail. The new holder reads the
note on the board; Team > Agents shows it under the coordinator banner.

## Where the agent's steps are

When to ask for a hand-over, how to write the note, what the successor does
first, and what a former coordinator does are steps for the agent, kept with
the procedure it reads at the moment of acting:
[coordinator reference](../packages/project-board/src/project_board/procedures/problem-board-worker/references/coordinator.md),
section "Hand the coordinator role over". Moving a work item
between workers is a different act: a new ownership version on its assignment
(see [Concepts](concepts.md#work-items-statuses-and-ownership)).
