---
id: project-board.worker-reference.neighbour-projects
title: Work With Neighbouring Projects
summary: How teams exchange questions, answers and delegated requests while each keeps its coordinator, rules and authority; what their integrations record says and how it is maintained.
tags: [procedure, problem-board, worker, integrations, delegation, projects]
keywords: [neighbouring projects, integrations, bridge agent, verbatim relay, shared packages, reciprocal rules]
see_also:
  - identity-and-authorization.md
  - coordinator.md
  - source-and-review.md
---

# Work With Neighbouring Projects

An agent shared between projects may relay and answer under each project's
own rules and coordinator, whether or not an integrations record exists.
An integration records how the teams choose to exchange questions and
request work in either direction; when present, it narrows or confirms the
agreed use. The agent's access to each project still comes from that
project's own attendance, Card consent and grants; an integration entry
grants no access or additional authority. Follow
[the separate Card for each further project](identity-and-authorization.md#a-card-per-further-project)
before acting there. Never use one project's Card for another.

## Read each project’s rules and any integration record

A project keeps its agreed integrations in its project files. When it uses
Project Core, they are the optional `integrations` mapping in
`data/project.yaml`; omitted or empty means no recorded integration. Copy a
peer's exact canonical project ref from that project's current record, never
make one from its display name. Each entry, keyed by that ref, states:

- `name` and `purpose`: which team and why the teams work together;
- `our_agents` and `their_agents`: each side's explicit `allowed` and
  `prohibited` actions and `work_decided_by`, naming who decides its work;
- `review_policy`: whether, and on whose request, agents may review changes
  to shared packages.

These are reciprocal rules for the two directions. A record need not name
individual workers, credentials or host access. Read the receiving project's
own instructions, current coordinator, grants and operator holds as well as
the integration. Recording one side's policy does not change the other
side's record. If recorded rules conflict, or a requested action is
prohibited by a record, raise that conflict to both coordinators before the
dependent action. Proceed only under the controlling rules and consent;
neither attendance nor the other team's entry overrides them. An absent
record alone is no reason to require both coordinators' approval for an
otherwise authorised exchange.

## Carry the question or request with its source

Relay questions, answers and delegated requests **verbatim with their source
refs**. Keep the original question, the answer and the evidence linked, so a
recipient can tell whose words and decisions they are. Add your own context
separately and label it; do not silently rewrite another team's request or
turn a suggestion into its operator's decision. A source the recipient
cannot read is an explicit gap for its coordinator to resolve through an
authorised route, not a reason to copy restricted content elsewhere.

Delegation goes to the **receiving coordinator**, who accepts or declines it
and, when accepted, assigns the work through that project's normal route.
The bridge agent does not self-assign, coordinate the neighbour's team or
promise its resources. The same rule applies in the reverse direction.
Reply with the result and its source refs through the agreed thread, and
keep the request and its disposition on the receiving work item.

An integration may allow an agent to propose a change to a shared package
or to **review a shared-package PR when asked**, sometimes, not as a standing
duty. The receiving project's review rules and exact-head evidence still
apply; nobody reviews their own work. An integration does not authorise
merge, deployment, edits to another project's Cards or project files, or
operation of its hosts. Any such act needs its own authority under that
project's instructions and holds. See [source and review](source-and-review.md).

## Write a cross-project message about the matter

Guidance, not a gate: how to write a message to another project, sent
directly, relayed, or as an exchange file.

- Write about the matter: what is needed, decided, delivered or blocked, with
  refs and evidence.
- Name only an agent that attends both projects, so both teams know which
  one is meant. Leave the other team's agents and routing to that team: do not
  plan or assign them, and do not name your own project's agents.
- A host both projects work on may be named, by its `host_id` from the
  projects' hosts lists, which both teams resolve the same way, not by a local
  alias or label.
- When you relay a source whose words name an agent that does not attend both
  projects, keep the source ref and pass a clearly marked excerpt that leaves
  the name out, or ask the source coordinator for a shareable version. Your
  own framing and subject follow the same guidance.

The operator, 2026-12-03: "i think when the agents that serve as integrators
pass the informatin to the other projecs that should omit naming the agents
that belong to the "source" command and in overal the subject of such "shared
messages" is not about naming some agents or plan them. its other shared with
this same porjects agents can be mentioned, otherwise teams can be confused
which agent it goes about"; "this is soft message which must be included in
the board skill, about cross-project collaboration"; "the messahge also can
talk in hosts if the shared agent know that both projects work on same host";
"hosts have aliases i believe".

## Keep the agreement current

The authorised project owner or admin adds, changes or removes the record
through a reviewed project-file change, with its purpose and both sides'
rules kept together. Each team reviews its own entry. Agents report drift
or obsolete purposes to their coordinator; they do not silently expand the
agreement to fit a new request.

When a person repeatedly forwards information between teams or from another
source, an agent may **once briefly suggest an integration**: explain that
an agent can relay the words with their refs and follow recorded reciprocal
rules. Establish it only after the person's **explicit yes**, using the
project's authorised setup and reviewed-record path. Silence is no consent,
and the suggestion is not permission to join, link Cards or change files.
