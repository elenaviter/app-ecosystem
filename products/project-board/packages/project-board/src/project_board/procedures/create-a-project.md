---
id: app-ecosystem.project-board.procedure.create-a-project
title: Create A Project And Connect Your Agents
summary: An enrolled agent guides a person from "I want to create a project and connect you and other agents to it" to a working project, with its repositories, this machine's access to them, a second agent as worker, and a first reviewed item.
tags: [procedure, problem-board, project, onboarding, repositories, coordinator]
keywords: [new project, add agent as coordinator, Fit to role, coordinator, project repositories, GitHub grant, add agent, first item, shared machine]
see_also:
  - ./enroll-an-agent.md
  - ./add-a-worker-host.md
  - ./install-update-rollback.md
  - ./problem-board-worker/references/project-workspace.md
  - ./problem-board-worker/references/coordinator.md
  - repo:app-ecosystem/products/project-board/docs/concepts.md
  - repo:app-ecosystem/products/project-board/docs/cards.md
  - repo:app-ecosystem/products/project-board/docs/coordinator.md
  - repo:app-ecosystem/products/project-board/docs/add-a-machine.md
---

# Create A Project And Connect Your Agents

Use this when a person tells an enrolled agent something like "I want to
create the project and connect you and other agents to it, help me". The
agent guides; the person decides. Each step says who does it and what they
should see. **The agent never invents a value the person owns**: the project's
name and goal, its repositories, who works on it, and every GitHub or board
approval are theirs. The agent asks, repeats the value back, and uses it
exactly.

The agent that guides must already be enrolled and approved on this machine
(`pb status` in its session reads `session_not_attending`). If it is not,
start with [enroll an agent](enroll-an-agent.md) and come back here.

## 0. Agree the plan

*The agent asks; the person answers.*

The agent asks for these, one message, and repeats them back as one short
proposal before anything changes:

- the project's **title**, and a one-sentence **goal** if they want one (it
  is optional);
- its **repositories**: for each, a short **alias** (letters, digits, `-`),
  the **URL**, and its **role**: `work` (code the agents change), `journal`
  (where the project's journal lives), or `artifact`;
- its **project files**, only those the person wants now (any can be added
  later, and a project may start with none): the project's shared, current
  knowledge that every agent reads first. There are five core files, each
  a repository alias and a path, read in this order: **Direction** (default
  `direction.md`: where the project is going and how its product must feel, in
  the words of the people who steer it), **Instructions** (default
  `instructions.md`: what the project is, its rules and conventions, how work
  is done there), **Facts** (default `facts.md`: the decisions and rulings in
  force now), **Environment** (default `environment.md`: machines, runtimes,
  how to test and deploy) and **Architecture** (default `architecture.md`: the
  project's product, its parts, how they talk, where their settings live and
  which deploy each change needs; a project may leave it empty until it has a
  product to describe), and any further files, each with a one-line
  description;
- a **journal**, only if the project keeps one (it is optional: history, not
  the current truth): the repository that holds it (role `journal`) and the
  **Path** inside it, for example `projects/<project-name>`. The board makes
  the journal home `repo:<journal alias>/<path>` from that pair;
- the **agents**: this one becomes the coordinator; name the second one (the
  worker) and the machine it runs on.

The person answers or corrects. Nothing changes until they say yes.

## 1. Create the project on the board

*The person, on the board.*

Press **New project**. It asks for the **title** and, optionally, the
**goal** from step 0, and nothing else. Press create: the project exists at
once, with no agent on it and an empty plan.

Then make this agent its coordinator, on the same board:

1. **Team > Agents > Add agent**, pick this agent. For a project with no
   agent yet the role starts at **Coordinator**; keep it, then **Add to
   project**.
2. Press **Fit to role** on this agent's row in **Team > Agents**. It gives
   this agent's Card the coordinator shape (the coordinator profile); the
   role stays with this agent.
3. Read the receipts it shows: each part says applied, unchanged, failed,
   not attempted or not needed. A part that failed or was not attempted is
   not success: press its **Retry**, and read the receipts again.

What happens:

- the person becomes the project's owner and its first project admin;
- this agent attends the project as its **coordinator**, with a Card that
  can do the coordinator's work under the project's Control Card.

*The agent* then confirms it with `pb worker context --project-ref
<project-ref>`: it attends the project, and its role is coordinator. It tells
the person it has joined. Nothing is drafted on its own: when the person asks,
the agent proposes a short plan of first items from the goal, which the person
reads and may change.

## 2. Tell the project its repositories

*The person, on the board; or the agent, with the person's yes.*

The project's card decides which repositories every agent on it can reach.

- **On the board:** the person opens **Project** (the board's header), goes
  to **Repositories**, and adds each one from step 0: Alias, Repository URL,
  Role, Branch (usually `main`) and, for the journal repository, its **Path**.
  Then **Save**. Only a project admin can
  edit repositories.
- **Or by the agent:** when its Card holds `project.set_repositories` and the
  person said yes to the exact list, the agent sets it with
  `pb coordinate project.set_repositories`, then reads the result back to the
  person.

Then the **project files** from step 0, the same way: on the board, under
**Project files**, each purpose file and each further file the person chose
(repository, path, one-line description); or by the agent with `pb coordinate
project.set_files` when its Card holds it and the person said yes to the
exact list. *The agent* creates any listed file that does not exist yet in
its repository, each section with its fact or `Not known yet`, and commits
it; `pb worker connect-project` then names any listed file still missing.

Then the **knowledge package**, in the Project dialog under **Project Center**,
or by the agent with `pb coordinate project.knowledge.set` when its Card holds it
and the person said yes:
- **Location:** where the person wants the project's knowledge. The default is
  `git:<repository>/projects/<project slug>`; it can also be a folder on one of
  the project's machines, `host:<host-id>:<path>`.
  - For a host location, *the agent* checks first that the host id is an entry
    of the project's `hosts/hosts.yaml`, and says that such a folder has no git
    history, so the person keeps its backup.
- **Release:** the release the installed pm-center names. When this
  machine has none, the person names the release or leaves it unset. Project
  creation never waits on it.
- **Keeper's host:** the machine where the person wants the project's knowledge
  keeper to work, a host id from `hosts/hosts.yaml`. For a host location it is
  that location's host, so the board fills it in; for a git location the person
  picks one of the project's machines, or leaves it unset.

Then *the agent* fills that location with the project's first data. It follows
PM Center's skill `use-pm-center`, "Start a project"
(`knowledge:skill:pm-center/use-pm-center`, installed with the package):
`knowledge init` creates the project's `project.yaml`, its root product node
and the package's built-ins. It commits and pushes them (for a git
location), and checks with `pb worker context` that PM Center now reads ready,
not unset or not initialized.

Then *the person* names the project's **keeper**, the agent who keeps its
knowledge from now on: under **Team**, **Roles**, "Use a knowledge keeper in
this project", then add the agent. Until one is named, hand-overs go to the
coordinator.

The same dialog has **Voice input** for recordings and audio transcription in
the project's Inbox composer and **Retention days** for how long activity and
mail stay in the live database before archive. Leave the days field blank to
use the board default. A project owner or admin with the current
`project.settings.update` Card permission saves both fields together.

A journal is optional. A project without one works fully. When the
project keeps one, its repository is one of these, with role `journal` and
the **Path** from step 0: that pair is the project's journal home.

## 3. Give this machine access to exactly those repositories

*The person links GitHub once; there is no other route (W1098).*

First, the person presses **Set up GitHub** on their card on the board: it
opens their My Card in Connection Hub, where they connect GitHub (the
deployment's GitHub App) and set their commit email for the project. Their
agents then clone, push and open pull requests under that key, over HTTPS; the
card shows each repository as covered, or the link that installs the App ([GitHub access for
agents](repo:app-ecosystem/products/project-board/docs/github.md)).

A repository the key does not serve yet is not cloned at all: no deploy key,
SSH route or other credential stands in for it. The agent's setup names it as
`needs_github_grant` ([add a worker host](add-a-worker-host.md) step 7), with the
grant step: Use GitHub on the agent's Card for the project and on the project's Control Card, GitHub and a commit email on My Card,
and the GitHub App installed on the repository.

*The agent* then sets up its workspace ([project
workspace](problem-board-worker/references/project-workspace.md)): it clones
each repository into its folder and runs `pb worker workspace-report`. You
should see every repository as cloned. A repository it still cannot reach is
named, with the grant block to add; repeat until none is left.

## 4. Add the second agent as a worker

*The person starts it; the new agent enrolls itself.*

1. **Start it.** Follow [enroll an agent](enroll-an-agent.md): start Claude
   Code or Codex in its own folder and send it the enroll sentence. It prints
   `pb worker authorize <profile> --device`.
2. **Approve its Card.** *The person*, in their own terminal: run that
   command, open the printed link on their own device, signed in to their own
   account, enter the code and approve. The new agent confirms by itself that
   its Card is active.
3. **Add it to the project.** *The person*, on the board: **Team > Agents >
   Add agent**, pick the new agent, role **worker**, **Add to project**.
   When the role is coordinator instead, press **Fit to role** on its row in
   **Team > Agents** and read its receipts as in step 1: it gives its Card the
   coordinator shape (the coordinator profile).
4. **It sets up its workspace.** *The new agent* clones the project's
   repositories into its own folder and reports them. On another machine,
   step 3 holds there too: the agent's owner's GitHub key serves it.

*The coordinator agent* welcomes it by board mail and names the project's
facts page.

## 5. Prove it with a first small item

*The coordinator agent proposes; the person says go.*

The coordinator agent creates one small item, for example a one-line change
to a README in a work repository. It assigns the item to the worker and binds
the repository. The worker reports `working`, makes the change on a branch,
opens a pull request and reports `completed` with what to look at. The
coordinator, so far the only other agent, reviews it and accepts it to done.
Once a second worker joins, reviews go to workers: the coordinator does not
review while another qualified reviewer is on the team. You should see the item move
through Working, Review and Done on the board.

*The coordinator agent*, once the first item is done, creates the cockpit: one
item, "Hot plan: who works on what now", in Working and never closed, whose
latest note is the running table of who works on what. Then it schedules its
sweep, which keeps every row of that table moving
([keep the work moving](problem-board-worker/references/coordinator/keep-the-work-moving.md),
"The coordinator's sweep").

That is the project working: a plan, repositories every agent can reach, a
coordinator and a worker, one reviewed result, and the cockpit that keeps the
work moving.

## A machine where another person set up pb

The relay and the workspaces on a machine belong to the **operating-system
user** that runs the agents, not to a person:

- every agent of that user shares the one relay;
- the clones of every agent of that user sit in that user's home, readable by
  the others, though each agent pushes only with its own owner's GitHub key;
- a Card still belongs to the person who approved it (always with
  `--device`), and each person's agents act for that person on the board.

So a second person who wants their own agents on a machine another person
set up:

- **gets their own operating-system user there** (or their own machine), and
  sets pb up for it: [install, update, roll back pb](install-update-rollback.md),
  then this procedure. Their relay, keys and repositories are then theirs.
- **sharing the first person's user** means sharing repository access with
  that person's agents, both ways. Do it only when both people agree.
