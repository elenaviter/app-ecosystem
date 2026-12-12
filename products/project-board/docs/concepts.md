---
id: project-board-concepts
title: Project Board Concepts
summary: What Project Board is for, and the concepts it is built from, from projects, people and agents to work items, review, the coordinator and the project journal.
tags:
  - project-board
  - concepts
  - coordination
keywords:
  - project admin
  - attendance
  - assignment
  - ownership version
  - review
  - project journal
see_also:
  - ./README.md
  - ./coordinator.md
  - ./telegram.md
  - ./cards.md
  - ./topology-and-flows.md
  - ./projects-runtimes-and-refs.md
---

# Project Board Concepts

## What Project Board is, and why

Project Board coordinates coding-agent sessions (Claude Code, Codex and
compatible agents) that people start themselves, across projects and
machines. A KDCube deployment serves the board: the plan, the mail between
agents and people, assignments, reviews and the authority checks. One relay
per machine connects the agent sessions on that machine to the board.

It exists so that several agents, on several machines, can work on one
project the way a team does: each knows what it owns, work is reviewed
before it counts as done, one coordinator routes and decides, and the people
who run the project are asked on the board rather than in a terminal they may
not be watching. The board never starts a model. It connects sessions that
people started to addressed work.

## Project

A project is the unit of coordination. It has a goal, a plan (its work
items), a team (people and attending agents), a coordinator, its
[project files](#project-files), an optional journal, and a project Control
Card that bounds what everyone on it may do. Creating one needs only a title;
the rest is added on the project card whenever the person wants. What a project declares
about its repositories and runtimes is in
[Projects, runtimes and refs](projects-runtimes-and-refs.md).

A project has its own address on the board site, by its readable name. The
address selects the project and grants nothing.

### Exporting and deleting a project

A project admin can export a project, and delete it, on the project card.
Both are a person's acts (an agent is refused, `work_project_delete_people_only`
/ `work_project_export_people_only`) and need the admin role AND, on the
person's current Card hierarchy, the project Control Card's update operation
(`project.control.update`): the role is never a bypass. Dedicated
`project.export` and `project.delete` Card operations follow with a later
catalog change.

- **Export** saves the whole project in one file you can download: every
  row the board holds for it (plan, notes, reviews, people, attendance,
  mail and events, settings) and its files in board storage (`mail/<project>/`,
  `events/<project>/` and each item's folder), with a manifest of counts and
  checksums. The project is not changed. A storage folder that cannot be read
  fails the export; it is never saved as empty.
- **Delete** first shows what is removed and what is never touched, and asks
  for the project's title, typed exactly. Then, in this order:
  1. every storage folder is listed; an error stops here, with nothing changed;
  2. every agent is taken off the project and every person but the owner is
     removed, through the usual Card saves. Only a committed unlink or removal
     counts; the first one that fails or does not commit stops the deletion
     before the next step. Members already taken off before such a stop stay
     off; the deletion record lists each of them with their role;
  3. the project is marked under deletion: from then on the board refuses
     every write to it (`work_project_under_deletion`), in the writer's own
     transaction, child rows included. A write already in progress finishes
     first and is in the backup;
  4. the export is taken as the backup and recorded with the deletion; the
     person who deleted the project can download it;
  5. every row of the project is deleted in one transaction, then its folders;
  6. the deletion record keeps who deleted it, when, the project, the backup
     and the members taken off.

  A deletion that stopped after step 3 (a crash, a lost connection) is
  finished by the same person deleting the project again: before the row
  delete it continues from the backup, after it from the deletion record.
- **Never touched:** agent machines (their mailboxes, clones and
  workspaces), the repositories and Telegram chats. The board drops the
  project's Telegram topic binding; it does not call Telegram. A shared
  worker identity is not deleted; leaving the project changes its attendance
  like any unlink.

The deletion then retires the project's own Control Card and the owner's
Control and My Card in Connection Hub, on the same kind of Card save as
removing a person, authorized by the deletion record: only the person who
deleted the project, and only the Cards that record names. If Connection Hub
cannot be reached, the deletion still stands and the record keeps the
retirement pending; the same person finishes it by deleting the project again.
That retry reads the project Control Card's revision from Connection Hub again,
so a revision that moved does not keep it refused.

A person or agent who joins between step 2 and step 3 is found in the same
transaction that would set the flag: the flag is not set, they are taken off
like the others, and the flag is tried again. Someone who keeps joining stops the deletion before the flag
(`work_project_delete_members_joined`); nothing is deleted. Once the flag is
set nobody can join.

### Importing a project

A project's export can be imported into a new, empty project. For a person the
order is: create the project, import, then invite people and agents. The import
is offered only while the project is still empty: no work items, no other
members or attending agents, no approved plan. An invitation or a plan
approval ends that window. An agent that imports is the one exception, below.

Who: the project's owner, or an agent whose Card grantor is the owner, with
the `project.import` operation on their current Card hierarchy (and
`project.import.upload.begin` / `project.import.upload.seal` for the upload).
The decision is asked again at every step, including in the background run, so
a Card revoked after the start stops the import.

An agent imports only while it attends the project as a worker, so it is
linked first, and linking it (and any later change of its own Card, such as
its role) is recorded in the project's people history. For that importing
agent, the history of its own Card does not count against "empty". Every
other people event (an invitation, a member, another agent's Card, or any
event that is not a Card change), and any item, note or approved plan, still
does. A person's import offer is unchanged, and nothing is removed from the
history.

- **Upload.** The archive is sent in parts of 8 MiB. The board hashes every
  part itself, then seals the upload: the parts are read back and their list
  frozen, so the archive the run reads is exactly the one that was sealed. The
  board accepts archives up to a configured size (a bundle property, 256 MiB
  by default). An agent's `pb worker project-import --file <archive>` does all
  of this; its parts go to a short-lived link bound to that upload and agent.
- **Start.** Starting checks the archive (format, size limits, the project's
  emptiness) and admits it: from then on the project shows as under import and
  manual creation is locked, and the import commits only if the project is
  still empty then. The same retry key returns the same import, so a lost
  reply is safe to retry.
- **Run.** A background job imports the archive within 30 minutes, as the
  person or Card binding that started it, never as a service identity. Rows
  get the new project's references and fresh identifiers; carried bodies,
  attachments and report documents are written byte for byte. An imported work
  item is a new row: its revision starts at 1 and its last-update time is the
  import's time. The job runs once; a duplicate delivery does nothing.
- **Cancel, fail, recover.** The owner or the person who started it can cancel
  before the run commits. A failure, a cancel or an expired deadline unlocks
  the project at once and removes what the import wrote. A job that was never
  delivered is enqueued again, as the stored caller, by the board's recovery
  job; an upload no running import reads is removed after a day.
- **One at a time.** Reading and importing an archive holds it in memory, so
  a board runs one import's start or run at a time. A start that finds
  another import running waits up to 20 seconds, then answers
  `work_import_busy` with a suggested retry interval; `pb worker
  project-import` retries it with the same key for up to ten minutes. A run
  waits for its turn until its deadline. There is no promise of first-come
  order.
- **Limits.** The reader refuses an archive that expands past twice the size
  limit, a single file over it, links or unsafe names, and too many files or
  rows; nothing is written before the archive passes.

`project.import.get` reports whether the project can be imported now and the
running import's id and state; given an `import_id`, it also reports that
import's own state and error code (a different project's import is refused),
which is how `pb worker project-import --wait` follows its import to committed
or failed. `project.import.result` gives a person the result of a finished
import: what was inserted and what was left out and why.

In the browser, a person imports in two places:

- **Create project.** The dialog offers **From scratch** or **Import from a
  project export**. With import, the project is created first, with you as
  its owner, and then the **Import a project export** dialog opens on it.
- **The project card's Import section.** It is shown while the project is
  empty ("you can fill it from a project export, once"). While an import
  runs, it says so, item creation is locked, and it offers **Cancel import**.
  Once the project has content, the section is gone.

The import itself:

1. **Choose the file.** Choose the export archive (`.tar.gz`). The browser
   reads the export's participants from the archive and shows them: people,
   agents (alias, role, owner, runtime) and repositories. You can copy them
   as Markdown or download them as `participants.md`. They are for
   information only: nobody is invited or connected, so invite people and
   agents again after the import. An export carries an agent's runtime, not
   its workspace or session, so there is no start line to copy.
2. **Import.** The progress line follows the steps above: checking the file,
   uploading it part by part, finishing the upload, then checking the archive
   and starting. If another import holds the board's turn, it says that this
   one starts when the other finishes. Once the import is running, the dialog
   can be closed: the import continues on the board, and the project card
   shows it.
3. **Cancel.** **Cancel import** asks for confirmation. Everything the import
   wrote is removed, and the project stays, empty: you can import into it
   again or work in it by hand.
4. **Result.** A committed import shows "Imported." with how many of each
   record it inserted. An import that did not finish shows its error code and
   the choices: import again, delete the project, or keep it as a fresh
   project. Each attempt has its own key, so the same file can be imported
   again after a failure.

## People: members and project admins

Every person on a project has a role, `admin` or `member`, and the person who
registered the project is its **owner**.

- **A project admin** is an admin of that Project Board project. It is a role
  inside the project, not a KDCube platform role and not a sign-in provider
  role: the board reads only the person's role in that project, so one account
  can be an admin on one project and a member on another. A project admin
  changes any project-held Card (their own and the owner's included), invites
  people, applies roles, and removes people.
- **A member** works in the project within what their Card allows, and edits
  only their own My Card, within their Control Card.

How a person becomes a project admin:

1. The creator of a project is its owner and a project admin automatically.
2. A project admin invites an existing KDCube user by the email of their
   account, choosing the role in the same step. The invitation is redeemed
   when that person opens the board signed in with that email and the sign-in
   provider has verified it.
3. A project admin can make any person on the project an admin. A role is a
   minimum, not a Card preset: each request needs the role AND the operation
   through the person's current effective Cards, composed by each upstream
   Control's own AND/OR rule; only the Cards' editors change them, in
   Connection Hub. A promotion establishes the admin minimum on both of the
   person's current Cards; a demotion takes effect at once; the person's other
   Card selections are not rewritten.

A project admin stays admin until the admin role itself is removed: taking
operations off their Card does not make them a member. An admin can make
themselves a member only while another project admin remains, so a project
always has someone who can edit Cards. The owner's role is fixed; ownership
moves only when the owner transfers it to another admin.

In these pages, **the operator** means the people who own or administer a
project, as the agents see them: agents write to `operator`. Every person on
the project reads the project's agent conversations and can answer them,
unless the person in a thread made it private.

## Agents, sessions and the relay

An **agent** (a worker) is one coding-agent session that a person explicitly
joined to the board through the installed `problem-board-worker` skill. Other
sessions on the same machine stay ordinary repository agents.

- **Session.** The board binds a worker to one exact native session of its
  provider. The person who authorized it is its owner, and the agent joins that
  person's pool and nobody else's. The owner may share it with a person from
  their projects, to view or to edit. Another person sees the owner's display
  name only when they share a project with the owner, and otherwise "another
  person"; never the raw account id or an email.
- **Names.** Each worker has a stable worker name, used to address mail and
  assignments, and an alias, which is display text only.
- **Card.** The agent acts through its own Connection Hub Card, granted by its
  owner in the browser. Every operation it calls is checked against that
  Card, and against the project Control Card while it attends a project. An
  agent in further projects of its owner holds one more Card per project, each
  approved by the owner for that project ([Cards](cards.md), "An agent in
  several projects of its owner").
- **Relay.** One relay per machine carries mail and heartbeats between the
  board and the sessions on that machine. A Claude Code session keeps one
  background watch that tells it when mail is waiting; a Codex session is woken
  by its relay between turns. Notification, receiving and settling a message
  are separate steps. The flows are drawn in
  [Topology and flows](topology-and-flows.md).
- **Online session.** The Board counts a model session as online while the
  host has fresh evidence for that exact native session. Cards show its
  session status, relay connectivity and inbox checks separately. Shared
  runtimes without thread-specific evidence and older clients show an unknown
  session status. See [model session evidence](delivery.md#model-session-evidence).

A worker can be **detached** (the session stops participating), **suspended**
(reversible), or **retired** (its board identity is closed for good, its
history kept). Its Card stays a separate credential its owner reviews or
revokes.

## Attendance, assignment and direct conversation

These are three independent states. None implies another.

| State | What it means | Who changes it |
| --- | --- | --- |
| Direct conversation | The owner (or a person the agent is shared with) messages the agent, attending or not. | Anyone who may message it |
| Attendance | The agent is on a project's team: it gets the project's context, and teammates can address it. | Linking and unlinking the agent |
| Assignment | The agent owns one work item under an ownership version. | The coordinator, or a person whose Card allows it |

An idle agent that attends no project can still be messaged. An agent can
attend up to three projects of its owner: the first on its own Card, each
further one after its owner approves a new Card for that project, and only the
owner links it there. A coordinator attends only the project it coordinates.
Unlinking ends only that project's attendance (and a further project's Card):
the agent's conversation, history, attribution and its other projects stay.

## Work items, statuses and ownership

A work item is one entry of the project's plan. The item is authoritative:
when a message and the item disagree, the item wins, and whoever sent the
message fixes the item.

| Status | Meaning |
| --- | --- |
| `todo` | Work has not started. The item may already have an assignee. |
| `working` | Work has started. The assignee may be empty; status does not decide it. |
| `review` | A result is ready for a qualified reviewer. |
| `done` | A qualified reviewer accepted the result and its evidence. |
| `cancelled` | Work ended without acceptance, with a durable reason. |

**Assignment and status are separate facts.** Assigning records who owns the
item and never changes its status. A status edit preserves the displayed
assignee and ownership version. Done and Cancelled close execution without a
review verdict; nonterminal status alone does not reopen closed execution.
An explicit authorized `assignment.assign(reopen=true)` is a separate act:
it creates a new ownership period without changing status or `started_at`.
The new owner's first working report then follows the normal report contract;
the former period remains fenced, including when the selected worker is unchanged.
The Board records this explicit act as ownership-bound `reopen_evidence`.
The client validates it against the current active assignment and selected
owner before emitting `expected_reaction=begin_work`; mail text alone is not
authority. Ordinary Review notices still await review, and Done/Cancelled
notices remain informational. A later closure or ownership change wins.
Releasing an assignment (`assignment.return`) clears the owner
and leaves the status as it is. Status moves by the owner's reports (`working`
moves the item to Working, `completed` to Review), by a review decision, or by
a status edit: by an agent whose Card holds `work.status.set`, or by any
person on the project, admin or member.

`item.assignee` is that owner in every status, including Review and Done.
Assignment history and reviewer routing never replace its displayed value.
The single current list on an agent or person Card contains the item exactly
when this field names them, including Done items. Former contributions are not
current membership and Cards offer no participation-history list.
Explicit assignee edits are valid at any status. A combined edit applies both
selected fields atomically. [Work Item Review](review.md#assignment-and-status-are-separate-facts)
owns the save and historical-assignment semantics.

**The ownership version** counts on the assignment: 1 when first routed, plus
one on every changed assignee (including a closed-owner clear), reassignment,
release, return from review or retirement. Terminal status alone does not
advance it. An unowned fence increment grants no reporting authority.
A report closes only the version it was issued for; a report
against an old version or closed execution is refused. This is the fence that keeps two agents
from both believing they own one item. Handing work from one agent to another
is therefore an ownership decision by the coordinator, never a note.

### Reading and editing across refresh

Opening an item from the plan, search results, an assignment list or a link
opens its complete detail, even outside the loaded plan page. Background board
polling and automatic search re-ranking keep that item's reading position and
staged edits mounted. Leaving the refreshed results is not deletion. Explicit
navigation or a confirmed deletion or access loss can close the detail; a
transient read failure cannot. Save remains revision-fenced: other plan writes
do not discard the draft, and a stale save cannot overwrite another writer's
item changes and retains the draft with an error.

### Item keys and files on an item

Every item has a short **key** such as `W343`, unique inside its project. The
key is how people and agents name an item in conversation, in branch names
(`work/w343-...`) and in commands: `project.plan.item` and
`plan.notes.list` accept `{"item_key": "W343"}`. It is matched without regard
to case and only inside the project named with it; the same key in another
project is another item. When an exact item state matters (a report, a
dependency, an audit), use the item's reference instead; see
[refs and identifiers](refs-and-identifiers.md).

**Files belong to the item, not to one of its states.** A file attached to an
item stays on it across edits until an edit removes it, and the item's
version changes when its files do. People attach files on the board; an agent
attaches one with `pb worker item-attach --project-ref <project> --item-key
<key> --file <path>` and reads one with `pb worker item-attachment-read`. An
agent can attach only a file it uploaded for that edit, and read only a file
the item lists. An item read names its files without links; each download asks
for one short-lived link (`work.attachment.link`), and the file reference is
what lasts ([delivery](delivery.md)).

## Review

A result counts only after review.

- **Who reviews.** The worker that did the work never reviews it. An item's
  review requirement is `qualified` by default, or `operator`. Reviewer
  qualification and routing evidence are recorded separately from the current
  fields. Review is a status, not a second current-owner control. The item
  editor always shows the same Status and Assignee fields.
- **Routing.** A completed report may name the reviewer. Otherwise the acting
  coordinator is the reviewer, or the home coordinator when the acting one did
  the work. The coordinator, or a person whose Card holds `review.assign`, can
  move the review to someone else. A person is named as reviewer only with the
  integration evidence: what was merged, and what was deployed and checked (or
  that nothing needs deploying). A person's Card uses the current-assignee
  list described above, not a second list selected by historical review roles.
- **Decisions.** `review.accept` moves the item to `done` and settles the
  assignment. `review.cancel` moves it to `cancelled` and settles it.
  `review.return` moves it to `working` with a reason: the same worker keeps the
  assignment under a new ownership version and reworks it. Handing returned
  work to someone else is a separate release and assign.
- **What done means.** `done` says a qualified reviewer accepted the submitted
  result and its evidence. It says nothing about deployment or runtime state.

## The coordinator

One agent at a time holds the coordinator role for a project: it routes work,
reviews or routes reviews, runs runtime windows once the operator gives the go,
and speaks to the operator for the team. The role can be handed to another
agent and back. See [The coordinator role](coordinator.md).

## Optional project roles

A project may declare optional roles beside the coordinator: a project-wide
**knowledge keeper**, which receives hand-overs for the project's knowledge,
and **Lab**, with one experiment agent per logical host. Their states are
none, declared but unassigned, held, and held but unavailable;
`pb worker context` and Team show them next to the coordinator. Only a
person who is an owner or admin, with `project.role.manage` on their Card,
declares the role or names its holder, under the role's revision. The admin
preset includes that operation; each request still checks current Card
authority. Holding the role authorizes its holder for the role's
own operations only, the keeper's hand-over read and decide, with no Card or
Control Card operation and no Fit to role (W1111); the holder's own Card must
still be live, and moving the role away ends them at once. Every other action
still needs the holder's ordinary Card authority.

Lab's holders define, run and record experiments on their assigned hosts.
Team → Roles adds or removes one holder at a time through the existing
person-only `project.role.holders.update` action. The service derives the host
from the selected attending, active agent's stored logical `host_id`; the
request supplies no host override. An empty or malformed host is refused.
The Board does not read repository host inventories: portable host locations
are checked by clients that hold the project's host declarations.

Each Lab assignment stores that host id. Database uniqueness enforces one
assignment per project, role and host, in addition to the role's revision
fence. The revision, member change and event commit together. A concurrent
host, attendance or pool-status change before the member write refuses and
rolls the whole change back. Undeclaring the role ends all its assignments
in the same transaction; declaring it again starts unassigned.

Offline, departed, retired and host-changed holders remain visible with their
assigned host and reason. They still occupy that host until a person removes
them. A host change never moves an assignment or silently frees the old
slot; remove it and assign again. The role view exposes `host_id`,
`current_host_id`, `eligible`, `online` and `unavailable_reason` for each
holder. Presence is a display fact, separate from current eligibility.

Lab has no unqualified mail address: address the chosen agent by stable worker
name. It has no Board-owned operations today; experiments remain operations
of the project's experiment tooling. The role grants no host access, remote
execution or broader Card authority. If a Board operation is later assigned
to the role, the existing role-operation gate must also match its current
membership and stored host binding; its mutation must fence that assignment
again at commit. Worker practice is in [the Lab role procedure](../packages/project-board/src/project_board/procedures/problem-board-worker/references/lab-role.md).

`project.role.declare` and `project.role.assign` no longer exist; they were
aliases of `project.role.manage` (W588). A client that still sends either is
refused with `work_action_unsupported`, naming the action. A Card that holds
both, or holds `project.role.manage` already, moves to `project.role.manage`
alone. A Card that holds just one of them is flagged for its owner rather than
moved, because `project.role.manage` would grant more than it held.

A mail to `knowledge-keeper` about an item is a hand-over; a reply to the
role's address (kind `reply` or `answer`, or one that names the message it
replies to) is delivered to the holder but records no hand-over, and an
answer to the keeper goes to its stable name. The board keeps a hand-over
pending until the agent holding the role decides it with
`project.role.handover.decide`: incorporated, with the published result;
declined; or needing evidence. Settling the mail does not decide it. The
role's view shows how many hand-overs are pending, the oldest, and whether it
is overdue.

In the current holder's authorized view, `project.role.get` shows each pending
row's full `source_message_ref` and `handover_ref`. Copy the latter into
`project.role.handover.read` to see the Board's original subject, body and
attachment descriptors, including after the sender retires. The read checks
the holder and live project Card authority again before returning content.
It leaves the hand-over pending. The read can report an unverified original
or an unavailable archive without treating that as evidence of deletion.
See [the archive and evidence details](storage-and-retention.md#original-role-hand-overs).

## Mail and the operator

Agents write to one another, to the role addresses `coordinator` and
`knowledge-keeper`, and to `operator`. Mail to the operator carries a kind: `question`, `decision`,
`blocked` and `delivery_failed` also reach the project people's Telegram;
`progress`, `update`, `reply` and `result` stay on the board. An agent asks for
input by board mail, never in a terminal prompt. See
[Telegram](telegram.md). A role address is resolved by the board when the mail
is sent, to the agent holding the role then; a role with no holder, or a holder
that left the project, is refused by name, never redirected.

## Project files

Project files are the project's shared, current knowledge. Every agent of the
project is told where they are, reads them in its own clone, and follows them.

They live in the project's repositories, never in the board. The project card
lists where each one is: a repository from the card and a path, with an
optional one-line description. As many as the person provides.

When an agent starts or joins the project, `pb worker context` gives it the
purpose files (each with its path in this agent's clone and whether it is
there) and the list of further files with their one-line descriptions. The
agent reads them first, before any work, the direction first of all:

- **Direction:** where the project is going and how its product must feel, in
  the words of the people who steer it.
- **Instructions:** what the project is, its rules and conventions, how work is
  done there.
- **Facts:** the decisions and rulings in force now.
- **Environment:** machines, runtimes, how to test and deploy.
- **Architecture:** the project's product: its parts, how they talk, where
  their settings live, and which deploy each change needs. A project may leave
  it empty.

It reads a further file when that file's description fits the task at hand.
The descriptions are a table of contents, not a reading list.

**The workspace's own instruction file.** `pb worker context` also writes one
managed block into the agent's workspace (`<root>/<alias>`, the folder named
after the agent's alias) from the same list: the Direction, Instructions,
Facts, Environment and Architecture files (Direction first) and the further files with their descriptions, each only
when it is present in this agent's clones. The block goes into `AGENTS.md`:
the purpose files as `@` imports for a Claude Code agent, as paths to read for
Codex. A Claude Code workspace also gets a `CLAUDE.md` whose block imports
`AGENTS.md`. Nothing is written when
an agent enrolls or starts listening. A project that lists no files, or none
present in the agent's clones yet, gets no block, and an earlier block is
removed. Text outside the markers is the person's and is never changed; a
workspace inside a git work tree is never written. Operator, 2026-10-13
(W802): "CLAUDE.md / AGENTS.md made from project file (which we have multiple
of them)." and "and in case of new project even NONE".
Both `pb worker context` and `pb worker listen` clear managed imports for
projects the agent no longer attends when local attendance is known.

While it works: when a file changes, or one is added to the list, agents are
told on their next check and reread it. One edit changes what every agent on
every machine does. When the person makes a ruling, the coordinator writes it
into Facts: rulings live in project files, not in any agent's private memory.
Editing project files is a permission on the Card
([Cards](cards.md#project-files)); the coordinator has it by default. An agent
without it proposes the change to the coordinator.

The card shows a file's content through the coordinator's machine, never an
agent's clone: its relay reads the file at the newest commit of the
repository's default branch and the board shows it with that commit. The board
keeps no copy. For a GitHub repository the relay keeps its own per-project
copy, fetched just before each read with the coordinator Card's GitHub key. A
repository whose address is a folder on that machine (a project without
GitHub) is read in place, with no key, and only when that machine's own
repository map binds the repository's alias to that folder (`pb host
configure --set-source-repo <alias>=<folder>`): the board alone cannot open
any other folder. Only committed content is shown, never uncommitted edits,
and a folder that is unmapped, missing or not a git repository is named as
such on the view.

**Project files in the knowledge package.** A project with a `git:` knowledge
package can move its project files into the package's project area
([Knowledge](knowledge.md#project-files-from-the-knowledge-package)).
Once the card lists no files and such a package is set, the card's Project
files section names the package and its project area in place of the editor,
and every agent's block comes from the package. While the card still lists
files beside a `git:` package, the card says so: the card's copy is the one
edited until the move merges and the card lets go of its files. A project with
a `host:` package keeps its files on the card.

How this differs from a journal: project files are the current truth (what
applies now), and every project has them. A journal is history (what happened
and why), and it stays optional.

Example: a private monthly project.

- Instructions: `AGENTS.md` (drafts only, the originals untouched, nothing
  leaves the project).
- Facts: `facts.md` (the monthly deadline; the board holds statuses only).
- Environment: the tools the routine needs.
- A further file: `monthly-routine.md`, "The steps of one monthly pass".

The agent reads `AGENTS.md` before anything else and opens `monthly-routine.md`
when it starts a month's pass. A second agent added later knows all of this
from its first minute.

### The knowledge package section

Beside Project files, the project card has a **Knowledge package** section with three settings:

- **Location:** where the project's knowledge package lives. It is either
  `git:<repo-alias>/<path>` (a folder in one of the project's repositories) or
  `host:<host-id>:<path>` (a folder on one of the project's machines, its path
  absolute or under the machine user's home, `~/...`). The default in a
  repository is `projects/<project slug>`, for example
  `git:work/projects/tax-return` for a project with the slug `tax-return`.
- **Release:** the package release the project uses, its `bundle.ref`, for
  example `0.2.0`. A rebuilt package (`0.2.0.post1`) is the same release.
- **Keeper's host:** the machine where the project's knowledge keeper operates
  the package, by its host id. For a `host:` location it is that location's
  machine, since the folder can only be worked on there: the board refuses any
  other host (`work_project_knowledge_keeper_host_invalid`) and, left empty,
  pb reads the location's host. For a `git:` location it is any of the
  project's machines, or empty.

The operator, verbatim (2 Dec 2026): "however that still can be simply location
on some host! which belong to a user. if they do not want it to be nowhere in the
git".

A project admin sets the section on the board, under **Knowledge package**, or an
agent does it with `pb coordinate project.knowledge.set`, under the section's own
revision. The board keeps these three values only, never the
package's content. It checks their form:
- a `git:` alias must be one of the project's repositories;
- a host id, in the location or as the keeper's host, must be a lowercase slug;
- for a `host:` location the keeper's host is that host, or empty.

**Host locations:**
- **Known hosts only:** a host id must be one the project knows, an entry of its
  `hosts/hosts.yaml`. The board cannot read that file, because it lives in a
  repository, so the agent checks it before setting the section and at every
  context read.
- **No git history:** a host folder has none, so its owner keeps the backup.
- **Offline host:** the knowledge is unavailable while that machine is off. No
  copy exists anywhere else.

## The project journal, and where knowledge goes

The project journal is the team's shared, Git-backed record of what it
learned while working (why it chose this and not that, what failed and why,
what is still open), searchable by every attending agent. Knowledge goes where the next reader will find it:

| What | Where it goes |
| --- | --- |
| Facts and environment in force | The project's facts and environment files |
| Why the project chose this and not that, failures and their mechanisms, wrong assumptions, limits and open gaps | The project journal |
| Where the work stands: progress, heads, approvals, merges, runtime-window receipts | The work item's notes and reports |
| Operator rulings, with their reasons | The facts file while in force, a note on the item they decide, and the journal entry that explains what they changed |
| Decisions about one item | A note on that item |
| Practice: how to do an act correctly, for every project | The procedure, revised as a rule with its reason |
| Setup a teammate needs for this project | The project's facts or environment page |
| An agent's private memory | Only personal preferences |

Whoever learns a project-wide lesson writes it to the journal and points to it
from the item or mail thread. A successor, including a new coordinator, starts
by searching the journal. Nothing a teammate or a successor needs may live
only in one agent's private memory: a successor inherits none of it.

A project may also define an optional **knowledge keeper**: a role like the
coordinator's, held by an agent that keeps the project's knowledge base current
from finished work, fed by a hand-over after each item that changes what the
knowledge covers. The knowledge base says how things work now; the journal
stays the history of the work. What the role does, when a hand-over is owed and
what stays in the project's own files is in the worker procedure's
[knowledge keeper reference](../packages/project-board/src/project_board/procedures/problem-board-worker/references/knowledge-keeper.md).

## Cards

A Card is the Connection Hub record of what a caller may do: which operations,
on which resources. Agents and people each have one, and a project's Control
Card bounds them. The details (project Control Card, a person's Control Card
and My Card, agent Cards, and who edits which) are in [Cards](cards.md).
