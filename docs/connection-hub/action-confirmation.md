# Action confirmation (service-only)

A **registered service** can ask one named person to approve or deny a few
sentences on their own device, for example "Show the secret X of project Y".
Connection Hub shows the sentences to that person only and tells the service the
decision, once.

**An approval gives no access to anything.** It carries no client, scope, grant,
Card or token. What follows from it is the service's own rule, checked again on
the service's side. That is the difference from the OAuth device flow.

```text
 service                    Connection Hub                   the named person
 ───────                    ──────────────                   ────────────────
 create(person, lines) ───► pending, for 5 minutes
        ◄── id, path
 sends the link ───────────────────────────────────────────► opens it, signed in
                            shows the lines, only to them ◄── read
                            approved or denied, once      ◄── decide
 poll(id) ────────────────► the decision and who made it,
        ◄── approved        given once; then used up
 checks its own rules,
 then acts
```

## The Four Operations

All are `POST …/connection-hub@1-0/operations/<name>`.

| Operation | Who | Sends | Gets |
| --- | --- | --- | --- |
| `action_confirmation_create` | the service | `subject` (the person's platform id), `lines`, `purpose`, `service_proof` | `confirmation_id`, `expires_at`, `confirm_path` |
| `action_confirmation_poll` | the service that asked | `confirmation_id`, `service_proof` | `status`, `decided_by` |
| `action_confirmation_read` | the named person, signed in | `confirmation_id` | the lines, the service's label, the state |
| `action_confirmation_decide` | the named person, signed in, with a csrf token | `confirmation_id`, `decision` (`approved` or `denied`) | `ok` |

- **`lines`:** one to four sentences of at most 200 characters, without control
  characters. Write what will happen in words the person understands.
- **`confirm_path`** is a path on this deployment. The service puts the public
  address in front and sends it to the person.

| `status` of a poll | Means |
| --- | --- |
| `pending` | no decision yet |
| `approved`, `denied` | the decision, with `decided_by`; returned by one poll only |
| `replayed` | an earlier poll has already fetched it |
| `expired` | the time is over, the id never existed, or another service asked |

A service that loses the answer of the deciding poll gets `replayed` and has to
ask the person again. It never treats `replayed` as an approval.

## Who May Ask

All of these must hold:

1. `connections.delegated_credentials.admission` is enabled, and the service is
   registered and enabled in it.
2. Its `resources` name `urn:kdcube:action-confirmation`.
3. The proof verifies with that service's own `secret_ref`, at least 32 bytes:

   ```text
   HMAC-SHA256(service secret,
     "connection-hub.action-confirmation.v1\n" + service_id + "\n" + timestamp + "\n" + nonce + "\n"
     + operation + "\n" + "urn:kdcube:action-confirmation\n" + digest)  → lowercase hex
   ```

   `digest` is the SHA-256 of the canonical JSON of `subject`, `lines` and
   `purpose` for a create, and of the `confirmation_id` for a poll. So a proof
   for one request fits no other.
4. The timestamp is within `max_clock_skew_seconds`, and the nonce is used once
   across all replicas.

`proof(...)` and `request_digest(...)` in
`connection_hub.delegated_credentials.action_confirmation` make both.

## What Each Side Can't Learn Or Do

- **Anyone but the named person** gets "not found", for reading and for deciding,
  like for an id that never existed.
- **Another service** gets `expired` for an id that isn't its own, and the
  confirmation stays as it was for the one that asked.
- **The log** has the service, the operation and the outcome, never the sentences
  or the person.

## Where It Is Kept

One record in Redis under a digest of the id, for five minutes. There is no
durable copy: after a lost Redis the service asks again. When Redis can't
answer, every operation returns `503 action_confirmation_unavailable`, and
nothing counts as approved.
