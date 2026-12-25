# Outside MCP servers a project may use

An owner or admin of a project can let its agents call tools of an MCP server they added for themselves
([custom MCP connector](custom-mcp-connector.md)). The server stays the person's: its sign-in never leaves Connection
Hub's store, and no agent, project or other person sees it.

It goes the way of [accounts a project may use](project-accounts.md): the same page that asks once, the same questions
to the application, the same switch of an agent's owner, the same trace. This page says what differs.

## What a person allows

One tool in one version. The version is a fingerprint of the tool's name, description and both schemas. When the server
changes any of them, the tool is gone from the agents' lists and refused until the person looks at it again. A new tool
is never allowed by itself. Nothing says whether a tool only reads, so every tool counts as one that can change things.

Before the yes the page names the server's address and every tool, and says: *What agents do there happens under your
sign-in. What they send goes to this server.* A tool that changed since their last yes is marked there, with what the
server says about it now.

**What the server's person said last is the limit.** A new yes replaces the one before, and what they take out themselves
needs a new yes to come back. Another owner or admin sets the tools only within that limit, and never changes it.

## Which servers

- Over `https` and at a public address only, also when `remote_mcp.outbound` allows more for a person's own use. The
  address is checked again at each connection, and a redirect isn't followed.
- None at a host in `own_hosts`, nor one whose sign-in goes there: that sign-in would be the person's own access here.
- At most 8 for a project and 60 tools for a server.

## What an agent sees

One entry in the delegated gateway for each server, `connection-hub:project-server:<loan id>` of the kind
`project_servers`, with the allowed tools under their own names, descriptions and schemas. `short_name` beside them is
the name the person gave the server. Nothing else the server says about a tool is passed on. A server that doesn't
answer within 6 seconds is left out of that list; the others stay.

## When a call is allowed

Each call is decided anew. All of these must hold, and a missing answer is a no:

- the agent's Card is valid and belongs to the project, and its owner left the project's accounts on;
- the project's own switch for outside MCP servers is on. A Control that widens a Card ("either one"), and a Card or
  Control that asks a person each time before an outside server, are refused;
- the record is open for exactly this project and names this tool in the version the server has now;
- the application says the person is still owner or admin, in the same term as at their yes, and pauses nobody;
- the server is still there and on, with the address and the sign-in it had at the yes, and it may be lent (above).

The row in the trace is written first, with the tool's name and never with what was sent or answered. A call ends after
25 seconds; the agent is told that the server may have done it all the same. An answer or an error that holds the
person's sign-in isn't passed on. That stops a server that repeats what it was sent; a hostile one has the sign-in anyway.

## When it ends

As with accounts, and also when the person removes the server. Its use in every project ends before the server is
removed; if that fails, the server stays. A new sign-in ends nothing, but no call gets through either: each is refused
with `lender_must_allow_again`, and the project's row says `allow_again`, until the person says yes to it once more. A server that can't be found at a call is only refused:
its record may be away for a moment.

When the server no longer takes the sign-in, or it can't be renewed, a call is refused with `lender_must_sign_in_again`
and isn't marked as worth another try. A server that is only away stays `retryable`. The project's row then says
`sign_in_needed` with `sign_in_refused` once the server itself answered 401, until it takes the sign-in again or the person
signs in anew. A 403 may be about one tool, and a failed renewal may be a short outage: neither changes the row.
The person's own list, `remote_mcp_connectors_list`, says `sign_in_refused` for that server too.

## Operations

All take the person from the browser's session, never from the request.

| Operation | For whom | Answer |
| --- | --- | --- |
| `project_server_loans_read` `{project_ref}` | owners and admins | `offered`: whether one can be added; `loans`: `changed` names the tools the server has changed |
| `project_server_loans_mine` `{}` | everybody, about their own servers | `loans` with the project of each |
| `project_server_loan_uses` `{project_ref, loan_id}` | the server's person, owners and admins | `uses`, newest first |
| `project_server_loan_open` `{project_ref, connector_id, tools: {name: fingerprint}}` | owners and admins | `url` of the page |
| `project_server_loan_lower` `{project_ref, loan_id, tools: [name]}` | owners and admins | the changed record |
| `project_server_loan_end` `{project_ref, loan_id}` | the server's person, owners and admins | `ended`, also while this is switched off |
| `project_server_question_read`, `project_server_question_answer` | this browser of this person, once, for ten minutes | used by the page itself |

`project_account_switch_read` names the servers under `servers`. In the news to the application a server is
`{"provider_id": "mcp_server", "name": "<its name>", "rights": ["tool:<tool name>"]}`.

## Settings

```yaml
connections:
  project_servers:
    enabled: false
    own_hosts: []   # the host names this deployment answers at, each with all below it; empty: no server is lent
    projects: []    # the projects this counts for, by their exact references; empty: none
```

A project counts here only when `project_accounts` is on and lists it too: an agent's owner takes it out of both with one
switch, and that switch is shown only there.
