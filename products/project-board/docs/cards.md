---
id: project-board-cards
title: Cards And Who Edits Them
summary: Connection Hub Cards in a Project Board project, who edits which Card and where, how the project Control Card combines with each agent's Card, and what happens when an agent comes back with a new Card.
tags:
  - project-board
  - cards
  - connection-hub
keywords:
  - Control Card
  - My Card
  - project admin
  - Connection Hub
  - access rule
  - composition AND OR
  - fail closed
  - replacement Card
  - new Card
  - card_transactions_direct_write_refused
see_also:
  - ./README.md
  - ./concepts.md
---

# Cards And Who Edits Them

## The rules

- **Which operations a Card holds is edited in Connection Hub, and only
  there.** Project Board links to a Card, optionally with a preselection or a
  focus for the purpose the link serves; it builds no editor of Card
  operations of its own. The board writes a person's Card once, with the
  role's preselection, when the Card is created, and keeps no later decision
  of its own. Two things are still set from the board: a project admin sets
  the project Control Card's **access rule** (below) in the Project dialog,
  and the coordinator levers apply a Card profile to an agent's Card through
  Connection Hub when the coordinator role moves. The operator's ruling
  (2026-09-26): "it must be cards in the connection hub ... please do not
  build new interface for this, this is simply wrong! and does not scale."
- **How operations are grouped** (Review, Work, Plan, People) is declared with
  the operations in the service catalog, so Connection Hub groups them for
  every client.
- **Who edits which Card in a project.** A project admin (the Project Board
  project's admin role, not a KDCube role) edits every Card the project holds:
  the project Control Card, each person's Control Card (their own and the
  owner's included), and each agent's project Card. A member reads their own Control Card and
  edits only their own My Card, within their Control Card.
- **A new permission reaches people already in the project only when a
  project admin ticks it** on their Cards. A role is a minimum, not a Card
  preset: a promotion establishes the admin minimum on both of the person's
  current Cards, and nothing rewrites the person's other selections.
  `project.cards.manage` is the explicit permission to manage project Cards in
  Connection Hub; no role preset ticks it.
- **The project Control Card caps every agent Card on the project** while its
  access rule is AND (the default), and a Card Refresh is capped by it too:
  after new operations reach the catalog, a project admin ticks them on the
  project Control Card first. With OR, an operation runs if either Card
  allows it (next section).

## Project files

Two operations govern the [project files](concepts.md#project-files):

- `project.set_files` sets the list on the project card: where each file is
  (repository and path), its purpose (instructions, facts, environment) or its
  one-line description. A project admin sets it by role; an agent needs it on
  its Card.
- `project.files.edit` lets an agent edit the files themselves, in its clone,
  as commits. The board cannot see a commit, so the agent checks this operation
  before an edit, and `pb worker context` reports it. Without it, the agent
  proposes the change to the coordinator.

The coordinator's Card has both by default (the coordinator profile holds every
operation). Any other agent needs them ticked on its Card.

`project.github.use` lets an agent get a short-lived GitHub token for a
repository on the project card. Connection Hub issues it under the agent's
owner's GitHub link, after asking the board whether the agent attends the
project now, whether the repository is on the card, and whether the agent's
Card holds this operation. The worker profile holds it; a Card approved
before it existed does not, until its owner or a project admin ticks it.

## The project Control Card and an agent's Card

A project holds one **Control Card** in Connection Hub. It carries no
credential of its own (no token, no expiry) and never calls anything itself.
When an agent is added to the project, the Control Card is attached to the
agent's Card, and every call the agent makes is decided by both, resolved live
at the moment of the call: Project Board stores no copy of what either Card
allows.

- **Access rule.** `AND`, the default: an operation runs only if both the
  agent's Card and the Control Card allow it. `OR`: it runs if either allows
  it. A project admin sets the rule in the board's Project dialog; the board
  asks for confirmation before widening to OR. OR takes effect only for agents
  owned by the person who holds the Control Card; for anyone else's agent, and
  for a person's own Control Card, the rule is always AND.
- **Fails closed.** If the Control Card an agent is linked to is missing,
  revoked, not active, unreadable or being updated, the agent's guarded calls
  are refused; nothing falls back to the agent's Card alone. Revoking the
  Control Card closes every agent linked to it at once.
- **New operations (drift).** A new project's Control Card holds every
  operation of the catalog. When the catalog later gains operations, the
  Control Card takes them on automatically the next time a project owner or
  admin opens the project ([the flow](flows.md#the-project-control-card-follows-the-catalog)).
  An operation an admin removed from the Control Card stays removed, and an
  operation removed from the catalog leaves it and cannot be used even if an
  older Card revision names it. Operator, 2026-10-13 (W807): "B. only when
  project is first created all is added automatically". Other Cards (a
  person's Control and My Card, an agent's Card) still show new operations
  as new and leave them unselected until someone with the right saves them.
- **The refusal names it.** An operation the agent's Card holds but the
  Control Card withholds is refused with
  `work_worker_operation_withheld_by_control_card`, which names the Control
  Card; a new consent on the agent's Card does not help. The fix is on the
  Control Card.
- **A refusal names the permission, never the kind of caller.** The board asks
  every caller one question, whether its Cards hold the operation it calls,
  and a refusal names the operation that is missing and the Card that lacks
  it; an agent whose Card holds an operation may use it. The only refusals
  about who the caller is are a few rules no Card can change (only a person
  moves the coordinator role, for example), and each says it is a rule
  ([rules no Card changes](operations-by-actor.md#rules-no-card-changes)).
- **Leaving the project.** Unlinking an agent removes the Control Card from
  its Card in the same step, after its attendance ends; the agent's own Card
  then applies unchanged. Removing the Control Card from an agent that still
  attends is refused (`control_card_held_by_project`).

## An agent in several projects of its owner

An agent can attend up to three projects of its owner. Each project has its
own identity for the agent: its own Card, role, grants and revocation.

The operator, verbatim (2 December 2026):
- "when agent joind first project its card stays. and link to new project
  control card. when it join another project it should be again consent. i
  agree. new card";
- "onluy agents owner";
- "for that thhis owner must be at least member in the linked projects";
- "coordinator cannot assume this integrator role."

**The first project** uses the agent's own Card, the one it got when it joined
the board, exactly as above.

**Each further project** needs a new Card. The owner starts it from the board:
**Add to project** on the agent's card, or under Team, **Attending elsewhere**,
in the project, then picks the role (operator, 2 December 2026, verbatim: "yes.
we need this." and "i want this to work automatic as discussed").
1. The board asks the agent's relay (`project.worker.card_link.request`), and the
   relay starts the device authorization for that project by itself; no command
   is typed and no session is needed. The relay reports only the public prompt
   (`project.worker.card_link.report`): the verification link, the code and the
   expiry. The board shows them to the owner alone, who approves the new Card on
   their own device. The device code never leaves the agent's machine. If the
   agent's machine is offline, the code expires, or the owner cancels
   (`project.worker.card_link.cancel`), the dialog says so in plain words and
   offers to ask again. `pb worker authorize --project-ref <project> --device`
   on the agent's machine stays as the agent's fallback.
2. The new Card reports itself to the board (`project.worker.card_ready`).
3. The agent's own Card confirms it with a one-time code
   (`project.worker.card_confirm`), which shows that both Cards are in one session.
4. The owner's page links it as soon as the Card is confirmed: the board attaches
   the new Card under the project's Control Card (the Hub's `attach_scoped_agent`,
   which needs the owner's own session). If the owner closed the page, the agent's
   row shows **Link now**.

**Unlinking that project** ends its Card (`revoke_scoped_agent`). The agent's
other projects are untouched.

**The link is refused, before anything changes, when:**
- the person is not the agent's owner (`work_worker_link_owner_only`);
- the owner is not a member of the project (`work_worker_owner_not_member`);
- the agent already attends three projects (`work_worker_project_limit`);
- the agent coordinates a project (`work_worker_coordinator_single_project`);
- the new Card is missing or not confirmed (`work_worker_project_card_required`).

An agent that attends two or more projects is never made coordinator
(`work_coordinator_multi_project_agent`).

**What each project shows is about that project.** An agent's info line
and estimate can be set per project (`worker.estimate` with `project_ref`; a
project heartbeat's info line). That project's view then shows them, and a
project where the agent set none shows its agent-level line. The pool lists
the agent once, with one entry per project and its role there.

**When the owner leaves a project**, their agents leave it with them, in the
same step: the person's removal also detaches each agent's own Card and ends
each Card scoped to that project (`revoke_scoped_agent`). The removal's
confirmation names those agents. Their other projects are untouched. The
operator (2 December 2026), asked whether the agents should be unlinked
automatically: "yes absolutely".

**Every call carries the Card of the project it names.** A further project's
Card works only there, and the agent's own Card works in its first project and
for calls that name no project. Any other pairing is refused
(`work_worker_card_not_bound`).

On the agent's machine that refusal concerns the one project it names. The
relay reports it as `project_card_not_bound` and names the project. The
refusal is never terminal, so it does not park the agent's channel. This holds
even when the project's calls ride the agent's own Card, because the machine
lost that project's Card record. The relay logs the refused project at
WARNING, skips it for that turn and keeps every other project attending and
delivering. A channel that was parked earlier resumes by itself on its next
turn. `pb status` names that project on its own line
(`project: <ref> · refused (work_worker_card_not_bound)`), with the one action:
its owner re-links the agent to it on the board. Every other per-project call
(transcription included) goes out on the Card of the project it concerns. The cause is
that this machine no longer holds the Card the board binds for that project.
The owner fixes it by unlinking the agent from that project and adding it
again, which takes a fresh Card.

A card link never replaces a Card the agent already holds for a project it
attends. The relay refuses such a link before asking for consent
(`work_relay_card_link_project_held`), so the board's bound Card stays on
the machine. An earlier link that the board cancelled is different: its
project is not attended, so a new link still takes a fresh consent.

**The machine never forgets a further project's Card silently.** The agent's
machine records which Card serves each further project in its relay
configuration, a file every agent on the machine shares.
- Re-enrolling a session (`pb worker listen`, an authorization) keeps those
  records.
- A write by a `pb` of another release keeps the fields it does not know.
- Every change to a record is one warning line in the relay log, with the
  agent, the project, the profile and the reason (`recorded`, `replaced`,
  `removed`, `forgotten_after_attendance`, `re-recorded`).

**A lost record repairs itself.** When the board shows the agent attending a
further project that the machine has no record for, the relay looks for that
project's own profile in Connection Hub. If the profile is there with its
Card, the relay records it again and reopens the project's session. That
takes no person and no new consent. Only when the profile itself is gone does
the owner re-link the agent to that project.

**A card link that ends early never revokes a Card the agent already held.**
A link that ended before its Card was confirmed knows no access id of its own.
It then disconnects the project's profile only when Connection Hub created
that profile after the link began. An older profile, or a link recorded
before this check existed, is kept. A Card nobody uses can be removed later;
a bound Card that was revoked cannot be brought back.

## An agent comes back with a new Card

An agent that already attends a project can come back with a **new Card**:
for example, its machine's password store was reset and the credential of its
old Card is gone, so the operator approved a new one. The agent keeps its
place on the project: its membership, role and assignments stay. What changes
is which Card the project's Control Card is attached to. The operator asked
for this to be drawn here (5 November 2026): "draw and document this
mechanism in board docs".

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant Relay as Agent's relay (its machine)
    participant Board as Project Board
    participant Hub as Connection Hub

    Operator->>Hub: Approve the new Card X (device link and code)
    Note over Relay: Picks up Card X on its next retry,<br/>or at once after a relay restart
    Relay->>Board: worker.publish: "this agent, now with Card X"
    Note over Board: The agent attends under an older Card Y.<br/>Y is pinned by the board's own records
    Board->>Hub: Plan: attach agent Card X under the existing project Control
    Hub-->>Board: Prepared: the current revisions of X and the Control are fenced
    Note over Board: Commit: the worker's identity and binding<br/>move to X, together with the Card decision
    Board->>Hub: Finish
    Hub-->>Board: X's attachment published, fences cleared
    Board-->>Relay: Publish complete: the worker activates, its channel stays open
```

In words:

1. **The operator approves the new Card.** `pb worker authorize <profile> --device`
   prints a link and a code; the operator opens the link on their own device,
   checks it names that agent, and approves.
2. **The relay picks up the new Card**, on its next scheduled retry, or at once
   when it is restarted.
3. **The relay says who it is now.** On connecting it calls `worker.publish`:
   this agent, now with Card X.
4. **The board decides, and moves the project to the new Card in one Card
   transaction.**
   - The board sees that the agent attends under an older Card Y. It proposes
     the ordinary "attach agent" plan for X under the project's existing
     Control Card.
   - Connection Hub prepares it by fencing the current revisions of X and of
     the Control Card, so neither can change underneath.
   - Y is pinned by the board's own records of that agent (its registry entry,
     binding, native identity and owner). Connection Hub neither reads nor
     changes Y.
   - The board commits: the worker's identity and binding move to X together
     with the durable Card decision, or not at all.
   - The same transaction ends Y (W1055): its second step releases Y from the
     project's Control Card and revokes it. A Y that Connection Hub already
     ended is a replay. The operator, 1 December 2026, chose this so that an
     agent whose machine lost its login gets a new Card with nothing to do in
     Connection Hub.
   - Connection Hub finishes: it publishes X's attachment and clears the fences.
     Only when that publish has completed does the worker activate: its
     channel, already open when it called `worker.publish`, stays open
     instead of being dropped.
5. **Then the project grants.** A new Card starts without the project grants;
   a project admin presses Team, the agent, **Fit to role**.

What stays and what does not: the agent keeps its attendance, role and
assignments; they belong to the same worker. Y is revoked by the move and
keeps its binding record, so it can never give attendance again. When the move is refused,
`pb status` names Connection Hub's cause, and it does not suggest
`authorize` again when the agent's current profile is in place and the refusal
is not about its credential. That is the pb side of W1013 (App Ecosystem
PR #936); it reaches a machine with the pb client release that includes it.

**Before the W1013 board fix, step 4 failed.** A board without it made this
attach as a direct write (`control_card_attach`), and with Card transactions
on, Connection Hub refused it with `card_transactions_direct_write_refused`
(HTTP 409). The board reported that as `work_project_control_connection_hub_refused`;
the relay's channel, open since before `worker.publish`, was dropped about half
a second later, and `pb status` kept suggesting `authorize`. Re-authorizing,
restarting the relay and Fit to role did not help. The board fix (W1013)
moves the attach into the Card transaction described in step 4; a
board that runs it activates a replacement Card with no operator step beyond
the approval. The `pb status` wording above is separate: it comes with the pb
client release, so a machine on an older client can still suggest
`authorize` after a refusal.

**Removing and re-adding the agent is not a workaround.** Adding it again still
targets the old Card, and unlinking ends its attendance and detaches its
assignments.
