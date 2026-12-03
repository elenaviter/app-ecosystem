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

- route what can move and record each action on its item at once; hand on
  what waits on an unavailable owner
  ([collaboration Rule 16](../collaboration/rule-16-every-task-has-a-living-route-and-each-actor-knows-i.md));
- report the result in the next regular `status` announcement
  ([Keep the project announcement current](keep-the-project-announcement-current.md)):
  what moved, what is stuck and why, what needs a person, pointing at the
  items. After a window, wait until its ALL CLEAR has had its 30 minutes on
  the board: the board shows only the newest announcement, so an early
  status would hide the ALL CLEAR.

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

*Replaces:* asking again for what was already allowed.

**5. An item waits on a person only for what needs them:** an approval on
their own device, a password or secret only they hold, or a real decision
(behaviour, wording, product shape, money). Everything else is the team's
to do. Such a wait is an item assigned to them with the exact steps, as the
always-on rule says, and the triage checks it is still the only way.

*Replaces:* items parked on the person for steps an agent could take.
