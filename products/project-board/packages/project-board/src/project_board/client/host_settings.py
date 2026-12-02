"""A machine's settings set from the board (W1091, slice 3): its name and its transcribe switch.

The board sends a person's request to the machine's own relay as its quiet notice: a ``mail`` control from the
service itself, ``mail.kind`` "update", with ``mail.payload["host_settings"]``:

    {"request_id", "project_ref", "host_id", "host_label"?, "transcribe"?}

The relay checks that the request comes from the board and names this machine, applies it to the host config with
the same writer as ``pb host configure --host-label`` / ``--transcribe`` (``update_host_config``), and reports
``project.machine.settings.report`` with the outcome and the settings it now holds. The host config stays the
machine's own record; the board only shows it. Who may ask is the board's rule (a person who owns every agent on
this machine's relay); the relay never widens it.

Only the name and the switch can be set this way. Paths, allowed roots and receiver policy stay local (CLI or PB
Console), never set from the board.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ..contract.errors import DomainError

PAYLOAD_KEY = "host_settings"
REPORT_ACTION = "project.machine.settings.report"
# The board stores its own notices with this sender (W1083: the live descriptor says "control-plane").
BOARD_SENDER_NAMES = frozenset({"", "control-plane"})
LABEL_MAX = 64

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROJECT = re.compile(r"^work:project:[A-Za-z0-9._:-]{1,160}$")
_HOST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,95}$")


@dataclass(frozen=True)
class HostSettingsRequest:
    request_id: str
    project_ref: str
    host_id: str
    host_label: str | None = None
    transcribe: bool | None = None


def _label(value: Any) -> str:
    label = " ".join(str(value).split())
    if not label or len(label) > LABEL_MAX or any(not ch.isprintable() for ch in label):
        raise DomainError("work_relay_host_settings_invalid",
                          f"A machine name is 1 to {LABEL_MAX} printable characters.", status=422)
    return label


def notice(item: Mapping[str, Any]) -> HostSettingsRequest | None:
    """The settings request a board control carries, or None when it is not one.

    A control that carries the key but does not come from the board as its own update notice is refused, never
    applied; a malformed request is refused too, rather than delivered to the inbox as mail.
    """

    payload = item.get("payload")
    mail = payload.get("mail") if isinstance(payload, Mapping) else None
    inner = mail.get("payload") if isinstance(mail, Mapping) else None
    carriers = [value for value in (payload, inner) if isinstance(value, Mapping)]
    if not any(PAYLOAD_KEY in value for value in carriers):
        return None
    identity = item.get("sender_identity")
    from_board = (
        str(item.get("kind") or "") == "mail"
        and isinstance(identity, Mapping)
        and str(identity.get("kind") or "") == "service"
        and str(identity.get("worker_name") or "") in BOARD_SENDER_NAMES
        and isinstance(mail, Mapping)
        and str(mail.get("kind") or "") == "update"
        and isinstance(inner, Mapping)
        and PAYLOAD_KEY in inner
    )
    if not from_board:
        raise DomainError("work_relay_host_settings_not_from_board",
                          "Only the board asks a machine to change its settings.", status=403)
    raw = inner[PAYLOAD_KEY]
    if not isinstance(raw, Mapping):
        raise DomainError("work_relay_host_settings_invalid", "The settings request is not an object.", status=422)
    request_id = str(raw.get("request_id") or "")
    project_ref = str(raw.get("project_ref") or "")
    host_id = str(raw.get("host_id") or "")
    if not _REQUEST_ID.match(request_id) or not _PROJECT.match(project_ref) or not _HOST_ID.match(host_id):
        raise DomainError("work_relay_host_settings_invalid",
                          "The settings request names no valid request, project or machine.", status=422)
    unknown = set(raw) - {"request_id", "project_ref", "host_id", "host_label", "transcribe"}
    if unknown:
        raise DomainError("work_relay_host_settings_invalid",
                          "The settings request carries a field the board cannot set.", status=422,
                          details={"fields": sorted(unknown)})
    label = _label(raw["host_label"]) if raw.get("host_label") is not None else None
    transcribe = raw.get("transcribe")
    if transcribe is not None and not isinstance(transcribe, bool):
        raise DomainError("work_relay_host_settings_invalid", "transcribe is true or false.", status=422)
    if label is None and transcribe is None:
        raise DomainError("work_relay_host_settings_invalid", "The settings request changes nothing.", status=422)
    return HostSettingsRequest(request_id=request_id, project_ref=project_ref, host_id=host_id,
                               host_label=label, transcribe=transcribe)


def _safe_code(code: Any) -> str:
    text = str(code or "")
    return text if _CODE.match(text) else "work_relay_host_settings_failed"


def apply(config_path: str | Path, request: HostSettingsRequest) -> dict[str, Any]:
    """Apply a request to this machine's host config and answer the report payload (never raises).

    A request for another machine is refused: the board addresses one machine, and a relay that is not that machine
    changes nothing. A write that fails is refused with its code; the host config is left as it was.
    """

    from .host_config import HostRelayConfig, update_host_config

    try:
        host = HostRelayConfig.load(config_path)
    except Exception as exc:  # noqa: BLE001 - answered as a refusal, never raised into the relay loop
        return _report(request, "refused", code=_safe_code(getattr(exc, "code", "")), held=None)
    if str(host.host_id or "") != request.host_id:
        return _report(request, "refused", code="work_relay_host_settings_other_host", held=host)
    try:
        updated = update_host_config(config_path, host_label=request.host_label, transcribe=request.transcribe)
    except Exception as exc:  # noqa: BLE001
        return _report(request, "refused", code=_safe_code(getattr(exc, "code", "")), held=host)
    return _report(request, "applied", code="", held=updated)


def _report(request: HostSettingsRequest, state: str, *, code: str, held: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"request_id": request.request_id, "host_id": request.host_id, "state": state}
    if code:
        payload["code"] = code
    if held is not None:
        payload["host_label"] = str(getattr(held, "host_label", "") or "")
        payload["transcribe"] = bool(getattr(held, "transcribe", True))
    return payload
