---
id: project-board.worker-reference.essentials
title: How The Project's Essentials Grow
summary: The team's working loop. Everything belongs to the project, the agent starts from what the project already has on a product-tree node, and what it learns goes back there through the keeper, so the next agent on that part starts further ahead.
tags: [procedure, problem-board, knowledge, skills, pm-center]
keywords: [essentials, working loop, skills, verified skills, verified.yaml, team-grown skills, built-in skills, shipped skills, project.context.changed, utilities, knowledge, correction, keeper, product tree, If-links]
see_also:
  - pm-center.md
  - knowledge-keeper.md
  - project-workspace.md
---

# How The Project's Essentials Grow

The operator, 7 Dec 2026: "on board, nothing belongs to one agent. the knowledge, the utilities, the work belong to
project. and PM center is the package, data package, which purpose is to either serve as a direct riim for this or link
this from other locations (machine:<machine id>) or repo: for git."

## The working loop

1. A task lands on a part of the product tree.
2. You start from what the project already has there, with one targeted lookup: PM Center's index for the node (the
   built-in `find-a-resource` skill), its utilities included, opening only what matches. A small change inside an
   area you already know skips it. The installed skill that matches the task opens itself, and its If-links lead you
   to that node's wiki pages, utilities and tests. The index exists so an agent reads less, not more. Operator,
   2026-12-07 (W1206): "i am afraid that such instructions will let the agents re-read the tons of information even
   when thats not needed."
3. You do the work, using those utilities and tests, and improving them where they fall short.
4. At a milestone you hand off what changed, signed ([knowledge keeper](knowledge-keeper.md)).
5. The keeper folds it into that node's knowledge and skills, and verifies the skills.
6. pb installs the updated skills on every agent of the project.
7. The next agent on that part starts further ahead.

A person's correction enters at step 5 the same way: it becomes a line in a skill or a page, so nobody has to say it
twice. Say which of two cases it was, because the fix differs:

- **Had it, didn't reach.** The project already knew it, but it didn't reach the agent when it acted: fix the path (an
  If-line where the agent was reading, a skill's description, the node the task started from).
- **Never had it.** Nothing said it: write it on its node, in the skill or page that the next agent on that task reads.

## What that means for you

- **Everything belongs to the project, nothing to one agent.** Your scratch folder and your agent folder are
  disposable. A script, a finding or a procedure that lives only there is lost with your session.
- **A material is in the project the day it's made.** A design, a mock, a draft, research for a decision, or the
  record of a decision is made in the project's materials, or moved there the same day, on its product-tree node
  (`materials/<tree path>/<yyyy>/<mm>/`, [PM Center](pm-center.md)). An attachment, a mail, a scratch file, a shared
  document or an open change request holds only a copy. A receipt (a walk screenshot, a log, a run result) isn't a
  material: it stays one note on its item. The operator, 10 Dec 2026: "also the materials must settle in the project
  storage. THIS project storage. and i think that this is not whnat happens."
- **Save only what adds to the essentials:** knowledge, skills, utilities, procedures, tests and rulings, each on its
  product-tree node in PM Center, the project's data package (embedded, or linked by `repo:` or `machine:`)
  ([PM Center](pm-center.md)). A script that isn't one-time goes into the project's utilities with a Utility record that
  says its purpose, inputs, outputs and how to run it. One-time scripts stay out.
- **Skills come in three kinds.** This skill comes with the board's installation, the same for every team, this one
  included. PM Center's built-in skills come with the PM Center package, from the built-ins the project declares, the
  same for every project that uses it. Team-grown skills live in the project's data place under `data/skills/`. pb
  installs a built-in or team-grown skill into each of the project's agents' own workspaces (`.claude/skills`,
  `.agents/skills` for Codex), never into an account folder, and only once the keeper has verified it: a team-grown one
  in the data place's `skills/verified.yaml`, a built-in one in the built-ins' own. A changed skill waits for the keeper
  again, and a project skill of the same name as a built-in wins. `pb worker context` lists each skill as installed, or
  not installed with the reason. When the data place moves on, `pb worker receive` says so (`project.context.changed`),
  and `pb worker context` brings in the new instructions and skills.
- **Point onward, conditionally.** Instructions and skills link onward with "If <situation>, read <path>" lines to wiki
  pages and utilities, so an agent reads them only when the situation applies.
- **Project files hold the current truth only.** They are the coordinator's, short, and loaded into every agent: what
  applies now and how to act. A long procedure goes to a sub-file the main file reaches by an If-line; history goes to
  the items, the journal and the release records, never into a project file ([project files](project-workspace.md)).
- **Who changes what.** Builders hand off. The keeper writes knowledge and verifies skills. The coordinator keeps the
  project files ([project files](project-workspace.md)).

## Habits that keep the work moving

- **Before "I can't", look where the project keeps how.** Its host pages (in SKILL.md, Act On The Project's Hosts
  Before Asking), the project's skills installed in your workspace, and its knowledge base in PM Center. Most "can't"
  turns out to be written down already. Only then hand it to a person, and only what needs them.
- **Search where the thing is, never the whole machine.** Search only your workspace or the exact folder a command
  named (a command that writes a file prints where it wrote), never from `/` or the home folder, on any machine. Such
  a walk reaches the person's network volumes and cloud drives, and the operating system asks them to allow it: on
  8 Dec 2026 one agent's search from `/` raised two such prompts on a person's Mac. *Lasting practice.*
- **A time you state is read from the clock, never estimated:** a start, a finish, a window's ALL CLEAR, how long ago
  something happened. Run `date -u`, or read the receipt's timestamp, and write that.
- **Talk to people in plain words.** In conversation with a person (mail, a reply, a summary in a terminal), name a
  feature by its plain name, as the product shows it, and say what it does for them. No item numbers, codes, refs,
  commit ids, file paths or "verbatim" labels there: they mean nothing without your context. Board records (item
  notes, journal entries, rulings, review verdicts) keep the exact refs and quote a person's words exactly, because
  agents act on them.
  The subject of a `question`, `decision` or `blocked` mail to a person counts too: the board shows it in their bell,
  on its own. Write it as one plain sentence saying what you need from them ("Can the Lab machine restart tonight?"),
  never a ref, an item key or a code.
- **Starting an agent from the board, and machines with several people.** Run on a machine starts the agent with the
  very lines the board's Set up on a machine dialog prints, the agent's name filled in, in a workspace folder named
  after its alias; never your own variant. A machine can serve several people: each other person who sets the board
  up on it gets their own row, inactive until the machine's owner presses Approve. An advance approval the owner
  records is narrow and expires: one machine, one person, a time limit, never a wildcard, and it never brings back a
  person the owner removed.
