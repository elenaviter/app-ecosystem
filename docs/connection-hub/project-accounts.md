# Accounts a project may use

An owner or admin of a project can let the project use an account of their own, for example a Google account. Every
agent of the project can then read or write through it, as far as was allowed. The account stays the person's: the key
never leaves Connection Hub's store, and no agent, project or other person sees it.

Off by default. It needs an application that keeps projects and roles and answers the signed question below.

## What a person does

1. In the project's services the application lists the person's own accounts. The person picks one and a level.
2. The application calls `project_account_loan_open` and opens the answered `url`. That page belongs to Connection
   Hub. It says which account, which project and what follows, and asks once: **Not now** or **Allow**.
3. Lowering a level or ending the use needs no page. Raising it above what the person allowed asks them again.

An agent's owner has a switch on the agent's Card, **Accounts of the project**. Only they can change it. It is on
unless they turned it off, and it starts off when they cut the Card down to single acts at its first approval. A Card
that isn't an agent's needs an explicit "on".

## When a call is allowed

Each call is decided anew. All of these must hold, and a missing answer is a no:

- the agent's Card is valid, belongs to a project of this application, and its switch is on;
- the record is open for exactly this project, and **this account** has the right. The Card alone never opens an
  account, and one account's right never counts for another;
- the right is offered here (`rights` below), and the project's Control has it too. A Control or Card set to "ask each
  time" is refused until a person can be asked, and a Control that widens a Card ("either one") opens no account;
- the application says that the person is still owner or admin, in the same term as at their yes, and pauses neither
  them nor the person whose agent calls;
- the account is the one that was chosen, signed in, and its provider allows the act.

Before the account is opened a row is written: agent, record, right, act, time, and a refusal's reason. Never what
was read or written. Rows are kept for 30 days. The account's person and the project's owners and admins can read them.
If the row can't be written, the call is refused.

## When it ends

- the person or another owner or admin ends it;
- the person is no longer owner or admin, or left and came back (a new term), noticed at the next call;
- the account is disconnected: its use in every project ends first, and if that fails the account stays connected;
- somebody signs in anew and the provider has no fixed id for its accounts, as with mail over IMAP.

A pause or a missing answer ends nothing. It works again by itself.

## Operations

All take the person from the browser's session, never from the request.

| Operation | For whom | Answer |
| --- | --- | --- |
| `project_account_loans_read` `{project_ref}` | owners and admins | `loans`, `rights_offered` |
| `project_account_loans_mine` `{}` | everybody, about their own accounts | `loans` with the project of each |
| `project_account_loan_uses` `{project_ref, loan_id}` | the account's person, owners and admins | `uses`, newest first |
| `project_account_loan_open` `{project_ref, loans: [{account_id, rights}]}` | owners and admins | `url` of the page |
| `project_account_loan_lower` `{project_ref, loan_id, rights}` | owners and admins | the changed record; above what was allowed `lender_must_allow` |
| `project_account_loan_end` `{project_ref, loan_id}` | the account's person, owners and admins | `ended` |
| `project_account_question_read`, `project_account_question_answer` | this browser of this person, once, for ten minutes | used by the page itself |
| `project_account_use` | only applications named in `services`, on this server | whose account the call opens, without a key |

The page says its answer on the browser channel `kdcube-connection-hub`:
`{type: "connection_hub.project_accounts.changed", project_ref, state: "allowed" | "not_now"}`.

An agent names such an account in a call as `pa_<loan_id>`, where an account id stands.

## The question to the application

The operation `project_account_lender_read` of the application, public route, signed with the secret of
`credential_release` (`connection_hub.account_lender_proof` signs, checks and reads it):

```json
{"request": {"request_id": "…", "tenant": "…", "project": "…", "project_ref": "…",
             "subject": "<whose account>", "caller": "<whose agent calls, or empty>", "for_page": false},
 "service_proof": {"service_id": "…", "timestamp": "…", "nonce": "…", "signature": "…"}}
```

The answer: `{"ok": true, "admin": true, "term": "…", "paused_until": "", "request": {…}}`, and with `for_page` also
`project_title`. `term` changes whenever the person's role changes. An application that can't tell answers with an
error, never with `admin: false`: that one word ends the use.

## Settings

```yaml
connections:
  project_accounts:
    enabled: false
    services: ["kdcube-services@1-0"]   # who may ask whose account a call opens
    rights: ["docs:read"]               # what is offered and used so far
```
