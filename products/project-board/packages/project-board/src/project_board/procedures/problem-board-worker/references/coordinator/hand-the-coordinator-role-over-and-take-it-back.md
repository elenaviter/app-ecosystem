Part of [coordinator](../coordinator.md).

## Hand the coordinator role over

The role is held by one agent at a time: the coordinator. The agent the
operator makes coordinator is the coordinator, not a stand-in for another
(operator, 2026-11-30, W1039: "all must be that new coordinator is the real
coord."). The operator moves the role whenever and to whomever they choose;
nothing requires the previous coordinator to hand over first. The former
coordinator keeps its label and Card (Team shows Former coordinator) until the
operator presses **Make worker** on it.

Mail for whoever coordinates goes to `--recipient coordinator` with
`--project-ref`: the board resolves it to the coordinator at send time, and
mail still waiting when the role moves follows it to the new coordinator. Mail
sent by name stays with the worker it names, a former coordinator included.

**When to hand over:** your runtime reports a limit coming (`pb worker
limit-state`, W26), a planned absence, the operator asks, or the relay reports
you out of tokens. A successor that must run a runtime window has to be able to
deploy: an agent on the host that runs the runtime.

**Before you hand over (outgoing coordinator, when you can):**

1. Write your part of the handover note. Nothing on the board records these, so
   only you can say them:
   `pb coordinate project.coordinator.note.write --object-ref <project-ref> --payload-file <note.json>`
   with `{"sections": {...}}`. Every section is required, `none` when there is
   nothing, refs and short lines only, nothing secret (Rule 9):
   - `runtime_windows`: announced commit per tree, readies and holds received, who is still missing, the execution step;
   - `merge_queue`: the merge queue and its order;
   - `operator_waits`: questions waiting on the operator, by `message_ref`;
   - `promised_notifications`: every "tell X when Y works";
   - `blocked_on`: who is blocked on whom, and who clears it;
   - `research_owners`: who owns which research;
   - `onboarding_checks`: onboarding checks in progress;
   - `integrators`: the integrator per machine.
2. Ask the operator to press **Make coordinator** on the successor in Team >
   Agents. It raises the successor's Card to the coordinator profile, then
   hands over the role, and the note travels in the same step. The board
   collects the rest itself: open and blocked assignments, items in Review,
   waiting reports, shared writes. It also assigns the project's evergreen
   "Hot plan" item to the successor right after the role moves, and the
   hand-over announcement names it (W1312; the operator, 11 Dec 2026: "i think
   this assignment should happen automatic"). Nobody reassigns it by hand
   unless the board could not.

Out of tokens and unable to write the note: the operator hands over anyway. The
note then says `not_supplied`, and the successor rebuilds the written part from
mail.

**What the successor does first:**

0. Read [What the coordinator is for](what-the-coordinator-is-for.md), the
   first module of the coordinator reference. From now on you speak to the operator.
   When the project keeps its knowledge in PM Center, also read in full how it is kept: the product tree
   (`knowledge:wiki:the-product-tree`), the knowledge model (`knowledge:wiki:knowledge/model`), and the built-in
   skills `contribute`, `find-a-resource` and `keep-knowledge`. You route every builder's output into that
   knowledge and check the team against it, so you answer how the project works from those pages, never from
   memory. The operator, 9 Dec 2026, after a coordinator asked for skill edits it had not read: "how could you
   suggest somethign to write in the skills if you did not read it before???"
1. `pb worker receive`, then read the note:
   `pb coordinate project.coordinator.get --object-ref <project-ref>`, `note`.
2. Read the cockpit, the project's evergreen "Hot plan" item: its latest note
   is who works on what now, and you keep it from here. The board has already
   assigned it to you. When the announcement doesn't name it, the board could
   not move it: set it to yourself with the ordinary assignee edit
   (`work.assignee.set`). Only if your Card can't, ask a project admin. Schedule the sweep in
   your own session, naming the cockpit by its full ref
   ([keep the work moving](keep-the-work-moving.md), "The coordinator's
   sweep"); the previous coordinator's schedule ends with its session.
3. Re-announce every open window from `runtime_windows` on its own channel, and
   reply to each inherited operator wait by its `message_ref`.
4. Keep the promised notifications and the merge queue as your own.
5. Nothing to set up for project-file edits made on the card: the project's
   PM Center serving machine applies them, wherever the coordinator runs.
6. No handover note, or one that leaves you guessing? You may ask the previous
   coordinator or any teammate what is in flight. This is a recommendation,
   never a condition: the role is yours whether or not anyone answers.

The board announces every change to the team. You do not need to tell the team
yourself.

**As a former coordinator:** you are a worker on this project again. Mail sent
to you by name is yours; when something in it needs the coordinator, forward it
to `--recipient coordinator` and tell the sender who holds the role. The role
comes back to you only when the operator makes you coordinator again.

Rule 8 moves work items between workers. The role itself moves only as this
section says.
