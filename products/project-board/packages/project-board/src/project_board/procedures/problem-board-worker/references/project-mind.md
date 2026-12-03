---
id: project-board.worker-reference.project-mind
title: Work Through The Project Mind
summary: Enter the project's maintained index, find resources on its product tree, and hand changes back to their one owning home.
tags: [procedure, problem-board, knowledge, project-mind]
keywords: [Project Mind, read-first, context view, skills, product tree, mind map, resource filters, keeper, one home, journal binding, core_unreadable, core_instructions_missing]
see_also:
  - knowledge-keeper.md
  - journaling.md
  - project-workspace.md
---

# Work Through The Project Mind

Read this when starting project work, finding a resource, integrating a handover,
or setting up a project's knowledge. **The project's Mind is the index of where
its resources are.** Its product tree locates knowledge, concepts, skills,
procedures, tests, documentation, operations, project data and the journal route.
Keep one editable home for each thing. The Mind package ships as `pb-mind` and imports as `pb_mind`. The canonical
viewer command is `project-mind`; its `project-viewer` compatibility command
uses the same payload. Preserve client fields, native program/package
identifiers and saved locations under their coordinated compatibility contract;
do not rename them as a documentation shortcut.

## Enter the actual project source

Use `pb worker context --project-ref <project-ref>` and decide which source is
active before choosing a file. While the Card still lists project files, follow
those declared read-first files. A separate Mind entry point does not replace
that source before the reviewed transition.

For a migrated `git:` project whose old list is empty, follow the generated
**Read first** block and the applicable linked project skills from its successful
immutable context view. The current implemented read-first set starts at
`data/wiki/project/instructions.md` and the eligible relative Markdown pages
linked from its first section. The block names the actual source/default-branch
commit. It is not a mutable checkout and does not declare a new `project.yaml`
read-first field.

That startup view contains `data/project.yaml`, `data/wiki/project` and
`data/skills`; it does **not** contain the root `data/wiki/start.md`. Where the
project exposes Start here through its separate Mind reader/console, use it as
an optional navigation entry to the full product tree and resources. Do not
instruct an arriving worker to open an absent startup-snapshot path.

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
package skills remain findable through the Mind's package scope; do not assume
every indexed skill is automatically linked into the runtime. Never overwrite
another skill with a colliding name or edit a generated managed block yourself.

## Find only what the task needs

Choose the owning product node in the mind map, then use the native reader or
console filters: `product_tree`, `components`, `kinds`, `statuses`, `audiences`
and `scopes` (`project` or `package`). For example, narrow to the actual console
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
keeper is held, the current coordinator owns the Mind maintenance duty and
arranges an author plus an independent reader. A skill-owner folder is not a
role appointment, and an unavailable keeper is routed under the normal owner
availability rule.

Project-management procedures, skills, knowledge, docs, concepts/ontology and
benchmark definitions live directly in the project's Mind. Things that
reasonably belong elsewhere, such as a repository's native suite, keep their
own source and get an indexed reference on their product node. Record exact
repository/path/commit or immutable evidence refs and actual run/use limits.
Keep code and receipt bodies at those owning homes. Native Mind articles are
already indexed; do not add a competing catalogue or a file's own future hash.
Update related concepts, skills and tests with the owning page.

For an insight, follow the project's journal binding and feature/month route
from the Mind, using the [journal protocol](journaling.md) when the project
has that role. Preserve the running entry's stable identity. Put current work
status on its Board item. Do not create a second journal copy or move its binding
as part of ordinary curation. Package-layer built-ins belong to their installed
package; change their source through its review/release route, never the copy.

## When the source is not ready

An unset Mind is **unset**, not an empty successfully initialized project. A
configured but unreadable source reports its actual state/code and clearing
actor; examples in the current client include `core_unreadable`,
`core_not_initialized`, `core_instructions_missing`, `core_view_context_unresolved`
and specific snapshot/write failures. A failed skill link is reported separately.
Keep the exact returned code, source/configuration version and relevant evidence
on the item; route the missing location, clone, reader, initialization or host
input to its current owner. Do not invent an installation or successful read.

After migration, never silently fall back to old mutable project files, another
project, a remembered path or an older successful reader. A still-declared Card
source before migration is an explicit transition state, not such a fallback.
Use the supported recovery named by the failure. A source change that retires
old paths needs the reviewed cutover and context refresh, not an ad hoc copy.
