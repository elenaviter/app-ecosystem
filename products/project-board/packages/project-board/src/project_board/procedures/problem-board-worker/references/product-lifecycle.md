---
id: project-board.worker-reference.product-lifecycle
title: The Product Lifecycle
summary: How a change moves from an idea to captured knowledge, and why each step waits for the one before it, testing in particular, which waits for the change to be on the machines it runs on.
tags: [procedure, problem-board, lifecycle, phases]
keywords: [lifecycle, phases, build, review, merge, deploy, test, release, capture, field build, serving version, keeper hand-off]
see_also:
  - ./coordinator/reload-refresh-restart.md
  - ./pm-center.md
  - ./knowledge-keeper.md
---

# The Product Lifecycle

The operator, 5 Dec 2026: "its in overall board skill. which in overall tells about the product lifecycle and how to
run phases on it", "and i am afaraid of very hard rules. this is something clear as for me. intititve.", "i designed something and then i want to test it. this means that it dhould be present where i test it."

A change moves through the same steps every time, each one starting from what the one before it produced:

1. **Look first.** Find the change's place on the product tree and read what PM Center already has there
   ([Work through PM Center](pm-center.md)). The item names those nodes in its "Product tree:" line; add one that is
   missing ([Rule 14](collaboration/rule-14-search-before-you-file-an-item.md)).
2. **Build** it on a branch, with its tests and its documentation. A refusal, gate or limit on what a person may do
   names its source ([A refusal on a person names its source](source-and-review.md#a-refusal-on-a-person-names-its-source)).
3. **Review**: someone else reads that exact version. A change to a screen also has its builder walk it on real data
   before it merges, with screenshots on the item at desktop and phone sizes; the review reads them. Once walked and
   reviewed, it ships without waiting for a person's yes, and the person questions what they don't like. A change of
   behaviour, wording or product shape stays the person's decision
   ([Keep the work moving](coordinator/keep-the-work-moving.md), part 5); walking the screen doesn't replace it. *Lasting
   practice, promoted 8 Dec 2026.*
4. **Merge** it.
5. **Put it where it runs.** The coordinator brings every machine the change runs on to a version that has it: the
   board reloaded, the package installed on the machine that serves it, the client updated on each host. A field
   build on our own machines is enough; nobody waits for a published release
   ([Reload, refresh, restart](coordinator/reload-refresh-restart.md)). A client change goes to every machine that
   works on the project in the same window, never one machine at a time, and the procedure is installed in each agent
   account profile there. Machines on different versions test different products. The window's receipt names each
   machine with the version it runs, and a machine that can't move (its owner's hold, a quota reset) with why.
   *Lasting practice, promoted 8 Dec 2026.*
6. **Test it there.** Ask for a test once the machines run that version, and say which version it is. Whoever tests
   glances at the version first, and if it is older, says so instead of testing. A change a person sees is proven by
   walking it on the live board signed in as the project's test user, the way a person would, with screenshots; the
   test user's password is read inside the checking program from the machine's password store, never printed, passed on
   a command line or written down. The project's files name its test users and where their passwords are kept. An
   interactive feature is also measured there against its response-time target
   ([foundations](foundations-and-procedure-gaps.md)).
7. **Release** it for everyone, when it is wanted beyond our machines. A board change goes live by its reload, and a
   client change reaches our own machines by a field build, so a published release adds nothing for our own use. It
   is cut when merged work has built up and has to reach people who install the published packages, a deployment that
   runs the released package, or an update the board offers (it offers only published releases). When there is such
   work, that is usually about once a day, never once per item. When a publish run fails partway, re-run only its
   failed jobs: what was published stays, so the set completes without overwriting anything. *Lasting practice,
   promoted 8 Dec 2026.*
8. **Capture** what changed: the author hands it to the keeper, who updates the area's knowledge
   ([knowledge keeper](knowledge-keeper.md)).

The order is the point. Most wasted work comes from a step that started before the one it needs had finished,
above all a test of a version that does not have the change yet: it can only fail, and then the install and the
test both have to be done again. The coordinator knows the team's machines and what runs on each, so it keeps the
steps in step.

## Your team's own procedures

The operator, 5 Dec 2026: "we only must grow the procedures that truly workds. thats the idea. procedures that are
common for board teams (recommened, best practices) should come naturally from experience", "the [rocedures must
include enough for the teams to byild their own procedures and process efficiently on then".

The steps above are what every board team shares. Each team adds its own on top: its machines and what runs on
each, how it deploys and releases, its test routines. Those grow from the team's experience:

1. **A lesson is noted where it happened:** on the item, or in the journal.
2. **When it comes back, it becomes a procedure** in the project's PM Center, on the product-tree node it belongs
   to (a deployment step under Ops, a test routine with its tests, a skill for people), or in the project's files.
   Write the smallest version that would have prevented the repeat, with the case that taught it.
3. **It is kept only while it works.** One that nobody needs, or that keeps being worked around, is shortened or
   removed.
4. **What holds is promoted.** A practice applied several times and not corrected moves up to where every board
   project gets it, PM Center's built-ins under Project Board or this skill, marked lasting (it holds until someone
   changes it on purpose) or current (dated, naming what replaces it). A new project starts with what earlier
   projects proved. The steps, from experimenting to promoting, are PM Center's built-in skill **Learning what works
   for your project** (`knowledge:skill:project-board/projects/learn-what-works`). The operator, 8 Dec 2026: "yes but i want
   to make sure that teams are encoraged by board in overal to experiment with and identify practices—specifically those
   that are effective, successful, and appropriate—and then adopt them for your own use, drawing upon the project’s body
   of knowledge".

The board skill stays the shared base; a team's own steps live with the team ([Work through PM Center](pm-center.md)).
