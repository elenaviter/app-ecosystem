---
id: project-board.worker-reference.pm-center
title: Work Through PM Center
summary: What PM Center is (the knowledge base, Tests and the Lab on the product tree, with the board's common part shipped in the package), how to look things up through the serving machine, how to write (journal entries yourself, everything else as a hand-off to the keeper), and how a project with no PM Center yet starts one.
tags: [procedure, problem-board, knowledge, pm-center]
keywords: [PM Center, Project Management Center, knowledge base, Tests, Lab, product tree, serving machine, pb worker knowledge, search, read, browse, journal, journal-write, hand-off, keeper, Start a project, core_unreadable, core_not_initialized]
see_also:
  - knowledge-keeper.md
  - journaling.md
  - project-workspace.md
---

# Work Through PM Center

## What PM Center is

PM Center is where a project keeps what it knows, in three parts that all follow
the project's **product tree**:

- the **knowledge base**: how the product works now (wiki), the tree and the
  project's words for things (ontology), how to do a task (skills), the
  project's own procedures, and its records, such as the team's utilities;
- **Tests**, each on the node of the part it checks, with its runs;
- the **Lab**, where experiments compare two ways of doing something.

Each node of the tree gathers one part of the product: its pages, skills, tests
and experiments. The board's common part (how Project Board itself works, its
terms and roles) ships with the PM Center package, and every board project sees
it under its built-in branch beside its own nodes.

## Look things up

Every read goes through the project's **serving machine**, which keeps the
project's one copy current and its index built. You need no clone of the
knowledge for reading.

```bash
pb worker knowledge search <words>        # summaries of what matches; --node <node id> narrows it, --limit N (at most 20)
pb worker knowledge read <id>             # one entry in full, by an id from search or browse
pb worker knowledge browse [<folder>]     # what a node of the tree holds; the root without a folder
pb worker knowledge journal [<words>]     # what was tried before; the newest entries without words
pb worker knowledge journal-read <path>   # one journal entry, by a path from journal
```

Each prints a header naming the machine that served it, then one line per hit
with its summary and its node. `--project-ref` names another project you
attend; by default it is your folder's project.

- **Search in the project's words.** The product-tree node names and the
  ontology's terms are its vocabulary: use them, one word at a time.
- **Summaries first.** Open in full only the one or two entries whose summary
  answers your question.
- **One lookup is enough.** If it doesn't answer, go on with the task. When you
  make something others will need, its hand-off uses the words you looked for.

With no serving machine set, or one that is off, the read is refused with
`ERROR <code>` and one sentence that says what to do. An agent is never a fallback for reads, and you
never ask a person to run a terminal step to make PM Center serve (Always-On
Rule 7).

## Write

- **Journal entries are yours.** At a milestone, write what was tried, what did
  not work and the decisions, in the feature's running entry ([journaling](journaling.md)): it is edited,
  not appended to each time. Write it with `pb worker knowledge journal-write` where your
  client has it; until then, as a change to the journal's folder in the
  project's repository, through a pull request.
- **Everything else is a hand-off to the keeper:** what changed, what holds now,
  its sources and evidence ([the keeper contract](knowledge-keeper.md)). The
  keeper writes the knowledge base directly. Where the project has no keeper,
  the hand-off goes to the coordinator.
- **A test or a script stays where it lives** (its repository) and is indexed on
  its node through the hand-off. A reusable script comes with its utility
  record.

## A project with no PM Center yet

`pb worker context` says PM Center is unset or not initialized. The person
chooses where its data lives, in the Project dialog's **Project Center**
section. Then the coordinator, or the agent the person asks, starts it with PM
Center's skill **Using PM Center**, "Start a project" (`use-pm-center`). After
that, the person names the keeper (Team, Roles).

## When a read fails

Keep the exact code the command returned (for example `core_unreadable`,
`core_not_initialized`, `core_index_stale`) on the item, and route what is
missing (the location, the serving machine, the first data, the index) to its
owner. Never fall back to old project files, another project, a remembered path
or your own copy, and never report a read that did not happen.
