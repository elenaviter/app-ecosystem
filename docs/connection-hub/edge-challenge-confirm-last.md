# Connecting an account from the application: the person confirms last

A signed-in person connects their own provider account (today: Telegram) to
their platform user, starting from the application. The application's bot reports
which account answered, and nothing is connected until the same signed-in person
confirms the account they are shown.

| Step | Who | Operation | What changes |
| --- | --- | --- | --- |
| 1 | the person, signed in | `connection_edge_challenge_create` with `confirm_last: true` | a code, 10 minutes, one use |
| 2 | the provider account, through the application's bot | `connection_edge_challenge_answer`, `action: offer` | nothing; the bot may ask "Connect this to …?" |
| 3 | the same account | `action: claim`, or `refuse` | the account is put on the code, once; or the code ends |
| 4 | the person who made the code, signed in | `connection_edge_challenge_confirm` with `accept` true or false | the connection; or the code ends |

`connection_edge_challenge_status` shows the person who made the code its state,
the account's name after a claim, and in `replaces` the accounts it would replace.
A finished code asked again answers its connection only while it is still that
person's (`connection_edge_challenge_not_connected` otherwise), never whose it became.
At any later time the account itself can undo the connection its code made, with
`action: disconnect`.

## Why both sides confirm

A code can be opened by somebody else, or be sent to somebody else. The account's
owner sees whose user it is before step 3, and the person sees whose account it is
before step 4. `telegram_connection_edge_complete`, which connects on the
provider's proof alone, refuses such a code
(`connection_edge_challenge_requires_confirmation`).

## One account per person

For Telegram, whose user ids are the same for every bot:

- an account that belongs to another person is refused
  (`connection_edge_belongs_to_another_principal`), whichever bot proved it;
- connecting another account replaces the person's earlier one, in every way a
  code can be finished.

An OIDC subject is unique only within its issuer, so neither rule applies to it.

## The application's report

`connection_edge_challenge_answer` is server to server. All of these must hold:

1. **A registered service** in `connections.delegated_credentials.admission`,
   whose `resources` contain `urn:kdcube:identity:provider-claim:<provider>`. The
   permission to look an account up (`provider-subject`) does not include it.
2. **Its own one-use proof** over every field:

   ```text
   HMAC-SHA256(service secret,
     "connection-hub.edge-challenge-answer.v1\n" + service_id + "\n" + timestamp + "\n" + nonce + "\n"
     + "connection_edge_challenge_answer\n" + "urn:kdcube:identity:provider-claim:<provider>\n"
     + sha256(canonical JSON {"action", "authority_id", "challenge_id", "label", "provider", "provider_subject"}))
   ```

   `connection_hub.hub.challenge_answers.proof` makes it.
3. **A configured bot:** `authority_id` names an enabled authenticator of that
   provider.

The service must take `provider_subject` only from an update the provider itself
delivered to it. It learns whether its report was taken, never whose code it is.
Neither the code nor the account is logged.
