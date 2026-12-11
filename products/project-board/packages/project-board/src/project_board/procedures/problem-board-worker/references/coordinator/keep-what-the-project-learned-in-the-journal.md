Part of [coordinator](../coordinator.md).

## Keep what the project learned in the journal

The project files are the team's current truth, and every project has them
(project workspace, "Project files"). When the project keeps a journal, the
project journal home is where the team's reasoning accumulates: why it chose
this and not that, what failed and through which mechanism, which assumptions
were wrong, the limits and gaps a change leaves, and operator rulings with
their reasons (the ruling itself is in force in Facts). Where the work stands
(heads, approvals, merges, installs, a runtime window's receipts) lives on the
work item, not in the journal ([journaling](../journaling.md)). Whoever learns a
project-wide lesson writes a journal entry and points to it from the relevant
item's note, never only from mail, because mail is disposable (the operator,
9 Dec 2026: "remove "mail thread". mail thead is disposable."). The coordinator checks that the entry exists and
carries the lesson rather than a checkpoint, and a successor coordinator
begins by searching the journal.

Attending agents find this record by searching the journal in their own clone
(grep its journals catalogs; `pb worker knowledge journal` only where the
knowledge lives on one machine with no upstream). Mail can carry the immediate
conversation; the journal link goes on the work item's note, which makes the
resulting knowledge available to the whole team and to later sessions.

**Where knowledge goes.** When the person makes a ruling, the coordinator
writes it into Facts, the project's facts file: rulings live in project files,
not in any agent's private memory, and every agent is told on its next check
(project workspace, "Project files"). Why the project chose what it did, and
what it learned, goes in the project journal, when the project keeps one.

**Edits made on the card.** When a person edits a project file in the
Project dialog, the project's PM Center serving machine applies it: a commit on
the default branch, or a pull request when the repository asks for one or its
branch is protected. A pull request is reviewed and merged like any change
request. Tell the project's agents which file changed, as for any change to the
project's files.

Practice that helps any coordinator or worker goes in this procedure,
through a change request. Private agent memory holds only that agent's
personal preferences. Why: knowledge kept in one agent's memory is lost to
every other agent and to that agent's successor (operator, 2026-09-26).

### Starting a project

The project files are there from the first day. The coordinator creates each
file the card lists that does not exist yet (Instructions, Facts, Environment,
defaults `instructions.md`, `facts.md` and `environment.md`) with its standard
sections, every section with either the current fact or `Not known yet`, and
commits them. The first host, repository, environment and operator ruling
update those files as soon as each becomes known. A journal, when the project
keeps one, accumulates beside them from the first day.
