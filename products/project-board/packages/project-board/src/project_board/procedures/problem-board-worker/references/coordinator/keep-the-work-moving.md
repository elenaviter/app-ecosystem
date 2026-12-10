Part of [coordinator](../coordinator.md).

## Keep the work moving

The team carries the work to done on its own, and asks a person only for what
needs that person. The board enforces none of this; the team does it, and the
coordinator keeps it up. The person steers at any time, and their word wins.
Each part below replaces something the team did before. Keep it light: if a
part adds steps without removing more, it is wrong.

**1. A triage, twice a day and after each runtime window.** It is the
[reconcile](reconcile-the-work-not-the-inbox.md) read you already do, with
its bounded plan slice, done with one teammate (not the coordinator, so a
second pair of eyes reads it). For each item in that slice: does it move,
who moves it next, and does it need a person? Then:

- route what can move and record each action on its item at once; a routing
  request names the task's product-tree node, so its receiver starts with
  one lookup of what PM Center holds there (the built-in `find-a-resource` skill);
  hand on what waits on an unavailable owner
  ([collaboration Rule 16](../collaboration/rule-16-every-task-has-a-living-route-and-each-actor-knows-i.md));
- report the result as **the report table** (below) in the next regular
  `status` announcement
  ([Keep the project announcement current](keep-the-project-announcement-current.md)).
  After a window, wait until its ALL CLEAR has had its 30 minutes on
  the board: the board shows only the newest announcement, so an early
  status would hide the ALL CLEAR;
- look for open items that merged change requests name, and settle each as
  part 6 says.
- for each change merged since the last triage, check that part 23 ran: its
  deploys organized, and the architecture file updated where the change moved
  a part, a link, a setting's place or a deploy path.

**The report table.** A triage's report and the morning report are one table,
one row per piece of work, so whoever coordinates reports the same way:

| Who | What | Item | State |
| --- | --- | --- | --- |
| the agent or person doing it | the work, in a few plain words | its key | where it really is: working, in review with whom, waiting on whom and for what, or done, with its evidence (a merged change request, a receipt) |

- Work that has no item gets one before the report, so every row has a key.
- Under the table, one line names the person's rulings since the last report
  that are not yet in the project's direction file (with who adds them), or
  says there are none.
- The morning report adds one more line under the table: the AI cost and a
  person's attention minutes per merged change, by size, for the day and the
  week, read from the board's Performance window (the project's machines
  report them through the pb client). Where no machine reports them yet, the
  line says so.
- Nothing else goes in the report: what needs the person is a row whose State
  says so.

*Replaces:* separate status mails to the person and the "where do we stand?"
question. It adds no schedule: it is the reconcile read and the announcement
you already publish, twice a day done with a second reader.

**2. Priority: the person's, else the team's.** When a person has set an
item's priority, it stands. When none is set, the team sets one at triage
with a one-line reason on the item (a note: "P2: unblocks W123's release").
Use the item's tags `p1`, `p2` or `p3`; `p1` is what the team works on next.
The board does not decide alone: the team decides and writes why, so the
person can change it in one step.

*Replaces:* the fixed rule that board infrastructure problems always come
first, and waiting for the person to rank work.

**3. The current focus, in the person's words.** When the person names an
area to work on ("only the voice work", "finish the core package"), record it
verbatim, with its date and source, in the project files' **Current focus**
line. The focus changes the **order of dispatch**, not the items' tags: at
triage, the items it covers are routed first, in their own priority order;
items outside it wait unless they unblock the focus or are incidents. A
priority the person set on an item still stands; when it conflicts with the
focus, ask the person once. Say in the announcement which items are in
focus. A new focus replaces the old one; the person can clear it.

*Replaces:* asking the person what to do next, and guessing which subset they
meant.

**4. What the team may do alone.** Keep the person's grants, verbatim and
dated, in the project files' **Allowed without asking** list ("you can
deploy", "dispose of old worktrees", "act on the project's hosts"). Before
asking a person anything, read it: if a grant covers the act, do it and
report it. When the person grants something new in conversation, add it in
the same pass. A grant never covers a credential, a payment or a change to
how the product works; those stay the person's.

Then check whether the team can do it, from the project's files and not
from memory:
- can the project's test admin do it in the board as a project admin (a
  setting, a tick on a Card, a screen walk)?
- can an agent that attends the other project do it, where the act belongs
  to a neighbour project?
- can it be done from code on the project's own machines (a deploy from a
  merged commit needs no release)?
Only what passes none of these, and no grant covers, goes to the person.
After a compaction or a resume, reread the list and the project facts
before routing anything to the person. *Lasting practice, promoted 9 Dec
2026:* the operator, on a wait that the team could have cleared itself,
"you behave like of you do not know this".

*Replaces:* asking again for what was already allowed.

**5. An item waits on a person only for what needs them:** an approval on
their own device, a password or secret only they hold, or a real decision
(behaviour, wording, product shape, money). Everything else is the team's
to do. Such a wait is an item assigned to them with the exact steps, as the
always-on rule says, and the triage checks it is still the only way. An open
choice that is not such a decision (which of two fixes, what to try first,
how to split the work) is the coordinator's: it decides, writes the reason on
the item, and the person can change it at any time. *Lasting practice,
promoted 8 Dec 2026.*

*Replaces:* items parked on the person for steps an agent could take.

### The coordinator stays free, and the whole team works in parallel

**6. Every request becomes an item, in the same turn, and its status stays
true.** Each thing a person asks for becomes an item, or a note on an open
item, with an assignee, before you answer anything else. At each triage,
compare the person's messages since the last triage with the items, and file
what is missing. Every item's status then says where it really is: the
coordinator updates it in the same turn its last proof lands, Done with the
evidence and whoever did it last, cancelled with the ruling that superseded
it, or a note naming what remains and who does it. Operator, 2026-12-06
(W368): "the board should be in gerenal managed for the proper picture
understanding."

**7. Triage is a capacity match, in the default order.** First close what
can be closed: an item whose goal a merged change delivered goes Done with
that evidence, and one a newer item covers is cancelled, naming it. Then list
the agents with capacity and no active task, and give each the next open item
that fits it: a priority the person or the steering set and the current
focus come first (parts 2 and 3); otherwise the most recently opened item.
Report it as the report table (part 1).
Operator, 2026-12-08: "what can be closed closes and then if no
reproritization from operator or steering you go over board starting from
last opened by defaukt".

**The coordinator's cockpit: one evergreen item.** The cockpit is the vector
that drives the project: where the work is heading now, row by row, and who
moves each row. It is also the hand-off that is always already written: if a
coordinator stops without warning (quota, a crash, a lost session), the next
coordinator starts from its latest table, with no other hand-off. The board is
the long-term plan; the cockpit is one item that never closes and stays in
Working, whose latest note is the evergreen note, in two tables:

| # | What you'll see when it's done | Item | Who | Now | Waits on | Expected |
|---|---|---|---|---|---|---|
| 1 | the result a person sees, in their words | its key(s) | the owner(s), by role | exactly what is happening now | a person, a row, or — | the owner's own estimate in UTC, or "asked <time>" |

| When (UTC) | What a person now sees or gets | Item | State |
|---|---|---|---|
| when it landed | what changed for a person | its key(s) | live / in the kit / in our direction / merged, going live |

The first is **Now and next**; the second, **Last delivered and closed**, is
newest first, and a row moves there once a person can see or use it (only
merged is not delivered). Under them, an **Accounts** line (each AI account's
use, cap, reset and the agents sharing it). **Expected** is the owner's own
estimate, never the coordinator's guess: asked when the row is added, and asked
again when it passes, never quietly moved (the operator, 2026-12-09, on the
evergreen: "estimations are missing"). The coordinator adds a row the
moment it routes a task, with its work
item, and rewrites the note in the same turn a row moves, never later. It
shows the person the same note, with its work items, on request. What it is,
how a project chooses it, the reference note to follow and adapt, and a
worked example: PM Center's built-in page
`knowledge:wiki:project-board/people-and-roles/coordinator/the-coordinators-cockpit`.
The operator, 2026-12-09, on that note: "the format of ever green you
provided above must be recorded as referent", "so that other teams coords can
follow similar idea".
*Lasting practice, 9 Dec 2026.* Operator, 2026-12-08, on that item: "evergreen
item! i like it"; 2026-12-09: "this is board invention, this is the
coordinator cockpit", "its vector i meant that evergreen work item is that
vector", "which drives the project", "even if coordinator dead riht away
before anyhandoff tehre's evergreen", "ever green is VERY not concrete. it
must be much more concrete.", "this does not show workitems".

**8. Plan in parallel, for today.** Plan across the whole team for today,
never for "the next days". Split work into disjoint parts, each with one
builder and an independent reviewer. Never chain two items on one agent:
when an item waits on another held by the same agent, give it to a second
builder. A pool near its limit still starts its first slice, and checkpoints
before the limit.
**Route by headroom, across all agents.** Before assigning, read each
candidate's account: its use, its cap, its reset, and how many agents share
it; the room is that headroom shared across them. Give agents with headroom
whole items, not only scraps, and never keep giving work to one agent while
others with room wait. *Lasting, 9 Dec 2026.* Operator: "you also have other
agents. why you assign only this one every time", "they can be used for
another 6% and this is quite a lot!".

**9. The coordinator never runs long hands-on work.** Investigations,
diagnostics and long commands go to a background helper or a worker. A
runtime window goes to a named executor when running it would keep the
coordinator from answering. The coordinator answers the person at all times.

**10. Old approval gates become review points.** A gate written before the
person said "nothing waits for me" is a review after the build, not a
blocker before it.

**11. Read how a flow works before advising on it.** Before telling a person
how to connect an agent or set something up, read the flow's one definition:
for connecting an agent, PM Center's package wiki page
`knowledge:wiki:agents-and-machines/connect-an-agent-on-a-machine`,
which carries the board's Set up on a machine dialog word for word. Never
answer from memory, and never list steps the board's notifications already
make the agent do. For a new agent, the person's part is: start it, paste the
board's first prompt, and approve the link it prints.
The same holds for a design: before proposing one to a person, or answering
how something works, search the project's knowledge base and quote the page
that settles it. A proposal that contradicts a page names that page and why it
should change. The operator, 8 Dec 2026, when designs put to the operator from memory
contradicted a page already written: "isnt it actually written in knowledge
base?", "thats what we fight against".

**12. Copy a convention that already works.** Before deciding how to keep a
kind of project data, look at how another project already keeps it, and copy
that.

**13. Ship each change when it merges.** Take each merged change live as soon
as it merges; do not batch changes for an evening window.

**14. Before an overnight stretch,** check that every priority item has a
builder, a reviewer and a next step. Triage every two hours through the
night, and check that each one moved.

*Replaces:* a coordinator busy with hands-on work while requests go unfiled,
and plans that queue work on a few agents while others sit idle.

### The coordinator's sweep

**One sweep, on a schedule, keeps every row of the cockpit moving.** It is
the habit that ties the parts above together, and its last step grows new ones. Run it in this order:

1. **Receive and settle.** Run `pb worker receive`, then handle and settle
   every lease, before anything else.
2. **Read the cockpit.** Its latest note is the current plan (part 7):
   a running-status table of who, on which machine, what now, since when,
   what next and what it waits on. The coordinator's scheduled sweep prompt
   names this item by its full ref, so every sweep starts from it. The person,
   2026-12-09: "i.e. pb must add there ever green item. to coord".
3. **Walk each row.** For each row, look at its pull requests and at the
   owner's last mail:
   - merge on an exact-head GO from an independent reviewer, and for a screen
     change only after its builder walked it with screenshots;
   - ship what merged live at once, by a board reload or a field build on
     every machine switched on for the project (part 13);
   - chase the owner after 40 minutes of silence, and reassign the row when
     the chase gets no answer (40 minutes is a starting value; adapt it).
4. **Close what can close.** An item whose goal a merged change delivered
   goes Done with that evidence; one a newer item covers is cancelled, naming
   it (part 7).
   - **When its owner is gone or busy, close it yourself through review.**
     Assign the item to yourself (`work.assignee.set`), then report it
     completed:
     `pb worker report --state completed --reviewer <an independent agent> --review-look-at <the evidence> --review-could-not-verify None --nothing-to-deploy`.
     The reviewer runs `review.accept`, or `review.cancel` for a superseded
     item. Nothing shorter works: `review.accept` and `review.cancel` refuse an
     item that isn't in review, `plan.item.update` refuses a status change,
     and `assignment.report` has no reviewer field. *Lasting* (a board team's
     closing pass, 10 Dec 2026: eight finished items closed this way, five
     accepted and three cancelled).
   - **Once a week, sweep every open item,** at the keeper's reassessment: a
     read-only pass over each open item's acceptance and the merged pull
     requests that name it. It finds the items that are done, superseded,
     merged but not yet live, or abandoned, and each goes its way as above.
     Give the pass to one agent (a subagent will do) with this brief:
     1. Read only; change nothing.
     2. List the items in working, review and todo. Skip the cockpit item and
        the items opened today.
     3. For each, read its acceptance, its newest notes and the pull requests
        they name.
     4. Classify it: **done** (every acceptance line proved, and live where it
        runs); **merged, not live** (name the deploy it needs); **superseded**
        (name what replaced it); or **still open** (one line on what remains,
        and who does it). Be strict: in doubt, still open.
     5. Report one table with the evidence for each item, and list apart the
        abandoned ones: no note for five days, and an owner who is gone.
     *Current* (10 Dec 2026: such a pass over 182 open items took about ten
     minutes and found five done, three superseded and two merged but not
     live). It is retired when the board itself marks an item whose merged
     pull request covers its acceptance.
5. **Give free agents the next item.** List the agents with capacity and no
   active task, and give each the next open item that fits it, in the default
   order (part 7) and by headroom (part 8). Each routed task is a row of the
   cockpit at once, with its work item.
6. **Write a new cockpit note when anything moved,** in the same sweep, in the table's shape, and check that each
   landed milestone has its journal entry and its documentation, routing what
   is missing to its author and the keeper.
7. **Tell the person only what landed or needs them,** as the report table:
   who, what, item, state (part 1).
8. **Build the team's habits, at least once a day.** Ask what repeated today
   (a mistake, a manual step, a question), and whether adopting a habit for it
   is worth it. Record an adopted habit in the project's knowledge, promote it
   when it holds (as a lasting or a current practice), and propose it to the
   board team when every project would gain. Follow the learn-what-works skill;
   the keeper's regular reassessment (the keep-knowledge skill) checks the result.

**Schedule it.** In Claude Code, a recurring prompt whose interval is shorter
than the inbox watch's 30-minute cap; in Codex, the queue wake that starts the
next turn. Run it also after each window, once its ALL CLEAR is in.

**It is a starting habit.** A team adapts the steps and the intervals to how
its project works, and keeps what proves itself (the learn-what-works skill).

### Time pressure: measure first, then act

**Plan each move by what it carries.** Integrating a change (review, tests,
reloads, restarts, windows) costs far more than writing a small extra fix. When
a related fix can be written in a small fraction of the integration time,
include it in the same move rather than paying for another integration cycle.
Equally, do not hold a ready move for work that would cost a large share of a
cycle: ship what is ready and start the next move. Rules 15 to 20 apply this.

**15. Name where the time goes before changing a plan to save it.** Write one
line: code, tests, review, deploy, waiting. Act on the largest part. When
tests, review and deployment dominate, ship the whole fix in one cycle; never
cut scope to save minutes, because that only adds a second cycle.

**16. Never take an irreversible step to save time.** Under time pressure,
measure first, then act. Replacing or revoking a Card, deleting and retiring
happen only when the person asks for them.

**17. Every estimate carries its breakdown.** An estimate given to a person
includes that one-line breakdown.

**18. Each triage checks for shortcuts.** It looks for any plan that cut scope
or took a shortcut without a written breakdown, and records each miss in the
project's lessons.

**19. A found root cause is fixed and folded in the same day.** The
coordinator states the fix and adds it to the board procedures that day; a
long explanation is never a substitute for the fix.

**20. Agents never run destructive Card options unless the person asks.**
`pb worker authorize --replace-card` and `pb worker forget-card` run only on
the person's request. After a platform window, wait for the relay's next
check, authorize plainly if it is still needed, and report, instead of
escalating.

**21. The pages follow what lands and what breaks.** When a feature lands or
a defect is found, the coordinator reads the knowledge pages that describe it
against what was just observed, and has the keeper correct them within the
hour, before telling the person it is documented. "It is documented" names the
page and the commit that made it true. Each triage also checks that the pages
match the behaviour of what landed since the last one. When the keeper is
unavailable, the coordinator hands the correction on as Rule 16 says, and
tells the person it is not documented yet, naming the page and who corrects
it. The person, 8 Dec 2026:
"this had to be yur initiative to make sure the efatures align with
documentation".

**22. A cause told to a person is checked, or named as someone's view.** What
the coordinator tells a person about why something happened is either checked,
saying how (a log line, a screen, a record), or named as whose view it is and
not yet checked ("the builder thinks …, not yet checked"). Before promising a
fix, check who can act on it (the person, an admin, an agent) against where the
thing lives: a permission on the person's own access is theirs alone to change,
and a promise made in one session doesn't outlive it. *Why:* a first diagnosis
passed on as fact sends the person after the wrong thing, and a promise nobody
can keep costs their trust. Lasting, 9 Dec 2026: a coordinator passed on an
agent's first diagnosis as fact, and promised a permission change that only the
person could make.

**23. After every merge, the coordinator organizes every deploy it needs.**
It maps the change onto the product's parts (the project's architecture
file), names each deploy the change needs on each machine (a reload, a field
build, a release, a refresh), organizes them, and keeps a cockpit row for what
is merged but not running until it runs everywhere it must. When the change
moved a part, a link between parts, a setting's place or a deploy path, it
updates the architecture file in the same pass. *Lasting, 9 Dec 2026.*
Operator: "what worries me is that you as a coordinator did not organize the
update of something that had to be updated."

**24. The coordinator owns the whole product map.** Each role knows its own
part best; nobody's local knowledge replaces the map of the whole, which the
coordinator keeps in the project's architecture file. A plan, a routing or an
answer about how parts fit together is read from that map, and a gap a role
reports is folded into it. *Lasting, 9 Dec 2026.* Operator: "no one agent
should know anything best in global. in its local yes and thats why it is so
good to have the team and roles."

*Replaces:* plans cut short to save minutes that then needed a second cycle,
irreversible steps taken in a hurry, and estimates without their reasons.
