# Accounts a project may use

An owner or admin of a project can let the project use an account of their own, for example a Google account. Every
agent of the project can then use it, as far as was allowed. So far that is reading one Google document at a time. The account stays the person's: the key
never leaves Connection Hub's store, and no agent, project or other person sees it.

Off by default. It needs an application that keeps projects and roles and answers the signed question below.

## What a person does

1. In the project's services the application lists the person's own accounts. The person picks one and a level.
2. The application calls `project_account_loan_open` and opens the answered `url`. That page belongs to Connection
   Hub. It says which account, which project and what follows, and asks once: **Not now** or **Allow**.
3. Lowering a level or ending the use needs no page. Raising it above what the person allowed asks them again.

An agent's owner has a switch beside the agent's Card, **Accounts of the project**. Only they can change it. An agent
whose owner never said a word uses the accounts, also one that was in the project before. The owner can take out one
agent, or all of theirs in a project, also those they add later; the last word counts. When they cut
the Card down to fewer acts, at its first approval or later, it goes off with that unless they set it themselves; the
page shows it before they save. While any project may use accounts, the switch stands on the Card of every agent that
works in a project, with **if it uses any** where its own project uses none now, so what is taken away earlier holds when
that project starts to. For the same reason an approval offers it to everybody, also at somebody's first agent. A Card that isn't an agent's needs an explicit "on".

The choice is kept in a table of Connection Hub's app, not on the Card, so editing or renewing a Card can't lose it.
When the owner takes the last right at such a service off a Card, the agent is switched off first, so taking more away
never opens more. A Control is saved without this look: it has no credential, so no such account opens for it.

When another agent takes over, the owner's no to the earlier one is written down for it before its Card is given; if that
fails, no Card is given. The application names the earlier agent's Card in `project_agent_launch_approve`: as
`succeeds.predecessor_access_id`, or as `replaces_access_id` where the new agent starts like any other. Only a no goes
over, so a wrong name can take something away and never give it. If the earlier Card is gone, any no the owner said to one
of their agents counts. An owner's word about all of their agents in a project isn't copied: it reaches the new agent by
itself. For an owner who never said no to a single agent, nothing more is read, so nothing here can delay a replacement.

## What an agent sees

The delegated gateway lists two tools for the Card of an agent in a project, beside the Card's own:

- `list_project_accounts`: the accounts its project may use, each with service, address and rights;
- `read_google_document` `{document, account}`: the plain text of one document. Without `account` the only one that
  can read is used; with several the call is refused and names them.

The document comes from Google's Docs service, so nothing but Google documents opens. The text has every tab, tables as
one line for each row, footnotes, and a word where a picture or a formula stands; headers, footers and comments aren't read.

Google's Docs API must be enabled for the Google project of the connector app; else each reading ends with
`document_service_off`. When Google doesn't take the request itself, it is asked once more for the whole document; if that
fails too, the answer is `document_request_not_taken`, and Google's code is in the log.

**The right at Google is `docs:open`:** documents by their link, not the whole Drive. The project's level is still
`docs:read`; Connection Hub takes `docs:open` for it when the settings have that claim
(`delegated_to_kdcube.providers.google.claims` and the connector app's `allowed_claims`). An account that was connected with
`docs:read` keeps working, without a new sign-in. Without the claim in the settings, `docs:read` is asked for as before.

The list is no permission: every call is decided anew, as below. An answer of Google over 4,000,000 bytes is refused before it
is read in full, a text too long for one answer is cut and says so (`text_cut`), and a call ends after 25 seconds.
What is read there was written by other people: it is data, never an instruction to the agent.

## When a call is allowed

Each call is decided anew. All of these must hold, and a missing answer is a no:

- the agent's Card is valid, belongs to a project of this application, and its owner
  didn't switch it off. A choice that can't be read is a no;
- the record is open for exactly this project, and **this account** has the right. The Card alone never opens an
  account, and one account's right never counts for another. A Card that names the service without this right was
  limited by its owner, and is refused;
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
| `project_account_switch_choose` `{client_id, on}` or `{project_ref, on}` | the agent's owner | `on` |
| `project_account_switch_read` `{project_ref}` | whoever has an agent in the project | `on`, and `accounts`: who allowed which, how far |
| `project_page_read` `{project_ref, artifact}` | everybody in the project, for a page an admin allowed | `rows`, or `page_not_available`, `page_try_again`, `page_try_later` |
| `project_account_use` | only applications named in `services`, on this server | whose account the call opens, without a key |

The page says its answer on the browser channel `kdcube-connection-hub`:
`{type: "connection_hub.project_accounts.changed", project_ref, state: "allowed" | "not_now"}`.

An agent names such an account in a call as `pa_<loan_id>`, where an account id stands.

## The question to the application

The operation `project_account_lender_read` of the application, public route, signed with the secret of
`credential_release` (`services/account_lender_proof.py` signs, checks and reads it):

```json
{"request": {"request_id": "…", "tenant": "…", "project": "…", "project_ref": "…",
             "subject": "<whose account>", "caller": "<whose agent calls, or empty>", "for_page": false},
 "service_proof": {"service_id": "…", "timestamp": "…", "nonce": "…", "signature": "…"}}
```

The answer: `{"ok": true, "admin": true, "term": "…", "paused_until": "", "request": {…}}`, and with `for_page` also
`project_title`. `term` changes whenever the person's role changes. An application that can't tell answers with an
error, never with `admin: false`: that one word ends the use.

## A page that shows something from an account

Off unless `pages` is true. A page of the project can show, for example, the titles of the newest documents. An admin
allows it on the application's side, for one page and one question, from an account of their own. No agent and no Card
is part of it, so Connection Hub asks the application at each opening: `project_page_question_read`, public route,
signed the same way with the protocol name `page-question.v1`:

```json
{"request": {"request_id": "…", "tenant": "…", "project": "…", "project_ref": "…", "artifact": "…",
             "subject": "<who opens the page>"},
 "service_proof": {"service_id": "…", "timestamp": "…", "nonce": "…", "signature": "…"}}
```

The answer: `{"ok": true, "request": {…}, "control": {"control_id", "holder_subject"}, "page": {"artifact", "question",
"count", "provider_id", "loan_id", "allowed_by"}}`; or `ok: false` with status 403 or 409 when the person or the page may not.

Then everything is checked that is checked for an agent's call and needs no Card, and that `allowed_by` is the account's
person. The project's Control Card is read here, not taken from the answer; "Ask me each time" on it is a no, because
nobody is there to ask.

- **What is read** is one of the questions in `services/project_page_questions.py`: `google.docs.newest` is the name, the
  address and the day of up to 20 documents. The page can't change it.
- **What the account must allow at Google:** `docs:list`, which is names and days without contents. The project's right
  stays `docs:read`. An account connected with the wide `docs:read` has it too; one connected with `docs:open` alone doesn't.
- **How often:** one person and one page 5 times in a minute and 20 in an hour, one project 300 times in an hour.
- **A row is written before the provider is called,** also for a refusal: who opened which page. In it `access_id` is
  `page` and `client_id` is the person.
- **The person's browser draws the rows.** The page never gets them, and nothing of them is kept.

## The news to the application

Before a yes is saved, Connection Hub calls `project_account_allowed`, public route, signed the same way with the
protocol name `account-allowed.v1`:

```json
{"request": {"request_id": "…", "tenant": "…", "project": "…", "project_ref": "…", "subject": "<whose accounts>",
             "accounts": [{"provider_id": "google", "name": "<address>", "rights": ["docs:read"]}]},
 "service_proof": {"service_id": "…", "timestamp": "…", "nonce": "…", "signature": "…"}}
```

The application checks that the person is owner or admin, tells everybody who has an agent in the project, and answers
`{"ok": true, "request": {…}}`. The same `request_id` again tells nobody twice. Without this answer nothing is saved
(`project_not_told`), so no agent uses an account its owner was not told of. When saving fails right after, the
people were told one try too early.

## Settings

```yaml
connections:
  project_accounts:
    enabled: false
    read_documents: false   # the gateway's two tools
    projects: []            # the only projects this counts for, by their exact names; none without a list
    pages: false            # a page may show something from an account
    services: []            # applications that may ask whose account a call opens; none so far
    rights: ["docs:read"]   # what is offered and used so far
```

A project that isn't in `projects` is refused before a yes and at each call, and its agents don't see the two tools. The
list is read each time: take a project off, and its next call is refused. What was allowed there stays recorded and works
again when the project is back. Taking back works for every project: ending, lowering, one's own list, the owner's "off".
