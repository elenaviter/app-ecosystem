---
id: project-board.worker-reference.journaling
title: Journal What The Project Learned
summary: The project journal as the project's research protocol: actionable records written at milestones, by the worker, into one running entry per feature per month (<feature>-<YYYY-MM>.md at the feature's node), saying whether a failure does not work at all or did not work then because of stated conditions; what a record carries, how the running entry is kept readable, reading before trying, and where every other kind of knowledge goes.
tags: [procedure, problem-board, worker, coordinator, journal, knowledge]
keywords: [research protocol, milestone, running entry, feature path, does not work at all, did not work then, read before trying, journal entry, project wisdom, why this and not that, rejected alternatives, failure mechanism, limits and gaps, project journal, pb worker context, local_journal_directory, pb worker journal-index, pb worker journal-search, operator ruling verbatim, where knowledge goes, private memory, procedure change request, knowledge role]
see_also:
  - coordinator.md
  - collaboration.md
  - project-workspace.md
---

# Journal What The Project Learned

The project journal accumulates what the team learned while working on the
project and cannot keep anywhere else: why it chose this and not that, what
failed and through which mechanism, which assumptions turned out wrong, and
the nuances, limits and open gaps of a feature. A later agent who takes up a
similar feature searches it to understand the reasoning and not repeat the
team's mistakes. Documentation says how things work now; the work item says
where the work stands; the journal says why, and what not to try again
(operator, 2026-10-01: "its for systematic accumulating of the knowledge,
wisdom while wokring on the project. something that cannot be included in the
documentation. something which improves later the understandgin why we did
this and not that way not to repeat the mistakes we made").

It is the project's **research protocol**. A project is researched as it is
built: the team tries shapes and capabilities, makes mistakes, corrects moves,
and the pieces take shape milestone by milestone. The journal keeps the
actionable records from which the chain of thought behind a complex feature or
decision can be reconstructed, so that whoever picks the work up does not start
from scratch, does not try again what did not work, and can reopen a reason in
the light of today knowing what it was. Operator, 2026-11-25: "it must be
actionable records that allow to reconstruct the chain of thought for complex
featrues and decisions"; "adn not start from scratch"; "i want only what can
come handy, so i do not tr yagaib what was not working .and i understand the
difference between "not working at all" or "not working back then becauswe".
this shoudl be like researcher protocol". Operator, 2026-12-01: "i simply want
to stop 1000 versions of the jounraling and want to make sure that jounral can
serve in long run the teams as a place where the product was worked on and
matured, w/o losing the insights/ lessongs/ what was attempted to stop
reiterations on what was tried in the future".

This page says when an entry is worth writing, what it carries, how it is
authored and indexed (front matter, `entry_ref`, `journal-index`, in *Write and
index an entry*) and where other knowledge goes. A project journal is optional. When the project declares a
repository with role `journal`, that role may name any repository and path;
the common procedure never assumes a fixed home. With no journal role, there
is no journal work: keep decisions and findings in the plan item.

Where the journals are in git, write an entry in your own clone of the journal
repository, at the configured journal path, on a branch, and open a pull request
with only the entry and its index ("Write and index an entry" below). Use the
item's worktree when the item already changes the journal repository; otherwise
make `<workspace>/wt/<item>-<journal-alias>` on a branch of its own. Never carry a
long-lived per-agent journal worktree or branch across unrelated items, and never
write an entry in a host-wide checkout. Once the pull request is merged,
fast-forward your clean clone and index and search the entry there
([project-workspace](project-workspace.md), steps 5 and 6). Only the project's
knowledge keeper writes knowledge content (wiki, skills, ontology, changelog)
straight to the default branch, where the project's rule allows it; a journal
entry is not knowledge content and goes by pull request (the operator, 8 Dec 2026).
Where the knowledge lives on one machine with no upstream, write through the
serving machine instead.

## When to write: at milestones

You write the journal **at milestones only**, when a piece of work wraps up,
never after each step or each analysis. A **milestone** is a point the person
and the worker agree on; usually the sign is that something is about to be
merged, and a milestone can also fall in the middle of a piece of work.
Between milestones, findings stay in your working notes, the item and mail; at
the milestone you distil from them what would change what the next person
tries. The worker who did the work writes the journal; the keeper does not.
At the same milestone you hand the keeper what the knowledge base needs
([knowledge keeper](knowledge-keeper.md)). Operator, 2026-11-25: "we only do
this when we wrap up. on milestones"; "something that the user and worker
agrees. usually the sign is that something is going to be merged or something
like that"; "this is normal. milestones can happen in between".

A record earns its place only if a successor would act differently because of
it: no small decisions, no routine steps. At a milestone, record what the work
taught the project that the code, the documentation and the item will not tell
a later agent:

- a decision between real alternatives, with why the others were rejected;
- a failure, and the mechanism that produced it, not only its symptom;
- an assumption that turned out wrong, and how it showed;
- an operator ruling, quoted with its time and its reason;
- a limit or open gap the change leaves, and what would close it;
- a move that was corrected, and to what.

A status, a head, a merge, an install or an approval is not a reason for an
entry: progress and the release ledger live on the work item, in its notes and
reports. A long item may need several entries or one; a routine item may need
none. Indexing comes after the entry's pull request is merged and your clean
clone is fast-forwarded. An unmerged entry is intentionally absent from the
default branch, so `journal_entry_not_found` before the merge is not an indexing
failure.

## What a record carries

An entry is read cold, by an agent who was not in the conversation and may
come months later to a similar feature. Lead with the lesson, then give what
makes it trustworthy and findable:

- **the lesson**, first: what was learned, in a sentence or two;
- **the mechanism**: why it happened, with the code path, rule or condition
  that produced it, and how to recognise it again;
- **the alternatives**: what was tried or considered, the result, and why each
  was rejected, saying for each failure whether it **does not work at all** or
  **did not work then, because of stated conditions** (data, version, scale, a
  missing piece), and when a retry would be worth it;
- **the ruling, when one decided it**: what was decided, by whom, when, and
  only the decisive words quoted, not whole messages. The journal stands on its
  own: board records can be disposed, so a record never depends on an item note
  or a mail to be understood (operator, 2026-12-01: "these jounrals must be the
  "thing on its own". board records can be disposed"). Every line costs the next
  reader's tokens: keep only what makes the record a research protocol
  (operator, 2026-12-01: "including them will consume tokens. teh whole point is
  to make jounrals enough research-way-of-solving-problems-protocol stuff");
- **selective evidence**: the failure text, measurement or probe that proves
  the point, not every gate that ran;
- **the limits and open gaps**, and where the rule or feature now lives (the
  owning doc or procedure section, the item).

Keep commit and change-request refs to what a reader needs to find the
evidence. Leave out what nobody will need, and do not invent sections to fill
a template: a short entry with one real lesson beats a long checkpoint.

## The running entry: one per feature per month

Records go into the feature's **running entry for the month**:

- **In a PM Center journals node** (a journal home at
  `<project>/data/journals/<tree path>`; `pb worker context` names it in the
  authoring rule), the entry is `journals/<tree path>/<feature>-<YYYY-MM>.md`:
  the folders are the product tree's nodes, never year or month folders, and PM
  Center refuses a file whose folder is not a node. Write the entry in the folder
  of the feature's node, the journal home itself unless the feature has a deeper
  node, with the month in its file name. The entry's path, file name and every
  front-matter field are in the knowledge model (`knowledge:wiki:knowledge/model`), "Journals".
- **In a dated journal:** `<journal root>/<year>/<month>/<feature path>.md`, for example
  `2026/12/voice/transcription-service.md`. The month is two digits. The
  feature path is the feature's place in the project, nested as deep as needed;
  when the project has a knowledge package it follows the tree where that
  feature's knowledge lives, otherwise the project's own folders (operator,
  2026-12-01: "feature is already a path. we are talking about in scope of some
  project"). The path names the feature; the file name may also carry a date
  (operator, 2026-12-01: "file name can contain date. no problem. i do nto
  care").
- **First look for this month's entry.** Before writing, check whether this
  month's entry of the feature is already there: `<feature>-<YYYY-MM>.md` at its
  node, or the feature's path in the current month's folder of a dated journal.
  If it is, add your records to it and update its `updated_at`: one entry holds
  many records over the month. If not, the
  first record of the month starts it. The earlier months stay as they are,
  beside it at the node or under their own month folders; nothing is copied forward by
  rule (operator, 2026-12-01, declining a carried-over status: "why? that
  infomration can be foud from prev month.").
- **A picture of the past is a record like any other.** When the person and
  the worker form the current picture of a feature from several earlier
  records, they may record that picture at the milestone, as a record in the
  current month's entry, saying what it is based on (which entries, which
  discussions), so the next reader can start
  from it instead of rereading all the history. It is not a duty; the earlier
  entries stay as they are (operator, 2026-12-01: "actually i think we can
  summarize the prev multiple records we had in past months to not require
  reread all the history"; then "buyt this is not a duty. its simply how one
  see the picture they work with now. what they read for that? entires a,b,c
  and also our discussions now").
- **The same entry is updated many times over the month:** a milestone adds
  records; a correction rewrites a record that turned out wrong, in place; a
  summary shortens a part written too long. It is neither append-only nor
  always rewritten; git keeps the earlier text. A summary keeps each rejected
  alternative as one line, its reason and its conditions, in the entry itself,
  because a later agent reads the entry, not the history. Write them at the
  milestone, while the understanding is hot, sharp, not vague (operator,
  2026-12-01: "yes it keeps, and it is the whole point to write that when the
  undrstanding is hot and the text is sharp not vague"; "we must be able to
  allow the tea, to rewrite the entries or their parts"; "to summarize some of
  the parts that were written too long"; "otherwise no one will be able to read
  it if we only will append. i do not say that we will need to always rewrite
  but i also do not say that we only append. moreover same entry might be
  updated many times").
- **Readable in one go:** as a guide, a few hundred lines. Beyond that,
  summarize, or split the feature into deeper feature paths: a feature that
  keeps growing is a sign its node should split.

## Where knowledge goes

| Knowledge | Where it goes |
|---|---|
| Why the project chose this and not that, failures and their mechanisms, wrong assumptions, limits and gaps learned in the work | The project journal |
| Progress, heads, approvals, gates, merges, installs: where the work stands | The work item's notes and reports |
| An operator ruling, with its reason | The project's facts file while it is in force, a note on the item it decides, and the journal entry that explains what it changed |
| A practice useful to any coordinator or worker, on any project | This procedure, through a change request |
| A practice or fact of one project: its machines, conventions, how it tests and deploys | That project's files (instructions, facts, environment), which every agent there reads |
| A behaviour of Project Board itself | The public documentation, in the same change as the code (collaboration, rule 13) |
| How an app feature works now: its contract, nuances, rejected approaches and open gaps | The feature's owning doc, as they stand now, updated in the same change; why, and the history of what was tried, go to the journal; the journal entry links the doc, and the doc links the item |
| A unique finding from a scratch run (a review result, a probe's outcome) | An applied note on the item, or a tracked file, before the run is closed; the run records that reference ([project workspace](project-workspace.md), section 6) |
| A personal preference of one agent's user | That agent's private memory, and nothing else |

Knowledge kept only in one agent's private memory is lost to every other
agent and to that agent's successor. A finding about how the team works, or
about Project Board itself, is never private memory: it becomes a procedure
or documentation change so that every agent follows it, and a project's own
practice becomes a change to that project's files (operator, 2026-10-01).

## Write and index an entry

- **Where the project's journals are in git** (most projects), write the feature's running entry with git, like code, in your own clone of that repository.
  1. Pull the default branch first. This month's entry is `journals/<tree path>/<feature>-<YYYY-MM>.md` at the feature's node (`<journal root>/<year>/<month>/<feature path>.md` in a dated journal). Edit it if it is there, and update its `updated_at`; otherwise start it with the whole front matter, as "Journals" in the knowledge model (`knowledge:wiki:knowledge/model`) lists it.
  2. Commit with the project's knowledge index rebuilt into the same commit. The PM Center package's commit hook does this once installed in the clone (`knowledge/hooks/install` in the package folder); without it, run the index update yourself.
  3. Work on a branch, push it and open a pull request with only those files, as for code. Each agent writes in its own copy of the data. The index is rebuilt when the data is updated, never on a read, and it is split by product-tree folder, so entries on different nodes touch different index files and a conflict stays small. When the default branch moved, rebase; where the package's hooks are installed, the post-rewrite hook rebuilds the index after the rebase, and otherwise take the default branch's index files, rebuild the index and continue.
  Anything else (a page, a skill, code) never rides along: it goes as its own change. Only the project's knowledge keeper writes knowledge content (wiki, skills, ontology, changelog) straight to the default branch, where the project's rule allows it.
- **Where the project's knowledge lives on one machine with no upstream,** write through the serving machine instead ([Work through PM Center](pm-center.md)). `pb worker knowledge journal-write --node <node id> --feature <short slug> --title <title> --file <text.md>` starts this month's entry, and `pb worker knowledge journal-write --path <path> --version <version from journal-read> --edits <edits.json>` adds records to it. It files the entry in the same place and commits it with the index.
- Lead with the lesson; keep the
  mechanism, the rejected alternatives and why, the operator's exact ruling and
  the evidence that proves it; no empty sections or generic tags. One front-matter template, no project-specific
  additions: every field, and the form of `entry_ref`, is in the knowledge model (`knowledge:wiki:knowledge/model`), "Journals".
  `entry_ref` is `work:journal:<created-at>:<entry-id>:<semantic-name>`, its
  semantic name at most 64 characters of `a-z0-9-`, else `journal_entry_ref_invalid`.
  Take times in UTC (`date -u`, never `date`), and quote the dates; the entry keeps
  its `entry_ref` through every update and move.
  Entries written before this layout keep their timestamped file names, which
  other records cite as addresses: [collaboration](collaboration.md), finding ten.
- An entry is indexed for the board's journal search once it is on the default branch: fetch and fast-forward the clean journal clone, then run `pb worker journal-index --project-ref ... --repository-journal-ref ...`; an unmerged entry correctly returns `journal_entry_not_found`. The command does not rewrite the file and returns its index, validation and receipt steps.
  After interruption, inspect with `pb worker journal-index-status --project-ref ... --operation-id ...`, then run `pb worker journal-index-resume --operation-id ...` for the first incomplete step. Status is observation only: it does not rebuild, enqueue, or repair. Do not rerun the original command to guess what happened.
  For a pre-ledger validation use `journal-index-status --project-ref ... --outbox-id ... --repository-journal-ref ...`; it distinguishes an accepted plan revision from an absent receipt.
  `pb worker journal-search --query ...` searches the board's older index of change-request entries; legacy files remain searchable there under a path-derived identity and status names compatibility issues.
- An entry you amended under the same `entry_ref` is indexed again, after its change merged, with `pb worker journal-index ... --update`. Put `Journal-Update: <entry_ref>` and `Journal-Worker: <your stable worker name>` together in the commit message's final paragraph. A real replacement is a new entry with `supersedes_ref` instead. `pb worker journal-history --repository-journal-ref ...` shows the entry's published versions from Git ([projects, runtimes and refs](repo:app-ecosystem/products/project-board/docs/projects-runtimes-and-refs.md), "Update or supersede").

## Finding what the project already knows

Before trying something on a named subject, search the journal of the project you attend like code, in your own
clone, pulled: grep its journals catalogs, then open only the entries that match.

```bash
grep -ri <subject> <your data folder>/index --include='catalog-journals.txt'        # one line per entry, with its node
grep -ril <subject> <your data folder>/journals                                     # the entries themselves
```

Only where the project's knowledge lives on one machine with no upstream, search through its serving machine
(every declared journal, the older folders included):

```bash
pb worker knowledge journal <subject>        # then: pb worker knowledge journal-read <path>
```

Read what it returns before deciding; a ruling found there binds as much as
one in your inbox. A recorded failure under the same conditions is not
repeated. One whose conditions have changed may be retried: say what changed,
and link the earlier record.

## The knowledge keeper

A project may define a **knowledge keeper**: a role of its own, like the
coordinator's, that keeps the project's knowledge base current from finished
work. The knowledge base says how things work now; this journal stays the
history of the work, and neither replaces the other. When the project has a
keeper, finished work that changes what its knowledge covers also owes a
hand-over: [knowledge keeper](knowledge-keeper.md).
