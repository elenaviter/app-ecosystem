"""How this app asks the platform to approve a waiting device for a person who allowed it.

The platform has a general call for it (``approve_device_for_person``): which application, which resource, which profile and
what of the device must match stands in this app's own settings, under ``device_approvals``. A platform without that call
is asked the earlier way. Where the call exists there is no way back to the earlier one: a missing entry refuses.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from starlette.responses import JSONResponse

LOGGER = logging.getLogger("connection-hub.device-approval")

# What an entry for an agent's launch has to ask for, by these names: the call of the project host carries them.
DEVICE_FACTS = ("machine", "runtime", "runtime_session_id", "account_fingerprint")
# What the person's yes counts for. Not the session: it is a new one at each start.
YES_FACTS = ("machine", "runtime", "account_fingerprint")
EARLIER_PROFILE = "worker"
# A yes from before the settings had an entry was given for this profile, and its device was compared like this.
EARLIER_MATCH = {
    "machine": {"field": "kdcube_machine_id"},
    "runtime": {"field": "kdcube_agent_provider"},
    "account_fingerprint": {"field": "kdcube_agent_account.email", "compare": "sha256"},
}

# The project host knows these codes. The general ones stay in the log until it knows them too.
_PRESENT_CODES = {
    "device_approval_required": ("board_launch_approval_required", 403),
    "device_approval_not_declared": ("agent_launch_approval_profile_unavailable", 503),
    "device_approval_profile_changed": ("agent_launch_approval_requires_updated_consent", 409),
    "device_approval_profile_unavailable": ("board_launch_worker_profile_unavailable", 409),
    "device_approval_facts_invalid": ("agent_launch_approval_profile_unavailable", 503),
    "device_approval_device_mismatch": ("board_launch_device_mismatch", 403),
    "device_approval_new_access_required": ("board_launch_new_card_required", 409),
    "device_approval_nothing_within_limit": ("board_launch_nothing_within_approval", 409),
}


def general_calls() -> tuple[Any, Any] | None:
    """The platform's two general calls, prepare and approve; ``None`` when it has none yet."""
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes

    prepare, approve = (getattr(routes, name, None) for name in ("prepare_device_approval", "approve_device_for_person"))
    return (prepare, approve) if callable(prepare) and callable(approve) else None


def present_refusal(result: Mapping[str, Any], status: int) -> dict[str, Any]:
    code = str(result.get("error") or "agent_launch_approval_unavailable")
    known = _PRESENT_CODES.get(code)
    if known is not None:
        LOGGER.warning("device approval refused code=%s setting=%s", code, result.get("setting") or "")
        code, status = known
    return {"ok": False, "error": code, "status": status}


def _readable_match(match: Any) -> bool:
    return isinstance(match, Mapping) and set(YES_FACTS) <= set(match) and all(
        isinstance(match[name], Mapping) and isinstance(match[name].get("field"), str) and match[name]["field"]
        for name in YES_FACTS)


async def prepare(request: Any, *, owner: Mapping[str, Any], application: str, resource: str) -> dict[str, Any]:
    """What the person is asked for; from the general call also ``profile`` and ``match``, to be kept with their yes."""
    calls = general_calls()
    if calls is None:
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.routes import (
            prepare_board_launch_profile,
        )
        return await prepare_board_launch_profile(request, owner=owner, resource=resource)
    prepared = await calls[0](request, owner=owner, application=application, resource=resource)
    if prepared.get("ok") is not True:
        return present_refusal(prepared, int(prepared.get("status") or 503))
    if set(prepared.get("match") or ()) != set(DEVICE_FACTS) or not _readable_match(prepared["match"]):
        return present_refusal({"error": "device_approval_facts_invalid"}, 503)
    return prepared


def kept_terms(profile: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]] | None:
    """The profile the person's yes was given for, and how the device was compared then. ``None``: it can't be read.

    Only a yes that names neither is from before. One that names half of it, or something unreadable, approves nothing:
    without its facts it would count for every device."""
    if "profile" not in profile and "match" not in profile:
        return EARLIER_PROFILE, EARLIER_MATCH
    name, match = profile.get("profile"), profile.get("match")
    return (name, match) if isinstance(name, str) and name and _readable_match(match) else None


def limited_to(match: Mapping[str, Any], launch: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """The facts of this launch, which the person's yes was just found to cover, as the platform compares them."""
    return {name: {**{key: match[name][key] for key in ("field", "compare") if match[name].get(key)}, "value": launch[name]}
            for name in YES_FACTS}


class CardSuccession:
    """The new agent takes over from another of the same person in the project: its Card is no wider than that one's."""

    def __init__(
        self, *, request: Any, claims: Any, access: Any, owner: str, launch: Mapping[str, str],
        proof_access_id: str, predecessor_access_id: str,
    ) -> None:
        self.names = {"proof_access_id": proof_access_id, "predecessor_access_id": predecessor_access_id}
        self._request, self._claims, self._access = request, claims, access
        self._owner, self._launch = owner, launch

    async def select(self, selection: Mapping[str, Any], *, receipt: str, client: Any, entry_resource: str) -> Any:
        """What the new Card may hold, with the predecessor taken for this decision; else the refusal."""
        from connection_hub.delegated_credentials.card_succession import (
            CardSuccessionRefused, SucceedingCard, succeeding_selection,
        )
        from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http.routes import (
            get_device_grant_store,
        )

        launch, [resource] = self._launch, list(selection["resource_operations"])

        async def read_held(access_id: str) -> Any:
            return await self._access.held_card(grantor_subject=self._owner, access_id=access_id)

        try:
            chosen = await succeeding_selection(
                read_held, owner_subject=self._owner, **self.names, project_ref=launch["project_ref"],
                machine=launch["machine"], runtime_session_id=launch["runtime_session_id"], resource=resource,
                proposal=selection)
            # The new Card by its id, as the consent decision resolves it next: the record names it for the step that
            # binds it in this project.
            identity = await self._access.resolve_oauth_card_identity(
                grantor_subject=self._owner, client_id=client.client_id, entry_resource=entry_resource,
                client_metadata=client.snapshot())
            if identity.get("ok") is not True or identity.get("existing") or not identity.get("access_id"):
                raise CardSuccessionRefused("card_succession_new_card_required")
        except CardSuccessionRefused as exc:
            return JSONResponse(status_code=403, content={"error": str(exc)})
        except Exception:  # noqa: BLE001 - a Card, its Control or a policy that can't be read is no ground for a new Card
            LOGGER.warning("card succession unreadable", exc_info=True)
            return JSONResponse(status_code=503, content={"error": "card_succession_unavailable"})
        predecessor = self.names["predecessor_access_id"]
        earlier = await self._claims.held_by(predecessor_access_id=predecessor)
        given = (bool(earlier) and earlier != receipt
                 and await get_device_grant_store(self._request).approval_receipt(earlier) is not None)
        if given:
            # Its reply was lost before it was written down. The approval's own record ends after a while, so it is now.
            await self._claims.given(predecessor_access_id=predecessor, receipt=earlier)
        if given or not await self._claims.claim(
            predecessor_access_id=predecessor, proof_access_id=self.names["proof_access_id"], receipt=receipt,
            instead_of=earlier,
            succeeding=SucceedingCard(
                access_id=str(identity["access_id"]), project_ref=launch["project_ref"], owner_subject=self._owner,
                machine=launch["machine"], runtime=launch["runtime"], account_fingerprint=launch["account_fingerprint"]),
        ):
            return JSONResponse(status_code=409, content={"error": "card_succession_already_used"})
        return chosen

    async def given(self, receipt: str) -> None:
        await self._claims.given(predecessor_access_id=self.names["predecessor_access_id"], receipt=receipt)
