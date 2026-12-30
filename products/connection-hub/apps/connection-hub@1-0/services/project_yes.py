# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A project's own yes to the tools of this platform's servers: whether it still covers what they say now, and saying it again.

An agent needs two yeses: the project's, on its Control Card, and the account owner's. When a server says something new of a tool,
such as that it takes files, both are from before. The owner's own row asks for theirs; this is the other half. Renewing it
touches no account and no record of a loan: the tick stays, and only what it was given for becomes what the server says today.

Who may read and change the Card says the project's own application, asked anew each time. Nobody is trusted for it here.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from connection_hub.delegated_credentials.cards.model import CardAuthority

from .each_time import platform_tool_kept_from_shared
from .platform_servers import allowed, allowed_files
from .project_account_use import ProjectAccountRefused

LOGGER = logging.getLogger("connection_hub.project_yes")


@dataclass(frozen=True)
class OldYes:
    """One kind of service. ``tools`` stay closed until the project says yes again; ``files``: tools that go on, without files."""

    service: str
    resource: str
    tools: tuple[str, ...]
    files: tuple[str, ...]
    grants: tuple[str, ...]   # what these tools need at their server now

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted({*self.tools, *self.files}))


def old_yeses(control: Any, kinds: Iterable[tuple[str, str, Mapping[str, Any], Mapping[str, str]]],
              *, shared: Collection[str] = ()) -> list[OldYes]:
    """``kinds``: service, resource, what each tool needs, and what its server says of its access. Only what the project has
    ticked can be old: a tool nobody ticked is offered as any other, and not here."""
    found = []
    for service, resource, needs, said in kinds:
        entry = SimpleNamespace(resource=resource, needs=needs, said=said, silent=())
        ticked = [
            tool for tool in dict(control.resource_operations or {}).get(resource) or ()
            if tool in needs and tool in said and (service not in shared or not platform_tool_kept_from_shared(needs[tool]))
        ]
        tools = [tool for tool in ticked if not allowed(control, entry, tool)]
        files = [tool for tool in ticked if tool not in tools and needs[tool].shown_files and not allowed_files(control, entry, tool)]
        if service and (tools or files):
            found.append(OldYes(service, resource, tuple(sorted(tools)), tuple(sorted(files)),
                                tuple(sorted({grant for tool in (*tools, *files) for grant in needs[tool].grants}))))
    return found


class ProjectYes:
    """For one signed-in person in one request. ``cards()`` is the project's way to its Control Card (``ProjectControlCardAccess``)."""

    def __init__(self, *, user: Mapping[str, Any], cards: Callable[[], Awaitable[Any]],
                 kinds: Callable[[], Awaitable[Iterable[Any]]], request_id: str = "",
                 personal_services: Callable[[str, tuple[str, ...]], Awaitable[Collection[str]]] | None = None) -> None:
        self._user, self._cards, self._kinds, self._request_id = user, cards, kinds, request_id
        self._personal_services = personal_services

    async def _look(self, project_ref: str, control_id: str, own_agents: bool | None) -> tuple[Any, Mapping[str, Any], list[OldYes]]:
        found = await (await self._cards()).get(self._user, control_id=control_id, project_ref=project_ref)
        if found.get("ok") is not True:
            raise ProjectAccountRefused("project_server_unavailable" if found.get("retryable") else "project_account_member_required",
                                        retryable=found.get("retryable") is True)
        control = CardAuthority.from_mapping(found["authority"])
        kinds = tuple(await self._kinds())
        old = old_yeses(control, kinds)
        if old and own_agents is not True:
            names = tuple(one.service for one in old)
            if own_agents is False:
                shared = set(names)
            elif self._personal_services is not None:
                shared = set(names).difference(await self._personal_services(project_ref, names))
            else:
                shared = set()
            if shared:
                old = old_yeses(control, kinds, shared=shared)
        return control, found["access"], old

    async def read(self, *, project_ref: str, control_id: str, own_agents: bool | None = None) -> list[dict[str, Any]] | None:
        """For every member. None: it can't be said now, and an older page hears nothing."""
        if not control_id:
            return None
        try:
            _control, access, old = await self._look(project_ref, control_id, own_agents)
        except Exception as exc:  # noqa: BLE001 - its kind only; the accounts are shown all the same
            LOGGER.warning("[connection-hub.project-yes] the project's yes can't be read: %s", type(exc).__name__)
            return None
        return [{"service": one.service, "tools": list(one.tools), "files": list(one.files),
                 "may_renew": access.get("can_edit") is True} for one in old]

    async def renew(self, *, project_ref: str, control_id: str, service: str, tools: Any,
                    own_agents: bool | None = None) -> None:
        """Say it again for what the person has just been shown: exactly these tools, or nothing is changed."""
        if not control_id or not isinstance(tools, list) or not tools or any(not isinstance(one, str) for one in tools):
            raise ProjectAccountRefused("project_server_tool_changed")
        control, access, old = await self._look(project_ref, control_id, own_agents)
        if access.get("can_edit") is not True:
            raise ProjectAccountRefused("project_account_owner_or_admin_required")
        now = next((one for one in old if one.service == service), None)
        if now is None or set(tools) != set(now.names):
            raise ProjectAccountRefused("project_server_tool_changed")
        held = {name: list(grants) for name, grants in dict(control.resource_grants or {}).items()}
        more = {**held, now.resource: sorted({*held.get(now.resource, ()), *now.grants})}
        saved = await (await self._cards()).update(
            self._user, control_id=control_id, project_ref=project_ref, request_id=self._request_id, _screen_save=True,
            resource_grants=more, resource_operations={name: list(one) for name, one in dict(control.resource_operations or {}).items()},
            accepted_operations={now.resource: list(now.names)},
            expected_card_revision=access.get("card_revision"),
            expected_catalog_version=(access.get("catalog_drift") or {}).get("current_version"))
        if saved.get("ok") is not True:
            LOGGER.warning("[connection-hub.project-yes] not renewed: %s", saved.get("error"))
            raise ProjectAccountRefused("project_server_unavailable", retryable=True)
        # A save keeps the earlier yes, without a word, while the server's answer isn't at hand. Only a new look tells.
        if any(one.service == service for one in (await self._look(project_ref, control_id, own_agents))[2]):
            raise ProjectAccountRefused("project_server_unavailable", retryable=True)


__all__ = ["OldYes", "ProjectYes", "old_yeses"]
