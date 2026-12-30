# Outside MCP servers a project may use

An owner or admin of a project can let its agents call tools of an MCP server they added for themselves
([custom MCP connector](custom-mcp-connector.md)). The server stays the person's: its sign-in never leaves Connection
Hub's store, and no agent, project or other person sees it.

It goes the way of [accounts a project may use](project-accounts.md): the same page that asks once, the same questions
to the application, the same switch of an agent's owner, the same trace. This page says what differs.

## What a person allows

One tool in one version. The version is a fingerprint of the tool's name, description and both schemas. When the server
changes any of them, the tool is gone from the agents' lists and refused until the person looks at it again. A new tool
is never allowed by itself. Where a server doesn't say what a tool does, the tool counts as one that can change things and
may send ([Each time, or always](#each-time-or-always)).

Before the yes the page names the server's address and every tool, and says: *What agents do there happens under your
sign-in. What they send goes to this server.* A tool that changed since their last yes is marked there, with what the
server says about it now.

**What the server's person said last is the limit.** A new yes replaces the one before, and what they take out themselves
needs a new yes to come back. Another owner or admin sets the tools only within that limit, and never changes it.

## Each time, or always

For each tool they allow, the account's owner picks one of two: **each time**, or **always** (`always`, the names). A tool
that isn't in `always` is one for each time. The record keeps the pick beside the tool (`ways`), with the fingerprint it was
made for and with what the server said then that the tool does. `services/each_time.py` answers from it whether a call has to
wait for the owner; it reads and writes nothing.

| The tool | Under "always" |
| --- | --- |
| sends, posts or uploads, by this platform's own marks (`sends`, `publishes`, `uploads`) | can be picked only while the project has ticked the tool, else `project_server_always_asks`, also past the page. A tool that sends and names no `recipients` can't be ticked |
| of an outside server, not marked as only reading | the same: only with the project's tick, because it may send and nobody knows |
| does more now than when it was picked | asks until its owner picks anew |
| every other one | goes |

- **The project's tick** is set in the application, and the application says it for every single call (`without_asking`). Under it
  a call goes without a question, also after the agent has read what others wrote. The pick is kept with the tick it was made
  under: when that tick is taken away, the tool asks, and a new tick needs a new pick. A pick from before there were ticks
  counts under the project's tick until it is taken away for the first time.
- **What asks in spite of a tick:** a message to an address that isn't on the owner's list, and an upload whose file is written
  into the call itself.
- **What is refused under a tick, and nobody is asked:** a message or a post with a file written into the call itself
  (`project_server_argument_not_given`), and a post in a channel that isn't on the owner's list.
- **A server's words are in no fingerprint,** so they can change while the yes stays good. Both count, those from then and
  those from now, and the stricter ones decide. Between the question and the yes such a change is `project_server_tool_changed`.
- **A record without a pick** is from before there was one, or from a page that doesn't know it: what sends, posts,
  uploads or deletes asks, and so does every tool of an outside server that isn't marked as only reading. Everything else goes.
  A pick that can't be read asks.
- **Pages hear of each tool** `always`, whether it can be picked, `always_with_tick: true` when that needs the project's tick,
  and `outward: true` when it sends or posts or nobody knows.
  Records, the list of what is shared and the question say in `always` which tools go without asking now.
- **An older version of this app doesn't know the pick** and runs every tool that is on. Before going back, switch off in the
  records what isn't on "always".
- **A call that waits must be shown whole.** One that holds signs nobody sees, the content of a file or more than anybody reads
  is refused (`project_call_can_not_be_shown`, `services/shown_whole.py`). A value that only names something kept elsewhere
  can't be told from any other: a tool with such an argument needs `not_given` or a stricter way.
- **Verified staged files can use up to 50 seconds from the Hub request entrance.** An ordinary call has up to
  25 seconds. That first allowance covers reading staged files under the current loan and verifying their owner,
  name, size and digest. Calls with only verified staged files can extend. They share a check deadline that includes
  waiting for the scanner, leaving up to 10 seconds to respond or dispatch the checked call. The configured scanner
  limit can end the check earlier. Before dispatch, the Hub checks the remaining time again.

## For the project, or for their own agents

An owner or admin lends a server to **every agent of the project**. Any member can lend one of theirs to **their own agents
there** instead (`own_agents: true`), new ones included. Then:

- no other agent finds it, and a call that names it is told that there is no such record;
- no owner or admin sees it, sets its tools or ends it, and nobody is told of it. The project's no stops it all the same;
- a project's servers and each person's own are counted apart, each up to `project_servers.limits.services`;
- a server is lent in one of the two ways. The person's yes for the other way ends the record and opens a new one, so
  owners and admins never find what the person's own agents did with it before.

A record for own agents is kept under a name of its own. A version of this app from before own agents doesn't find it: while
that version runs, nobody's agents use the server. The person still sees the record among their own servers there, and
can't end it on that page. With the newer version it is there again as it was, and needs no new yes.

**The project chooses which way a server is used.** The application says so at each question and at each call, for exactly
this address and this way. Its no refuses the call and ends no yes: chosen again, the server works again.

## Which servers

- Over `https` and at a public address only, also when `remote_mcp.outbound` allows more for a person's own use. The
  address is checked again at each connection, and a redirect isn't followed.
- None at a host in `own_hosts`, nor one whose sign-in goes there: that sign-in would be the person's own access here.
- At most 20 servers for a project and 160 tools of all of them together, unless `project_servers.limits` says otherwise.

## What an agent sees

One entry in the delegated gateway for each server, `connection-hub:project-server:<loan id>` of the kind
`project_servers`, with the allowed tools under their own names, descriptions and schemas. `short_name` beside them is
the name the person gave the server. Nothing else the server says about a tool is passed on. A server that doesn't
answer within 6 seconds of getting a place is left out of that list; the others stay.

An agent's live tool-list read uses the lender's outside-service call places.
The defaults allow up to 15 concurrent calls across the lender's outside services
and up to 5 to one service in a project. While a service is busy, the other
services stay listed. The access description names that service with
`outside_service_busy`. A busy response does not change the service's sign-in state.
A list can wait up to 2 seconds for a place. A tool call can wait up to 10 seconds
and uses one place from descriptor lookup through dispatch.

## When a call is allowed

Each call is decided anew. All of these must hold, and a missing answer is a no:

- the agent's Card is valid and belongs to the project, and its owner left the project's accounts on;
- the project's own switch for outside MCP servers is on. A Control that widens a Card ("either one"), and a Card or
  Control that asks a person each time before an outside server, are refused;
- the record is open for exactly this project and names this tool in the version the server has now;
- a record for the lender's own agents is called by one of these;
- the application says the person is still owner or admin, or for their own agents still a member, in the same term as at
  their yes, that the project uses this server in this way now, and pauses nobody;
- the server is still there and on, with the address and the sign-in it had at the yes, and it may be lent (above).

The row in the trace is written first, with the tool's name and never with what was sent or answered. A call ends after
25 seconds; the agent is told that the server may have done it all the same. An answer or an error that holds the
person's sign-in isn't passed on. That stops a server that repeats what it was sent; a hostile one has the sign-in anyway.

**A call that doesn't fit the tool's fields asks nobody.** Before the account's owner is asked, the call is compared with the
tool's own list of fields. A missing field, one the tool doesn't have or a value of the wrong kind goes back to the agent at once
(`project_server_fields_wrong`), with the field's name and never its value. For this platform's own tools the list is complete. For
an outside server only what its list itself forbids is refused: a field it doesn't name passes unless it says that there are no
others, and a list that is missing or can't be read refuses nothing. No reference in a list is followed and no pattern is run. A
call that goes without a question is judged by its service, as before.

## When it ends

As with accounts, and also when the person removes the server. Its use in every project ends before the server is
removed; if that fails, the server stays. A new sign-in ends nothing, but no call gets through either: each is refused
with `lender_must_allow_again`, and the project's row says `allow_again`, until the person says yes to it once more.
A server that can't be found at a call is only refused: its record may be away for a moment.

When the server no longer takes the sign-in, or it can't be renewed, a call is refused with `lender_must_sign_in_again`
and isn't marked as worth another try. A server that is only away stays `retryable`. The project's row then says
`sign_in_needed` with `sign_in_refused` once the server itself answered 401, until it takes the sign-in again or the person
signs in anew. A failed renewal may be a short outage and doesn't change the row.

A 403 may be about one tool or one thing it was asked for. It is told as `project_server_refused_it`, isn't marked as worth
another try, changes no row and sends nobody to sign in again.

The person's own list, `remote_mcp_connectors_list`, says `sign_in_refused` for that server too.

## Operations

All take the person from the browser's session, never from the request.

| Operation | For whom | Answer |
| --- | --- | --- |
| `project_server_loans_read` `{project_ref}` | owners and admins | `offered`: whether one can be added; `loans`: `changed` names the tools the server has changed |
| `project_server_loans_shared` `{project_ref}` | every member | what the project shares with all its agents: `loans` with `service`, `service_label` (for this platform's own kinds), `lender_subject`, `state` and `tools`, those that count now, each with `name` and `description`. No account's name, id or address, and nothing of a person's own. `description` is empty where the words of the allowed version aren't known: no server is asked with the sharing person's sign-in because somebody looks. `checked: false`: the application couldn't be asked, and nothing is listed |
| `project_server_loans_mine` `{project_ref?}` | everybody, about their own servers | `loans` with the project of each; of one project also how each stands there, and `own_agents: true`: this version can lend to own agents alone |
| `project_server_loans_before` `{project_ref}` | owners and admins | `services`: `{service, people, own}`: how many people have an account of their own there for their own agents (`own`), and how many of them in the older way (`people`), for a kind that takes over an older right. For the window before it is shared or switched off. By number only. `checked: false`: the application couldn't be asked |
| `project_server_loan_uses` `{project_ref, loan_id}` | the server's person, owners and admins | `uses`, newest first |
| `project_server_loan_open` `{project_ref, connector_id, tools: {name: fingerprint}, always?: [name], own_agents?}` | owners and admins; with `own_agents` every member | `url` of the page |
| `project_server_loan_lower` `{project_ref, loan_id, tools: [name]}` | owners and admins; for their own agents only the server's person | the changed record |
| `project_server_loan_describe` `{project_ref, loan_id, purpose}` | the server's owner; for the project's also owners and admins | sets the one line, at most 200 characters, that says what this account is for. `""` takes it away. What is allowed doesn't change. The rows of owners and admins show who changed it last and when (`purpose_changed`: `by`, `at`). What a person wrote for their own agents doesn't go over when the account is shared: the new yes begins with an empty line unless it brings one, and the page of the question shows the words it will save |
| `project_server_loan_write_to` `{project_ref, loan_id, everyone, recipients}` | only the mailbox's owner, also for one the project shares | to whom agents of this project may send mail from this mailbox: `everyone: true`, or only `recipients`, at most 100 whole addresses or whole domains (`@example.com`). It begins empty, and again so when the mailbox goes from the owner's own agents to the project's or back, or after a new sign-in; the page of the question says to whom agents may write after the yes. One mailbox writes at most 30 drafts and messages an hour, over all projects (`project_mail_limit_reached`, with `retry_after_seconds`). An address that a mail program could read as another one is refused. The owner's rows show it as `may_write_to`; `null` there: it can't be read now, and nothing is sent |
| `project_server_loan_end` `{project_ref, loan_id}` | the server's person; for the project's also owners and admins | `ended`, also while this is switched off |
| `project_server_question_read`, `project_server_question_answer` | this browser of this person, once, for ten minutes | used by the page itself |

**The question to the application** is the one about accounts with two fields more, `service` (the server's address) and
`own_agents`, signed as `account-lender.v2`. The answer has `chosen` more, true or false; without it there is no answer.
`admin` then says whether this person may lend in this way: for their own agents every member may.
`way` may stand beside it: `personal`, `shared` or `off`, what the project's people chose, and empty while nobody chose.

## What people allowed before a project had services

An account allowed the older way ([accounts](project-accounts.md)) needed no service on the project's list. When an owner or
admin adds a kind that takes such a right over, each right goes for itself, and the choice decides:

| The project's choice | The older right |
| --- | --- |
| not on the list, nothing chosen, or an application that doesn't send `way` | goes on unchanged |
| Personal | becomes a record for its person's own agents alone, with exactly the tools marked for it. The older right ends only when that record and its Card stand; whatever fails before leaves it as it was, and the next look tries again. A no said meanwhile counts: the new record ends again with its Card |
| Shared or Off | ends. Nothing goes over; choosing Personal later doesn't bring it back |

It happens before the list of that person's agent is made, when the person opens their services of that project, or at a call
the older way. A call the older way then says `project_account_went_over`. No server is asked with the account for it: the
tools are read with a Card that opens none. An older yes that no longer counts, after a change of role or a new sign-in,
doesn't go over.

`project_account_switch_read` names the servers under `servers`. In the news to the application a server is
`{"provider_id": "mcp_server", "name": "<its name>", "rights": ["tool:<tool name>"]}`.

## Marks of this platform's own tools

In the catalog (`delegated_credentials.oauth.resources`, an entry with `project_decides: true`) a tool or a group can say:

| Mark | At | Meaning |
| --- | --- | --- |
| `several_accounts: true` | group | a person may add several accounts of this kind to one project, at most 8. Without it a second one takes the place of the first |
| `lists_accounts: true` | tool | names the accounts of the kind; it opens none |
| `recipients: [to, cc, bcc]` | tool | these arguments hold mail addresses and are checked |
| `sends: true` | tool | it goes out, only to whom the mailbox's owner allowed. Without `recipients` the tool isn't offered |
| `not_given: [name]` | tool | arguments no agent may use |
| `our_reader: search` or `read` | tool | also works for a mailbox added under "Other mailbox". This app reads that one itself, the server is never asked with it, and the record's Card opens no account. Tools without the mark aren't offered for it |
| `takes_over: mail:read` | tool | does what this right did before the services (above). Counts only at a tool that writes to nobody |
| `publishes: true` | tool | others than the account's owner see at once what it writes |
| `others_text: true` | tool | its answer can hold what somebody else wrote: a message, a document, a table (below) |
| `for_host: true` | tool | only this app calls it, with the Card of a loan, to learn what it has to show before it asks the owner about another tool of the same service. It stands in no list and no agent can call it |
| `stricter_way: true` | tool | not given to projects this way |

A mark that is written wrongly only takes the tool away.

In `remote_mcp_connectors_list` an entry of such a kind says `several_accounts: true`, and one whose account can send says
`sends: true`; without an account it says what the kind can do. A page asks these two and needs no service's name.

## A server that says its tools itself

`tools_from_server: true` at such an entry makes the server the only source: its services, their tools, what each tool
needs and the marks above come from its own `tools/list`, under `_meta` of each tool
(`connection_hub.mcp_tool_access.tool_access_meta` writes it).

**A server appears when its app is on, its `@mcp` says `tells_apps_its_tools=True`, and Connection Hub has one entry for it**
with its address, `project_decides: true` and `tools_from_server: true`. No tool, kind or name of a service is written down.

**A call gets through only when the endpoint's own policy names the tool too:** `tools` in its `auth_config` settings, each with
the same access as in `tools/list` and `read_only`. The app builds both from one place, as its `configuration_defaults`. Without
it the tools are shown, and every call is refused with `tool not allowed by endpoint policy`.

- `tools` and `operation_groups` that still stand at the entry count for nothing. `grants` stays the limit of what its tools
  may ask for.
- **The rights come from the server too.** `delegable_roles` at the entry names the platform roles whose people may give them,
  such as `["kdcube:role:registered"]`; inside a project its owner or admin still decides, and each person at their own account.
  No right needs a line of its own in `capabilities`. One that stands there keeps its own rule. A right from the server counts
  for that server's tools alone: not when another entry uses the same name, and never as a role (`kdcube…`) or a pattern (`*`).
  Without `delegable_roles` only a right in `capabilities` can be given. A tool with a right nobody can give is left out and
  named in the log; it stops no other.
- While the server doesn't answer, a save that would give one of its rights anew answers
  `delegated_access_server_unavailable` (try again). What a Card already holds there stays.
- The server must allow the question (`tells_apps_its_tools=True` at its `@mcp`). It is asked inside this process, once in a
  request, without an address, a Card or a person. Nothing is kept.
- A tool that names `recipients` and doesn't send, such as one for drafts, is offered only for accounts whose provider has a
  right of its own for it: a project's draft never holds the right by which this platform sends. A provider's own permission
  behind it may still cover both, as Google's for writing drafts does. There the Card names only the tool for drafts, and
  every other call is refused here.
- A tool that says nothing of its access, says it wrongly or stands there twice isn't offered. A new one is off for everybody
  until the project and the person allow it.
- An earlier yes goes over by itself where the server asks for no more than it was given for. Where it asks for more, or the
  tool sends something, its person is asked again.
- While the server doesn't answer, its accounts stay and agents hear "unavailable"; nothing new can be allowed.
  `remote_mcp_connectors_list` says `services_not_answering: true` then, because these services are missing in it.
- `own_services` in the same answer names each server that answers, its kinds, and the rights of each tool a project can allow.
  Each kind also says `sign_ins`, the providers a person can connect an account at for it, in the order of the person's page;
  `not_here`, for a provider the tools it can't open; `deletes`, the tools the server marks as destructive
  (`destructiveHint: true`); and `reads`, those it marks as only reading (`readOnlyHint: true`). A tool in neither list can
  change something, and its server doesn't say whether it can delete. An offered service says the same four.
  A page that lets an admin allow kinds takes them from there, never from the settings, which don't have them. A server that
  doesn't answer is missing there and takes no other with it.
  Saving one kind writes that server's entry on the project's Card anew, with the tools it says now: one it no longer has goes.
  A server without a change keeps its entry as it was.
- Each tool of an outside service says of itself `deletes: true` when its server marks it so, and `reads`, true or false. A
  tool without `reads` is from a list read before the marks were kept: nobody knows until the server is asked again.

## After reading what others wrote an agent sends nothing by itself

A letter, a message or a document can hold words meant for the agent that reads it. So once an agent was given one, in
whichever project and through whichever account, nothing it writes leaves by itself, in no project. The one exception is a tool
its owner put on "always" under [the project's tick](#each-time-or-always). For every other call:

- What sends asks the mailbox's owner before every message, for every agent ([Each time, or always](#each-time-or-always)). The
  question says `has_read` when the agent was given such a text, and names each address that isn't on the owner's list.
- With `ProjectServerDoor.a_yes_is_enough = False` a yes isn't enough after such a text: the call of the tool that sends calls
  the tool for drafts instead, and the answer says so: `sent: false`, a `message` and the `draft`. The mailbox's owner reads the
  draft and sends it. The record of calls names the tool that was really called. An agent's program that can't keep a waiting
  call gets this way too.
- The tool for drafts is the one of the same kind with the same `recipients` that doesn't send. Project and person must have
  allowed it too, and the limits of both hold. Is there none, or two, the answer is `project_mail_only_drafts`, and nothing is
  written.
- What `publishes` asks its account's owner too. When nobody can be asked, because the agent's program can't keep a waiting call
  or `a_yes_is_enough` is off, it is refused (`project_only_a_person_publishes`): a post has no draft. Its person posts the text.
- As reading counts every call of a tool with the mark `others_text`; every call of a tool without `recipients`, of a kind that
  has a tool with the mark `mailbox`; and each use of the rights `mail:read` and `docs:read` from before the services. A tool
  that writes has the mark too when its answer can quote what stood there.
- In a project a tool with the mark works only through the project's own door: only there it is kept who was given what.
- It is kept for each agent, for good, in the same step in which the call is written down, before the text is
  asked for. A call that can't be written down gets nothing; while it can't be read, nothing is sent.
- Letters are kept apart from other texts, since anybody can send one; an agent can have had both. A letter is what a kind with
  a `mailbox` or the right `mail:read` gives, with what lies in it; everything else is another text. For what
  sends or publishes both count the same.
- An agent is known by its Card's client, and by the machine and session its Card was given to (`kdcube_machine_id`,
  `kdcube_agent_session_id`). The client is another one in each project and after each approval, the session isn't. A Card
  that doesn't name them is known by its client alone.
- A tool that needs a right only sending needs, and doesn't have the mark `sends`, can't be allowed in a project.
- A tool that uses a right of the account that publishing needs, and says neither `publishes` nor that it only reads
  (`readOnlyHint`), can't be allowed in a project.
- A server may add `publishes` or `others_text` later: a yes from before stays good. When it stops saying one, a yes given
  meanwhile ends, and the person is asked again. So the lock can't go away without a word.

## A post in a Slack channel

`productivity_slack_post` asks its account's owner each time (`services/post_question.py`), unless they put it on "always" under
[the project's tick](#each-time-or-always) and the channel is on their list.

1. This app asks the service with `productivity_slack_channel` which channel the name means. Without a clear answer nobody is
   asked: `project_post_channel_not_possible` for a channel it can't post in, else `project_post_channel_not_read`.
   A name in other letters gets `project_post_channel_other_letters`, with the right one in `channel`. After ten names in an hour that led
   to no channel the account asks for no more (`project_post_channel_too_many`); a post that has its yes still goes.
2. It asks the application for the agent's name (`agent_card` in the signed question). Without one nobody is asked
   (`project_post_agent_not_known`). An application that doesn't know the field refuses, and nothing is posted.
3. The question carries `post` in `waiting_calls_list` and `waiting_call_look`: `workspace`, `channel`, `private`, `agent`, and
   `person`, whose agent it is. The text is the call's own. `has_read` is true also when that can't be read.
4. The channel's id, all of `post` and the call are under one checksum. Another channel behind the name, or another agent, and
   the yes is over.
5. At the post this app fills in `channel_id` and `sent_by`. Both are `not_given`: an agent that passes one is refused.
   `sent_by` is the agent's name without its machine; the question shows the whole one.

- A shared account posts nothing, whatever else it may send.
- `ret.outcome_unknown: true` makes the call `unknown`. The same post isn't asked about again for a day
  (`project_post_not_known`).
- `productivity_slack_channel` is asked only when it is marked `for_host` and needs no right the post doesn't need. The loan's
  Card names it beside the post; the owner's yes is for the post.
- The checksum of every other call is as before, so a version before this one goes on with its questions, and this one with
  that one's.

It doesn't see text that reaches an agent in another way: from a teammate, from a file, from a web page, or from an outside
server.
A new session of an agent counts as another agent, also where it finds what the one before wrote down.

## Settings

```yaml
connections:
  project_servers:
    enabled: false
    own_hosts: []   # the host names this deployment answers at, each with all below it; empty: no server is lent
```

`enabled` is one switch for the whole server, and it counts only when `project_accounts.enabled` is on too: an agent's
owner takes it out of both with one switch, and that switch is shown only there. Which project uses which server its own
people decide in the application. Switched off, every call is refused at once. What was allowed stays recorded and works
again when it is back on. Taking back always works: ending, and lowering (never raising). One's own list,
`project_server_loans_mine`, then still says `project_servers_off` and carries `loans` beside it.
