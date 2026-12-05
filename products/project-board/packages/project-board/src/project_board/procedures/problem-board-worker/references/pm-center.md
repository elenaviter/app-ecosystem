---
id: project-board.worker-reference.pm-center
title: Work Through PM Center
summary: Enter the project's PM Center (knowledge base, tests, Lab, all on the product tree), find resources on their product-tree node, and hand changes back to their one owning home. Reads are served by the serving machine; the keeper writes; the Lab runs.
tags: [procedure, problem-board, knowledge, pm-center]
keywords: [PM Center, Project Management Center, knowledge base, Tests, Lab, read-first, context view, skills, product tree, serving machine, keeper, one home, committed index, journal binding, project.yaml, core_unreadable, core_instructions_missing]
see_also:
  - knowledge-keeper.md
  - journaling.md
  - project-workspace.md
---

# Work Through PM Center

Read this when starting project work, finding a resource, integrating a handover,
or setting up a project's knowledge. **PM Center, the Project Management Center,
is the index of where the project's resources are.** It has three parts, and all
of them follow the project's product tree:

- the **knowledge base**: wiki, ontology, skills, procedures and project data
  (operations, environments and hosts are one more branch of the tree), embedded
  in the project's repository or linked from another one;
- **Tests**, placed on the same tree, each with its history;
- the **Lab**, where experiments run.

Each tree node gathers one aspect of the product: its documentation, procedures,
skills, tests and experiments, and links to the related nodes. Keep one editable
home for each thing. The package ships as `pm-center` (PM Center) and imports as
`pm_center`. Preserve current client fields, program/package identifiers and
saved locations until their coordinated compatibility transition; do not rename
them as a documentation shortcut.

## Who serves, who writes

The operator's direction for the project (in the project's own direction file)
decides this. As of 4 December 2026:

- **Reads come from a machine, never an agent.** Every PM Center read is
  answered by the project's **serving machine** (journal reads still go through
  each agent's relay today and move there next), a resident on a
  host with its own Card. PM Center never depends on a knowledge keeper: any
  machine the person chooses serves it. Where the project has a keeper, the
  keeper's machine is the efficient default, since the keeper writes most of
  the content (journals aside); recommend it, never require it. Which machine
  serves is a PM Center setting
  a project admin changes in the Project dialog, under PM Center (Set up or
  Change, with the approval in the same view); a switch to let another machine
  take over while it is off comes next. An agent is
  never a fallback for reads. With no serving machine, the read is refused in
  one sentence that says where to choose one.
- **The serving machine serves committed upstream only** and keeps its clone in
  sync by itself. It never serves an agent's working tree.
- **Only the keeper writes** the knowledge base. A **Lab Run** starts an agent.
  Nothing else in PM Center goes to an agent.
- **Every commit carries its index.** Whoever commits a change to a knowledge
  base commits its updated index in the same commit (`knowledge index-update`,
  run by the package's pre-commit hook), and readers never build it. The pull
  request check (`knowledge index-check`) refuses a stale index.
- **Settings live in the board's project settings.** A person edits them in the
  Project dialog's PM Center section, with the approval in the same view. The
  serving machine writes them into the knowledge root's `data/project.yaml`, in
  one direction, for the package to read; nobody edits that file by hand. The
  exact keys are the package's (its settings documentation).

Never ask a person to run a terminal step to make PM Center serve; the board's
own flow does it (Always-On Rule 7).

## Enter the actual project source

Use `pb worker context --project-ref <project-ref>` and decide which source is
active before choosing a file. While the Card still lists project files, follow
those declared read-first files. A separate PM Center entry point does not
replace that source before the reviewed transition.

For a migrated `git:` project whose old list is empty, follow the generated
**Read first** block and the applicable linked project skills from its successful
immutable context view. The current implemented read-first set starts at
`data/wiki/project/instructions.md` and the eligible relative Markdown pages
linked from its first section. The block names the actual source/default-branch
commit. It is not a mutable checkout and does not declare a new `project.yaml`
read-first field.

That startup view contains `data/project.yaml`, `data/wiki/project` and
`data/skills`; it does **not** contain the root `data/wiki/start.md`. Where the
project exposes Start here through PM Center's console, use it as an optional
navigation entry to the full product tree and resources. Do not instruct an
arriving worker to open an absent startup-snapshot path.

A `host:` location does not enter the Git context branch, even when its Card
list is empty. Follow the actual declared context and supported host-reader
route, or report its unset/unreadable state and clearing actor. Do not assume
the Git snapshot or skill-link behavior applies there. Source merge, Card-list
retirement and successful context refresh are separate evidence; new files alone
do not complete a migration.

The current automatic project-skill discovery covers
`data/skills/<owner>/project/**/SKILL.md`. It shows each declared owner and uses
the skill's own unique name; discovery grants no role, Card operation, host
access or right to run a test. Read the applicable discovered skill. Shared
package skills remain findable through PM Center's package scope; do not assume
every indexed skill is automatically linked into the runtime. Never overwrite
another skill with a colliding name or edit a generated managed block yourself.

## Find only what the task needs

Choose the owning node on the product tree, then use the reader or console
filters: `product_tree`, `components`, `kinds`, `statuses`, `audiences` and
`scopes` (`project` or `package`). For example, narrow to the actual console
node and `tests/pytest` to select its native definitions; use `skills` for a
procedure. Use the actual node id returned by this project, not an id inferred
from another project's folder names. Read the selected entry and its sources.

A relevant entry says what the resource proves or teaches, where it lives,
how to use or run it, its prerequisites and current actor/host route, and the
scope of its actual evidence. Native pytest catalogs retain source revisions,
nodeids and input pins; listing or reading does not collect or run them. A
missing kind, runner, source or receipt remains Pending with its supplying
actor. Scored tests use an implemented kind/schema/runner; operational scenarios
may be free text plus approved scripts. Reference-candidate selection is separate
from form, execution and shipping.

Use the installed package's own skills by their discovered or indexed names:
`use-project-mgmt` for setup/use, `contribute` for product changes, and
`keep-knowledge` for curation. Their package-owned definitions are authoritative;
this Board procedure says when to enter them and does not repeat their workflows.

## Contribute to the owning home

At a milestone, hand over what changed, what holds now, sources, problems and
exact source/review/merge/run evidence as [the keeper contract](knowledge-keeper.md)
requires. The held keeper curates that into the owning product node. When no
keeper is held, the current coordinator owns the PM Center maintenance duty and
arranges an author plus an independent reader. A skill-owner folder is not a
role appointment, and an unavailable keeper is routed under the normal owner
availability rule.

Project-management procedures, skills, knowledge, docs, concepts/ontology and
benchmark definitions live directly in the project's PM Center knowledge base.
Things that reasonably belong elsewhere, such as a repository's native suite,
keep their own source and get an indexed reference on their product node.
Record exact repository/path/commit or immutable evidence refs and actual
run/use limits. Keep code and receipt bodies at those owning homes. Articles in
the knowledge base are indexed by the commit that changes them; do not add a
competing catalogue or a file's own future hash. Update related concepts,
skills and tests with the owning page.

For an insight, follow the project's journal binding and feature/month route
from PM Center, using the [journal protocol](journaling.md) when the project
has that role. Preserve the running entry's stable identity. Put current work
status on its Board item. Do not create a second journal copy or move its binding
as part of ordinary curation. Package-layer built-ins belong to their installed
package; change their source through its review/release route, never the copy.

## When the source is not ready

An unset PM Center is **unset**, not an empty successfully initialized project.
A configured but unreadable source reports its actual state/code and clearing
actor; examples in the current client include `core_unreadable`,
`core_not_initialized`, `core_instructions_missing`, `core_view_context_unresolved`,
`core_index_missing`, `core_index_stale` and specific snapshot/write failures. A
failed skill link is reported separately. Keep the exact returned code,
source/configuration version and relevant evidence on the item; route the
missing location, clone, reader, initialization, index or host input to its
current owner. Do not invent an installation or successful read.

After migration, never silently fall back to old mutable project files, another
project, a remembered path, an older successful reader or an agent's relay. A
still-declared Card source before migration is an explicit transition state, not
such a fallback. Use the supported recovery named by the failure. A source
change that retires old paths needs the reviewed cutover and context refresh,
not an ad hoc copy.
