# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Lifecycle service for project-held, per-person Control Cards."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import time
from typing import Any, Callable, Iterable, Mapping

from connection_hub import request_counters
from connection_hub.concurrency import bounded_gather

from connection_hub.agent_account_scope import normalize_account_scope
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE,
    CARD_STATE_REVOKED,
    CONTROL_COMPOSITION_AND,
    CardAuthority,
    CardRecordError,
    NamedServiceSelection,
    authority_is_credentialless,
)
from connection_hub.delegated_credentials.cards.resolver import CardUnavailable
from connection_hub.delegated_credentials.cards.service import (
    CardCommitFailed,
    CardConflict,
    CardServingUnavailable,
    replace_state,
)
from connection_hub.delegated_credentials.caller_writer_gate import CallerWrite, CallerWriteRefused
from connection_hub.delegated_credentials.catalog.descriptors import (
    canonical_digest,
    next_resource_acceptance,
)
from connection_hub.delegated_credentials.catalog.resolver import CatalogUnavailable
from connection_hub.delegated_credentials.catalog.shared_reads import shared_catalog_reads_scope
from connection_hub.delegated_credentials.controls.effective import (
    ControlCardMismatch,
    intersect_card_authority_selection,
)
from connection_hub.delegated_credentials.controls.model import (
    ControlCardError,
    new_credentialless_card,
)
from connection_hub.delegated_credentials.controls.project_person import (
    PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE,
    PROJECT_PERSON_CONTROL_ISSUER_KIND,
    ProjectPersonControlAudit,
    ProjectPersonControlError,
    ProjectPersonControlIdentity,
    bind_project_person_control,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    control_snapshot_is_exact,
    materialize_control_snapshot,
)
from connection_hub.delegated_credentials.project_authorization import (
    ViewerAuthority,
    ViewerSource,
    decision_for_viewer,
    PROJECT_BOARD_RESTARTING,
    unanswered_policy_refusal,
    PROJECT_PERSON_CONTROL_CREATE,
    PROJECT_PERSON_CONTROL_READ,
    PROJECT_PERSON_CONTROL_REVOKE,
    PROJECT_PERSON_CONTROL_UPDATE,
    PROJECT_PERSON_MY_CARD_SEED,
    PROJECT_PERSON_CONTROL_BIND_PROJECT,
    ProjectAuthorizationDecision,
    ProjectAuthorizationError,
    ProjectAuthorizationPort,
    ProjectAuthorizationRequest,
    shared_membership_scope,
)
from connection_hub.delegated_credentials import project_control_binding
from connection_hub.delegated_credentials.card_lifecycle_plan import build_project_person_control
from connection_hub.delegated_credentials.project_identity_authorization import (
    ProjectOperationAuthorizationDecision,
    ProjectOperationRequest,
)
from connection_hub.delegated_credentials.project_identity_lifecycle import (
    MY_CARD_PERSON_PROPERTIES,
    MY_CARD_SELF_ONLY_PROPERTIES,
    PROJECT_PERSON_MY_CARD_ISSUER_KIND,
    ProjectIdentityLifecycle,
    ProjectIdentityLifecycleError,
    ProjectIdentityLifecycleResult,
    ProjectPersonCardIdentity,
)
from connection_hub.delegated_credentials.named_service_policy import clean_text as _clean
from connection_hub.delegated_credentials.resource_operations import (
    normalize_resource_grants,
    normalize_resource_operations,
)


AuthorityFromRecord = Callable[[Any], CardAuthority]
RecordFromAuthority = Callable[[CardAuthority], Any]

PROJECT_PERSON_MY_CARD_SEED_PROVENANCE = "project_person_my_card_seed"
PROJECT_PERSON_MY_CARD_SEED_SCHEMA = "connection_hub.project_person_my_card_seed.v1"
PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE = "project_person_control_migration"
PROJECT_PERSON_CONTROL_MIGRATION_SCHEMA = (
    "connection_hub.project_person_control_migration.v1"
)
PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE = (
    "project_person_control_project_creation"
)
PROJECT_PERSON_CONTROL_PROJECT_CREATION_SCHEMA = (
    "connection_hub.project_person_control_project_creation.v1"
)


# W2203: how many people one read may name (a project's members), and how many are read at once.
PERSON_CONTROLS_READ_MAX = 200
PERSON_CONTROLS_READ_TOGETHER = 8


class _Once:
    """``source`` asked once, its answer shared by every caller (W2203: the viewer of one read is one viewer).

    ``close`` cancels and awaits it while it is still running, so it never outlives the read that asked it."""

    def __init__(self, source: Callable[[], Any]) -> None:
        self._source = source
        self._task: asyncio.Future | None = None

    async def __call__(self) -> Any:
        if self._task is None:
            self._task = asyncio.ensure_future(self._source())
        return await asyncio.shield(self._task)

    async def close(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _person_read_failed() -> dict[str, Any]:
    """W2203: one person's read that raised, as that person's answer; the other people of the read are still answered."""
    return {
        "ok": False,
        "error": "project_person_control_read_unavailable",
        "reason": "person_read_failed",
        "retryable": True,
        "status": 503,
    }


def _seed_request(
    *,
    project_ref: str,
    target_subject: str,
    resource_grants: Mapping[str, Any],
    resource_operations: Mapping[str, Any],
    named_service_operations: Mapping[str, Any] | str,
    account_scope: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    normalized = {
        "project_ref": str(project_ref or "").strip(),
        "target_subject": str(target_subject or "").strip(),
        "resource_grants": normalize_resource_grants(resource_grants),
        "resource_operations": normalize_resource_operations(resource_operations),
        "named_service_operations": NamedServiceSelection.from_stored(
            named_service_operations,
            present=True,
        ).to_stored(),
        "account_scope": normalize_account_scope(account_scope),
    }
    return canonical_digest(normalized), normalized


def _my_card_untouched(authority: CardAuthority) -> bool:
    return bool(
        authority.card_revision == 1
        and not authority.operations
        and not authority.resource_grants
        and not authority.resource_operations
        and authority.named_service_operations.is_none
        and not authority.named_services
        and not authority.account_scope
        and not authority.resource_acceptance
    )


NOT_DELEGABLE = "delegated_access_grants_not_delegable"


def _named_not_delegable(result: Mapping[str, Any], decision: Any) -> dict[str, Any]:
    """Name the grants a save may not add and the project host's reason (W296).

    The bound is the project host's: Problem Board sends why these grants are
    what the acting person may hand out (``delegation_bound`` in the acting
    person's membership evidence). The fixed text about Connection Hub's
    capability list named a setting this path never reads.
    """

    if result.get("error") != NOT_DELEGABLE:
        return dict(result)
    evidence = getattr(decision, "evidence", None) or {}
    actor = evidence.get("actor_membership") if isinstance(evidence, Mapping) else None
    host = actor.get("evidence") if isinstance(actor, Mapping) else None
    reason = str((host or {}).get("delegation_bound") or "").strip() if isinstance(host, Mapping) else ""
    grants = ", ".join(str(grant) for grant in result.get("grants") or ()) or "some permissions"
    refused = dict(result)
    refused["message"] = (
        f"You cannot add {grants} to this Card."
        + (f" {reason}" if reason else " The project does not let you delegate them.")
    )
    if reason:
        refused["reason"] = reason
    return refused


def _serving_state_unavailable(exc: CardServingUnavailable) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "delegated_card_serving_state_unavailable",
        "reason": exc.reason,
        "access_id": exc.access_id,
        "retryable": True,
        "status": 503,
    }


_LOG = logging.getLogger(__name__)


async def _retire(task: "asyncio.Future") -> None:
    """Cancel a question this read owns but no longer needs, and wait for it to finish."""
    if task.done():
        if not task.cancelled():
            task.exception()  # consumed: an unneeded answer's failure is not this read's failure
        return
    task.cancel()
    try:
        await task
    except BaseException:  # noqa: BLE001 - its cancellation or failure belongs to no caller
        pass


class ProjectPersonControlLifecycle:
    """Project-authorized lifecycle over the ordinary durable Card store."""

    def __init__(
        self,
        *,
        host: Any,
        authorization_port: ProjectAuthorizationPort | None,
        authority_from_record: AuthorityFromRecord,
        record_from_authority: RecordFromAuthority,
    ) -> None:
        self._host = host
        self._authorization_port = authorization_port
        self._authority_from_record = authority_from_record
        self._record_from_authority = record_from_authority
        self._project_identities = ProjectIdentityLifecycle(
            host=host,
            authority_from_record=authority_from_record,
            record_from_authority=record_from_authority,
        )

    @staticmethod
    def _identity_failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, ProjectIdentityLifecycleError):
            return {"ok": False, "error": exc.reason, "status": 409}
        if isinstance(exc, CardServingUnavailable):
            return _serving_state_unavailable(exc)
        if isinstance(exc, CardUnavailable):
            return {
                "ok": False,
                "error": "project_identity_edge_unavailable",
                "reason": exc.reason,
                "retryable": True,
                "status": 503,
            }
        if isinstance(exc, (CardConflict, CardCommitFailed)):
            return {
                "ok": False,
                "error": "project_identity_edge_not_committed",
                "reason": getattr(exc, "reason", ""),
                "retryable": True,
                "status": 503,
            }
        raise exc

    @staticmethod
    def _identity_view(
        result: dict[str, Any],
        identity: ProjectIdentityLifecycleResult,
    ) -> dict[str, Any]:
        result["project_identity_edge"] = identity.edge.to_dict()
        result["my_card"] = identity.my_card.to_public_dict()
        result["my_card_created"] = identity.my_card_created
        return result

    async def _authorize(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        operation: str,
        request_id: str,
    ) -> tuple[ProjectAuthorizationRequest, ProjectAuthorizationDecision] | dict[str, Any]:
        # Changing one's own project Control Card is decided by the policy
        # port like any other change: a project admin may (their own included),
        # anyone else is refused there (W260, the operator's rule of
        # 2026-09-26).
        try:
            request = ProjectAuthorizationRequest.build(
                actor_subject=actor_subject,
                project_ref=project_ref,
                target_subject=target_subject,
                operation=operation,
                request_id=request_id,
            )
        except ProjectAuthorizationError as exc:
            return {"ok": False, "error": exc.reason, "status": 400}
        if self._authorization_port is None:
            return {
                "ok": False,
                "error": "project_person_control_authorization_unavailable",
                "reason": "authorization_port_not_configured",
                "retryable": True,
                "status": 503,
            }
        try:
            decision = await self._authorization_port.authorize_project_person_control(
                request
            )
        except Exception:  # noqa: BLE001 - the policy host is an availability boundary
            return {
                "ok": False,
                "error": "project_person_control_authorization_unavailable",
                "reason": "authorization_port_failed",
                "retryable": True,
                "status": 503,
            }
        if not isinstance(decision, ProjectAuthorizationDecision):
            return {
                "ok": False,
                "error": "project_person_control_authorization_invalid",
                "reason": "authorization_decision_type_invalid",
                "retryable": True,
                "status": 503,
            }
        try:
            decision.validate_for(request)
        except ProjectAuthorizationError as exc:
            return {
                "ok": False,
                "error": "project_person_control_authorization_invalid",
                "reason": exc.reason,
                "retryable": True,
                "status": 503,
            }
        if not decision.allowed:
            unanswered = unanswered_policy_refusal(decision.reason, error="project_person_control_authorization_unavailable")
            if unanswered is not None:
                return unanswered
            return {
                "ok": False,
                "error": decision.reason,
                "status": 403,
            }
        return request, await decision_for_viewer(decision, viewer)

    @staticmethod
    def _project_user(identity: ProjectPersonControlIdentity) -> dict[str, Any]:
        """Storage identity only; authorization remains in the injected port."""

        return {
            "user_id": identity.project_subject,
            "roles": [],
            "permissions": [],
        }

    async def _load(
        self,
        identity: ProjectPersonControlIdentity,
    ) -> tuple[Any, str] | dict[str, Any]:
        try:
            loaded = await self._host._load_record_any_state(
                identity.control_id,
                grantor_subject=identity.project_subject,
            )
        except CardUnavailable as exc:
            return {
                "ok": False,
                "error": "project_person_control_unavailable",
                "reason": exc.reason,
                "retryable": True,
                "status": 503,
            }
        if loaded is None:
            return {
                "ok": False,
                "error": "project_person_control_not_found",
                "status": 404,
            }
        record, state = loaded
        try:
            ProjectPersonControlIdentity.from_authority(
                self._authority_from_record(record)
            )
        except ProjectPersonControlError as exc:
            return {
                "ok": False,
                "error": "project_person_control_identity_conflict",
                "reason": exc.reason,
                "status": 409,
            }
        return record, state

    async def _view(
        self,
        *,
        identity: ProjectPersonControlIdentity,
        decision: ProjectAuthorizationDecision,
        catalog: Any = None,
    ) -> dict[str, Any]:
        loaded = await self._load(identity)
        if isinstance(loaded, dict):
            return loaded
        record, state = loaded
        if state == CARD_STATE_ACTIVE:
            try:
                record = await self._host._ensure_control_snapshot(record)
            except CardUnavailable as exc:
                return {
                    "ok": False,
                    "error": "project_person_control_snapshot_unavailable",
                    "reason": exc.reason,
                    "retryable": True,
                    "status": 503,
                }
        authority = dataclasses.replace(
            self._authority_from_record(record),
            state=state,
        )
        card = await self._host._control_card_public_view(
            self._project_user(identity),
            record,
            state=state,
            _delegable_grants=decision.delegable_grants,
            _platform_admin=decision.platform_admin,
            **({} if catalog is None else {"_active": catalog}),
        )
        access = record.to_public_dict()
        access["state"] = state
        access["catalog_drift"] = dict(card.get("catalog_drift") or {})
        access["resource_offers"] = list(card.get("resource_offers") or [])
        return {
            "ok": True,
            "control_card": card,
            "card": card,
            "access": access,
            "authority": authority.to_dict(),
            "project_person_control": identity.to_property(),
            "audit": copy.deepcopy(
                dict(authority.provenance or {}).get(
                    PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE,
                    {},
                )
            ),
        }

    async def get(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
    ) -> dict[str, Any]:
        # Live 2026-10-09 (operator: "waiting 10 seconds for card retrieval is unacceptable"): the read's
        # authorization and the viewer's edit question are independent policy-port questions, so they are
        # asked together instead of one after the other; the view needs only the read's decision.
        # W819: one counted Hub operation for W812's harness (a no-op without an observer).
        with request_counters.operation_scope("project_person_control_get"):
            async with shared_membership_scope():
                return await self._get(viewer=viewer, actor_subject=actor_subject, project_ref=project_ref,
                                       target_subject=target_subject, request_id=request_id)

    async def get_many(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subjects: Iterable[str],
        request_id: str,
    ) -> dict[str, Any]:
        """W2203: several people's Control Cards in one read, each answered exactly as ``get`` answers it.

        Every person is still authorized on its own; what they share is what does not depend on the person: the
        viewer's authority, each membership, the active catalog and each saved catalog version, read once for the
        whole answer (``shared_catalog_reads_scope``), so every Card of it is shown against the same catalog and a
        read of one person and of ten makes the same number of catalog reads. Nothing is kept after the read."""
        subjects = list(dict.fromkeys(str(subject or "").strip() for subject in target_subjects))
        subjects = [subject for subject in subjects if subject]
        if not subjects:
            return {"ok": False, "error": "project_person_controls_targets_missing", "status": 400}
        if len(subjects) > PERSON_CONTROLS_READ_MAX:
            return {"ok": False, "error": "project_person_controls_too_many", "status": 400,
                    "limit": PERSON_CONTROLS_READ_MAX}
        with request_counters.operation_scope("project_person_controls_get"):
            async with shared_membership_scope(), shared_catalog_reads_scope():
                shared_viewer = None if viewer is None else _Once(viewer)

                async def one(subject: str) -> dict[str, Any]:
                    # One person's failure is that person's answer: a raise here would answer the whole read at
                    # once and leave the other people's reads running after both scopes ended. A cancellation is
                    # not an Exception, so it still cancels every read of the request.
                    try:
                        return await self._get(viewer=shared_viewer, actor_subject=actor_subject,
                                               project_ref=project_ref, target_subject=subject, request_id=request_id)
                    except Exception:  # noqa: BLE001 - one person's read is that person's answer
                        _LOG.warning("project person control read failed", exc_info=True)
                        return _person_read_failed()

                try:
                    answers = await bounded_gather((one(subject) for subject in subjects),
                                                   limit=PERSON_CONTROLS_READ_TOGETHER)
                finally:
                    if shared_viewer is not None:
                        await shared_viewer.close()
        return {"ok": True, "people": [{"target_subject": subject, **answer}
                                       for subject, answer in zip(subjects, answers)]}

    async def _get(
        self,
        *,
        viewer: ViewerSource | None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
    ) -> dict[str, Any]:
        started = time.monotonic()
        timings: dict[str, float] = {}
        request_counters.count("person_control_read")

        async def timed(name: str, call):
            begin = time.monotonic()
            try:
                return await call
            finally:
                timings[name] = (time.monotonic() - begin) * 1000.0
                request_counters.phase(name, timings[name])

        async def ask_edit() -> dict[str, Any]:
            # The question is created inside the task, so a task retired before it starts creates nothing.
            return await timed("edit_authorize", self._viewer(
                actor_subject=actor_subject,
                project_ref=project_ref,
                target_subject=target_subject,
                request_id=request_id,
            ))

        catalog: Any = None

        async def ask_viewer() -> ViewerAuthority:
            # The view below describes the catalog the viewer's grants were read from: one request, one read.
            nonlocal catalog
            authority = await viewer()
            catalog = authority.catalog
            return authority

        edit_question = asyncio.ensure_future(ask_edit())
        try:
            authorized = await timed("read_authorize", self._authorize(
                viewer=None if viewer is None else ask_viewer,
                actor_subject=actor_subject,
                project_ref=project_ref,
                target_subject=target_subject,
                operation=PROJECT_PERSON_CONTROL_READ,
                request_id=request_id,
            ))
            if isinstance(authorized, dict):
                # A decided refusal returns at once; the edit question cannot contribute (CodeApp return).
                await _retire(edit_question)
                return authorized
            _request, decision = authorized
            identity = ProjectPersonControlIdentity.build(
                project_ref=project_ref,
                target_subject=target_subject,
            )
            # The edit question keeps running while the view is read; it is awaited only for a view that
            # needs viewer metadata. An unsuccessful view (e.g. not found) returns at once (CodeApp return).
            view = await timed("view", self._view(identity=identity, decision=decision, catalog=catalog))
            if view.get("ok") is not True:
                await _retire(edit_question)
                return view
            view["viewer"] = await edit_question
            return view
        except BaseException:
            await _retire(edit_question)
            raise
        finally:
            _LOG.info("person control read timing total_ms=%.1f read_authorize_ms=%.1f edit_authorize_ms=%.1f "
                      "view_ms=%.1f", (time.monotonic() - started) * 1000.0, timings.get("read_authorize", 0.0),
                      timings.get("edit_authorize", 0.0), timings.get("view", 0.0))

    async def _viewer(
        self,
        *,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
    ) -> dict[str, Any]:
        """What this viewer may do with the Card they are reading (W260).

        Connection Hub is the only Card editor (operator ruling, 2026-09-26):
        a project admin changes any person's Control Card here, and anyone
        else reads it (a person reads their own). The policy port answers,
        with the same question an edit asks, so the view and the save agree.
        """

        admin = await self._authorize(
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_UPDATE,
            request_id=f"{request_id}:viewer",
        )
        if isinstance(admin, dict) and (admin.get("retryable") or int(admin.get("status") or 0) >= 500):
            # W587 follow-up C (EMain 15:54): the policy port could not answer
            # (for example the board was reloading). That is not a refusal, so
            # the viewer is not told "a project admin decides this"; the save
            # is still decided by the port.
            restarting = admin.get("error") == PROJECT_BOARD_RESTARTING
            return {
                "can_edit": None,
                "reason": PROJECT_BOARD_RESTARTING if restarting else "project_person_control_permission_unavailable",
                "retryable": True,
            }
        can_edit = not isinstance(admin, dict)
        return {
            "can_edit": can_edit,
            "reason": (
                "project_person_control_editable_by_project_admin"
                if can_edit
                else "project_person_control_decided_by_admin"
            ),
        }

    async def create(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
        resource_grants: Mapping[str, Any] | None = None,
        resource_operations: Mapping[str, Any] | None = None,
        named_service_operations: Mapping[str, Any] | str | None = None,
        account_scope: Mapping[str, Any] | None = None,
        properties: Mapping[str, Any] | None = None,
        composition_mode: str = CONTROL_COMPOSITION_AND,
        label: str = "",
        manage_url: str = "",
        migration: bool = False,
        project_creation: bool = False,
    ) -> dict[str, Any]:
        if migration and project_creation:
            return {
                "ok": False,
                "error": "project_person_control_seed_origin_conflict",
                "status": 400,
            }
        authorized = await self._authorize(
            viewer=viewer,
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_CREATE,
            request_id=request_id,
        )
        if isinstance(authorized, dict):
            return authorized
        request, decision = authorized
        selected_composition_mode = (
            str(composition_mode or "").strip().lower() or CONTROL_COMPOSITION_AND
        )
        if selected_composition_mode not in ("and", "or"):
            return {
                "ok": False,
                "error": "control_card_composition_mode_invalid",
                "status": 400,
            }
        identity = ProjectPersonControlIdentity.build(
            project_ref=project_ref,
            target_subject=target_subject,
        )
        existing = await self._load(identity)
        if not isinstance(existing, dict):
            record, state = existing
            if state != CARD_STATE_ACTIVE:
                return {
                    "ok": False,
                    "error": "project_person_control_not_active",
                    "status": 409,
                }
            try:
                project_identity = await self._project_identities.ensure(record)
            except (
                CardUnavailable,
                CardServingUnavailable,
                CardConflict,
                CardCommitFailed,
                ProjectIdentityLifecycleError,
            ) as exc:
                return self._identity_failure(exc)
            bound = await self._bind_on_create(identity, decision, created=False)
            if bound.get("ok") is not True:
                return bound
            result = await self._view(identity=identity, decision=decision)
            if result.get("ok") is True:
                result["created"] = False
                result["project_control_binding"] = bound["outcome"]
                self._identity_view(result, project_identity)
            return result
        if existing.get("error") != "project_person_control_not_found":
            return existing
        # W502: a C is never created under a P that is absent or not exactly the project's.
        refusal = await project_control_binding.check_project_control(self._host, identity, decision.project_control)
        if refusal is not None:
            return refusal

        try:
            active = await self._host._active_catalog()
            catalog_version = self._host._version_of(active)
            catalog_config = await self._host._catalog_config(
                active,
                owner_subject=identity.project_subject,
            )
            created_at = int(time.time())
            authority = build_project_person_control(
                identity=identity,
                catalog_version=catalog_version,
                actor_subject=request.actor_subject,
                request_id=request.request_id,
                label=label,
                manage_url=manage_url,
                properties=properties,
                composition_mode=selected_composition_mode,
                now=created_at,
                finalize=False,
            )
            record = self._record_from_authority(authority)
            pruned: dict[str, Any] = {
                "resources": [],
                "claims": [],
                "named_service_operations": [],
            }
            resolved = None
            if any(
                selection is not None
                for selection in (
                    resource_grants,
                    resource_operations,
                    named_service_operations,
                    account_scope,
                )
            ):
                resolved = await self._host._resolve_card_authority(
                    user=self._project_user(identity),
                    existing=record,
                    active=active,
                    resource_grants=resource_grants,
                    resource_operations=resource_operations,
                    operations=(),
                    named_service_operations=named_service_operations,
                    account_scope=account_scope,
                    properties=record.properties,
                    _delegable_grants=decision.delegable_grants,
                    _platform_admin=decision.platform_admin,
                )
                if resolved.error is not None:
                    return _named_not_delegable(resolved.error, decision)
                if resolved.revoke:
                    return {
                        "ok": False,
                        "error": "project_person_control_selection_empty",
                        "status": 409,
                        "pruned": resolved.reconciled.to_public_dict(),
                    }
                pruned = resolved.reconciled.to_public_dict()
            seed_origin = (
                (
                    PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE,
                    PROJECT_PERSON_CONTROL_MIGRATION_SCHEMA,
                )
                if migration
                else (
                    PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE,
                    PROJECT_PERSON_CONTROL_PROJECT_CREATION_SCHEMA,
                )
                if project_creation
                else None
            )
            authority = build_project_person_control(
                identity=identity,
                catalog_version=catalog_version,
                actor_subject=request.actor_subject,
                request_id=request.request_id,
                base=self._authority_from_record(record),
                resolved=resolved,
                resource_row_for=(
                    lambda resource: self._host._configured_resource(
                        resource, config=catalog_config
                    )
                ) if resolved is not None else None,
                seed_origin=seed_origin,
                now=created_at,
                audit_at=int(time.time()),
            )
            record = self._record_from_authority(authority)
            # W502: with a named P, C's first revision is already bound under it.
            bound_record = await project_control_binding.bound_at_creation(
                self._host, identity, decision.project_control, record)
            if isinstance(bound_record, dict):
                return bound_record
            record = bound_record
            # A bound C is a create of a bound Card: its binding's policy decides it.
            enlisted = ({"caller_write": CallerWrite("create", request.actor_subject, request.request_id)}
                        if record.control_card is not None else {})
            await self._host._persist_record(record, expected_revision=0, **enlisted)
            project_identity = await self._project_identities.ensure(record)
        except CallerWriteRefused as exc:
            return exc.to_dict()
        except CatalogUnavailable as exc:
            return {
                "ok": False,
                "error": "delegated_catalog_unavailable",
                "reason": exc.reason,
                "retryable": True,
                "status": 503,
            }
        except (
            CardRecordError,
            ControlCardError,
            ProjectIdentityLifecycleError,
            ProjectPersonControlError,
        ) as exc:
            return {
                "ok": False,
                "error": getattr(exc, "reason", str(exc)),
                "status": 400,
            }
        except CardServingUnavailable as exc:
            return _serving_state_unavailable(exc)
        except (CardUnavailable, CardConflict, CardCommitFailed) as exc:
            return {
                "ok": False,
                "error": "project_person_control_not_committed",
                "reason": getattr(exc, "reason", ""),
                "retryable": True,
                "status": 503,
            }
        await self._host.notify_change(
            identity.target_subject,
            action="project_person_control_created",
            access=record.to_public_dict(),
        )
        result = await self._view(identity=identity, decision=decision)
        if result.get("ok") is True:
            result["created"] = True
            result["pruned"] = pruned
            result["project_control_binding"] = (
                "bound" if record.control_card is not None else "no_project_control")
            self._identity_view(result, project_identity)
        return result

    async def _bind_on_create(self, identity: ProjectPersonControlIdentity,
                              decision: ProjectAuthorizationDecision, *, created: bool) -> dict[str, Any]:
        """An existing C found by create is bound under the decision's P (a new C is born bound)."""
        try:
            bound = await project_control_binding.bind_project_control(self._host, identity, decision.project_control)
        except (CardUnavailable, CardConflict, CardCommitFailed) as exc:
            bound = {"ok": False, "error": "project_person_control_not_committed", "outcome": "not_bound",
                     "reason": getattr(exc, "reason", ""), "retryable": True, "status": 503}
        if bound.get("ok") is not True:
            return {**bound, "created": created, "project_control_binding": bound.get("outcome", "not_bound")}
        return bound

    async def bind_project_control(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
    ) -> dict[str, Any]:
        """W502 repair: bind one existing person's project Control under the project's Control P.

        The project host decides who may (``project.person_control.bind_project``)
        and names P in its decision; nothing in the request selects P. The
        result names this person's outcome, so a migration can prove every
        person bound: ``bound``, ``already_bound``, or a refusal.
        """
        authorized = await self._authorize(
            viewer=viewer, actor_subject=actor_subject, project_ref=project_ref, target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_BIND_PROJECT, request_id=request_id)
        if isinstance(authorized, dict):
            return authorized
        _request, decision = authorized
        if decision.project_control is None:
            return {"ok": False, "error": "project_control_locator_missing", "outcome": "no_project_control",
                    "person": target_subject, "status": 409}
        identity = ProjectPersonControlIdentity.build(project_ref=project_ref, target_subject=target_subject)
        try:
            outcome = await project_control_binding.bind_project_control(self._host, identity, decision.project_control)
        except (CardUnavailable, CardConflict, CardCommitFailed) as exc:
            return {"ok": False, "error": "project_person_control_not_committed", "outcome": "not_bound",
                    "reason": getattr(exc, "reason", ""), "retryable": True, "status": 503, "person": target_subject}
        return {**outcome, "person": target_subject}

    async def update(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
        resource_grants: Mapping[str, Any] | None = None,
        resource_operations: Mapping[str, Any] | None = None,
        named_service_operations: Mapping[str, Any] | str | None = None,
        account_scope: Mapping[str, Any] | None = None,
        properties: Mapping[str, Any] | None = None,
        composition_mode: str | None = None,
        label: str | None = None,
        expected_card_revision: int | None = None,
        expected_catalog_version: str | None = None,
        accepted_operations: Mapping[str, Iterable[str]] | None = None,
    ) -> dict[str, Any]:
        authorized = await self._authorize(
            viewer=viewer,
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_UPDATE,
            request_id=request_id,
        )
        if isinstance(authorized, dict):
            return authorized
        request, decision = authorized
        if (
            composition_mode is not None
            and str(composition_mode).strip().lower() not in ("and", "or")
        ):
            return {
                "ok": False,
                "error": "control_card_composition_mode_invalid",
                "status": 400,
            }
        identity = ProjectPersonControlIdentity.build(
            project_ref=project_ref,
            target_subject=target_subject,
        )
        loaded = await self._load(identity)
        if isinstance(loaded, dict):
            return loaded
        existing, state = loaded
        if state != CARD_STATE_ACTIVE:
            return {
                "ok": False,
                "error": "project_person_control_not_active",
                "status": 409,
            }
        before = self._authority_from_record(existing)

        def _stamp_audit(_before: Any, candidate: Any) -> Any:
            del _before
            authority = bind_project_person_control(
                self._authority_from_record(candidate),
                identity=identity,
            )
            audit = ProjectPersonControlAudit.build(
                action="updated",
                actor_subject=request.actor_subject,
                identity=identity,
                request_id=request.request_id,
                occurred_at=int(time.time()),
                before=before,
                after=authority,
            )
            return self._record_from_authority(
                bind_project_person_control(
                    authority,
                    identity=identity,
                    audit=audit,
                )
            )

        try:
            updated = await self._host.update_access(
                self._project_user(identity),
                _person_control=True,
                access_id=identity.control_id,
                resource_grants=(
                    resource_grants
                    if resource_grants is not None
                    else existing.resource_grants
                ),
                resource_operations=(
                    resource_operations
                    if resource_operations is not None
                    else existing.resource_operations
                ),
                named_service_operations=(
                    named_service_operations
                    if named_service_operations is not None
                    else existing.named_service_operations.to_stored()
                ),
                account_scope=(
                    account_scope
                    if account_scope is not None
                    else existing.account_scope
                ),
                properties=(
                    properties if properties is not None else existing.properties
                ),
                composition_mode=composition_mode if composition_mode is not None else existing.composition_mode,
                label=label,
                expected_card_revision=expected_card_revision,
                expected_catalog_version=expected_catalog_version,
                accepted_operations=accepted_operations,
                _delegable_grants=decision.delegable_grants,
                _platform_admin=decision.platform_admin,
                _record_transform=_stamp_audit,
                _notification_subject=identity.target_subject,
            )
        except ProjectPersonControlError as exc:
            status = 409 if exc.reason == "project_person_control_audit_changes_empty" else 400
            return {"ok": False, "error": exc.reason, "status": status}
        if updated.get("ok") is not True:
            return _named_not_delegable(updated, decision)
        result = await self._view(identity=identity, decision=decision)
        if updated.get("pruned") is not None:
            result["pruned"] = updated["pruned"]
        return result

    async def revoke(
        self,
        *,
        viewer: ViewerSource | None = None,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
    ) -> dict[str, Any]:
        """Revoke one project-held Card through the durable Card lifecycle."""

        authorized = await self._authorize(
            viewer=viewer,
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_REVOKE,
            request_id=request_id,
        )
        if isinstance(authorized, dict):
            return authorized
        request, _decision = authorized
        identity = ProjectPersonControlIdentity.build(
            project_ref=project_ref,
            target_subject=target_subject,
        )
        try:
            edge_removed = await self._project_identities.end(
                project_ref=project_ref,
                person_subject=target_subject,
            )
        except (
            CardUnavailable,
            CardServingUnavailable,
            CardConflict,
            CardCommitFailed,
            ProjectIdentityLifecycleError,
        ) as exc:
            return self._identity_failure(exc)
        loaded = await self._load(identity)
        if isinstance(loaded, dict):
            if loaded.get("error") == "project_person_control_not_found":
                return {
                    "ok": True,
                    "removed": False,
                    "project_identity_edge_removed": edge_removed,
                }
            return loaded
        existing, state = loaded
        before = self._authority_from_record(existing)
        if state == CARD_STATE_REVOKED:
            return {
                "ok": True,
                "removed": False,
                "control_id": identity.control_id,
                "project_identity_edge_removed": edge_removed,
                "project_person_control": identity.to_property(),
                "audit": copy.deepcopy(
                    dict(before.provenance or {}).get(
                        PROJECT_PERSON_CONTROL_AUDIT_PROVENANCE,
                        {},
                    )
                ),
            }
        if state != CARD_STATE_ACTIVE:
            return {
                "ok": False,
                "error": "project_person_control_not_active",
                "status": 409,
            }
        try:
            revoked = bind_project_person_control(
                replace_state(before, CARD_STATE_REVOKED),
                identity=identity,
            )
            audit = ProjectPersonControlAudit.build(
                action="revoked",
                actor_subject=request.actor_subject,
                identity=identity,
                request_id=request.request_id,
                occurred_at=int(time.time()),
                before=before,
                after=revoked,
            )
            revoked_record = self._record_from_authority(
                bind_project_person_control(
                    revoked,
                    identity=identity,
                    audit=audit,
                )
            )
            await self._host._forget_record(
                existing,
                revoked_record=revoked_record,
            )
        except ProjectPersonControlError as exc:
            return {"ok": False, "error": exc.reason, "status": 400}
        except CardServingUnavailable as exc:
            return _serving_state_unavailable(exc)
        except (CardUnavailable, CardConflict, CardCommitFailed) as exc:
            return {
                "ok": False,
                "error": "project_person_control_not_committed",
                "reason": getattr(exc, "reason", ""),
                "retryable": True,
                "status": 503,
            }
        await self._host.notify_change(
            identity.target_subject,
            action="project_person_control_revoked",
            access_id=identity.control_id,
        )
        return {
            "ok": True,
            "removed": True,
            "control_id": identity.control_id,
            "project_identity_edge_removed": edge_removed,
            "project_person_control": identity.to_property(),
            "audit": audit.to_dict(),
        }

    async def _my_card_actor(
        self,
        *,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        operation: str,
        request_id: str,
    ) -> str | dict[str, Any]:
        """The person whose My Card is addressed; another person's needs project policy."""

        target = _clean(target_subject) or _clean(actor_subject)
        if target == _clean(actor_subject):
            return target
        authorized = await self._authorize(
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target,
            operation=operation,
            request_id=request_id,
        )
        return authorized if isinstance(authorized, dict) else target

    async def my_card_person_properties(
        self,
        *,
        actor_subject: str,
        project_ref: str,
        target_subject: str = "",
        request_id: str,
    ) -> dict[str, Any]:
        """The person-owned settings on a My Card (W371), with the revision read."""

        target = await self._my_card_actor(
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_READ,
            request_id=request_id,
        )
        if isinstance(target, dict):
            return target
        try:
            properties, revision = await self._project_identities.my_card_properties(
                project_ref=project_ref,
                person_subject=target,
            )
        except (
            CardUnavailable,
            CardServingUnavailable,
            CardConflict,
            CardCommitFailed,
            ProjectIdentityLifecycleError,
        ) as exc:
            return self._identity_failure(exc)
        return {
            "ok": True,
            "project_ref": _clean(project_ref),
            "person_subject": target,
            "card_revision": revision,
            "properties": {key: properties[key] for key in MY_CARD_PERSON_PROPERTIES if key in properties},
        }

    async def set_my_card_person_properties(
        self,
        *,
        actor_subject: str,
        project_ref: str,
        changes: Mapping[str, Any],
        target_subject: str = "",
        request_id: str,
        expected_card_revision: int | None = None,
    ) -> dict[str, Any]:
        """Set or clear person-owned settings on a My Card (W371).

        The person sets their own. A project admin may set another person's
        settings except the GitHub link, which only its person may make,
        because it names that person's own GitHub account. With managed Card
        saves enabled, all these settings are owner-only and use the project
        transaction instead of the direct writer.
        """

        unknown = sorted(set(changes) - set(MY_CARD_PERSON_PROPERTIES)) if isinstance(changes, Mapping) else []
        if unknown or not isinstance(changes, Mapping) or not changes:
            return {
                "ok": False,
                "error": "project_person_my_card_property_invalid",
                "properties": unknown,
                "status": 400,
            }
        managed_gate = getattr(self._host, "_managed_direct_write_refused", None)
        managed = callable(managed_gate) and managed_gate() is not None
        # Managed settings belong only to the authenticated My owner, even for
        # an admin. Legacy transaction-off policy keeps its existing behavior.
        if managed and _clean(target_subject or actor_subject) != _clean(actor_subject):
            return {"ok": False, "error": "project_person_my_card_property_self_only", "status": 403}
        target = await self._my_card_actor(
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_CONTROL_UPDATE,
            request_id=request_id,
        )
        if isinstance(target, dict):
            return target
        if target != _clean(actor_subject) and set(changes) & MY_CARD_SELF_ONLY_PROPERTIES:
            return {
                "ok": False,
                "error": "project_person_my_card_property_self_only",
                "properties": sorted(set(changes) & MY_CARD_SELF_ONLY_PROPERTIES),
                "status": 403,
            }
        try:
            if managed:
                from .my_card_person_properties_plan import settings_patch
                try:
                    patch = settings_patch(changes, internal_audit=True)
                except ValueError:
                    return {"ok": False, "error": "project_person_my_card_property_invalid", "status": 400}
                record = await self._project_identities._my_card_record(project_ref=project_ref, person_subject=target)
                if (expected_card_revision is not None and (type(expected_card_revision) is not int
                        or expected_card_revision != record.card_revision)):
                    return {"ok": False, "error": "managed_card_edit_revision_changed", "status": 409}
                # A semantic no-op is a read, not another revision or history event.
                stored = dict(record.properties or {})
                try:
                    current = settings_patch({key: stored.get(key) for key in patch}, internal_audit=True)
                except ValueError:
                    return {"ok": False, "error": "project_person_my_card_property_invalid", "status": 400}
                changed = current != patch
                if changed:
                    forwarded = await self._host._forward_managed_my_card_settings(
                        actor_subject=_clean(actor_subject), project_ref=_clean(project_ref), record=record,
                        changes=patch, request_id=request_id)
                    if not forwarded.get("ok"):
                        return forwarded
                    record = await self._project_identities._my_card_record(
                        project_ref=project_ref, person_subject=target)
            else:
                record, changed = await self._project_identities.set_my_card_properties(
                    project_ref=project_ref, person_subject=target, changes=changes,
                    expected_card_revision=expected_card_revision)
        except CallerWriteRefused as exc:
            return exc.to_dict()
        except (
            CardUnavailable,
            CardServingUnavailable,
            CardConflict,
            CardCommitFailed,
            ProjectIdentityLifecycleError,
        ) as exc:
            return self._identity_failure(exc)
        properties = dict(record.properties or {})
        if changed:
            await self._host.notify_change(
                target,
                action="project_person_my_card_settings_changed",
                access=record.to_public_dict(),
            )
        return {
            "ok": True,
            "project_ref": _clean(project_ref),
            "person_subject": target,
            "card_revision": int(record.card_revision),
            "changed": changed,
            "properties": {key: properties[key] for key in MY_CARD_PERSON_PROPERTIES if key in properties},
        }

    async def seed_my_card(
        self,
        *,
        actor_subject: str,
        project_ref: str,
        target_subject: str,
        request_id: str,
        resource_grants: Mapping[str, Any],
        resource_operations: Mapping[str, Any],
        named_service_operations: Mapping[str, Any] | str | None = None,
        account_scope: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Seed one untouched My Card during the project-person migration."""

        authorized = await self._authorize(
            actor_subject=actor_subject,
            project_ref=project_ref,
            target_subject=target_subject,
            operation=PROJECT_PERSON_MY_CARD_SEED,
            request_id=request_id,
        )
        if isinstance(authorized, dict):
            return authorized
        request, decision = authorized
        try:
            request_digest, normalized = _seed_request(
                project_ref=project_ref,
                target_subject=target_subject,
                resource_grants=resource_grants,
                resource_operations=resource_operations,
                named_service_operations=named_service_operations or {},
                account_scope=account_scope or {},
            )
        except (CardRecordError, ValueError) as exc:
            return {
                "ok": False,
                "error": getattr(exc, "reason", "project_person_my_card_seed_invalid"),
                "status": 400,
            }
        try:
            resolution = await self._project_identities.resolve(
                project_ref=project_ref,
                person_subject=target_subject,
            )
        except (
            CardUnavailable,
            CardServingUnavailable,
            CardConflict,
            CardCommitFailed,
            ProjectIdentityLifecycleError,
        ) as exc:
            return self._identity_failure(exc)

        control = resolution.control_card.authority
        my_card = resolution.my_card.authority
        if resolution.edge is None or control is None or my_card is None:
            return {
                "ok": False,
                "error": "project_identity_edge_missing",
                "status": 409,
            }
        if control.state != CARD_STATE_ACTIVE:
            return {
                "ok": False,
                "error": "project_person_control_not_active",
                "status": 409,
            }
        if (
            not authority_is_credentialless(control)
            or control.composition_mode != CONTROL_COMPOSITION_AND
            or not control_snapshot_is_exact(control)
        ):
            return {
                "ok": False,
                "error": "project_person_control_invalid",
                "status": 409,
            }
        provenance = dict(control.provenance or {})
        seed_origins = [
            ("migration", provenance.get(PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE)),
            (
                "project_creation",
                provenance.get(PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE),
            ),
        ]
        present_origins = [entry for entry in seed_origins if entry[1] is not None]
        if not present_origins:
            return {
                "ok": False,
                "error": "project_person_my_card_seed_not_migrated",
                "status": 409,
            }
        if len(present_origins) != 1:
            return {
                "ok": False,
                "error": "project_person_control_seed_origin_conflict",
                "status": 409,
            }
        seed_origin, origin_marker = present_origins[0]
        expected_origin_schema = {
            "migration": PROJECT_PERSON_CONTROL_MIGRATION_SCHEMA,
            "project_creation": PROJECT_PERSON_CONTROL_PROJECT_CREATION_SCHEMA,
        }[seed_origin]
        if (
            not isinstance(origin_marker, Mapping)
            or origin_marker.get("schema") != expected_origin_schema
        ):
            return {
                "ok": False,
                "error": f"project_person_control_{seed_origin}_marker_invalid",
                "status": 409,
            }
        if my_card.state != CARD_STATE_ACTIVE:
            return {
                "ok": False,
                "error": "project_identity_my_card_not_active",
                "status": 409,
            }
        if my_card.issuer_kind != PROJECT_PERSON_MY_CARD_ISSUER_KIND:
            return {
                "ok": False,
                "error": "project_identity_my_card_issuer_mismatch",
                "status": 409,
            }

        marker = dict(my_card.provenance or {}).get(
            PROJECT_PERSON_MY_CARD_SEED_PROVENANCE
        )
        if marker is not None:
            if (
                not isinstance(marker, Mapping)
                or marker.get("schema") != PROJECT_PERSON_MY_CARD_SEED_SCHEMA
            ):
                return {
                    "ok": False,
                    "error": "project_person_my_card_seed_marker_invalid",
                    "status": 409,
                }
            if marker.get("request_digest") != request_digest:
                return {
                    "ok": False,
                    "error": "project_person_my_card_seed_conflict",
                    "status": 409,
                }
            return {
                "ok": True,
                "seeded": False,
                "my_card": self._record_from_authority(my_card).to_public_dict(),
                "authority": my_card.to_dict(),
                "project_identity_edge": resolution.edge.to_dict(),
                "seed": copy.deepcopy(dict(marker)),
            }
        if not _my_card_untouched(my_card):
            return {
                "ok": False,
                "error": "project_person_my_card_already_managed",
                "status": 409,
            }

        seed_marker = {
            "schema": PROJECT_PERSON_MY_CARD_SEED_SCHEMA,
            "project_ref": project_ref,
            "target_subject": target_subject,
            "actor_subject": request.actor_subject,
            "request_id": request.request_id,
            "request_digest": request_digest,
            "origin": seed_origin,
            "control_id": control.access_id,
            "control_revision": control.card_revision,
            "seeded_at": int(time.time()),
        }

        def _cap_and_stamp(_before: Any, candidate: Any) -> Any:
            candidate_authority = self._authority_from_record(candidate)
            capped = intersect_card_authority_selection(
                candidate_authority,
                control,
            )
            provenance = copy.deepcopy(dict(candidate_authority.provenance or {}))
            provenance[PROJECT_PERSON_MY_CARD_SEED_PROVENANCE] = seed_marker
            return self._record_from_authority(
                dataclasses.replace(
                    candidate_authority,
                    operations=capped.operations,
                    resource_grants=capped.resource_grants,
                    resource_operations=capped.resource_operations,
                    named_service_operations=capped.named_service_operations,
                    named_services=capped.named_services,
                    account_scope=capped.account_scope,
                    resource_acceptance={
                        resource: acceptance
                        for resource, acceptance in (
                            candidate_authority.resource_acceptance.items()
                        )
                        if resource in capped.resource_grants
                    },
                    provenance=provenance,
                )
            )

        identity = ProjectPersonCardIdentity.build(
            project_ref=project_ref,
            person_subject=target_subject,
        )
        try:
            updated = await self._host.update_access(
                {"user_id": target_subject, "roles": [], "permissions": []},
                _application_write=True,  # W661 S5: the Reset copies the Control's grants
                access_id=identity.my_card_id,
                resource_grants=normalized["resource_grants"],
                resource_operations=normalized["resource_operations"],
                named_service_operations=normalized["named_service_operations"],
                account_scope=normalized["account_scope"],
                expected_card_revision=1,
                properties=my_card.properties,
                _delegable_grants=decision.delegable_grants,
                _platform_admin=decision.platform_admin,
                _record_transform=_cap_and_stamp,
                _notification_subject=target_subject,
            )
        except ControlCardMismatch as exc:
            return {"ok": False, "error": exc.reason, "status": 409}
        if updated.get("ok") is not True:
            return _named_not_delegable(updated, decision)
        try:
            current = await self._project_identities.resolve(
                project_ref=project_ref,
                person_subject=target_subject,
            )
        except (
            CardUnavailable,
            CardServingUnavailable,
            CardConflict,
            CardCommitFailed,
            ProjectIdentityLifecycleError,
        ) as exc:
            return self._identity_failure(exc)
        current_my_card = current.my_card.authority
        if current.edge is None or current_my_card is None:
            return {
                "ok": False,
                "error": "project_identity_edge_missing",
                "status": 409,
            }
        result = {
            "ok": True,
            "seeded": True,
            "my_card": self._record_from_authority(
                current_my_card
            ).to_public_dict(),
            "authority": current_my_card.to_dict(),
            "project_identity_edge": current.edge.to_dict(),
            "seed": copy.deepcopy(seed_marker),
        }
        if updated.get("pruned") is not None:
            result["pruned"] = updated["pruned"]
        return result

    async def authorize_operation(
        self,
        request: ProjectOperationRequest,
    ) -> ProjectOperationAuthorizationDecision:
        """Resolve the live project edge and evaluate one exact operation."""

        return await self._project_identities.authorize(request)

    async def authorize_operations(self, requests: list) -> list:
        """Resolve the live project edge ONCE and evaluate every requested operation."""

        return await self._project_identities.authorize_many(requests)


__all__ = [
    "PROJECT_PERSON_CONTROL_MIGRATION_PROVENANCE",
    "PROJECT_PERSON_CONTROL_MIGRATION_SCHEMA",
    "PROJECT_PERSON_CONTROL_PROJECT_CREATION_PROVENANCE",
    "PROJECT_PERSON_CONTROL_PROJECT_CREATION_SCHEMA",
    "PROJECT_PERSON_MY_CARD_SEED_PROVENANCE",
    "PROJECT_PERSON_MY_CARD_SEED_SCHEMA",
    "ProjectPersonControlLifecycle",
]
