---
id: project-board.worker-reference.pm-center
title: Work Through PM Center
summary: What PM Center is (the knowledge base, Tests and the Lab on the product tree, with the board's common part shipped in the package), how to look things up like code in your own clone (the serving machine only for knowledge with no upstream), how to write (journal entries yourself, on a branch with a pull request where the journals are in git, everything else as a hand-off to the keeper), and how a project with no PM Center yet starts one.
tags: [procedure, problem-board, knowledge, pm-center]
keywords: [PM Center, Project Management Center, knowledge base, Tests, Lab, product tree, own clone, grep, catalog, builtins-index, serving machine, no upstream, pb worker knowledge, search, read, browse, journal, journal-write, hand-off, keeper, Start a project, core_unreadable, core_not_initialized]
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

Where the project's knowledge is in a git repository (most projects), your own
clone of it is your copy: pull it, then search its data folder like code with
your own tools (`grep`, file search, reading a file). Grep the index catalogs
first: `data/index/<tree path>/catalog-*.txt` (knowledge, journals, procedures,
tests; one line per entry, with its node), and for the board's common part the
built-ins' own `builtins-index` in the built-ins folder `pb worker context`
names (the board's copy on this machine; the installed package carries none).
Your data folder is the project's PM Center location in your clone, which
`pb worker context` also prints. Then open only the files that match. You also edit and write there, and send the change with git.
The index is committed with the data, so a pull brings it current; you never
rebuild it to read. The operator, 8 Dec 2026, to one copy per agent, its own
clone: "wyes. agents have one copy each". The console reads the serving
machine's clone.

```bash
grep -ri <word> <your data folder>/index --include='catalog-*.txt'               # what matches, one line per entry
grep -ri <word> <your data folder>/index --include='catalog-journals.txt'        # the journal only
```

Only where the knowledge lives on one machine with no upstream do you search,
read and write through the serving machine, with the commands below (the
operator, 8 Dec 2026). They are not the path for knowledge in git.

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

**The project's own commands** (W1250). A team adds a command by giving one of
its utility records a `command` block (a dotted name with the team's prefix,
one line, its inputs, who may run it, the contract `pb-extension/1`):

```bash
pb worker commands                                  # the project's commands, and any pb refused, with why
pb do <name> [--item <key>] [-- <its arguments>]    # runs it: the utility's pinned code, its approved secrets
```

`pb do` runs it through `pb worker run-utility`, so the same approval holds: a
project admin approves the code at its digest and the secret names it reads,
and a changed script waits again. The command gets `PB_PROJECT_REF`,
`PB_WORKER_NAME`, `PB_ITEM_KEY` (with `--item`) and `PB_OUTPUT_DIR`; a
`result.json` it leaves there is shown after its output, masked the same way.
With `--item`, one note on the item says it ran and how it ended.

- **Search in the project's words.** The product-tree node names and the
  ontology's terms are its vocabulary: use them, one word at a time.
- **Summaries first.** Open in full only the one or two entries whose summary
  answers your question.
- **One lookup is enough.** If it doesn't answer, go on with the task. When you
  make something others will need, its hand-off uses the words you looked for.
- **Ask instead of inventing.** When what's missing is something only the
  project's people know (a term, a rule, a boundary, which version is current,
  a decision), never fill it from a guess. Ask the keeper first. If the keeper
  doesn't know either, send the person one board `question` that names the
  product-tree node and what is missing there.

For knowledge with no upstream, with no serving machine set, or one that is off,
the read is refused with `ERROR <code>` and one sentence that says what to do. An agent is never a fallback for reads, and you
never ask a person to run a terminal step to make PM Center serve (Always-On
Rule 7).

## Write

- **Journal entries are yours.** At a milestone, write what was tried, what did
  not work and the decisions, in the feature's running entry ([journaling](journaling.md)): it is edited,
  not appended to each time. Where the journals are in git, write it with git like code in your own clone: pull,
  edit it at its node on a branch, commit it with the index, push the branch and open a pull request with only
  those files ([journaling](journaling.md), "Write and index an entry"). Only the knowledge keeper writes knowledge
  content (wiki, skills, ontology, changelog) straight to the default branch, where the project's rule allows it.
  Only where the project's knowledge lives on one machine with no upstream, write it through the serving machine:

  ```bash
  pb worker knowledge journal-write --node <node id> --feature <short slug> --title <title> --file <text.md>   # starts this month's entry
  pb worker knowledge journal-write --path <path> --version <version> --edits <edits.json>                    # adds to it
  ```

  The second takes the path and version `journal-read` printed and a JSON list of
  `{old, new}` pairs, applied all or none. The serving machine commits the entry with
  the project's index and tells the keeper. A refusal names its code and what to do
  (for example `journal_write_entry_exists` when this month's entry is already there:
  add to it instead). Answered `work_worker_operation_not_granted`, your Card
  predates the knowledge operations: ask the coordinator for Fit to role on your
  row (Team, Agents).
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

Then the coordinator asks the project's people, in one board `question`, for
what they already have (notes, documents, diagrams, repositories) and routes
each piece to the keeper. The keeper places it on the product tree as it is and
asks back what it leaves unclear (PM Center's skill `keep-knowledge`, "Material
a person sends"). A new project's tree grows from that material, not from an
agent's guesses.

## When a read fails

Keep the exact code the command returned (for example `core_unreadable`,
`core_not_initialized`, `core_index_stale`) on the item, and route what is
missing (the location, the serving machine, the first data, the index) to its
owner. Never fall back to old project files, another project or a remembered
path, and never report a read that did not happen. Your own clone, pulled, is
the normal source where the knowledge is in git, not a fallback.
