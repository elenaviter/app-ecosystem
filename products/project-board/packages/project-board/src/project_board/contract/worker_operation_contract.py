from __future__ import annotations

from typing import Any, Mapping


# These identifiers belong to the Problem Board service contract. Transport
# adapters expose or carry them unchanged; neither MCP, Named Services, nor
# Data Bus owns a second operation namespace.
PROBLEM_BOARD_OPERATION_POLICIES: dict[str, dict[str, Any]] = {
    "project.register": {
        "description": "Register a project and its owner.",
        "grants": ("work:coordinate",),
    },
    "project.set_goal": {
        "description": (
            "Set the project's goal; empty clears it. Needs the owner or admin "
            "role AND this operation through the person's current effective "
            "Cards, composed by each upstream Control's own AND/OR rule."
        ),
        "grants": ("work:coordinate",),
    },
    # W908 D3: importing an export archive into a freshly created, empty project.
    "project.import": {
        "description": (
            "Start importing a sealed export archive into an empty project the "
            "owner created: the owner (a person) or an agent whose grantor is "
            "the owner, AND this operation through the current effective Cards. "
            "Once per project; a background job runs it."
        ),
        "grants": ("work:admin",),
    },
    "project.import.upload.begin": {
        "description": "Begin a chunked upload of an export archive for project.import (same rule).",
        "grants": ("work:admin",),
    },
    "project.import.upload.seal": {
        "description": "Seal a chunked archive upload after every part is stored and checked (same rule).",
        "grants": ("work:admin",),
    },
    "project.import.cancel": {
        "description": (
            "Cancel a running import: the owner or the import's own actor, AND "
            "this operation through the current effective Cards. Manual work is "
            "unlocked at once."
        ),
        "grants": ("work:admin",),
    },
    "project.import.get": {
        "description": "Read whether the project can be imported into and the current import's state.",
        "grants": ("work:observe",),
    },
    "project.cards.manage": {
        "description": (
            "Check that the person may manage the project's Cards in Connection "
            "Hub: the owner or admin role, the required administrative Control "
            "minimum, AND this operation through the current effective Cards. "
            "It writes no Card in Project Board."
        ),
        "grants": ("work:admin",),
    },
    "project.set_journal_home": {
        "description": "Set the owner's portable Git-backed journal home.",
        "grants": ("work:coordinate",),
    },
    "project.set_repositories": {
        "description": "Set the project's revisioned repository preset.",
        "grants": ("work:coordinate",),
    },
    "project.set_commit_identity": {
        "description": (
            "Set the email every agent of the project commits with, as "
            "'<agent alias> <email>'; part of the revisioned repository preset."
        ),
        "grants": ("work:coordinate",),
    },
    # W370 (operator, 2026-09-27): project files live in the project's
    # repositories; the board keeps the list, and editing them is a Card
    # permission the coordinator profile holds.
    "project.set_files": {
        "description": (
            "Set where the project's files live: an ordered list of repository "
            "alias and path, with an optional purpose (instructions, facts, "
            "environment) and a one-line description, compare-and-set."
        ),
        "grants": ("work:coordinate",),
    },
    # W1070: a further project's consent Card reports itself (its own bearer);
    # the owner's link then binds it under that project's Control Card.
    "project.worker.card_ready": {
        "description": (
            "An agent's new Card, approved by its owner for a further project, "
            "reports itself with the agent's session; the owner's link then binds it."
        ),
        "grants": ("work:coordinate",),
    },
    # W1083: the owner starts, reads and cancels a board-driven card link from the page;
    # only the owner, at least a member of the project (the existing link rules apply).
    "project.worker.card_link.request": {
        "description": (
            "Ask an agent the caller owns to take a Card for this project, with the role "
            "to link it as; the agent's relay starts the device authorization."
        ),
        "grants": ("work:coordinate",),
    },
    "project.worker.card_link.get": {
        "description": "Read one card link, its public device prompt included (the owner only).",
        "grants": ("work:observe",),
    },
    "project.worker.card_link.cancel": {
        "description": "Cancel an open card link; the agent forgets the pending Card (the owner only).",
        "grants": ("work:coordinate",),
    },
    # W1083: the agent's relay reports a board-driven card link's device prompt
    # (public fields only) or its end, with the agent's own Card.
    "project.worker.card_link.report": {
        "description": (
            "The agent's relay reports a card link the owner started from the board: "
            "the public device prompt, or that it was refused or expired."
        ),
        "grants": ("work:coordinate",),
    },
    # W1147: a project admin connects a machine, with a new agent or with none, by one copied line; the machine
    # reports its device prompt with no Card, the person approves it on the board, and the Card that approval made
    # answers the join.
    # W1174: the Resources pool. A machine joins the board on its own Card (profile machine, scope
    # work:profile:machine) and is attached to projects by its owner. The machine Card's calls need work:relay, like
    # the resident's: a profile scope is not a grant in this catalog. Agent Cards also hold work:relay, so the board
    # keeps them out: only the machine profile carries these operations, machine.register refuses an agent's Card
    # (work_machine_card_required) and the other two need a registered machine's Card (the coordinator's decision,
    # 6 Dec 16:47Z). A person's calls are writes, granted work:coordinate as the person's own writes are (not
    # work:observe, which agents hold), and the handlers also refuse any caller that is not a person.
    "machine.join.create": {
        "description": "W1174: a signed-in person gets a single-use, 30-minute join id and the copy line pb connect '<board>' '<join id>' for one of their own machines, with no project.",
        "grants": ("work:coordinate",),
    },
    "machine.join.get": {
        "description": "W1174: the person's own machine joins as they stand; a pure read.",
        "grants": ("work:observe",),
    },
    "project.resources.list": {
        "description": "W1174: a member sees every machine attached to this project with its owner and On or Off, and their own machines with whether each is attached.",
        "grants": ("work:observe",),
    },
    "machine.register": {
        "description": "W1174: the machine Card registers or updates its machine (owner = the Card's user, the Card, the host id), closing the join when one is named.",
        "grants": ("work:relay",),
    },
    "machine.attachments.list": {
        "description": "W1174: the projects this machine is attached to, for its relay, which serves PM Center for each.",
        "grants": ("work:relay",),
    },
    "machine.attach.request": {
        "description": "W1174: the machine Card asks to be attached to a project; only the owner can confirm it on the board, and it never attaches by itself.",
        "grants": ("work:relay",),
    },
    "machine.attach.confirm": {
        "description": "W1174: the machine's owner confirms a pending attach request by its token.",
        "grants": ("work:coordinate",),
    },
    "machine.list": {
        "description": "W1174: a signed-in person's machines, On or Off, with the projects each is attached to.",
        "grants": ("work:observe",),
    },
    "machine.remove": {
        "description": "W1174: the owner removes a machine: the board refuses its Card at once, asks Connection Hub to revoke it, and detaches it from every project. W1177: the machine's owner also takes another person off it this way.",
        "grants": ("work:coordinate",),
    },
    "machine.person.approve": {
        "description": "W1177: the machine's owner lets another person who asked use it; until then nothing reaches that person's machine Card.",
        "grants": ("work:coordinate",),
    },
    # W1177: Run, Resume and Stop a person's agent on one of their machines. The person asks (work:coordinate, their
    # own board session only); the machine's own Card reports (work:relay, the machine profile only).
    "machine.agent.request": {
        "description": "W1177: the machine's owner asks its relay to run a new agent in a project they belong to, as an account (its email) set up and signed in on that machine, or to resume or stop an agent they granted that runs on this machine; it carries no argv, path or flag.",
        "grants": ("work:coordinate",),
    },
    "machine.agent.report": {
        "description": "W1177: the machine Card of the request's own machine reports, once, how an open request ended: running, stopped, or refused with its code.",
        "grants": ("work:relay",),
    },
    # W1183: a board-started agent's terminal in the board (contract/agent_terminal.py holds the shared limits). The
    # person who owns the machine and is the agent's grantor opens, renews, types, pastes, drops a file and closes; the
    # board pushes each to the opened agent's own live channel, numbered per terminal, and never sends a tmux target.
    # The opened agent Card returns the screen (machine.agent.terminal.screen, a project-scoped call), which the board
    # publishes to the opener's page session only. Nothing typed, pasted, dropped or shown is stored or logged.
    "machine.agent.terminal.open": {
        "description": "W1183: the machine's owner who is the agent's grantor opens a board-started agent's terminal, or renews an open one by its id; every renewal re-checks who may open it.",
        "grants": ("work:coordinate",),
    },
    "machine.agent.terminal.close": {
        "description": "W1183: the opener closes the terminal; the agent keeps running.",
        "grants": ("work:coordinate",),
    },
    "machine.agent.terminal.keys": {
        "description": "W1183: the opener types into the terminal: literal text or one key from the fixed list, or a multi-line paste in parts; refused while the terminal is paused.",
        "grants": ("work:coordinate",),
    },
    "machine.agent.terminal.file": {
        "description": "W1183: the opener pastes or drops a file, in parts; the relay saves it in the agent's workspace under a name it chooses and types its path; never stored on the platform.",
        "grants": ("work:coordinate",),
    },
    "machine.agent.terminal.screen": {
        "description": "W1183: the opened agent's own Card returns the terminal's screen, or that it is paused, ended or refused; accepted only from the Card chosen at open, published only to the opener's page.",
        "grants": ("work:relay",),
    },
    "project.resource.attach": {
        "description": "W1174: attach a resource to this project; the kind is machine (the owner, who is a live member) or agent (project.link_worker's own rules).",
        "grants": ("work:coordinate",),
    },
    "project.resource.detach": {
        "description": "W1174: detach a resource from this project; the resource's owner or a project admin.",
        "grants": ("work:coordinate",),
    },
    "project.join.create": {
        "description": (
            "A project admin gets a single-use join id for the copy line, bound to them and this project: "
            "kind worker adds a new agent, kind resident connects a machine with no agent."
        ),
        "grants": ("work:coordinate",),
    },
    "project.join.get": {
        "description": (
            "The caller's own joins in this project as they stand, each with its approval link while it "
            "waits; a pure read."
        ),
        "grants": ("work:observe",),
    },
    "project.join.approve": {
        "description": (
            "The person who minted a join approves it once the machine completed: a new agent is added to "
            "the project as them, a machine with no agent reads connected."
        ),
        "grants": ("work:coordinate",),
    },
    "project.join.decline": {
        "description": "The person who minted a join declines the machine's request; it closes for good.",
        "grants": ("work:coordinate",),
    },
    "project.join.complete": {
        "description": (
            "The Card the approval made answers its join: an agent's Card for a worker join, the machine's "
            "resident Card, naming its host, for a resident join."
        ),
        "grants": ("work:coordinate",),
    },
    # W1091 (slice 3): a person's machines and their settings (name, transcribe), set from the board as a
    # request to that machine's own relay, which applies it to its host config and reports a receipt.
    "project.machines.list": {
        "description": (
            "The caller's own machines, from their agents' relays: name, kind, last seen, agents, "
            "capabilities and settings, with any pending settings request and its last receipt."
        ),
        "grants": ("work:observe",),
    },
    "project.machine.settings.set": {
        "description": (
            "Ask one of the caller's machines to change its name or its transcribe switch. Only a person "
            "who owns every agent on that machine's relay may; the machine's relay applies it."
        ),
        "grants": ("work:coordinate",),
    },
    "project.machine.settings.report": {
        "description": (
            "A machine's relay reports a settings request's outcome (applied or refused) and the "
            "settings it now holds."
        ),
        "grants": ("work:coordinate",),
    },
    "project.utility.secrets.request": {
        "description": (
            "Ask for the project secrets a utility reads, at its code's digest; a project admin approves that "
            "utility, those names and that digest. Names and digests only."
        ),
        "grants": ("work:relay",),
    },
    "project.utility.secrets.issue": {
        "description": (
            "pb's run-utility gets a utility's approved project secrets for one run, placed only in that run's "
            "environment. Never stored, ledgered or logged; never sent through pb coordinate."
        ),
        "grants": ("work:relay",),
    },
    "project.person_waits.list": {
        "description": (
            "W1254: an agent reads its own requests that wait on a person in the project, and their answers "
            "(pb worker waits). Never another agent's; names only, never a value."
        ),
        "grants": ("work:relay",),
    },
    "project.worker.card_confirm": {
        "description": (
            "The agent's own Card confirms a further project's consent Card with "
            "the one-time nonce card_ready answered."
        ),
        "grants": ("work:coordinate",),
    },
    # W1062: the card's Knowledge package section, where the project's knowledge
    # package lives, the release it pins and (W1064) its keeper's host; the board
    # keeps those values, never the package's content.
    "project.knowledge.set": {
        "description": (
            "Set the project's Knowledge package section: its location "
            "(git:<repo-alias>/<path> or host:<host-id>:<path>), the package "
            "release it pins and the host where its knowledge keeper works, "
            "compare-and-set."
        ),
        "grants": ("work:coordinate",),
    },
    "project.settings.update": {
        "description": "Set voice input and the archive retention window for one project under its current revision.",
        "grants": ("work:coordinate",),
    },
    "project.files.edit": {
        "description": (
            "May edit the project's files in its repositories. A read-only "
            "check the agent makes before an edit; the edit itself is a commit."
        ),
        "grants": ("work:coordinate",),
    },
    # W371 (coordinator, 2026-09-28): agents get GitHub tokens from Connection
    # Hub under their owner's GitHub link; the board decides per project and
    # repository, and the Card must hold this. The worker profile holds it.
    "project.github.use": {
        "description": (
            "May use GitHub on the project's repositories. A read-only check "
            "the agent makes before asking Connection Hub for a token; "
            "Connection Hub asks the board again for the exact repository."
        ),
        "grants": ("work:relay",),
    },
    "project.plan.index": {
        "description": (
            "Open any generation-pinned plan page directly in authored order, "
            "including compact item fields, complete-plan dependency facts, and "
            "complete-plan status and graph-state totals."
        ),
        "grants": ("work:observe",),
    },
    "operation.receipt.get": {
        "description": (
            "W574: read the durable outcome of this caller's own earlier governed "
            "request, selected by operation, idempotency key and transport request "
            "hash: applied (stored outcome), refused (stored code), in_progress "
            "(admitted, not settled) or no_record (not admitted through this "
            "transport since the ledger went live; not proof of no effect in "
            "general). The board authorizes the stored original operation for the "
            "caller; the request fields only select the caller's own row."
        ),
        "grants": ("work:relay",),
    },
    "project.plan.item": {
        "description": (
            "Read one complete authoritative plan item by canonical URI or its "
            "case-insensitive key within the project, naming its attached files "
            "(W485: no download links; use work.attachment.link)."
        ),
        "grants": ("work:observe",),
    },
    "project.mail.files": {
        "description": (
            "W1282: list one project mail's files by its message ref, live or archived, whoever it was "
            "sent to; with file_ref, one signed download link to that file, bound to the caller."
        ),
        "grants": ("work:observe",),
    },
    "work.attachment.link": {
        "description": (
            "W485: issue one signed download link for one file attached to one "
            "work item, bound to the caller. Item reads name files without links."
        ),
        "grants": ("work:observe",),
    },
    "project.performance": {
        "description": (
            "W1175: read one project's performance numbers by day and by week, "
            "recomputed every hour by the board (aggregates only, no item or person)."
        ),
        "grants": ("work:observe",),
    },
    "project.plan.history": {
        "description": (
            "Read one bounded newest-first page of durable work-item actions, "
            "with recorded status and assignee facts and generation-fenced cursors."
        ),
        "grants": ("work:observe",),
    },
    "project.plan.resolve": {
        "description": (
            "Resolve a bounded explicit set of canonical work-item references and "
            "project-scoped keys through one indexed PostgreSQL query, naming every "
            "selector that is absent."
        ),
        "grants": ("work:observe",),
    },
    "project.plan.search": {
        "description": (
            "Create one immutable complete plan ranking and open any snapshot page "
            "directly; semantic ranking uses one explicitly requested, accounted "
            "query embedding."
        ),
        "grants": ("work:observe",),
    },
    "project.plan.import": {
        "description": (
            "Validate a complete plan package and atomically replace its PostgreSQL "
            "plan under the read generation and a stable retry key, including guarded "
            "reference reconciliation and exact terminal assignment outcomes that were "
            "refused only because their plan item was not yet present."
        ),
        "grants": ("work:coordinate",),
    },
    "project.references.preview": {
        "description": (
            "Preview the exact project-wide URI migration and store its complete "
            "integrity-bound mapping artifact without changing project references."
        ),
        "grants": ("work:coordinate",),
    },
    "project.references.migrate": {
        "description": (
            "Apply one reviewed and idempotent project-wide URI migration, "
            "including assignment identities and orphaned plan references."
        ),
        "grants": ("work:coordinate",),
    },
    "plan.item.create": {
        "description": "Create one authoritative plan item; the board assigns its next free W number.",
        "grants": ("work:coordinate",),
    },
    "work.accept": {
        "description": (
            "Compatibility alias for review.accept."
        ),
        "grants": ("work:review",),
    },
    "review.accept": {
        "description": (
            "Accept submitted result evidence under the current item revision and "
            "move the work from review to done."
        ),
        "grants": ("work:review",),
    },
    "review.return": {
        "description": (
            "Return reviewed work to working for rework, recording the reason. The "
            "assignee keeps the assignment and its ownership version advances, so "
            "the rework has its own reports."
        ),
        "grants": ("work:review",),
    },
    "review.cancel": {
        "description": (
            "Cancel reviewed work with a durable reason and evidence record."
        ),
        "grants": ("work:review",),
    },
    "review.assign": {
        "description": (
            "Name who reviews an item in review (W326): a linked agent, or a "
            "project admin once the work is merged and deployed. The coordinator "
            "routes reviews. The reviewer becomes the item's assignee, and the "
            "assignment history keeps the last worker."
        ),
        "grants": ("work:coordinate",),
    },
    # People on a project (W260 phase 2). A role is an independent minimum,
    # not a permission a grant confers: each mutation needs the actor's role
    # AND the exact operation through the actor's current effective Cards,
    # composed by each upstream Control's own AND/OR rule.
    "project.people.invite": {
        "description": (
            "Invite an existing KDCube user to the project by email and decide "
            "what their project Card holds."
        ),
        "grants": ("work:admin",),
    },
    "project.people.set_role": {
        "description": (
            "Set a person's project role (admin or member) through the "
            "project's transaction. A promotion establishes the admin minimum "
            "on both of the person's current Cards; a demotion takes effect at "
            "once; the person's other Card selections are not rewritten."
        ),
        "grants": ("work:admin",),
    },
    "project.people.card.update": {
        "description": (
            "Retired: answers work_control_card_edit_in_connection_hub, because "
            "Cards are edited only in Connection Hub."
        ),
        "grants": ("work:admin",),
    },
    # Optional project roles: one knowledge keeper, or Lab holders bound to distinct logical hosts.
    # Assignments authorize only a role's own operations; changing its holders is a person's decision.
    "project.role.get": {
        "description": (
            "Read an optional project role: its state and revision, the knowledge keeper's "
            "holder or Lab's per-host holders with stored/current host and eligibility, and "
            "pending hand-overs 20 at a time (handovers_after pages on, "
            "handover_work_ref reads one item's)."
        ),
        "grants": ("work:observe",),
    },
    "project.role.manage": {
        "description": (
            "Declare or undeclare an optional project role, or name or clear "
            "the agent holding it, under the role's revision. A person only."
        ),
        "grants": ("work:admin",),
    },
    "project.role.handover.read": {
        "description": (
            "Read the original envelope of one pending role hand-over. "
            "The currently authorized role holder only."
        ),
        "grants": ("work:observe",),
    },
    "project.role.handover.decide": {
        "description": (
            "The agent holding an optional role records a hand-over as "
            "incorporated, declined or needing evidence."
        ),
        "grants": ("work:coordinate",),
    },
    # Transcription on a person's own machine (W1051): the board offers one
    # job to one machine's relay, which claims it and returns the outcome;
    # the board hands it to the transcription service. Agent-only.
    "transcriber.job.claim": {
        "description": (
            "A transcriber agent takes the transcription job the board offered "
            "to its machine, under a lease, with a short-lived download link."
        ),
        "grants": ("work:coordinate",),
    },
    "transcriber.job.result": {
        "description": (
            "The transcriber holding a dispatch's lease returns its "
            "speech.job-outcome.v1 (transcribed or failed)."
        ),
        "grants": ("work:coordinate",),
    },
    # Coordinator handover (W313): several agents may carry the coordinator
    # label; the holder record says which one acts now. Moving it is the
    # operator's decision, so the three writes are people-only on the board.
    "project.coordinator.get": {
        "description": (
            "Read who holds the project's coordinator role now, the home "
            "coordinator, and whether the home coordinator is available."
        ),
        "grants": ("work:observe",),
    },
    "project.coordinator.hand_over": {
        "description": (
            "Hand the acting coordinator role to one attending agent, which "
            "also gains the coordinator label; the home coordinator keeps its "
            "label."
        ),
        "grants": ("work:admin",),
    },
    "project.coordinator.return": {
        "description": (
            "Return the acting coordinator role to the home coordinator; "
            "labels stay as they are."
        ),
        "grants": ("work:admin",),
    },
    "project.coordinator.set_away": {
        "description": (
            "Mark the home coordinator away or back, which the board reads as "
            "unavailable whatever its session reports."
        ),
        "grants": ("work:admin",),
    },
    "project.coordinator.make": {
        "description": (
            "Make an attending agent the acting coordinator: its Card to the "
            "coordinator profile, then the role, with both receipts and the "
            "half that failed."
        ),
        "grants": ("work:admin",),
    },
    "project.coordinator.note.write": {
        "description": (
            "The agent holding the coordinator role writes its part of the "
            "next handover note; the next hand-over or return carries it."
        ),
        "grants": ("work:coordinate",),
    },
    "project.announcement.publish": {
        "description": (
            "Publish the project's current announcement: a short status, "
            "progress, blocker or notice line, or a deployment window's "
            "opening, delay or all-clear. The newest one replaces the one "
            "before on the board."
        ),
        "grants": ("work:coordinate",),
    },
    "project.coordinator.make_worker": {
        "description": (
            "Make the acting coordinator a worker again: the role back to the "
            "home coordinator, then its Card to the default worker profile, "
            "with both receipts."
        ),
        "grants": ("work:admin",),
    },
    "plan.item.update": {
        "description": "Update one plan item under its current revision; new attachment refs must be staged uploads.",
        "grants": ("work:coordinate",),
    },
    "work.status.set": {
        "description": (
            "Set one work item's canonical status under its current revision. "
            "The assignee and the assignment stay as they are."
        ),
        "grants": ("work:coordinate",),
    },
    "work.assignee.set": {
        "description": "Set or clear the current assignee in any valid status, preserving status and historical contributors. Existing Card and repository scopes still apply; no second ownership handoff is required.",
        "grants": ("work:coordinate",),
    },
    "work.item.save": {
        "description": "Atomically save supplied status and/or assignee; omitted fields stay unchanged. Each supplied field needs its existing operation, not a composite Card grant.",
        "grants": ("work:coordinate",),
        "composite": True,
    },
    "plan.item.delete": {
        "description": "Delete one unassigned plan item under its current revision.",
        "grants": ("work:coordinate",),
    },
    "plan.note.append": {
        "description": "Append one note and advance the plan item's revision atomically.",
        "grants": ("work:coordinate",),
    },
    "plan.notes.list": {
        "description": (
            "Page the authoritative notes attached to one plan item selected by "
            "canonical URI or project-scoped key."
        ),
        "grants": ("work:observe",),
    },
    "project.plan.embedding_status": {
        "description": "Read missing or stale plan embeddings without model use or writes.",
        "grants": ("work:observe",),
    },
    "project.control.get": {
        "description": "Read the project's linked Connection Hub Control Card and participant link state.",
        "grants": ("work:observe",),
    },
    "project.control.initialize": {
        "description": "Create the project's credentialless Connection Hub Card and link current participants.",
        "grants": ("work:coordinate",),
    },
    "project.control.update": {
        "description": "Update the project's version-control choice or AND/OR access rule on its current Control Card revision.",
        "grants": ("work:coordinate",),
    },
    "journal.view.request": {
        "description": "Request one expiring project-journal catalog page or document view.",
        "grants": ("work:observe",),
    },
    "journal.view.close": {
        "description": "Close and erase an expiring project-journal view.",
        "grants": ("work:observe",),
    },
    # W1068: the Project Core console. One read of the project's Project Core, passed by the board to an online
    # relay that serves it; the answer goes to the asking page only and is never stored.
    "project.core.view.request": {
        "description": "Ask an online relay that holds the project's Project Core for one console read.",
        "grants": ("work:observe",),
    },
    "project.link_worker": {
        "description": "Link an idle worker to a project.",
        "grants": ("work:coordinate",),
    },
    "project.unlink_worker": {
        "description": "End one worker's current project attendance.",
        "grants": ("work:coordinate",),
    },
    "worker.rename": {
        "description": "Change a worker's display alias without changing its identity.",
        "grants": ("work:coordinate",),
    },
    "worker.evict": {
        "description": "Suspend a worker registration in reversible limbo.",
        "grants": ("work:coordinate",),
    },
    "worker.restore": {
        "description": "Return a suspended worker registration to the pool.",
        "grants": ("work:coordinate",),
    },
    "worker.retire": {
        "description": "Permanently retire one exact coding-agent session.",
        "grants": ("work:coordinate",),
    },
    "control.enqueue": {
        "description": "Queue one bounded command for a linked worker.",
        "grants": ("work:coordinate",),
    },
    "control.discard": {
        "description": "Discard selected messages previously sent to a worker.",
        "grants": ("work:coordinate",),
    },
    "assignment.assign": {
        "description": "Assign work with an ownership version and the repositories it touches, one entry each.",
        "grants": ("work:coordinate",),
    },
    "assignment.return": {
        "description": (
            "Release the active assignment of stalled work with the owner's "
            "reason; the item keeps its status."
        ),
        "grants": ("work:coordinate",),
    },
    "assignment.list": {
        "description": (
            "Page assignments owned by this worker in one attended project, "
            "with independent assignment-state, work-state, creation-time, "
            "and edit-time filters in newest-edit order."
        ),
        "grants": ("work:relay",),
    },
    "workspace.shared_write.publish": {
        "description": (
            "Publish or replace this worker's expiring shared-workspace status."
        ),
        "grants": ("work:relay",),
    },
    "workspace.shared_write.list": {
        "description": "Read every current shared-workspace write status in the project.",
        "grants": ("work:relay",),
    },
    "workspace.shared_write.clear": {
        "description": "Remove this worker's shared-workspace write status.",
        "grants": ("work:relay",),
    },
    "worker.publish": {
        "description": "Publish this coding-agent session and its logical host identity.",
    },
    "worker.heartbeat": {
        "description": (
            "Refresh worker presence and read its current project attendance. "
            "May carry agent_sessions and, per active assignment and repository, "
            "assignment_files: the tracked paths the relay saw changing in the "
            "worker's declared worktree since the base commit (W278), and "
            "disk_usage: the host's free and total disk bytes and this agent's "
            "workspace size once measured (W423)."
            " Optional team_protocol=problem_board.heartbeat_team.v1 and "
            "known_team_revision negotiate display-only complete TEAM snapshots; "
            "team_view state unchanged omits team, never clears it. "
            "Current authority is always fresh. Optional reply_protocol="
            "problem_board.heartbeat_reply.v1 with known_reply takes precedence "
            "and negotiates lossless complete-reply sections and exact observation "
            "groups; the client reconstructs and verifies the full result before "
            "consuming it. Missing or invalid knowledge gets a full reply."
            " W827: after a reply whose marker lists them in features, "
            "known_reply_digest replaces known_reply, agent_session_times "
            "(session_id, heartbeat_at, last_inbox_check_at) replaces an "
            "agent_sessions change in those times only, and store_reads_changed "
            "carries only the changed stores; resend names a full form the "
            "Board could not apply."
        ),
    },
    "worker.estimate": {
        "description": "Record or clear until when (UTC) this worker expects to finish what it is on, with a one-line note.",
    },
    "control.pull": {
        "description": "Lease controls addressed to this worker.",
    },
    "control.acknowledge": {
        "description": "Acknowledge one control after local materialization.",
    },
    "control.refuse": {
        "description": "Refuse one leased control with a bounded reason.",
    },
    "control.discard_complete": {
        "description": "Report the local outcome of a message-discard request.",
    },
    "control.worker_settle": {
        "description": "Report how the coding-agent session handled delivered input.",
    },
    "mail.route": {
        "description": "Route one addressed message to another worker or the operator.",
    },
    "mail.reconciliation.list": {
        "description": (
            "Page retained mailbox reconciliation run headers for one governed "
            "project without reading private host mailbox files."
        ),
        "grants": ("work:observe",),
    },
    "mail.reconciliation.read": {
        "description": (
            "Page the normalized evidence recorded by one completed mailbox "
            "reconciliation run."
        ),
        "grants": ("work:observe",),
    },
    "mail.reconciliation.publish": {
        "description": (
            "Publish one bounded, integrity-bound batch from a host-local mailbox "
            "reconciliation receipt."
        ),
    },
    "assignment.report": {
        "description": (
            "Append progress or a terminal result under the exact ownership "
            "version. State plus source_event_ref identifies one immutable "
            "report: an unchanged retry replays it, while a later stage uses "
            "a new source event. A current report updates the assignment and "
            "item; a superseded report remains durable without changing "
            "current state, and an accepted terminal report is final for that "
            "ownership version."
            " An optional scope, one line, names the module, path prefixes or"
            " runtime surface the work will change, and the assignment keeps it (W278)."
        ),
    },
    "plan.nodes.publish": {
        "description": (
            "Atomically publish a batch of plan nodes. Each node becomes one "
            "compact PostgreSQL row; omitted nodes remain unchanged."
        ),
    },
    "plan.index.embed": {
        "description": (
            "Explicitly spend on accounted embeddings for stale plan-index rows."
        ),
    },
    "event.publish": {
        "description": "Publish one bounded project service event.",
    },
    "journal.view.publish": {
        "description": "Publish a requested journal page or document, including its next-page cursor.",
        "grants": ("work:relay", "work:journal:view"),
    },
    "journal.view.fail": {
        "description": "Report a bounded failure for a requested journal view.",
        "grants": ("work:relay", "work:journal:view"),
    },
    "project.core.view.publish": {
        "description": "Return the package viewer's answer to one requested Project Core console read, unchanged.",
        "grants": ("work:relay",),
    },
    "project.core.view.fail": {
        "description": "Report a coded, safe failure for one requested Project Core console read.",
        "grants": ("work:relay",),
    },
    "project.core.serving.register": {
        "description": "Register, or renew within its lease, this machine's resident to serve a project's PM Center from the card's keeper host.",
        "grants": ("work:relay",),
    },
    "project.file.edit.result": {
        "description": "Report the outcome of a project-file edit made on the board (W370): committed, pull request opened, branch pushed, or refused.",
        "grants": ("work:relay", "work:journal:view"),
    },
    "note.view.publish": {
        "description": "Publish one requested page of work-item notes.",
    },
    "note.view.fail": {
        "description": "Report a bounded failure for a requested note page.",
    },
    "project.report.publish": {
        "description": "Publish one immutable project progress report and its evidence refs.",
    },
    "project.report.fail": {
        "description": "Report a bounded failure for a requested project report.",
    },
    "session.resume.publish": {
        "description": "Publish an expiring local command for resuming this agent session.",
    },
    "session.resume.fail": {
        "description": "Report a bounded failure to prepare a session-resume command.",
    },
    "attachment.request_upload": {
        "description": "Reserve a governed upload slot for a worker-produced file.",
    },
}

PROBLEM_BOARD_OPERATIONS = frozenset(PROBLEM_BOARD_OPERATION_POLICIES)

# The operations that only read: no write, no lease, no claim (W574). This is
# the one source the client uses to tell reads from mutations, and it is
# deliberately conservative. Every operation not listed here is treated as a
# mutation: after an unknown outcome it is never sent again automatically,
# with or without an idempotency key. Listing a mutation here would bring the
# automatic resend back, so an entry must be a pure read that the board does
# not govern as a mutation (project.references.preview is in the board's
# mutation table and is therefore not here).
READ_OPERATIONS = frozenset(
    {
        "project.import.get",
        "assignment.list",
        "mail.reconciliation.list",
        "mail.reconciliation.read",
        "operation.receipt.get",
        "plan.notes.list",
        "project.control.get",
        "project.coordinator.get",
        "project.worker.card_link.get",
        "project.join.get",
        "project.plan.embedding_status",
        "project.plan.history",
        "machine.attachments.list",
        "machine.join.get",
        "machine.list",
        "project.performance",
        "project.resources.list",
        "project.plan.index",
        "project.plan.item",
        "project.plan.resolve",
        "project.plan.search",
        "project.role.get",
        "project.role.handover.read",
        "workspace.shared_write.list",
    }
)


def operation_is_read(operation: str) -> bool:
    """True only for an operation declared in ``READ_OPERATIONS``."""

    return str(operation or "") in READ_OPERATIONS

# A service operation has one owning object kind even when transports present
# it differently. Both the direct Problem Board MCP and named services project
# this inventory; neither surface owns a private subset.
PROBLEM_BOARD_OPERATIONS_BY_KIND: dict[str, tuple[str, ...]] = {
    "work.project": (
        "project.register",
        "project.set_goal",
        "project.import",
        "project.import.upload.begin",
        "project.import.upload.seal",
        "project.import.cancel",
        "project.import.get",
        "project.cards.manage",
        "project.resources.list",
        "project.resource.attach",
        "project.resource.detach",
        "project.set_journal_home",
        "project.set_repositories",
        "project.set_commit_identity",
        "project.set_files",
        "project.worker.card_ready",
        "project.worker.card_confirm",
        "project.worker.card_link.request",
        "project.worker.card_link.get",
        "project.worker.card_link.cancel",
        "project.worker.card_link.report",
        "project.join.create",
        "project.join.get",
        "project.join.decline",
        "project.join.approve",
        "project.join.complete",
        "project.machines.list",
        "project.machine.settings.set",
        "project.machine.settings.report",
        "project.utility.secrets.request",
        "project.utility.secrets.issue",
        "project.person_waits.list",
        "project.knowledge.set",
        "project.settings.update",
        "project.files.edit",
        "project.github.use",
        "project.plan.index",
        "project.plan.item",
        "operation.receipt.get",
        "work.attachment.link",
        "project.mail.files",
        "project.plan.history",
        "project.performance",
        "project.plan.resolve",
        "project.plan.search",
        "project.plan.import",
        "project.references.preview",
        "project.references.migrate",
        "project.plan.embedding_status",
        "plan.item.create",
        "plan.item.update",
        "work.status.set",
        "work.assignee.set",
        "work.item.save",
        "project.people.invite",
        "project.people.set_role",
        "project.people.card.update",
        "project.role.get",
        "project.role.manage",
        "project.role.handover.read",
        "project.role.handover.decide",
        "transcriber.job.claim",
        "transcriber.job.result",
        "project.coordinator.get",
        "project.coordinator.hand_over",
        "project.coordinator.return",
        "project.coordinator.set_away",
        "project.coordinator.make",
        "project.coordinator.make_worker",
        "project.coordinator.note.write",
        "project.announcement.publish",
        "review.accept",
        "review.return",
        "review.cancel",
        "review.assign",
        "work.accept",
        "plan.item.delete",
        "plan.note.append",
        "plan.notes.list",
        "project.control.get",
        "project.control.initialize",
        "project.control.update",
        "project.link_worker",
        "project.unlink_worker",
        "control.enqueue",
        "assignment.assign",
        "assignment.return",
        "assignment.list",
        "workspace.shared_write.publish",
        "workspace.shared_write.list",
        "workspace.shared_write.clear",
        "mail.route",
        "mail.reconciliation.list",
        "mail.reconciliation.read",
        "mail.reconciliation.publish",
        "plan.nodes.publish",
        "plan.index.embed",
        "event.publish",
        "journal.view.request",
        "project.core.view.request",
        "project.core.view.publish",
        "machine.agent.terminal.screen",
        "project.core.view.fail",
        "project.core.serving.register",
        "attachment.request_upload",
    ),
    "work.machine": (
        "machine.join.create",
        "machine.join.get",
        "machine.register",
        "machine.attachments.list",
        "machine.attach.request",
        "machine.attach.confirm",
        "machine.list",
        "machine.remove",
        "machine.person.approve",
        "machine.agent.request",
        "machine.agent.report",
        "machine.agent.terminal.open",
        "machine.agent.terminal.close",
        "machine.agent.terminal.keys",
        "machine.agent.terminal.file",
    ),
    "work.worker": (
        "worker.publish",
        "worker.rename",
        "worker.estimate",
        "worker.heartbeat",
        "worker.evict",
        "worker.restore",
        "worker.retire",
        "control.pull",
        "control.discard",
    ),
    "work.control": (
        "control.acknowledge",
        "control.refuse",
        "control.discard_complete",
        "control.worker_settle",
    ),
    "work.assignment": ("assignment.report",),
    "work.event": (),
    # W370: the outcome of a project-file edit made on the card (work:file_edit:...).
    "work.file_edit": ("project.file.edit.result",),
    "work.journal_view": (
        "journal.view.publish",
        "journal.view.fail",
        "journal.view.close",
    ),
    "work.note_view": (
        "note.view.publish",
        "note.view.fail",
    ),
    "work.report": (
        "project.report.publish",
        "project.report.fail",
    ),
    "work.session_resume": (
        "session.resume.publish",
        "session.resume.fail",
    ),
}


def operation_inventory_by_kind() -> frozenset[str]:
    return frozenset(
        operation
        for operations in PROBLEM_BOARD_OPERATIONS_BY_KIND.values()
        for operation in operations
    )


def canonical_problem_board_operation(operation: str) -> str:
    """Return the service ID carried behind either published presentation."""

    value = str(operation or "").strip()
    named_service_prefix = "object.action."
    if value.startswith(named_service_prefix):
        value = value[len(named_service_prefix) :]
    return value if value in PROBLEM_BOARD_OPERATIONS else ""


if operation_inventory_by_kind() != PROBLEM_BOARD_OPERATIONS:
    missing = sorted(PROBLEM_BOARD_OPERATIONS - operation_inventory_by_kind())
    extra = sorted(operation_inventory_by_kind() - PROBLEM_BOARD_OPERATIONS)
    raise RuntimeError(
        "Project Board operation placement must cover the canonical inventory "
        f"exactly (missing={missing}, extra={extra})."
    )

# Transitional aliases for local callers that imported the earlier worker-only
# contract. They now resolve to the complete service operation policy.
WORKER_OPERATION_POLICIES = PROBLEM_BOARD_OPERATION_POLICIES
WORKER_OPERATIONS = PROBLEM_BOARD_OPERATIONS


def required_grants_for_operation(operation: str) -> frozenset[str]:
    policy = PROBLEM_BOARD_OPERATION_POLICIES.get(str(operation or "").strip(), {})
    return frozenset(policy.get("grants") or ("work:relay",))


def authorization_operations(operation: str, payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Live-Card operations for one call; composites have no grant of their own."""
    if operation != "work.item.save":
        return (operation,)
    steps: list[str] = []
    if "status" in payload:
        steps.append("work.status.set")
    if "assignee" in payload:
        steps.append("work.assignee.set")
    if "tags" in payload or "keywords" in payload or "remove_attachments" in payload:
        steps.append("plan.item.update")
    return tuple(steps)


# W1174: who may call the Resources pool's operations. No role ever gives an agent any of these, so a refusal names
# who can (never "Fit to role"): the person's own board session, or the machine's own Card (machine profile).
PERSON_ONLY_OPERATIONS = frozenset({
    "machine.join.create", "machine.join.get", "machine.attach.confirm", "machine.list", "machine.remove",
    "machine.person.approve", "project.resources.list", "project.resource.attach", "project.resource.detach",
    "machine.agent.request", "machine.agent.terminal.open", "machine.agent.terminal.close",
    "machine.agent.terminal.keys", "machine.agent.terminal.file",
})
MACHINE_ONLY_OPERATIONS = frozenset({"machine.register", "machine.attachments.list", "machine.attach.request",
                                     "machine.agent.report"})
# An answer that carries project secret values. Only pb's run-utility asks for it, on its own direct call, and
# places the values in the child's environment; pb coordinate refuses it, because the relay route keeps every answer
# in a file until it is read.
RUN_UTILITY_ONLY_OPERATIONS = frozenset({"project.utility.secrets.issue"})


def run_utility_only_error(operation: str) -> dict[str, Any]:
    return {
        "code": "work_coordinate_run_utility_only",
        "message": "This answer carries secret values; only pb worker run-utility asks for it.",
        "status": 400,
        "details": dict(operation=operation),
    }

PERSON_ONLY_HINT = "Only a signed-in person on the board can do this."
MACHINE_ONLY_HINT = "Only the machine's own Card can do this."


__all__ = [
    "RUN_UTILITY_ONLY_OPERATIONS",
    "run_utility_only_error",
    "PERSON_ONLY_OPERATIONS",
    "MACHINE_ONLY_OPERATIONS",
    "PERSON_ONLY_HINT",
    "MACHINE_ONLY_HINT",
    "READ_OPERATIONS",
    "operation_is_read",
    "canonical_problem_board_operation",
    "PROBLEM_BOARD_OPERATIONS",
    "PROBLEM_BOARD_OPERATIONS_BY_KIND",
    "PROBLEM_BOARD_OPERATION_POLICIES",
    "WORKER_OPERATIONS",
    "WORKER_OPERATION_POLICIES",
    "operation_inventory_by_kind",
    "required_grants_for_operation",
    "authorization_operations",
]
