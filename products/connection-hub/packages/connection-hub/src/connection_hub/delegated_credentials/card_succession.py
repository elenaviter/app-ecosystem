# SPDX-License-Identifier: MIT

"""One agent takes over from another of the same person: what its new Card may hold, and that it is given once.

Two Cards are named in the request, and each has one part:

* the **proof** is the Card the new agent already runs with; it says which agent asks, and from which machine;
* the **predecessor** is the Card of the agent it takes over from, in the project the new Card is for. It is the
  ceiling: the new Card holds at most what the predecessor holds at the moment of the decision.

Both are read here, at that moment. That this agent takes over from that one is the application's word and proves
nothing: the person's own permission for this act is asked before (``agent_launch_consent.ROTATE_SHARED``). The
predecessor stays active until its agent leaves the project, so that it can hand over its work. The new Card is fixed at
the decision, so neither gains from the other afterwards.

**A predecessor near its end is no ground.** A person can give an access a fixed end, which no renewal moves; it stands with
the Card's credential, not on the Card. The new Card gets the usual end, so it would outlast that one. A fixed end nearer
than the longest one a person can choose there (``automation_access.DELEGATED_SESSION_MAX_TTL_SECONDS``) may be theirs, and
gives nothing. A later one is only the first end of the approval. One that can't be read gives nothing either.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from connection_hub.delegated_credentials.agent_launch_consent import ROTATE_SHARED, AgentLaunchScope
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT, CARD_KIND_AUTOMATION
from connection_hub.delegated_credentials.cards.model import CardAuthority
from connection_hub.delegated_credentials.catalog.drift import selected_named_service_operations
from connection_hub.delegated_credentials.controls.effective import _intersect_values
from connection_hub.delegated_credentials.oauth.device import DEVICE_REQUEST_TTL_SECONDS
from connection_hub.hub.authenticator_store import schema_for_scope
from connection_hub.invocation_policy.models import POLICY_ONCE, SURFACE_OUTER


class CardSuccessionRefused(ValueError):
    """The new Card is not given; ``str()`` is the code."""


@dataclass(frozen=True)
class HeldCard:
    """One active Card as stored, the same Card under its Control, and how often each operation may be called."""

    card: CardAuthority
    effective: CardAuthority
    policies: tuple[Any, ...] = ()
    ends_soon: bool = False   # its credential has a fixed end that a person may have chosen, or has none left


@dataclass(frozen=True)
class SucceedingCard:
    """The new Card a succession gives, by its id, and what the person's permission was asked for."""

    access_id: str
    project_ref: str
    owner_subject: str
    machine: str
    runtime: str
    account_fingerprint: str


def _is_agents_card(card: CardAuthority) -> bool:
    """Whether this is an agent's own Card, by its kind and its source, as the step that attaches it to a project asks.

    An agent on a person's machine signs in as a general client, so its Card is of the kind "automation"
    (``automation_access.oauth_card_kind``); "agent" is a hosted agent's. A Card that a person made by hand has the source
    "manual" and is none. Another general client of the same person that signed in by OAuth looks the same here: only the
    application's own choice of the two Cards keeps it out.
    """
    return card.card_kind in {CARD_KIND_AGENT, CARD_KIND_AUTOMATION} and card.source in {"oauth", "agent"}


async def may_attach_for_owner(claims: Any, consents: Any, *, card: CardAuthority, project_ref: str) -> bool:
    """Whether somebody other than its owner may bind this new Card in this project.

    Only the owner binds a further project's Card. The exception is a Card that a succession gave in this very project,
    while the owner's permission for that act is active. Both are read here, at this moment. That the Card is new, and so
    is bound once, is the planner's own rule for every such Card.
    """
    given = await claims.given_card(access_id=card.access_id)
    if (given is None or given.access_id != card.access_id or given.project_ref != project_ref
            or given.owner_subject != card.grantor_subject or not _is_agents_card(card)):
        return False
    consent = await consents.read(project_ref=project_ref, owner_subject=given.owner_subject)
    if consent is None or consent["scope"] is None:
        return False
    return AgentLaunchScope.from_input(consent["scope"]).permits_fingerprint(
        machine=given.machine, runtime=given.runtime, account_fingerprint=given.account_fingerprint,
        action=ROTATE_SHARED, now=datetime.now(timezone.utc))


async def succeeding_selection(
    read_held: Any, *, owner_subject: str, project_ref: str, proof_access_id: str, predecessor_access_id: str,
    machine: str, runtime_session_id: str, resource: str, proposal: Mapping[str, Any],
) -> dict[str, Any]:
    """What the new Card gets: the proposal, no wider than the predecessor. ``read_held(access_id)`` reads one active
    Card of this owner, or ``None``; a Card of somebody else is ``None`` too."""
    if not proof_access_id or not predecessor_access_id or proof_access_id == predecessor_access_id:
        raise CardSuccessionRefused("card_succession_request_invalid")
    proof = await read_held(proof_access_id)
    if (proof is None or proof.card.grantor_subject != owner_subject or not _is_agents_card(proof.card)
            or not machine or not runtime_session_id
            or asserted_session(proof.card) != (machine, runtime_session_id)):
        raise CardSuccessionRefused("card_succession_proof_refused")
    old = await read_held(predecessor_access_id)
    binding = old.card.control_card if old is not None else None
    if (old is None or old.card.grantor_subject != owner_subject or not _is_agents_card(old.card)
            or binding is None or binding.issuer_kind != "application" or binding.issuer_ref != project_ref):
        raise CardSuccessionRefused("card_succession_predecessor_refused")
    if old.ends_soon:
        raise CardSuccessionRefused("card_succession_predecessor_ends")

    # The stored Card and the one under its Control: a Control that adds something adds it to the new Card itself.
    ceilings = (old.card, old.effective)
    grants = tuple((proposal.get("resource_grants") or {}).get(resource) or ())
    operations = tuple((proposal.get("resource_operations") or {}).get(resource) or ())
    for ceiling in ceilings:
        grants = _intersect_values(grants, tuple(ceiling.resource_grants.get(resource, ())))
        operations = _intersect_values(operations, tuple(ceiling.resource_operations.get(resource, ())))
    # Allowed once is allowed to the old agent. Both Cards are active for a while, so on the new one it would be a second
    # time: the new agent asks the person when it needs it.
    modes = dict.fromkeys(operations, "always")
    for policy in old.policies:
        authority = policy.authority
        if (authority.surface == SURFACE_OUTER and authority.resource == resource and authority.operation in modes
                and policy.mode == POLICY_ONCE):
            del modes[authority.operation]
    if not grants or not modes:
        raise CardSuccessionRefused("card_succession_nothing_to_give")
    return {"resource_grants": {resource: list(grants)}, "resource_operations": {resource: sorted(modes)},
            "named_service_operations": _named(proposal, resource, ceilings), "account_scope": {},
            "invocation_policies": {resource: modes}}


def asserted_session(card: CardAuthority) -> tuple[str, str]:
    """The machine and the agent session this Card was given to."""
    metadata = getattr(card, "client_metadata", None)
    metadata = metadata if isinstance(metadata, Mapping) else {}
    nested = metadata.get("client_metadata")
    asserted = nested if isinstance(nested, Mapping) else metadata
    return str(asserted.get("kdcube_machine_id") or ""), str(asserted.get("kdcube_agent_session_id") or "")


def _named(proposal: Mapping[str, Any], resource: str, ceilings: tuple[CardAuthority, ...]) -> dict[str, Any]:
    wanted = proposal.get("named_service_operations")
    wanted = (wanted.get(resource) or {}) if isinstance(wanted, Mapping) else {}
    held = [selected_named_service_operations(ceiling).get(resource, {}) for ceiling in ceilings]
    kept = {namespace: sorted(set(names).intersection(*(one.get(namespace, ()) for one in held)))
            for namespace, names in wanted.items()}
    kept = {namespace: names for namespace, names in kept.items() if names}
    return {resource: kept} if kept else {}


class PostgresCardSuccession:
    """One predecessor is the ground for one new Card only. The primary key says so, not a look before the write."""

    def __init__(self, *, pool: Any, tenant: str, project: str) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_card_succession"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    predecessor_access_id TEXT PRIMARY KEY, proof_access_id TEXT NOT NULL, receipt TEXT NOT NULL,
                    claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), given_at TIMESTAMPTZ
                )
            """)
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS succeeding JSONB")
            await connection.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_card_succession_new_card
                                         ON {self._table} ((succeeding->>'access_id'))""")

    async def given_card(self, *, access_id: str) -> SucceedingCard | None:
        """The succession that gave this Card. One only claimed, whose Card was never approved, is none."""
        async with self._pool.acquire() as connection:
            kept = await connection.fetchval(
                f"""SELECT succeeding FROM {self._table}
                    WHERE succeeding->>'access_id'=$1 AND given_at IS NOT NULL""", access_id)
        if kept is None:
            return None
        return SucceedingCard(**(json.loads(kept) if isinstance(kept, str) else kept))

    async def held_by(self, *, predecessor_access_id: str) -> str:
        """The receipt of the decision that holds this predecessor now, or ``""``."""
        async with self._pool.acquire() as connection:
            return await connection.fetchval(
                f"SELECT receipt FROM {self._table} WHERE predecessor_access_id=$1", predecessor_access_id) or ""

    async def claim(self, *, predecessor_access_id: str, proof_access_id: str, receipt: str, instead_of: str = "",
                    succeeding: SucceedingCard | None = None) -> bool:
        """Take this predecessor for this one decision. The same decision may ask again.

        Another device request, of whichever agent, takes over only when the earlier one, named by ``instead_of``, gave no
        Card and can't give one any more: its device request has lapsed. ``succeeding`` is the Card this decision gives;
        without it only the owner can bind that Card. A Card another predecessor's claim already names is refused, also
        when that claim has lapsed: whether its Card was given after all is not known here.
        """
        try:
            return await self._claim(predecessor_access_id, proof_access_id, receipt, instead_of, succeeding)
        except Exception as exc:
            if getattr(exc, "sqlstate", "") == "23505":  # unique_violation, on the new Card's index
                return False
            raise

    async def _claim(self, predecessor_access_id: str, proof_access_id: str, receipt: str, instead_of: str,
                     succeeding: SucceedingCard | None) -> bool:
        async with self._pool.acquire() as connection:
            # Through text: a pool with a jsonb codec would store the record as one JSON string, and no query finds it.
            return await connection.fetchval(
                f"""INSERT INTO {self._table} AS held (predecessor_access_id, proof_access_id, receipt, succeeding)
                    VALUES ($1,$2,$3,($6::text)::jsonb)
                    ON CONFLICT (predecessor_access_id) DO UPDATE
                    SET proof_access_id=EXCLUDED.proof_access_id, receipt=EXCLUDED.receipt,
                        succeeding=CASE WHEN held.receipt=EXCLUDED.receipt THEN held.succeeding ELSE EXCLUDED.succeeding END,
                        claimed_at=CASE WHEN held.receipt=EXCLUDED.receipt THEN held.claimed_at ELSE NOW() END
                    WHERE (held.receipt=EXCLUDED.receipt AND held.proof_access_id=EXCLUDED.proof_access_id)
                       OR (held.receipt=$4 AND held.given_at IS NULL
                           AND held.claimed_at < NOW() - make_interval(secs => $5))
                    RETURNING TRUE""",
                predecessor_access_id, proof_access_id, receipt, instead_of, float(DEVICE_REQUEST_TTL_SECONDS),
                json.dumps(asdict(succeeding)) if succeeding is not None else None,
            ) is True

    async def given(self, *, predecessor_access_id: str, receipt: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""UPDATE {self._table} SET given_at=COALESCE(given_at, NOW())
                    WHERE predecessor_access_id=$1 AND receipt=$2""", predecessor_access_id, receipt)
