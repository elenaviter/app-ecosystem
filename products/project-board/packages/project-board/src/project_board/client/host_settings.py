"""A machine's settings set from the board (W1091, slice 3): its name and its transcribe switch.

The board sends a person's request to the machine's own relay as its quiet notice: a ``mail`` control from the
service itself, ``mail.kind`` "update", with ``mail.payload["host_settings"]``:

    {"request_id", "project_ref", "host_id", "revision", "host_label", "transcribe"}

Each request is the machine's **complete** desired settings (both fields), and ``revision`` is the board's sequence
for this machine: a request older than one already applied here is refused as stale, never applied, so a late or
replayed request cannot undo a newer one, and dropping it loses nothing the newer one does not carry.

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
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..contract.errors import DomainError
from .io import atomic_write_json, read_json

PAYLOAD_KEY = "host_settings"
REPORT_ACTION = "project.machine.settings.report"
# The board's answers to a report that prove the request is closed on its side: the receipt is then done. Any other
# refusal (an admission failure, a transport loss) keeps it for a resend.
REPORT_TERMINAL_CODES = frozenset({"work_machine_settings_request_closed", "work_machine_settings_request_unknown"})
# The board stores its own notices with this sender (W1083: the live descriptor says "control-plane").
BOARD_SENDER_NAMES = frozenset({"", "control-plane"})
LABEL_MAX = 64
REVISION_MAX = 2**53
LEDGER_KEEP = 50          # reported requests kept, so a redelivered control is answered, never applied again

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROJECT = re.compile(r"^work:project:[A-Za-z0-9._:-]{1,160}$")
_HOST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,95}$")


@dataclass(frozen=True)
class HostSettingsRequest:
    request_id: str
    project_ref: str
    host_id: str
    revision: int = 0
    host_label: str = ""
    transcribe: bool = True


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
    if not _REQUEST_ID.fullmatch(request_id) or not _PROJECT.fullmatch(project_ref) or not _HOST_ID.fullmatch(host_id):
        raise DomainError("work_relay_host_settings_invalid",
                          "The settings request names no valid request, project or machine.", status=422)
    unknown = set(raw) - {"request_id", "project_ref", "host_id", "revision", "host_label", "transcribe"}
    if unknown:
        raise DomainError("work_relay_host_settings_invalid",
                          "The settings request carries a field the board cannot set.", status=422,
                          details={"fields": sorted(unknown)})
    revision = raw.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or not 1 <= revision <= REVISION_MAX:
        raise DomainError("work_relay_host_settings_invalid", "The settings request names no valid revision.",
                          status=422)
    if raw.get("host_label") is None or "transcribe" not in raw:
        raise DomainError("work_relay_host_settings_invalid",
                          "A settings request carries the machine's complete settings: host_label and transcribe.",
                          status=422)
    label = _label(raw["host_label"])
    transcribe = raw.get("transcribe")
    if not isinstance(transcribe, bool):
        raise DomainError("work_relay_host_settings_invalid", "transcribe is true or false.", status=422)
    return HostSettingsRequest(request_id=request_id, project_ref=project_ref, host_id=host_id, revision=revision,
                               host_label=label, transcribe=transcribe)


def _safe_code(code: Any) -> str:
    text = str(code or "")
    return text if _CODE.fullmatch(text) else "work_relay_host_settings_failed"


def held(config_path: str | Path) -> dict[str, Any] | None:
    """The settings this machine holds now ({host_label, transcribe}), or None when its config is unreadable."""

    from .host_config import HostRelayConfig

    try:
        host = HostRelayConfig.load(config_path)
    except Exception:  # noqa: BLE001
        return None
    return {"host_label": str(host.host_label or ""), "transcribe": bool(host.transcribe)}


def host_id(config_path: str | Path) -> str | None:
    from .host_config import HostRelayConfig

    try:
        return str(HostRelayConfig.load(config_path).host_id or "")
    except Exception:  # noqa: BLE001
        return None


def reconcile(config_path: str | Path, request: HostSettingsRequest, before: Mapping[str, Any]) -> dict[str, Any] | None:
    """A request whose write may have happened before a stop (review P2): its answer, or None to write it now.

    The rule: the config already holds the request's values, so it was applied; the config still holds the values
    from just before the write, so it was not, and is written now; anything else is a newer local edit (CLI or PB
    Console), which is kept and never overwritten.
    """

    own_id = host_id(config_path)
    if own_id is None:
        return refused(request, "work_relay_host_config_unreadable")
    if own_id != request.host_id:   # review: a recovery never speaks for another machine
        return refused(request, "work_relay_host_settings_other_host")
    now = held(config_path)
    if now is None:
        return refused(request, "work_relay_host_config_unreadable")
    target = {"host_label": request.host_label, "transcribe": request.transcribe}
    if now == target:
        return _report(request, "applied", code="", held=_Held(**now))
    if now == {"host_label": str(before.get("host_label") or ""), "transcribe": bool(before.get("transcribe"))}:
        return None
    return _report(request, "refused", code="work_relay_host_settings_changed_locally", held=_Held(**now))


@dataclass(frozen=True)
class _Held:
    host_label: str
    transcribe: bool


def apply(config_path: str | Path, request: HostSettingsRequest,
          before: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Apply a request to this machine's host config and answer the report payload (never raises).

    A request for another machine is refused: the board addresses one machine, and a relay that is not that machine
    changes nothing and says nothing about its own settings (review). A write that fails is refused with its code;
    the host config is left as it was.
    """

    from .host_config import HostRelayConfig, update_host_config

    try:
        host = HostRelayConfig.load(config_path)
    except Exception as exc:  # noqa: BLE001 - answered as a refusal, never raised into the relay loop
        return _report(request, "refused", code=_safe_code(getattr(exc, "code", "")), held=None)
    if str(host.host_id or "") != request.host_id:
        return _report(request, "refused", code="work_relay_host_settings_other_host", held=None)
    def expect(current: Any) -> None:
        # Under the config's own lock, just before the write (review P2): the addressed host, still holding exactly
        # the values this request replaces. Anything else is a newer local edit, which is kept.
        if str(current.host_id or "") != request.host_id:
            raise DomainError("work_relay_host_settings_other_host", "Another machine.", status=409)
        if before is not None and (str(current.host_label or ""), bool(current.transcribe)) != (
                str(before.get("host_label") or ""), bool(before.get("transcribe"))):
            raise DomainError("work_relay_host_settings_changed_locally",
                              "The machine's settings changed locally; they are kept.", status=409)

    try:
        updated = update_host_config(config_path, host_label=request.host_label, transcribe=request.transcribe,
                                     expect=expect)
    except DomainError as exc:
        if exc.code == "work_relay_host_settings_other_host":
            return _report(request, "refused", code=exc.code, held=None)
        if exc.code == "work_relay_host_settings_changed_locally":
            now = held(config_path)
            return _report(request, "refused", code=exc.code, held=_Held(**now) if now else None)
        return _report(request, "refused", code=_safe_code(exc.code), held=host)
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


def refused(request: HostSettingsRequest, code: str) -> dict[str, Any]:
    """A refusal that describes nothing of this machine (stale, or its config unreadable)."""

    return _report(request, "refused", code=_safe_code(code), held=None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class HostSettingsLedger:
    """This machine's settings requests, durable from admission to the board's receipt (review P1).

    A request is written ``pending`` before its control is acknowledged; then ``applied`` with its answer (and, when
    it changed the machine, its revision as ``last_revision``) before it is reported; then ``reported`` once the
    board took the report. After a restart, or a lost report, ``resumable()`` names what is left: a pending request
    is applied (unless a newer revision was applied meanwhile, then refused as stale), an applied one is reported
    again with the same answer, never applied twice.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _read(self) -> dict[str, Any]:
        value = read_json(self.path, required=False) or {}
        requests = value.get("requests") if isinstance(value, Mapping) else None
        return {
            "last_revision": int(value.get("last_revision") or 0) if isinstance(value, Mapping) else 0,
            "requests": {str(k): dict(v) for k, v in (requests or {}).items() if isinstance(v, Mapping)}
            if isinstance(requests, Mapping) else {},
        }

    def _write(self, state: Mapping[str, Any]) -> None:
        requests = dict(state["requests"])
        reported = sorted((k for k, v in requests.items() if v.get("state") == "reported"),
                          key=lambda k: str(requests[k].get("updated_at") or ""), reverse=True)
        for request_id in reported[LEDGER_KEEP:]:
            requests.pop(request_id, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.path, {"schema": "problem-board.host-settings.v1",
                                      "last_revision": int(state["last_revision"]), "requests": requests})

    @property
    def last_revision(self) -> int:
        return self._read()["last_revision"]

    def get(self, request_id: str) -> dict[str, Any] | None:
        return self._read()["requests"].get(request_id)

    def admit(self, request: HostSettingsRequest, worker_name: str) -> None:
        state = self._read()
        state["requests"][request.request_id] = {"state": "pending", "request": asdict(request),
                                                 "worker_name": worker_name, "updated_at": _now()}
        self._write(state)

    def applying(self, request: HostSettingsRequest, before: Mapping[str, Any]) -> None:
        """Durable just before the config write, with the values it replaces (review P2)."""

        state = self._read()
        row = state["requests"].setdefault(request.request_id, {"request": asdict(request)})
        row.update(state="applying", before=dict(before), updated_at=_now())
        self._write(state)

    def applied(self, request: HostSettingsRequest, answer: Mapping[str, Any]) -> None:
        state = self._read()
        row = state["requests"].setdefault(request.request_id, {"request": asdict(request)})
        row.update(state="applied", answer=dict(answer), updated_at=_now())
        if answer.get("state") == "applied":
            state["last_revision"] = max(int(state["last_revision"]), int(request.revision))
        self._write(state)

    def reported(self, request_id: str) -> None:
        state = self._read()
        row = state["requests"].get(request_id)
        if row is not None:
            row.update(state="reported", updated_at=_now())
            self._write(state)

    def resumable(self) -> list[tuple[HostSettingsRequest, dict[str, Any]]]:
        """Requests not yet reported, oldest revision first, with their rows."""

        rows = []
        for row in self._read()["requests"].values():
            if row.get("state") in {"pending", "applying", "applied"} and isinstance(row.get("request"), Mapping):
                try:
                    rows.append((HostSettingsRequest(**row["request"]), row))
                except TypeError:
                    continue
        return sorted(rows, key=lambda item: item[0].revision)
