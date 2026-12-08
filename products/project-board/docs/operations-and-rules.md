---
id: project-board-operations-and-rules
title: Operations And Rules
summary: For every Project Board operation, what decides it for a person (their Card, membership or a stated identity rule) and its business rules, generated from the board's own tables.
tags:
  - project-board
  - authorization
  - operations
  - cards
keywords:
  - identity rules
  - business rules
  - project Card
  - membership
  - generated
see_also:
  - ./operations-by-actor.md
  - ./cards.md
---

# Operations And Rules

Generated from the Project Board app: the delegated catalog, `services/operation_rules.py`
and `services/identity_rules.py`. Do not edit this page; change those sources and run
`scripts/generate_operation_rules_page.py`. A test fails when the two differ.

Project mutations require the applicable role AND current effective Card authority.
For a person, resolve project Control -> person Control -> My Card using the
conjunction defined by each upstream Control (AND/OR). Owner and admin roles bypass neither requirement.
Do not turn OR into a blanket requirement that every raw personal tick be present in both Cards.
The required administrative Control minimum remains a separate predicate.
Agent channels keep their separately stated Card contracts, including explicit raw-Card checks.
Identity, business, ownership and revision rules are additional vetoes.
Membership-scoped reads and global lifecycle or bootstrap boundaries keep their
separately stated contracts; no ordinary mutation gains authority from a missing Card.
Which actor should hold each operation is in [Operations By Actor](operations-by-actor.md).

## Identity rules

| Rule id | Rule |
| --- | --- |
| `own_card_is_its_persons` | A person's own My Card is managed only by that person: the Reset on their own row in Team resets their own Card, never another person's, and an agent never does it. |
| `role_holder_decides_handovers` | The agent holding an optional project role, such as the knowledge keeper, decides the hand-overs mailed to that role; a person never does, and holding the role is a condition on the operation, never authority by itself. |
| `project_membership` | A person on the project reads it: the plan, items, notes, reports, people, workers, the board and the timeline. Membership scopes a person to a project; it is not an operation on a Card. |
| `operator_inbox_people_only` | The operator inbox is for people: its threads, replies, read state and worker directory are read and written by a signed-in person on the project (not an older read-only viewer), never by an agent. |
| `private_thread` | A thread its person made private is visible only to that person, the timeline included. |
| `person_views_people_only` | The views the board opens on a person's screen (a project report, a note view, a session-resume view, a command to the local plan host) are requested and managed by a signed-in person on the project; agents publish them. |
| `project_admin_by_role` | An owner or admin role is the minimum for project administration. The applicable operation must also pass the current effective Card hierarchy using each upstream Control's conjunction; the role is not a bypass. Connection Hub remains the only Card editor. |
| `project_owner_is_a_person` | A project is registered by, and owned by, a signed-in person. |
| `owner_exempt_from_card` | Retired historical exception: the owner has no ordinary project-mutation bypass. Their role AND current effective Card hierarchy must permit the applicable operation. Bootstrap and recovery do not silently grant ordinary mutation authority. |
| `one_owner` | Every project has exactly one owner, its owner_principal_key, and the owner is an admin. The owner's role does not change and the owner is not removed, so an admin always remains; ownership moves only by transfer to another admin, in one transaction. A project without exactly one owner refuses its own membership and ownership writes (project_owner_invalid). |
| `own_role` | A person does not change their own project role. |
| `worker_pool_is_its_grantors` | A worker belongs to the pool of the person who authorized it; another person reaches it only through a share or a project it is linked to. |
| `shared_write_agents_only` | Shared workspace writes are made by agents, each as itself. |
| `coordinator_publishes_reports` | A project report is published, or failed, by the project's coordinator. |
| `attachment_upload_people_only` | Attachments are staged by a signed-in person. |
| `project_file_edits_people_only` | A listed project-file edit on the board is requested by a signed-in person on the project; the coordinator writes the file through its own relay. The person still needs the applicable role AND current effective Card hierarchy for each requested operation. |

## Operations a Card holds

| Operation | Group | Permission | For a person | Business rules |
| --- | --- | --- | --- | --- |
| `project.set_goal` | project | `work:coordinate` | Role AND current effective Card hierarchy | An owner/admin role AND current effective Card hierarchy; empty clears the goal. |
| `project.import` | project | `work:admin` | Role AND current effective Card hierarchy | The project's owner (a person) or an agent whose grantor is the owner, AND project.import on the current Card hierarchy (W908 D3). Only into a ready, empty project, once; refused while another import runs. |
| `project.import.upload.begin` | project | `work:admin` | Role AND current effective Card hierarchy | As project.import: the owner, or an agent whose grantor is the owner, AND project.import on the current Card hierarchy (W908 D3). The server mints the upload; the cap is the board's archive limit. |
| `project.import.upload.seal` | project | `work:admin` | Role AND current effective Card hierarchy | As project.import (W908 D3). Every part read back and the whole archive hash checked; then the upload cannot change. |
| `project.import.cancel` | project | `work:admin` | Role AND current effective Card hierarchy | The project's owner or the import's own actor, AND project.import.cancel on the current Card hierarchy (W908 D3). Unlocks manual work at once. |
| `project.import.get` | project | `work:observe` | Membership (`project_membership`) | Whether the project can be imported into and the current import's public state (W908 D3). |
| `project.cards.manage` | people | `work:admin` | Role AND current effective Card hierarchy | A person with the owner/admin role AND current effective Card hierarchy. No person's role preset ticks it. Checks authority for Connection Hub management, never writes a Card in Project Board. Retired project.people.card.update remains retired. |
| `project.register` | project | `work:coordinate` | Identity rule `project_owner_is_a_person` | The signed-in person who registers a project is its owner and first admin. A new project is retained if Card initialization fails: work_project_cards_initialization_unavailable (503) names the incomplete step and unconfirmed cutover. This failure is not retryable by repeating registration; recovery requires explicit Card-initialization authority. No rollback, automatic reseed or legacy mutation authority is implied. Re-registering an existing project does not initialize its Cards. |
| `project.set_journal_home` | project | `work:coordinate` | Role AND current effective Card hierarchy | Read only while the repository preset names no journal repository with a path. |
| `project.set_repositories` | project | `work:coordinate` | Role AND current effective Card hierarchy | Written under the preset's current revision. W1165: the journal entry may name a folder on one of the project's machines instead of a remote: url host:<machine id>, path absolute or ~/, no branch or file_edits; no other entry may. Once the preset is the journal home, a repository keeps the journal role and a path. A machine journal names one of the project's machines (work_journal_machine_unknown) and is refused while another machine may stand in for PM Center (work_journal_home_takeover_machine_place). W1165 4d: a journal moved onto a machine is refused while another machine serves PM Center (work_journal_home_serving_machine) or PM Center's content is on another machine (work_core_view_places_on_two_machines); an unchanged machine entry and a journal moved off its machine are never refused. The other machine-entry refusals are work_project_repository_machine_role, work_project_repository_machine_invalid and work_project_repository_path_invalid. |
| `project.set_commit_identity` | project | `work:coordinate` | Role AND current effective Card hierarchy | One email address, or empty to clear, under the preset's current revision, which it advances. |
| `project.knowledge.set` | project | `work:coordinate` | Role AND current effective Card hierarchy | W1062: the card's Knowledge package section, {location, release, keeper_host}, under its own revision (work_project_knowledge_revision_conflict). The location is git:<repo-alias>/<path> with an alias the card lists, or host:<host-id>:<path> with an absolute or ~/ path; the release is a bare bundle.ref such as 0.2.0; keeper_host (W1064) is the host where the knowledge keeper operates the package, a host id, and for a host: location that location's host or empty. The board checks the form only (work_project_knowledge_location_invalid, work_project_knowledge_repository_unknown, work_project_knowledge_host_invalid, work_project_knowledge_release_invalid, work_project_knowledge_keeper_host_invalid); pb checks the host ids against the project's hosts/hosts.yaml. W1165 4d: a changed keeper_host other than the machine keeping the journal is work_core_view_serving_host_mismatch, and a content place moved onto another machine than the journal's is work_core_view_places_on_two_machines; a content place moved off its machine is never refused. The same idempotency key with other values is work_control_idempotency_conflict. |
| `project.settings.update` | project | `work:coordinate` | Role AND current effective Card hierarchy | A project owner or admin whose current effective Card hierarchy allows this operation saves voice input and hot retention under the settings revision and may write project secrets through the protected browser endpoint. |
| `project.set_files` | project | `work:coordinate` | Role AND current effective Card hierarchy | An ordered list of repository alias and path, each alias one of the project's repositories; the instructions, facts and environment purposes at most once each; written under the list's current revision. |
| `project.files.edit` | project | `work:coordinate` | Role AND current effective Card hierarchy | A permission check before editing the project's files in its repositories; the coordinator profile holds it. |
| `project.worker.card_ready` | project | `work:coordinate` | An agent's channel; not a person's | W1070: an agent's new Card, approved by its owner on their device for a further project, reports itself with its own bearer and the agent's session, its runtime kind and native session id. The board reads the Card id and owner from the caller only: the session's agent must be the owner's (work_worker_owner_mismatch), the Card must be new (work_worker_card_is_own) and not already serve another project (work_worker_card_already_bound), the project not yet attended (work_worker_project_already_attended), and the owner a member of it (work_worker_owner_not_member). W1083: a Card taken for a board-driven card link names its link_id and answers only that link while it waits for approval (work_card_link_mismatch, work_card_link_closed); card_confirm then moves exactly that link, and the final link reserves it until the decision commits. It records the Card unconfirmed and answers a one-time confirm_nonce (5 minutes) that only this Card sees; nothing is granted until the agent's own Card confirms it and the owner links the project. |
| `project.worker.card_confirm` | project | `work:coordinate` | An agent's channel; not a person's | W1070: the agent's own Card presents the confirm_nonce card_ready answered, for the same agent and project (work_worker_card_confirm_not_own for any other Card; work_worker_card_confirm_invalid for a wrong, expired or reused nonce). The consent Card is then linkable by the owner for one hour, with attach_scoped_agent. |
| `project.worker.card_link.request` | project | `work:coordinate` | Its business rule | W1083: the agent's owner only (work_worker_link_owner_only), with project.link_worker on both of their Cards for this project, the link it leads to, and the link rules checked now (member, at most three projects, never coordinator; role worker or relay). The control travels on a project the agent attends with its own Card (work_card_link_no_route without one); refused when card_link.verification_uri is not configured (work_card_link_unconfigured). W1165 4d: a machine asked to serve or stand by is refused before it is asked when the project keeps its content or journal on another machine (work_core_view_serving_host_mismatch, with the place). A second request replaces an unanswered one. |
| `project.worker.card_link.get` | project | `work:observe` | Its business rule | W1083: a member who is the link's owner only (work_card_link_owner_only); a pure read of the link as it stands now (past its deadline it reads as expired), with the device prompt only while it waits for approval. |
| `project.worker.card_link.cancel` | project | `work:coordinate` | Its business rule | W1083: the link's owner, with project.link_worker on both of their Cards; the consent Card it took is forgotten and the agent's relay is told. A link being linked cannot be cancelled (work_card_link_linking). |
| `project.worker.card_link.report` | project | `work:coordinate` | An agent's channel; not a person's | W1083: only the link's agent, with its own existing Card, for its open link in this project (work_card_link_agent_only); the prompt's verification_uri must be exactly the configured Connection Hub device page (work_card_link_not_hub_link), and the board builds the complete link itself; a refused prompt ends the link; never a device code. |
| `project.join.create` | project | `work:coordinate` | Its business rule | W1147: a project admin only (project.link_worker; work_join_admin_only): a single-use join id for 30 minutes, bound to that person and project, kind worker (a new agent) or resident (a machine with no agent); only its hash is stored, and an earlier open id of theirs lapses. |
| `project.join.get` | project | `work:observe` | Its business rule | W1147: the person's own joins in this project, as they stand; a pure read. |
| `project.join.decline` | project | `work:coordinate` | Its business rule | W1147: the person who minted the join only (work_join_not_found otherwise); it closes for good. |
| `project.join.approve` | project | `work:coordinate` | Its business rule | W1147: the person who minted the join only (work_join_not_found otherwise), once the machine completed (work_join_not_ready before): a worker join is added to the project as that person (project.link_worker), linked or refused with its code; a resident join reads connected. A repeat answers the join as it stands. |
| `project.join.complete` | project | `work:coordinate` | An agent's channel; not a person's | W1147: the Card the approval made: a worker join by an agent whose Card belongs to the person who minted it, a resident join by that person's resident Card naming its host (work_join_mismatch otherwise). |
| `machine.join.create` | machines | `work:coordinate` | Its business rule | W1174: any signed-in person: a single-use join id for 30 minutes, bound to that person; its machine Card closes it with machine.register. Made from a project's own Add a machine, it names a project the person is in, and its completion switches the machine on for it. |
| `machine.join.get` | machines | `work:observe` | Its business rule | W1174: the person's own machine joins, as they stand; a pure read. |
| `machine.register` | machines | `work:relay` | An agent's channel; not a person's | W1174: only a machine Card (profile machine), never a person or an agent's Card (work_machine_card_required); a host id another person registered is refused, never taken over (work_machine_host_taken). W1177: an extra person on a machine registers <machine>-<n> with machine_key naming the machine (work_machine_key_invalid otherwise); a person already on that machine is refused (work_machine_already_yours). |
| `machine.attachments.list` | machines | `work:relay` | An agent's channel; not a person's | W1174: the machine Card's own machine only; refused once removed (work_machine_removed). |
| `machine.attach.request` | machines | `work:relay` | An agent's channel; not a person's | W1174: the machine Card asks to work on a project; single-use, lapses in 10 minutes, never attaches by itself: its owner confirms it on the board. |
| `machine.attach.confirm` | machines | `work:coordinate` | Its business rule | W1174: the machine's owner in their own board session, while the request is open, if still a member of the project (work_machine_attach_needs_person, work_machine_owner_not_member). |
| `machine.list` | machines | `work:observe` | Its business rule | W1174: the person's own machines, with the projects each works on. |
| `machine.remove` | machines | `work:coordinate` | Its business rule | W1174: the machine's owner only (work_machine_not_found); its Card is refused at once and it works on no project. W1177: the machine's owner also takes another person off it this way. |
| `machine.person.approve` | machines | `work:coordinate` | Its business rule | W1177: the owner of the machine another person asked to use, from their own board session only (work_machine_person_not_found); until then nothing reaches that person's row (work_machine_waiting_for_owner). |
| `machine.agent.request` | machines | `work:coordinate` | Its business rule | W1177: a person, for a machine they own that works on the project and is On (work_agent_run_not_machine_owner, work_machine_not_attached, work_agent_run_machine_off); resume and stop only for an agent they granted whose relay last reported that machine (work_agent_run_not_agent_owner, work_agent_run_wrong_machine); run mints the project's worker join under its own rules. Never argv, a path or a flag. One open request per machine and agent (run: per project and kind); a second click returns it; it expires after 10 minutes. |
| `machine.agent.report` | machines | `work:relay` | An agent's channel; not a person's | W1177: the machine Card of the request's own machine only (work_agent_report_wrong_machine), for an open request, once (work_agent_request_closed): running, stopped, or refused with its code. |
| `machine.agent.terminal.open` | machines | `work:coordinate` | Its business rule | W1183: the machine's owner, a member of the project, who granted the agent, whose relay runs on that machine and which is linked to the project (work_agent_terminal_not_owner, work_agent_terminal_agent_unknown); in their own board session; every renewal re-runs these checks. W1177: or the person's own sign-in Run, by its request id, on the base row of their own machine, until its agent joins or the sign-in time ends (work_agent_terminal_sign_in_over). |
| `machine.agent.terminal.close` | machines | `work:coordinate` | Its business rule | W1183: the opener, while the terminal is open (work_agent_terminal_not_found); the agent keeps running. |
| `machine.agent.terminal.keys` | machines | `work:coordinate` | Its business rule | W1183: the opener, while open and not paused (work_agent_terminal_paused): text or a key from the fixed list, at most 4 KB, or a paste of at most 64 KB in parts, or the window size, or an ask for at most 500 earlier lines of the window (before and count alone; the agent gets nothing, work_agent_terminal_history_invalid); never stored or logged. |
| `machine.agent.terminal.file` | machines | `work:coordinate` | Its business rule | W1183: the opener, while open and not paused: any file type in parts, 10 MB per file, 20 files and 30 MB per open terminal (work_agent_terminal_file_too_large, work_agent_terminal_file_limit); never stored or logged. Never to a sign-in terminal (work_agent_terminal_sign_in_no_files). |
| `machine.agent.terminal.screen` | machines | `work:relay` | An agent's channel; not a person's | W1183: only the opened agent's own Card the board chose at open, for that open terminal (work_agent_terminal_wrong_sender, work_agent_terminal_not_found); for a sign-in terminal, only that Run's own machine Card while the Run still signs in; published to the opener's page session only, never stored or logged. |
| `project.resources.list` | project | `work:observe` | Membership (`project_membership`) | W1174: a member sees every machine attached to the project with its owner and On or Off, and their own machines with whether each works on it. |
| `project.resource.attach` | project | `work:coordinate` | Its business rule | W1174: a closed list of kinds (machine, agent; work_resource_kind_unknown otherwise), each with its own rules: a machine by its owner in their own board session, never any Card (work_machine_attach_needs_person), into a project they're a member of now; an agent by its grantor in their own board session, through project.link_worker's rules (the project's Control Card intersection). |
| `project.resource.detach` | project | `work:coordinate` | Its business rule | W1174: the resource's owner, or an admin of that project removing anyone's machine (work_machine_detach_not_allowed); an agent through project.unlink_worker's rules. |
| `project.machines.list` | project | `work:observe` | Its business rule | W1091: a person's own machines only, from their agents' relays (host id, name, kind, last seen, agents, transcription state), with the pending settings request and the last receipt; a machine another person's agents also run on is listed with settings_editable false (work_machine_settings_person_only for an agent). |
| `project.machine.settings.set` | project | `work:coordinate` | Its business rule | W1091: a person, on one of their own machines that no other person's agent runs on (work_machine_not_found, work_machine_settings_shared_host); at most one request outstanding per machine until its receipt or ten minutes (work_machine_settings_request_pending); the machine online (work_machine_offline). The request is the machine's complete settings, name and transcribe switch, from its last receipt plus the change, with the next revision, sent to that machine's relay. |
| `project.machine.settings.report` | project | `work:coordinate` | An agent's channel; not a person's | W1091: an agent's own existing Card whose relay runs on that machine (work_machine_settings_agent_only, work_machine_settings_not_this_host), for the request outstanding there; a repeat answers the same receipt; any other request is work_machine_settings_request_unknown, which ends the relay's resends. |
| `project.github.use` | project | `work:relay` | An agent's channel; not a person's | An attending worker/coordinator AND project.github.use on both its raw live Card and the exact project's Control Card. Connection Hub's signed peer question binds the current agent, owner, project and listed repository before any My Card key or token is read; nonce/replay/expiry fences remain. No owner/admin, relay, snapshot or Effective Card OR bypass. |
| `operation.receipt.get` | agent | `work:relay` | An agent's channel; not a person's | W575: an agent reads the outcome of its own earlier request after a lost reply; the board authorizes the stored original operation for the caller, and the request only selects the caller's own row. no_record is never proof of no effect. Recovery resends no mutation automatically. |
| `project.plan.index` | plan | `work:observe` | Membership (`project_membership`) |  |
| `project.plan.item` | plan | `work:observe` | Membership (`project_membership`) |  |
| `work.attachment.link` | plan | `work:observe` | Membership (`project_membership`) | W485: one signed link to one file on one item, bound to the caller; reads never carry links. |
| `project.performance` | plan | `work:observe` | Membership (`project_membership`) |  |
| `project.plan.history` | plan | `work:observe` | Membership (`project_membership`) |  |
| `project.plan.resolve` | plan | `work:observe` | Membership (`project_membership`) |  |
| `project.plan.search` | plan | `work:observe` | Membership (`project_membership`) |  |
| `project.plan.import` | plan | `work:coordinate` | Role AND current effective Card hierarchy | Replaces the whole plan from a complete package. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `project.references.preview` | plan | `work:coordinate` | Role AND current effective Card hierarchy | Stores a complete integrity-bound mapping artifact, without changing project references. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `project.references.migrate` | plan | `work:coordinate` | Role AND current effective Card hierarchy | Applies exactly the rewrite a preview returned. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `project.plan.embedding_status` | plan | `work:observe` | Membership (`project_membership`) |  |
| `plan.item.create` | plan | `work:coordinate` | Role AND current effective Card hierarchy | The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `work.status.set` | work | `work:coordinate` | Role AND current effective Card hierarchy | Entering review needs review.look_at and review.could_not_verify. The displayed assignee and ownership version stay unchanged, including an empty assignee in Working; Done and Cancelled close execution without review approval, and a nonterminal status alone does not reopen it. An ordinary status edit, including leaving Review, records no review verdict; dedicated review operations retain their own authority and audit fences without additional field grants. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `work.item.save` | work | `work:coordinate` | Membership (`project_membership`) | People and agents supply status, assignee, or both; omitted fields stay unchanged and both supplied fields commit or neither does. remove_attachments removes files in a save of its own: a person who may edit the item removes any of its files, an agent only files it attached itself. There is no composite Card grant: each supplied field needs only work.status.set or work.assignee.set; plan.item.update is checked separately for supplied labels and for remove_attachments. |
| `work.assignee.set` | work | `work:coordinate` | Role AND current effective Card hierarchy | Sets or clears the current assignee in any valid status, without changing status; every changed assignee advances the ownership fence exactly once. At a nonterminal status the new assignee does the next work using its existing Card and repository scope; Done and Cancelled keep the display owner but create no active dispatch, and selection creates no permissions or credentials. Historical contributors and stale-owner fences remain intact; actual review decisions retain their authority and no-self-review fences. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `work.accept` | work | `work:review` | Role AND current effective Card hierarchy | An alias of review.accept, with its rules. |
| `review.accept` | review | `work:review` | Role AND current effective Card hierarchy | No one accepts their own work (work_review_self_forbidden). An agent decides a review only as the item's named reviewer or the acting coordinator (work_review_not_reviewer). |
| `review.return` | review | `work:review` | Role AND current effective Card hierarchy | A reason is required. An agent decides a review only as the item's named reviewer or the acting coordinator (work_review_not_reviewer). |
| `review.cancel` | review | `work:review` | Role AND current effective Card hierarchy | A reason is required. An agent decides a review only as the item's named reviewer or the acting coordinator (work_review_not_reviewer). |
| `review.assign` | review | `work:coordinate` | Role AND current effective Card hierarchy | Routes only an item in review. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `project.people.invite` | people | `work:admin` | Role AND current effective Card hierarchy | An existing KDCube user, by email, with a role; their Control Card starts with that role's preselection. |
| `project.people.set_role` | people | `work:admin` | Role AND current effective Card hierarchy | A role writes no Card. The owner's role does not change, so an admin always remains (one_owner, own_role). |
| `project.people.card.update` | people | `work:admin` | Retired | Answers work_control_card_edit_in_connection_hub: Cards are edited in Connection Hub. |
| `project.coordinator.get` | coordinator | `work:observe` | Membership (`project_membership`) | Agents also receive it on every heartbeat. |
| `project.role.get` | roles | `work:observe` | Membership (`project_membership`) | Read an optional role: its state and revision, the knowledge keeper holder or retained Lab holders with assigned/current logical hosts and eligibility. |
| `project.role.manage` | roles | `work:admin` | Role AND current effective Card hierarchy | W517: a person who is an owner or admin only (work_human_operator_required, work_project_admin_required); revision-fenced (work_role_holder_revision_conflict). The holder is an attending, active agent named by its stable worker name (work_role_holder_not_attending, work_role_holder_not_active). The application-set admin preset includes it; each request still needs current Card authority. Assigning the role authorizes its holder for the role's own operations only (W1111: project_roles.ROLE_OPERATIONS; the keeper's hand-over read and decide), with no Card or Control Card operation; moving the role away ends them. |
| `project.role.handover.read` | roles | `work:observe` | An agent's channel; not a person's | W1037, W1111: only the current holder reads one pending hand-over's exact original, authorized by holding the role (its own Card live and its owner's; no Card or Control Card operation) by its displayed handover_ref: the subject, body, attachment descriptors and source_message_ref. A supplied file_ref must name a file in that exact original. The read leaves delivery and queue state alone. |
| `project.role.handover.decide` | roles | `work:coordinate` | An agent's channel; not a person's | W517: the agent holding the role only (work_role_handover_agent_only, work_role_handover_not_holder), under the hand-over's revision (work_role_handover_revision_conflict). Incorporated names its result_ref; declined and needs_evidence give a reason. Settling the mail is not a decision. W1111: holding the role authorizes it (no Card or Control Card operation, no Fit to role); its own Card must be live; only the current holder decides. |
| `transcriber.job.claim` | agent | `work:coordinate` | An agent's channel; not a person's | W1051: only the agent whose machine the board offered the job to, attending and active, and only within the claim window (30 s from the notice); it takes the dispatch under a lease and gets lease_seconds_remaining, counted by the board, and a short-lived, single-use recording_url that is never printed or logged; a 404 or 410 on it means recording_unavailable and is never retried. Without an offered dispatch it answers dispatch: null. |
| `transcriber.job.result` | agent | `work:coordinate` | An agent's channel; not a person's | W1051: only under the dispatch's live lease (work_transcriber_dispatch_mismatch: drop the result, no retry). The board hands the speech.job-outcome.v1 to the transcription service that asked; the text never reaches an agent. A machine that cannot transcribe refuses the notice (control.refuse with result.transcriber.declined), and the board returns the job to the service at once. |
| `project.coordinator.hand_over` | coordinator | `work:admin` | Role AND current effective Card hierarchy | A signed-in person only; revision-fenced. |
| `project.coordinator.return` | coordinator | `work:admin` | Role AND current effective Card hierarchy | A signed-in person only; revision-fenced. |
| `project.coordinator.set_away` | coordinator | `work:admin` | Role AND current effective Card hierarchy | Away reads as unavailable whatever the session reports. |
| `project.coordinator.note.write` | coordinator | `work:coordinate` | An agent's channel; not a person's | The coordinator holder only (work_coordinator_note_not_holder); every section is required. |
| `project.announcement.publish` | coordinator | `work:coordinate` | Role AND current effective Card hierarchy | An agent must hold this project's coordinator role (work_announcement_not_coordinator), and a person must be owner or admin; both need current Card authority. The newest announcement replaces the one before and stops showing when it expires. |
| `project.coordinator.make` | coordinator | `work:admin` | Role AND current effective Card hierarchy | A signed-in person only. |
| `project.coordinator.make_worker` | coordinator | `work:admin` | Role AND current effective Card hierarchy | Refused for the home coordinator's own Card. |
| `plan.item.update` | plan | `work:coordinate` | Role AND current effective Card hierarchy | Under the item's current revision; new attachment refs must be staged uploads. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `plan.item.delete` | plan | `work:coordinate` | Role AND current effective Card hierarchy | Only an unassigned leaf item. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `plan.note.append` | plan | `work:coordinate` | Role AND current effective Card hierarchy | The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `plan.notes.list` | plan | `work:observe` | Membership (`project_membership`) |  |
| `project.control.get` | control | `work:observe` | Membership (`project_membership`) |  |
| `project.control.initialize` | control | `work:coordinate` | Role AND current effective Card hierarchy | Once per project. |
| `project.control.update` | control | `work:coordinate` | Role AND current effective Card hierarchy | Each edit is in People History with who made it. |
| `project.core.view.request` | reports | `work:observe` | Role AND current effective Card hierarchy | W1068: one read of the project's PM Center, passed to an online relay the person may command, or to the project's resident on its keeper host; the answer goes to their page only. |
| `journal.view.request` | reports | `work:observe` | Role AND current effective Card hierarchy | The project must have a journal home; the queued agent command also requires control.enqueue. |
| `journal.view.close` | reports | `work:observe` | Role AND current effective Card hierarchy | Erases the requesting person's own snapshot. |
| `project.link_worker` | project | `work:coordinate` | Role AND current effective Card hierarchy | Whose agent it is: its owner's, or shared with the caller (worker_pool_is_its_grantors). Linking the project's first coordinator creates its Control Card, which only a project admin does. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `project.unlink_worker` | project | `work:coordinate` | Role AND current effective Card hierarchy | The agent's owner unlinks it, or a project admin unlinks any agent. The project's Control Card comes off after the attendance stops. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `worker.rename` | agent | `work:coordinate` | Identity rule `worker_pool_is_its_grantors` | An agent renames only itself; a person only an agent it owns. |
| `worker.estimate` | agent | `work:relay` | Identity rule `worker_pool_is_its_grantors` | An agent states its own; its owner may state it. |
| `worker.evict` | agent | `work:coordinate` | Role AND current effective Card hierarchy | Only an agent the caller owns (worker_pool_is_its_grantors), linked to the project. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `worker.restore` | agent | `work:coordinate` | Role AND current effective Card hierarchy | Only an agent the caller owns (worker_pool_is_its_grantors), linked to the project. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `worker.retire` | agent | `work:coordinate` | Identity rule `worker_pool_is_its_grantors` | Permanent; the retirement names the agent to confirm it, and revokes the Card the session was enrolled with (a failed revocation is recorded and retried by retiring again). |
| `control.enqueue` | agent | `work:coordinate` | Role AND current effective Card hierarchy | Only to an agent linked to the project, the caller's own or shared with them. Attachments are staged by a person (attachment_upload_people_only). The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `control.discard` | agent | `work:coordinate` | Role AND current effective Card hierarchy | Each project target requires control.discard through its current effective Card hierarchy; only messages the caller sent may be discarded (work_control_discard_target_denied). No-project lifecycle targets keep their separately scoped ownership contract; no project authority is fabricated. |
| `assignment.assign` | work | `work:coordinate` | Role AND current effective Card hierarchy | Explicit authorized reopen establishes a new ownership period at review, done or cancelled without changing status or started_at; validated Board evidence makes its notice work to begin, and its new owner's first working report needs no preliminary status save. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `assignment.return` | work | `work:coordinate` | Role AND current effective Card hierarchy | The owner's reason is required; the item keeps its status. The applicable role AND current effective Card hierarchy are required, using each upstream Control's conjunction; owner and admin roles bypass neither requirement. |
| `assignment.list` | work | `work:relay` | Membership (`project_membership`) | An agent pages its own assignments; the active coordinator holder may page any linked worker. |
| `workspace.shared_write.publish` | agent | `work:relay` | Identity rule `shared_write_agents_only` |  |
| `workspace.shared_write.list` | agent | `work:relay` | Membership (`project_membership`) |  |
| `workspace.shared_write.clear` | agent | `work:relay` | Identity rule `shared_write_agents_only` | An agent clears only its own entry. |
| `worker.publish` | agent | `work:relay` | An agent's channel; not a person's |  |
| `worker.heartbeat` | agent | `work:relay` | An agent's channel; not a person's |  |
| `control.pull` | agent | `work:relay` | An agent's channel; not a person's |  |
| `control.acknowledge` | agent | `work:relay` | An agent's channel; not a person's |  |
| `control.refuse` | agent | `work:relay` | An agent's channel; not a person's |  |
| `control.discard_complete` | agent | `work:relay` | An agent's channel; not a person's |  |
| `control.worker_settle` | agent | `work:relay` | An agent's channel; not a person's |  |
| `mail.route` | agent | `work:relay` | An agent's channel; not a person's | Worker-to-worker mail needs a project both workers attend. |
| `mail.reconciliation.list` | agent | `work:observe` | Membership (`project_membership`) |  |
| `mail.reconciliation.read` | agent | `work:observe` | Membership (`project_membership`) |  |
| `mail.reconciliation.publish` | agent | `work:relay` | An agent's channel; not a person's |  |
| `assignment.report` | work | `work:relay` | An agent's channel; not a person's | Closes only the ownership version it was issued for; old-period reports cannot restart closed execution, while recorded reports replay unchanged and an explicit authorized reopen permits its new ownership's reports. A completed report says what the reviewer can look at and what could not be verified. |
| `plan.nodes.publish` | plan | `work:relay` | An agent's channel; not a person's |  |
| `plan.index.embed` | plan | `work:relay` | Role AND current effective Card hierarchy | Spends on accounted embeddings. |
| `event.publish` | agent | `work:relay` | An agent's channel; not a person's | Applied publication requires the worker/coordinator role AND both live Cards. A currently registered limbo sender's bounded, linked-project attempt remains board-owned ignored evidence, never an applied domain effect; current work identity, privacy, size and immutable replay fences still apply. |
| `journal.view.publish` | reports | `work:relay`, `work:journal:view` | An agent's channel; not a person's |  |
| `project.core.view.publish` | reports | `work:relay` | An agent's channel; not a person's |  |
| `project.core.view.fail` | reports | `work:relay` | An agent's channel; not a person's |  |
| `project.core.serving.register` | reports | `work:relay` | An agent's channel; not a person's | A machine's resident Card only, from the card's keeper host; the first live lease wins. |
| `journal.view.fail` | reports | `work:relay`, `work:journal:view` | An agent's channel; not a person's |  |
| `project.file.edit.result` | reports | `work:relay`, `work:journal:view` | An agent's channel; not a person's | Accepted once, from the coordinator the edit was addressed to. |
| `note.view.publish` | reports | `work:relay` | An agent's channel; not a person's |  |
| `note.view.fail` | reports | `work:relay` | An agent's channel; not a person's |  |
| `project.report.publish` | reports | `work:relay` | Identity rule `coordinator_publishes_reports` |  |
| `project.report.fail` | reports | `work:relay` | Identity rule `coordinator_publishes_reports` |  |
| `session.resume.publish` | agent | `work:relay` | An agent's channel; not a person's |  |
| `session.resume.fail` | agent | `work:relay` | An agent's channel; not a person's |  |
| `attachment.request_upload` | agent | `work:relay` | An agent's channel; not a person's | A person attaches through the board page, not this operation. |

## Operations of the board page

The board's own page calls these for a signed-in person. An alias uses its stated
canonical Card permission rather than a second permission named after the page call.

| Operation | For a person | Business rules |
| --- | --- | --- |
| `worker.settings.update` | Identity rule `worker_pool_is_its_grantors` | Only the signed-in owner may change an agent's paid-credit setting; agents and other project admins cannot. |
| `projects.list` | Membership (`project_membership`) | The caller's own projects. |
| `projects.resolve` | Membership (`project_membership`) | Resolves an exact project address without falling back to another project. |
| `project.register.status` | Identity rule `project_owner_is_a_person` | W1132: the person who sent project.register asks what became of that exact request (same request_id and the same title, status, goal and journal home), after the browser lost the answer. It only reads the recorded decision: it never admits a draft, starts a step or finishes an unfinished one, and answers nothing when that person made no such request. Every answer and refusal is logged with its code, request id and project ref (W1130). |
| `project.connect_machine` | Membership (`project_membership`) | Read-only connection instructions; without a project, a signed-in person receives board-level instructions. |
| `telegram.bot_info` | Membership (`project_membership`) | Reads the configured bot's topic settings. |
| `project.people.list` | Membership (`project_membership`) | Project membership and Card reconciliation retain their own authority fences. |
| `project.people.card` | Membership (`project_membership`) | An admin reads another person's Card projection; other members read only their own. |
| `project.people.card.reset` | Membership (`project_membership`) | A person resets only their own My Card's Project Board service to what their Control allows: preview shows the exact result, and confirm commits only that shown result in one PB/Hub transaction (work_card_transaction_card_reset_display_changed when it moved). |
| `project.people.control.backfill` | Membership (`project_membership`) | Fit to role adds the missing server-defined operations and required grants of the committed role, removing nothing. Own self_preview/self_confirm is authorized by current project membership, targets only the session person, and fences role version, membership incarnation, catalog and Control revision through the existing role save; confirmation carries only the shown digest and request id. Fitting another person remains a project-admin Card-edit operation requiring cards.manage. Own My alignment is a separate exact preview and confirmation. |
| `project.file.edit.request` | Role AND current effective Card hierarchy | A signed-in person needs project.files.edit and control.enqueue; edits only a file listed on this project. |
| `project.file.edit.get` | Membership (`project_membership`) | The requesting person's own edit result. |
| `project.lab.run.request` | Role AND current effective Card hierarchy | W1161: a signed-in project owner or admin with control.enqueue asks the project's Lab holder (on the machine that serves PM Center, else the only one) to run one experiment; the board queues one board mail and runs nothing (work_lab_not_declared, work_lab_holder_unavailable, work_lab_holder_ambiguous, work_lab_run_source_invalid). |
| `project.role.holders.update` | Role AND current effective Card hierarchy | A project owner or admin with project.role.manage adds or removes one Lab holder under the role revision (work_role_holder_revision_conflict). The host is derived from the attending, active agent: work_role_holder_host_required refuses an absent/invalid logical host; work_role_host_occupied refuses a retained assignment on that host; work_role_holder_already_member requires explicit removal before reassignment. Worker/attendance rows are locked and rechecked at the member write (work_role_holder_host_changed, work_role_holder_not_attending, work_role_holder_not_active); revision, event and membership roll back together. Undeclare ends all assignments. Lab owns no Board operations or group mail address. An unconfirmed result is work_role_change_outcome_unknown: read the role before retrying. [Role contract](concepts.md#optional-project-roles). |
| `work.attachment.add` | Role AND current effective Card hierarchy | plan.item.update through the current effective Card hierarchy, before promoting the staged upload; revision-fenced. |
| `work.attachment.remove` | Role AND current effective Card hierarchy | plan.item.update through the current effective Card hierarchy; names one file on the item; strictly revision-fenced; the file's row is marked removed, never deleted (W1153). |
| `work.notes.list` | Membership (`project_membership`) | An alias of work.notes.request with the same scope and view ownership. |
| `worker.share` | Identity rule `worker_pool_is_its_grantors` | The agent's owner shares its Card through Connection Hub at view or edit level; this is a global workpool boundary. |
| `worker.unshare` | Identity rule `worker_pool_is_its_grantors` | The agent's owner removes an exact share through Connection Hub; this is a global workpool boundary. |
| `worker.shares` | Identity rule `worker_pool_is_its_grantors` | The agent's owner reads its shares in Connection Hub. |
| `worker.share.candidates` | Identity rule `worker_pool_is_its_grantors` | Reads people on the caller's operating projects. |
| `board.get` | Membership (`project_membership`) |  |
| `knowledge.search` | Membership (`project_membership`) | Read-only ranked search in an explicitly enabled project corpus; Board app authority, separate from optional Docs Card selections. |
| `knowledge.read` | Membership (`project_membership`) | Read one authorized maintained note in the selected project corpus; hidden and absent refs share one result. |
| `knowledge.list` | Membership (`project_membership`) | Page authorized immediate knowledge-folder children; the initial root call resolves the configured enabled default corpus. |
| `knowledge.neighbors` | Membership (`project_membership`) | Explore a bounded note neighborhood only when the configured knowledge principal also has graph-tool permission. |
| `timeline.list` | Membership (`project_membership`) | Inbox rows only for the people who read the inbox; a private thread only for its person. |
| `workers.list` | Membership (`project_membership`) |  |
| `workers.archive` | Membership (`project_membership`) | Your own retired agents, read-only; a platform admin may ask for everyone's. |
| `workers.card_reconciliation` | Identity rule `worker_pool_is_its_grantors` | Proposes retired agents whose Card is still live; revokes only the owner's exact agents whose confirmation token is sent back (a platform admin's everyone view is read-only). |
| `worker.delete` | Identity rule `worker_pool_is_its_grantors` | Permanent; only a retired agent whose Card is revoked, with its name and "delete permanently" typed back. Leaves an attributable tombstone. |
| `workers.search` | Identity rule `operator_inbox_people_only` |  |
| `inbox.list` | Identity rule `operator_inbox_people_only` |  |
| `inbox.summary` | Identity rule `operator_inbox_people_only` |  |
| `inbox.thread` | Identity rule `operator_inbox_people_only` |  |
| `inbox.thread.page` | Identity rule `operator_inbox_people_only` |  |
| `inbox.read` | Identity rule `operator_inbox_people_only` | Each person has their own read state. |
| `inbox.reply` | Identity rule `operator_inbox_people_only` | A reply to an agent is control.enqueue, decided on the person's Card. |
| `inbox.thread.privacy` | Identity rule `private_thread` | Audited; a private thread is visible only to its person. |
| `journal.view.get` | Membership (`project_membership`) |  |
| `journal.views.list` | Membership (`project_membership`) |  |
| `project.github_access` | Identity rule `person_views_people_only` | A person on the project reads their own GitHub key on the project, from Connection Hub under their session; it carries no token. |
| `review.history.list` | Membership (`project_membership`) | The signed-in person pages only review decisions they made. |
| `work.back_to_todo` | Identity rule `project_admin_by_role` | Only a Working item with no active assignment, with a reason kept on it; assigning and releasing still never change status, and a nonterminal status edit preserves execution state. An agent uses work.status.set with status todo. |
| `project.file.view.request` | Role AND current effective Card hierarchy | An operating person role (not viewer) AND control.enqueue through the current effective Card hierarchy, before creating the expiring view or queueing the coordinator. This is a queued request, not a pure read. Only a file on this project's list; the board keeps no durable content. |
| `project.people.history` | Membership (`project_membership`) | Thread privacy events are not shown. |
| `project.people.disk_alerts.share` | Membership (`project_membership`) | A person turns on or off sharing their own machines' low-disk alerts with this project, on their own project access; nobody else changes it, an agent never. Off by default; a machine's alert reaches the project only when every owner of the agents there turned it on (W991). |
| `project.people.invitation.withdraw` | Identity rule `project_admin_by_role` |  |
| `project.people.remove` | Identity rule `project_admin_by_role` | The owner is not removed; nobody removes themselves (one_owner). |
| `project.people.transfer_ownership` | Identity rule `one_owner` | Only the current owner, to another admin. |
| `project.report.request` | Identity rule `person_views_people_only` |  |
| `project.report.get` | Membership (`project_membership`) |  |
| `project.reports.list` | Membership (`project_membership`) |  |
| `project.report.archive` | Identity rule `person_views_people_only` |  |
| `project.report.restore` | Identity rule `person_views_people_only` |  |
| `project.report.delete` | Identity rule `person_views_people_only` |  |
| `project.import.result` | Identity rule `person_views_people_only` | The import's outcome, for its own actor or the project owner (W908 D3). |
| `project.export` | Identity rule `project_admin_by_role` | A person (never an agent) with the admin role AND project.control.update on their current Card hierarchy (W805). |
| `project.delete` | Identity rule `project_admin_by_role` | A person (never an agent) with the admin role AND project.control.update on their current Card hierarchy, after typing the title (W805). |
| `session.resume.request` | Identity rule `worker_pool_is_its_grantors` | Only an agent the caller owns. |
| `session.resume.get` | Identity rule `person_views_people_only` |  |
| `session.resume.close` | Identity rule `person_views_people_only` |  |
| `work.cancel` | Role AND current effective Card hierarchy | A review decision: review.cancel on the person's Card, with its rules. |
| `work.command.get` | Identity rule `person_views_people_only` |  |
| `work.note.append` | Role AND current effective Card hierarchy | plan.note.append on the person's Card. |
| `work.notes.request` | Membership (`project_membership`) |  |
| `work.notes.get` | Identity rule `person_views_people_only` |  |
| `work.notes.close` | Identity rule `person_views_people_only` |  |
| `work.retag` | Role AND current effective Card hierarchy | plan.item.update on the person's Card, under the item's current revision. |
