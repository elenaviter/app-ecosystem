"""OAuth authorization and refresh for governed MCP caller profiles."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, TypeVar
from urllib.parse import urlsplit, urlunsplit

from filelock import AsyncFileLock, FileLock, Timeout
from platformdirs import user_cache_dir

from connection_hub.delegated_credentials.cards.identity import (
    CARD_KIND_AGENT,
    CARD_KIND_AUTOMATION,
    CARD_KIND_CONNECTOR,
)
from connection_hub.delegated_credentials.oauth.clients import (
    client_uses_full_card_catalog,
)
from connection_hub.caller.authorization.client import OAuthClient
from connection_hub.caller.authorization.device import DeviceAuthorizationFlow, Presenter
from connection_hub.caller.authorization.discovery import (
    McpOAuthEndpointDiscovery,
    OAuthDiscovery,
    OAuthDiscoveryResult,
)
from connection_hub.caller.authorization.flow import BrowserAuthorizationFlow
from connection_hub.caller.authorization import lock_spans, request_records
from connection_hub.caller.authorization.sign_in_wait import SignInWait
from connection_hub.caller.authorization.session import OAUTH_PROFILE_KEYRING_SERVICE
from connection_hub.caller.authorization.models import (
    OAuthClientRegistration,
    OAuthTokenSet,
    valid_refresh_attempt,
)
from connection_hub.caller.errors import AuthorizationError, ProfileError
from connection_hub.caller.models import (
    CallerProfile,
    ProbeResult,
    ProfileOAuthMetadata,
    validate_access_id,
    validate_endpoint,
    validate_name,
)
from connection_hub.caller.state import ProfileStore


class OAuthProfileCredentialStore(Protocol):
    def put(self, credential_ref: str, token: OAuthTokenSet) -> None: ...

    def get(self, credential_ref: str) -> OAuthTokenSet | None: ...

    def remove(self, credential_ref: str) -> bool: ...


Probe = Callable[..., Awaitable[ProbeResult]]
_WHOLE_CARD_KINDS = frozenset({CARD_KIND_AGENT, CARD_KIND_AUTOMATION})


def _device_continuity_refusal(
    error: AuthorizationError, *, endpoint: str | None
) -> bool:
    """The device endpoint refused an existing-Card login for missing continuity (W414)."""

    details = getattr(error, "details", {})
    if not isinstance(details, Mapping) or not endpoint:
        return False
    parsed = urlsplit(endpoint)
    safe_endpoint = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return (
        error.code == "oauth_token_request_failed"
        and details.get("oauth_error") == "card_continuity_required"
        and details.get("url") == safe_endpoint
    )


def _device_reconnect_refusal(
    error: AuthorizationError, *, endpoint: str | None
) -> bool:
    """Recognize a device-endpoint client refusal without guessing its cause."""

    details = getattr(error, "details", {})
    if not isinstance(details, Mapping) or not endpoint:
        return False
    parsed = urlsplit(endpoint)
    safe_endpoint = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return (
        error.code == "oauth_token_request_failed"
        and details.get("oauth_error") == "unauthorized_client"
        and details.get("status") == 400
        and details.get("method") == "POST"
        and details.get("url") == safe_endpoint
    )


@dataclass(frozen=True, slots=True)
class OAuthProfileAuthorizationResult:
    profile: CallerProfile
    probe: ProbeResult


# A refresh the token endpoint answered has rotated the refresh token, so its
# replacement is the only copy of the new chain until it is stored. Both maps
# are process-wide: the relay builds a new service for each channel open, and
# a channel torn down and reopened must still find what its predecessor
# received (2026-10-01 17:25Z, W456). Neither is ever logged or persisted
# outside the credential store.
_PENDING_REPLACEMENTS: dict[
    tuple[str, str], tuple[CallerProfile, OAuthTokenSet, OAuthTokenSet]
] = {}
# One thread for every credential custody call (OS keychain) of this process,
# off the event loop and outside the default executor (W461).
_CUSTODY_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="connection-hub-custody")
# W558 (host mint, 2026-10-05): a keychain call that blocks for good (a locked
# Secret Service waiting for an unlock prompt nobody sees) held the one custody
# thread, and every later call of the process queued behind it until the relay
# was restarted. A READ still running after this bound is abandoned and the
# next call runs on a fresh custody thread; a write is never abandoned
# (_in_custody_read).
CUSTODY_DEADLINE_SECONDS = 30.0


def _replace_stuck_custody_executor(stuck: ThreadPoolExecutor) -> None:
    """Give later custody calls a fresh thread; the stuck one is left to finish or not."""

    global _CUSTODY_EXECUTOR
    if _CUSTODY_EXECUTOR is stuck:
        _CUSTODY_EXECUTOR = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="connection-hub-custody"
        )
        stuck.shutdown(wait=False)
_T = TypeVar("_T")


async def _abandonable_read(call: Callable[..., _T], /, *args: Any) -> _T:
    """A custody READ on its own daemon thread, given up after CUSTODY_DEADLINE_SECONDS (W1012).

    For a one-shot command: a native store that never answers must not keep
    the process alive after the refusal. An executor thread is joined at
    interpreter exit, so a stuck one holds the process; a daemon thread does
    not. Reads only: an abandoned read changes nothing.
    """

    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def settle(outcome: tuple[bool, Any]) -> None:
        if not future.done():
            ok, value = outcome
            future.set_result(value) if ok else future.set_exception(value)

    def run() -> None:
        try:
            outcome = (True, call(*args))
        except BaseException as exc:  # noqa: BLE001 - delivered to the waiting caller
            outcome = (False, exc)
        try:
            loop.call_soon_threadsafe(settle, outcome)
        except RuntimeError:
            pass  # the caller's loop is gone: nobody waits for this read

    threading.Thread(target=run, name="connection-hub-custody-read", daemon=True).start()
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout=CUSTODY_DEADLINE_SECONDS)
    except asyncio.TimeoutError:
        # Abandoned: the future is cancelled, so a late outcome is dropped
        # silently by settle and never logged as an unretrieved exception.
        future.cancel()
        raise AuthorizationError(
            "oauth_credential_custody_timeout",
            "The credential store did not answer in time (a locked store waiting for a prompt?).",
        ) from None
    except asyncio.CancelledError:
        future.cancel()
        raise


class _CancelledAfterFailure(asyncio.CancelledError):
    """A cancellation raised after a custody call that failed; ``failure`` is that call's exception."""

    def __init__(self, failure: BaseException) -> None:
        super().__init__()
        self.failure = failure

_UNSPLIT_REFRESHES: set[asyncio.Future] = set()


def default_credential_lock_dir() -> Path:
    """One directory per OS user for the credential locks, outside every state root.

    The native credential store is per OS user and every state root shares
    it, so the lock that serializes one credential must be shared by every
    root holding that credential (W464).
    """

    return Path(user_cache_dir("connection-hub", appauthor=False)) / "credential-locks"


def credential_lock_path(lock_dir: Path, credential_ref: str) -> Path:
    """The lock file that serializes one OAuth profile credential, in every state root and process."""

    key = hashlib.sha256(
        f"{OAUTH_PROFILE_KEYRING_SERVICE}\0{credential_ref}".encode("utf-8")
    ).hexdigest()[:32]
    return lock_dir / f"cred-{key}.lock"


def _record_custody_call(
    call: Callable[..., Any],
    seq: int | None,
    ended: BaseException | None,
    submitted: float,
    marks: Mapping[str, float],
) -> None:
    """Record one custody call's queue, run and resume time; never raises into the caller."""

    resumed = time.monotonic()
    start = marks.get("start")
    end = marks.get("end")
    try:
        lock_spans.record_custody_call(
            lock_spans.custody_call_name(call),
            seq=seq,
            outcome=lock_spans.outcome_of(ended),
            queue_seconds=None if start is None else start - submitted,
            run_seconds=None if start is None or end is None else end - start,
            resume_seconds=None if end is None else resumed - end,
        )
    except BaseException as broken:  # noqa: BLE001 - timing must never change a custody outcome
        # A diagnostic that raises, even a CancelledError from a getter, is
        # dropped: the caller's own result, exception or cancellation stands.
        if isinstance(broken, (KeyboardInterrupt, SystemExit)):
            raise


async def drain_pending_refreshes(timeout_seconds: float) -> int:
    """Await this loop's refreshes still committing, at most ``timeout_seconds``.

    A process that stops calls this before its loop closes, so a refresh in its
    token round trip or commit is stored rather than cancelled. Returns how
    many were still running at the bound.
    """

    loop = asyncio.get_running_loop()
    running = {
        task
        for task in _UNSPLIT_REFRESHES
        if not task.done() and task.get_loop() is loop
    }
    if running:
        await asyncio.wait(running, timeout=max(0.0, float(timeout_seconds)))
    return sum(1 for task in running if not task.done())


# Statuses a client or an intermediary returns without the token endpoint
# having decided the grant: a request timeout and a rate limit.
_UNDECIDED_CLIENT_STATUSES = frozenset({408, 429})


def _token_endpoint_refused(error: AuthorizationError) -> bool:
    """True when the token endpoint itself refused the refresh (W408).

    That is a 4xx answer carrying a registered OAuth error code, which the
    transport records as ``details["oauth_error"]``. A 5xx, a 408 or 429, or a
    status without an OAuth error body can come from a proxy or tunnel in
    front of the endpoint, after the endpoint rotated the token.
    """

    status = getattr(error, "status", None)
    if not isinstance(status, int) or not 400 <= status < 500:
        return False
    if status in _UNDECIDED_CLIENT_STATUSES:
        return False
    details = getattr(error, "details", None)
    return isinstance(details, Mapping) and bool(details.get("oauth_error"))


def _same_credential(
    read: CallerProfile, current: CallerProfile | None, message: str
) -> CallerProfile:
    """The record read under ``read``'s credential lock, when it is still that credential's OAuth record.

    ``profile_changed`` otherwise: the record is gone, no longer OAuth, or
    names another credential (it was forgotten and signed in again under the
    same name meanwhile).
    """

    if (
        current is None
        or current.auth_type != "oauth"
        or current.oauth is None
        or current.credential_ref != read.credential_ref
    ):
        raise ProfileError("profile_changed", message)
    return current


class OAuthProfileSessionService:
    """Own OAuth profile tokens without returning refresh credentials to callers."""

    def __init__(
        self,
        *,
        profiles: ProfileStore,
        credentials: OAuthProfileCredentialStore,
        endpoint_discovery: McpOAuthEndpointDiscovery,
        discovery: OAuthDiscovery,
        authorization: BrowserAuthorizationFlow,
        device_authorization: DeviceAuthorizationFlow | None = None,
        oauth: OAuthClient,
        probe: Probe,
        credential_lock_dir: Path | None = None,
        new_sign_in_wait: Callable[..., SignInWait] = SignInWait,
    ) -> None:
        self._profiles = profiles
        self._new_sign_in_wait = new_sign_in_wait
        self._credential_lock_dir = credential_lock_dir or default_credential_lock_dir()
        self._credentials = credentials
        self._endpoint_discovery = endpoint_discovery
        self._discovery = discovery
        self._authorization = authorization
        self._device_authorization = device_authorization
        self._oauth = oauth
        self._probe = probe
        self._transaction_lock = profiles.path.with_suffix(
            f"{profiles.path.suffix}.oauth.transaction.lock"
        )

    async def authorize(
        self,
        *,
        name: str,
        endpoint: str,
        scope: str = "",
        default_scope: str = "",
        client_name: str = "Connection Hub CLI",
        client_metadata: Mapping[str, Any] | None = None,
        provisioned_client_id: str | None = None,
        client_metadata_url: str | None = None,
        whole_card: bool | None = None,
        callback_port: int | None = None,
        device: bool = False,
        device_presenter: Presenter | None = None,
        timeout_seconds: float = 300.0,
        browser_opener=None,
        on_server_away: Callable[[int, float], None] | None = None,
    ) -> OAuthProfileAuthorizationResult:
        profile_name = validate_name(name)
        target = validate_endpoint(endpoint)
        async with self._authorization_slot(profile_name):
            self.verify_credential_store()
            wait_for_server = self._new_sign_in_wait(told=on_server_away)
            located = await wait_for_server.ask(
                lambda: self._endpoint_discovery.discover(target, default_scope=default_scope)
            )
            # An explicit scope is the caller overriding everything, including
            # the server's challenge. default_scope is the weaker statement
            # "these are the claims my operations need", which yields to a
            # challenge and only displaces the deployment's full advertised set.
            selected_scope = str(scope or located.scope).strip()
            discovered = OAuthDiscoveryResult(
                protected_resource=located.protected_resource,
                authorization_server=located.authorization_server,
            )
            use_whole_card = (
                client_uses_full_card_catalog(client_metadata)
                if whole_card is None
                else bool(whole_card)
            )
            authorization_resource = (
                "" if use_whole_card else located.protected_resource.resource
            )
            if device:
                if self._device_authorization is None or device_presenter is None:
                    raise AuthorizationError(
                        "oauth_device_authorization_unavailable",
                        "Device authorization is unavailable in this process.",
                    )
                grant = await self._device_authorization.authorize_discovered(
                    protected_resource_metadata_url=(
                        located.protected_resource_metadata_url
                    ),
                    discovered=discovered,
                    resource=authorization_resource,
                    scope=selected_scope,
                    client_name=client_name,
                    client_metadata=client_metadata,
                    provisioned_client_id=provisioned_client_id,
                    client_metadata_url=client_metadata_url,
                    presenter=device_presenter,
                    timeout_seconds=timeout_seconds,
                    wait_for_server=wait_for_server,
                )
            else:
                grant = await self._authorization.authorize_discovered(
                    protected_resource_metadata_url=(
                        located.protected_resource_metadata_url
                    ),
                    discovered=discovered,
                    resource=authorization_resource,
                    scope=selected_scope,
                    client_name=client_name,
                    client_metadata=client_metadata,
                    provisioned_client_id=provisioned_client_id,
                    client_metadata_url=client_metadata_url,
                    callback_port=callback_port,
                    timeout_seconds=timeout_seconds,
                    browser_opener=browser_opener,
                    wait_for_server=wait_for_server,
                )
            try:
                access_id = validate_access_id(grant.token.access_id)
            except ProfileError:
                access_id = None
            if access_id is None:
                await self._revoke_grant(grant)
                raise AuthorizationError(
                    "oauth_access_id_missing",
                    "The OAuth credential is not bound to a delegated caller card.",
                )
            try:
                metadata = self._metadata_from_grant(
                    grant,
                    scope=grant.token.scope or selected_scope,
                )
            except AuthorizationError:
                await self._revoke_grant(grant)
                raise
            profile = CallerProfile.create_oauth(
                name=profile_name,
                endpoint=target,
                access_id=access_id,
                oauth=metadata,
            )
            bound_token = self._token_for_profile(profile, grant.token)
            committing = False
            try:
                probe = await self._probe(
                    endpoint=profile.endpoint,
                    bearer=bound_token.access_token,
                )
                async with self._credential_lock(
                    profile.name, profile.credential_ref, operation="authorize_store"
                ):
                    # The credential and its profile are one commit, run as one
                    # custody call: a caller cancelled while it runs gets the
                    # cancellation only after both are stored or both rolled back,
                    # never a stored credential without its profile (W461 review).
                    committing = True
                    await self._in_custody(self._store_new_profile, profile, bound_token)
            except _CancelledAfterFailure:
                # Cancelled while the commit failed and rolled back: the grant
                # the server issued is recorded nowhere, so it is revoked
                # before the cancellation goes on.
                await self._revoke_grant_through_cancellation(grant)
                raise
            except asyncio.CancelledError:
                # Cancelled before the commit started (during the probe or
                # while waiting for the credential lock): the grant is
                # recorded nowhere, so it is revoked (W464, the P7 window). A
                # cancel during the commit means the commit completed.
                if not committing:
                    await self._revoke_grant_through_cancellation(grant)
                raise
            except Exception:
                await self._revoke_grant(grant)
                raise
            return OAuthProfileAuthorizationResult(profile=profile, probe=probe)

    async def reconnect(
        self,
        profile_name: str,
        *,
        callback_port: int | None = None,
        device: bool = False,
        device_presenter: Presenter | None = None,
        timeout_seconds: float = 300.0,
        browser_opener=None,
        on_server_away: Callable[[int, float], None] | None = None,
    ) -> OAuthProfileAuthorizationResult:
        """Replace OAuth custody while preserving the recorded caller Card."""

        name = validate_name(profile_name)
        async with self._authorization_slot(name, require_existing=True):
            self.verify_credential_store()
            profile = self._require_oauth_profile(name)
            metadata = self._require_oauth(profile)
            client_id = str(metadata.client_id or "").strip()
            if not client_id:
                raise AuthorizationError(
                    "oauth_reconnect_client_id_missing",
                    "The OAuth profile needs its recorded client identifier before it can reconnect.",
                )

            wait_for_server = self._new_sign_in_wait(told=on_server_away)
            located = await wait_for_server.ask(
                lambda: self._endpoint_discovery.discover(profile.endpoint, default_scope=metadata.scope)
            )
            use_whole_card = metadata.card_kind in _WHOLE_CARD_KINDS
            self._verify_reconnect_endpoint(
                profile,
                located,
                compare_resource=not use_whole_card,
            )
            discovered = OAuthDiscoveryResult(
                protected_resource=located.protected_resource,
                authorization_server=located.authorization_server,
            )
            authorization_resource = (
                "" if use_whole_card else located.protected_resource.resource
            )
            if device:
                if self._device_authorization is None or device_presenter is None:
                    raise AuthorizationError(
                        "oauth_device_authorization_unavailable",
                        "Device authorization is unavailable in this process.",
                    )
                # W414: the Card's last refresh token proves this machine held
                # it; the server re-authorizes an existing Card only with it.
                async with self._credential_lock(
                    profile.name, profile.credential_ref, operation="reconnect_continuity"
                ):
                    held = await self._in_custody(self._credentials.get, profile.credential_ref)
                continuity = str(getattr(held, "refresh_token", "") or "")
                try:
                    grant = await self._device_authorization.authorize_discovered(
                        protected_resource_metadata_url=(
                            located.protected_resource_metadata_url
                        ),
                        discovered=discovered,
                        resource=authorization_resource,
                        scope=metadata.scope,
                        provisioned_client_id=client_id,
                        requested_access_id=profile.access_id,
                        continuity_refresh_token=continuity,
                        presenter=device_presenter,
                        timeout_seconds=timeout_seconds,
                        wait_for_server=wait_for_server,
                    )
                except AuthorizationError as error:
                    if _device_continuity_refusal(
                        error,
                        endpoint=discovered.authorization_server.device_authorization_endpoint,
                    ):
                        raise AuthorizationError(
                            "oauth_reconnect_card_continuity_required",
                            "The server re-authorizes an existing Card by device login only "
                            "with proof that this machine held it, and this profile's stored "
                            "credential does not prove it. The Card was not re-authorized.",
                        ) from error
                    if not _device_reconnect_refusal(
                        error,
                        endpoint=discovered.authorization_server.device_authorization_endpoint,
                    ):
                        raise
                    raise AuthorizationError(
                        "oauth_reconnect_device_client_unauthorized",
                        "The server refused this profile's recorded OAuth client for device "
                        "login: it has not deployed the Connection Hub release that gives "
                        "existing clients device login (the W414 Card continuity check). After "
                        "it is deployed, run the same device login again; the client and "
                        "the Card stay the same.",
                    ) from error
            else:
                grant = await self._authorization.authorize_discovered(
                    protected_resource_metadata_url=(
                        located.protected_resource_metadata_url
                    ),
                    discovered=discovered,
                    resource=authorization_resource,
                    scope=metadata.scope,
                    provisioned_client_id=client_id,
                    callback_port=callback_port,
                    timeout_seconds=timeout_seconds,
                    browser_opener=browser_opener,
                    wait_for_server=wait_for_server,
                )
            if grant.registration.client_id != client_id:
                await self._revoke_grant(grant)
                raise AuthorizationError(
                    "oauth_reconnect_client_mismatch",
                    "The new OAuth grant used a different client identifier and was revoked.",
                )

            try:
                access_id = validate_access_id(grant.token.access_id)
            except ProfileError:
                access_id = None
            if access_id != profile.access_id:
                await self._revoke_grant(grant)
                error = AuthorizationError(
                    "oauth_reconnect_card_mismatch",
                    "The new OAuth grant belongs to a different caller Card and was revoked.",
                )
                error.details = {
                    "expected_access_id": profile.access_id,
                    "received_access_id": access_id,
                }
                raise error

            replacement = self._token_for_profile(
                profile,
                grant.token,
                require_explicit=True,
            )
            try:
                replacement_metadata = self._metadata_from_grant(
                    grant,
                    scope=grant.token.scope or metadata.scope,
                )
            except AuthorizationError:
                await self._revoke_grant(grant)
                raise
            try:
                committed = await self._commit_reconnected_token(
                    expected=profile,
                    replacement=replacement,
                    replacement_metadata=replacement_metadata,
                )
            except Exception as exc:
                raise self._matching_grant_failure(
                    exc,
                    credential_stored=False,
                ) from exc
            try:
                probe = await self._probe(
                    endpoint=profile.endpoint,
                    bearer=replacement.access_token,
                )
            except Exception as exc:
                raise self._matching_grant_failure(
                    exc,
                    credential_stored=True,
                ) from exc
            return OAuthProfileAuthorizationResult(profile=committed, probe=probe)

    async def access_token(self, profile_name: str) -> str:
        """The profile's current access token, refreshed first when it is expiring.

        The store lock is held only to read and to write. The refresh itself,
        a network round trip to the token endpoint, runs outside it under a
        lock of this profile's own, so one profile's refresh hanging on an
        absent server never makes another profile's read wait (2026-09-23:
        four channels opened together against a runtime still down, the
        first held the store lock through its hung refresh and the other
        three timed out on it). Two callers of the same profile still refresh
        once: the second finds the replacement when it re-reads.
        """

        # One correlation for this operation's lock spans and HTTP requests,
        # so they join each other and the proxy's request ids (W461).
        with request_records.correlate(profile_name):
            profile, token = await self._read_token(profile_name)
            if (
                not token.is_expiring(leeway_seconds=60)
                and self._pending_key(profile_name) not in _PENDING_REPLACEMENTS
            ):
                return token.access_token
            return await self._refresh_unsplit(profile_name, force=False)

    async def access_token_expiry(self, profile_name: str, access_token: str) -> int:
        """When ``access_token`` lapses (epoch seconds), or 0 when that is not known here.

        A transport that holds a session admitted with this bearer (the Data
        Bus socket) is refused once it lapses, although the Card is active.
        Its owner renews the session shortly before (W1140). The time is the
        stored token's, and only when the stored token is the one given: one
        another process refreshed meanwhile is a different bearer, whose time
        says nothing about this one. The token itself is never returned.
        """

        with request_records.correlate(profile_name):
            _, token = await self._read_token(profile_name)
        if not access_token or not secrets.compare_digest(
            token.access_token.encode("utf-8"), access_token.encode("utf-8")
        ):
            return 0
        return max(0, int(token.expires_at or 0))

    async def refresh_access_token(self, profile_name: str) -> str:
        """Mint a new access token now, whatever the local expiry says.

        ``access_token`` refreshes on this side's clock. A server that lost
        the session behind a locally current token (a store restart, an
        eviction) answers 401 to a bearer this clock still trusts, and the
        clock alone would re-present that bearer until its hour lapsed. The
        caller that met the refusal asks for the refresh here, once, with the
        refresh token that proves the card is still the card. A refused
        refresh is then the card's answer and not a stale session's.
        """

        with request_records.correlate(profile_name):
            return await self._refresh_unsplit(profile_name, force=True)

    # A refresh the server answered has rotated the refresh token: the
    # replacement is then the only copy of the new chain. Dropping it leaves the
    # spent token stored, the next refresh is refused as reuse, and the Card
    # needs re-approval (2026-10-01: a relay channel torn down 66 ms after its
    # token response lost the replacement). So the refresh and its commit run
    # as one task a caller's cancellation does not split, the commit waits out
    # store-lock timeouts, and a replacement whose commit attempts all time
    # out stays pending: the next refresh of the profile commits it instead
    # of spending the stored token again.
    REFRESH_COMMIT_ATTEMPTS = 12

    def _pending_key(self, profile_name: str) -> tuple[str, str]:
        return (str(self._profiles.path), profile_name)

    async def _refresh_unsplit(self, profile_name: str, *, force: bool) -> str:
        task = asyncio.ensure_future(
            self._refresh_and_commit(profile_name, force=force)
        )
        _UNSPLIT_REFRESHES.add(task)
        task.add_done_callback(self._unsplit_refresh_done)
        return await asyncio.shield(task)

    @staticmethod
    def _unsplit_refresh_done(task: asyncio.Future) -> None:
        _UNSPLIT_REFRESHES.discard(task)
        if not task.cancelled():
            # Retrieved here so a refresh whose caller was cancelled does not
            # log an unretrieved exception; a waiting caller still gets it.
            task.exception()

    async def _refresh_and_commit(self, profile_name: str, *, force: bool) -> str:
        key = self._pending_key(profile_name)
        async with self._refresh_slot(profile_name):
            pending = _PENDING_REPLACEMENTS.get(key)
            if pending is not None:
                # A replacement the server already issued is newer than the
                # stored token; it is committed, or found stale, first.
                return await self._commit_until_stored(*pending)
            profile, token = await self._read_token(profile_name)
            if not force and not token.is_expiring(leeway_seconds=60):
                return token.access_token
            refresh_started = time.monotonic()
            try:
                replacement = await self._refresh(profile, token)
            except BaseException as exc:
                lock_spans.record(
                    "refresh",
                    operation="token_refresh",
                    profile_name=profile_name,
                    outcome=lock_spans.outcome_of(exc),
                    hold_seconds=time.monotonic() - refresh_started,
                )
                raise
            lock_spans.record(
                "refresh",
                operation="token_refresh",
                profile_name=profile_name,
                outcome="ok",
                hold_seconds=time.monotonic() - refresh_started,
            )
            _PENDING_REPLACEMENTS[key] = (profile, token, replacement)
            return await self._commit_until_stored(profile, token, replacement)

    async def _commit_until_stored(
        self,
        profile: CallerProfile,
        refreshed: OAuthTokenSet,
        replacement: OAuthTokenSet,
    ) -> str:
        """Commit a server-issued replacement, retrying the store lock.

        Each attempt waits the store lock's own 10 s. The per-profile refresh
        slot stays held, so no second refresh of this chain starts meanwhile.
        A commit that lands, or finds the stored chain replaced (the stale
        check returns the stored token), clears the pending replacement. When
        every attempt timed out it stays pending for the next refresh. Any
        other refusal clears it: that replacement can never be stored.
        """

        key = self._pending_key(profile.name)
        for attempt in range(1, self.REFRESH_COMMIT_ATTEMPTS + 1):
            try:
                access = await self._commit_refreshed_token(
                    profile, refreshed, replacement
                )
            except AuthorizationError as exc:
                if exc.code != "oauth_profile_lock_timeout":
                    self._clear_pending(key, replacement)
                    raise
                if attempt == self.REFRESH_COMMIT_ATTEMPTS:
                    raise
                continue
            self._clear_pending(key, replacement)
            return access
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _clear_pending(key: tuple[str, str], replacement: OAuthTokenSet) -> None:
        pending = _PENDING_REPLACEMENTS.get(key)
        if pending is not None and pending[2] is replacement:
            del _PENDING_REPLACEMENTS[key]

    async def _read_token(self, profile_name: str) -> tuple[CallerProfile, OAuthTokenSet]:
        """The profile record and its stored token, read under the store lock."""

        async with self._custody_section(profile_name, operation="read_token") as profile:
            return profile, await self._in_custody_read(self._load_token, profile)

    async def _commit_refreshed_token(
        self,
        profile: CallerProfile,
        refreshed: OAuthTokenSet,
        replacement: OAuthTokenSet,
    ) -> str:
        """Store a refreshed token under the store lock and return its access token.

        The profile and its stored token are read again under the lock. When
        the stored token is no longer the one that was refreshed, a browser
        authorization or a reconnect completed while the refresh was in
        flight (a reconnect writes under the same credential_ref and
        access_id), and its credential wins: the refresh result came from a
        chain the server may already have rotated, so it is dropped.
        """

        async with self._custody_section(profile.name, operation="commit_refreshed") as current:
            stored = await self._in_custody(self._load_token, current)
            if (
                current.credential_ref != profile.credential_ref
                or current.access_id != profile.access_id
                or stored.refresh_token != refreshed.refresh_token
                or stored.access_token != refreshed.access_token
            ):
                return stored.access_token
            replacement = self._token_for_profile(current, replacement)
            await self._in_custody(self._replace_token, current, stored, replacement)
            return replacement.access_token

    @asynccontextmanager
    async def _transaction(
        self, lock_path: Path, *, profile_name: str = "", operation: str = ""
    ):
        """The store-wide lock, for a read or a write of profile state, never for I/O.

        Its wait and hold are recorded as a redacted span (lock_spans, W461).
        """

        async with self._timed_lock(
            "transaction",
            lock_path,
            profile_name=profile_name,
            operation=operation,
            timeout_message="Timed out waiting for the OAuth profile lock.",
        ):
            yield

    @asynccontextmanager
    async def _timed_lock(
        self,
        kind: str,
        lock_path: Path,
        *,
        profile_name: str,
        operation: str,
        timeout_message: str,
    ):
        """Hold one OAuth file lock and record its wait and hold as a span."""

        self._prepare_lock(lock_path)
        lock = AsyncFileLock(str(lock_path), timeout=10, mode=0o600)
        started = time.monotonic()
        acquired: float | None = None
        outcome = "ok"
        watch = None
        try:
            async with lock:
                acquired = time.monotonic()
                # A holder still inside the lock after HOLD_WARN_SECONDS is
                # recorded while it holds, so a stuck holder is visible before
                # it completes (W461).
                watch = lock_spans.watch_hold(
                    kind,
                    operation=operation,
                    profile_name=profile_name,
                    wait_seconds=acquired - started,
                    acquired_at=acquired,
                )
                self._secure_lock(lock_path)
                yield
        except BaseException as exc:
            # Every failure counts: in the body, in securing the lock after
            # acquisition, in release, or a cancellation. The span names it;
            # the original exception still propagates unchanged.
            if isinstance(exc, Timeout) and acquired is None:
                outcome = "timeout"
                raise AuthorizationError(
                    "oauth_profile_lock_timeout", timeout_message
                ) from None
            outcome = lock_spans.outcome_of(exc)
            raise
        finally:
            if watch is not None:
                watch.cancel()
            ended = time.monotonic()
            lock_spans.record(
                kind,
                operation=operation,
                profile_name=profile_name,
                outcome=outcome,
                wait_seconds=(acquired if acquired is not None else ended) - started,
                hold_seconds=None if acquired is None else ended - acquired,
            )

    def _prepare_credential_lock_dir(self) -> None:
        try:
            self._credential_lock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(self._credential_lock_dir, 0o700)
        except OSError:
            raise AuthorizationError(
                "oauth_profile_directory_permissions",
                "Connection Hub cannot secure its credential lock directory.",
            ) from None

    def _credential_lock_path(self, credential_ref: str) -> Path:
        return credential_lock_path(self._credential_lock_dir, credential_ref)

    @asynccontextmanager
    async def _credential_lock(self, profile_name: str, credential_ref: str, *, operation: str):
        """One native credential at a time, across every state root and process (W464).

        Each credential has its own lock, so one agent's keychain work never
        holds another agent's. Copies of one credential in two state roots
        share it. It is taken before the store-wide lock and never inside it.
        """

        lock_path = self._credential_lock_path(credential_ref)
        self._prepare_credential_lock_dir()
        async with self._timed_lock(
            "credential",
            lock_path,
            profile_name=profile_name,
            operation=operation,
            timeout_message="Timed out waiting for the OAuth profile lock.",
        ):
            yield

    @asynccontextmanager
    async def _custody_section(self, profile_name: str, *, operation: str):
        """The profile's credential lock, with its record read again under it.

        Yields the current record. The keychain calls the caller makes inside
        run under the credential lock only: the store-wide lock is held just
        for the record read, never across a custody or network call (W464,
        the store-wide lock "never for I/O"). A record that moved to another
        credential between the two reads is read once more under that
        credential's lock.
        """

        for _ in range(2):
            first = self._require_oauth_profile(profile_name)
            async with self._credential_lock(
                profile_name, first.credential_ref, operation=operation
            ):
                async with self._transaction(
                    self._transaction_lock, profile_name=profile_name, operation=operation
                ):
                    current = self._require_oauth_profile(profile_name)
                if current.credential_ref == first.credential_ref:
                    yield current
                    return
        raise AuthorizationError(
            "oauth_profile_credential_changed",
            "The OAuth profile's credential changed twice while it was being read; retry.",
        )

    @asynccontextmanager
    async def _refresh_slot(self, profile_name: str):
        """One refresh at a time per profile, so two callers refresh once."""

        lock_path = self._profiles.path.with_suffix(
            f"{self._profiles.path.suffix}.{profile_name}.oauth.refresh.lock"
        )
        async with self._timed_lock(
            "refresh_slot",
            lock_path,
            profile_name=profile_name,
            operation="refresh",
            timeout_message="Timed out waiting for this profile's OAuth refresh lock.",
        ):
            yield

    async def probe(self, profile_name: str) -> ProbeResult:
        profile = self._require_oauth_profile(profile_name)
        bearer = await self.access_token(profile.name)
        return await self._probe(endpoint=profile.endpoint, bearer=bearer)

    def credential_present(self, profile: CallerProfile) -> bool:
        self._require_oauth(profile)
        return self._credentials.get(profile.credential_ref) is not None

    async def credential_present_bounded(self, profile: CallerProfile) -> bool:
        """Whether this profile's credential is in custody, as a boolean, within CUSTODY_DEADLINE_SECONDS.

        W1012: a one-shot command's check. The read runs on a daemon thread
        and is abandoned at the deadline with oauth_credential_custody_timeout,
        so a store that never answers neither hangs nor keeps the process
        alive. The value read is never returned.
        """

        self._require_oauth(profile)
        return await _abandonable_read(self._credentials.get, profile.credential_ref) is not None

    def credential_status(self, profile: CallerProfile) -> dict[str, object]:
        self._require_oauth(profile)
        token = self._credentials.get(profile.credential_ref)
        if token is None:
            return {
                "credential": "missing",
                "expiry": "unknown",
                "expires_at": None,
                "refresh_ready": False,
            }
        self._token_for_profile(profile, token, require_explicit=True)
        now = int(time.time())
        if token.expires_at <= 0:
            expiry = "not_published"
        elif token.expires_at <= now:
            expiry = "expired"
        elif token.is_expiring(now=now, leeway_seconds=60):
            expiry = "expiring"
        else:
            expiry = "current"
        return {
            "credential": "present",
            "expiry": expiry,
            "expires_at": token.expires_at or None,
            "refresh_ready": bool(token.refresh_token),
        }

    async def revoke(self, profile: CallerProfile) -> None:
        metadata = self._require_oauth(profile)
        token = await self._in_custody(self._load_token, profile)
        server = await self._discover_server(profile)
        if (
            metadata.revocation_endpoint is None
            or server.revocation_endpoint != metadata.revocation_endpoint
        ):
            raise AuthorizationError(
                "oauth_profile_server_changed",
                "The OAuth revocation service changed; revoke this caller card in Connection Hub.",
            )
        await self._oauth.revoke(
            metadata=server,
            client=self._registration(profile),
            token=token.refresh_token or token.access_token,
            token_type_hint=(
                "refresh_token" if token.refresh_token else "access_token"
            ),
        )

    def remove_local(self, profile: CallerProfile) -> bool:
        self._require_oauth(profile)
        return self._credentials.remove(profile.credential_ref)

    def retire_local(self, profile: CallerProfile) -> CallerProfile:
        """Remove OAuth custody and metadata under the profile's credential lock (sync callers).

        It blocks on the credential lock, so it refuses to run on a thread with
        a running event loop: an async caller uses ``revoke_and_retire``, or
        runs this in a worker thread (W464, P2-C2). Under the lock the record
        is read again; when it is gone or names another credential nothing is
        removed (``profile_changed``), and the record read under the lock is
        the one removed.
        """

        self._require_oauth(profile)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise AuthorizationError(
                "oauth_profile_retire_on_event_loop",
                "Removing an OAuth profile waits for its credential lock; call it from a worker "
                "thread, or use revoke_and_retire from async code.",
            )
        lock_path = self._credential_lock_path(profile.credential_ref)
        self._prepare_credential_lock_dir()
        self._prepare_lock(lock_path)
        try:
            with FileLock(str(lock_path), timeout=10, mode=0o600):
                self._secure_lock(lock_path)
                # The record read again under the credential lock, with the
                # store-wide lock held only for the read: a record replaced
                # meanwhile by a new sign-in under the same name names another
                # credential, and is never removed.
                self._prepare_lock(self._transaction_lock)
                with FileLock(str(self._transaction_lock), timeout=10, mode=0o600):
                    self._secure_lock(self._transaction_lock)
                    current = self._profiles.get(profile.name)
                current = _same_credential(
                    profile,
                    current,
                    f"Caller profile '{profile.name}' changed while it was being removed; nothing was removed.",
                )
                return self._retire_unlocked(current)
        except Timeout:
            raise AuthorizationError(
                "oauth_profile_lock_timeout", "Timed out waiting for the OAuth profile lock."
            ) from None

    async def retire_revoked_without_custody(
        self, profile_name: str, *, access_id: str
    ) -> CallerProfile:
        """Forget a local record whose Card the person revoked, when this machine holds no credential for it.

        W1012: after a password store reset the credential is gone, so the Card
        cannot be revoked from here; the person revokes it in Connection Hub and
        gives its access_id. Under the profile's credential lock, the one a
        refresh or reconnect takes, with the record read again under it: the
        exact recorded access_id, no credential in custody (a bounded read whose
        failure refuses), and the record still exactly the one read when it is
        removed. It removes the metadata only, never a credential, and never
        claims a server revocation: the access_id is the person's assertion.
        """

        async with self._custody_section(
            profile_name, operation="retire_revoked"
        ) as current:
            if not current.access_id or access_id != current.access_id:
                raise ProfileError(
                    "oauth_profile_access_id_confirmation_required",
                    "Local OAuth profile removal requires its exact recorded access_id.",
                )
            held = await _abandonable_read(
                self._credentials.get, current.credential_ref
            )
            if held is not None:
                raise ProfileError(
                    "oauth_profile_credential_present",
                    "This machine still holds this profile's credential: revoke and retire it with that "
                    "credential ('profile disconnect') instead of forgetting it.",
                )
            # The state-lock wait runs off the event loop and is never abandoned,
            # so a cancel cannot release custody while the removal continues.
            return await self._in_custody(self._profiles.remove_matching, profile_name, current)

    async def revoke_and_retire(self, profile: CallerProfile) -> CallerProfile:
        """Revoke the Card at its server, then remove it locally, as one credential-lock operation.

        No other operation on this credential (a refresh commit, a reconnect)
        runs between the revoke and the retire (W464, P2-C2). ``profile`` is
        the record as the caller read it, before the lock: under the lock the
        record is read again, and when it is gone or now names another
        credential (it was forgotten and signed in again under the same name
        meanwhile) nothing is revoked and nothing is removed
        (``profile_changed``). Otherwise the record read under the lock is the
        one revoked and removed, so a refresh commit that changed it in
        between is no reason to refuse.
        """

        self._require_oauth(profile)
        async with self._credential_lock(
            profile.name, profile.credential_ref, operation="disconnect"
        ):
            current = await self._reread_under_credential_lock(profile, operation="disconnect")
            await self.revoke(current)
            return await self._in_custody(self._retire_unlocked, current)

    async def _reread_under_credential_lock(
        self, profile: CallerProfile, *, operation: str
    ) -> CallerProfile:
        """The record named like ``profile``, read again; the caller holds its credential lock.

        The store-wide lock is held only for the read. A record that is gone,
        no longer OAuth or names another credential is refused with
        ``profile_changed``.
        """

        async with self._transaction(
            self._transaction_lock, profile_name=profile.name, operation=operation
        ):
            current = self._profiles.get(profile.name)
        return _same_credential(
            profile,
            current,
            f"Caller profile '{profile.name}' changed while it was being disconnected; "
            "nothing was revoked or removed.",
        )

    def _retire_unlocked(self, profile: CallerProfile) -> CallerProfile:
        """Remove OAuth custody and metadata, restoring custody on state failure; the caller holds the lock.

        ``profile`` is the record the caller read under that lock, and the
        record is removed only while it is still exactly that one.
        """

        previous = self._credentials.get(profile.credential_ref)
        if previous is not None:
            self._credentials.remove(profile.credential_ref)
        try:
            return self._profiles.remove_matching(profile.name, profile)
        except Exception:
            if previous is not None:
                try:
                    self._credentials.put(profile.credential_ref, previous)
                except Exception:  # noqa: BLE001 - rollback must contain any store failure
                    raise AuthorizationError(
                        "oauth_profile_store_rollback_failed",
                        "The OAuth profile removal failed and its previous credential could not be restored.",
                    ) from None
            raise

    def verify_credential_store(self) -> None:
        credential_ref = secrets.token_hex(16)
        token = OAuthTokenSet(
            access_token=secrets.token_urlsafe(32),
            access_id=f"credential-store-probe-{secrets.token_hex(8)}",
        )
        self._credentials.put(credential_ref, token)
        try:
            if self._credentials.get(credential_ref) != token:
                raise AuthorizationError(
                    "oauth_profile_store_probe_failed",
                    "The OAuth profile store did not return its disposable check value.",
                )
        finally:
            if not self._credentials.remove(credential_ref):
                raise AuthorizationError(
                    "oauth_profile_store_probe_cleanup_failed",
                    "The disposable OAuth profile value could not be removed.",
                )

    async def _refresh(
        self,
        profile: CallerProfile,
        token: OAuthTokenSet,
    ) -> OAuthTokenSet:
        metadata = self._require_oauth(profile)
        if not token.refresh_token:
            raise AuthorizationError(
                "oauth_profile_login_required",
                "The OAuth profile expired and requires browser authorization again.",
            )
        server = await self._discover_server(profile)
        token = await self._with_refresh_attempt(profile, token)
        try:
            return await self._oauth.refresh(
                metadata=server,
                client=self._registration(profile),
                resource=(
                    None if metadata.card_kind in _WHOLE_CARD_KINDS else metadata.resource
                ),
                refresh_token=token.refresh_token,
                scope=metadata.scope,
                refresh_attempt=token.refresh_attempt,
            )
        except AuthorizationError as exc:
            # Only the token endpoint's own refusal settles the attempt: a 4xx
            # carrying a registered OAuth error code means nothing was rotated,
            # so no retry of it can be needed. Anything else keeps the attempt
            # with the token for the next refresh: no answer at all, a 408 or
            # 429, or a 5xx, which a proxy or tunnel in front of the endpoint
            # also writes when the endpoint did rotate and its answer was lost
            # (W408 review, 2026-10-01). A kept attempt is harmless: a live
            # token rotates normally and the server records the new fingerprint.
            if _token_endpoint_refused(exc):
                await self._clear_refresh_attempt(profile, token)
            raise

    async def _clear_refresh_attempt(
        self, profile: CallerProfile, token: OAuthTokenSet
    ) -> None:
        """Drop a settled attempt id from the stored token, when it is still that token."""

        try:
            async with self._custody_section(
                profile.name, operation="clear_refresh_attempt"
            ) as current:
                stored = await self._in_custody(self._load_token, current)
                if (
                    stored.refresh_token == token.refresh_token
                    and stored.access_token == token.access_token
                    and stored.refresh_attempt
                ):
                    await self._in_custody(
                        self._credentials.put,
                        current.credential_ref,
                        replace(stored, refresh_attempt=""),
                    )
        except Exception:  # noqa: BLE001 - a stale attempt id is harmless, the refusal is not hidden
            return

    async def _with_refresh_attempt(
        self, profile: CallerProfile, token: OAuthTokenSet
    ) -> OAuthTokenSet:
        """The token with this refresh's attempt id, stored before the request is sent (W408).

        A refresh whose response is lost after the server rotated leaves this
        token consumed. Sending the same attempt id with it again lets the
        server recognise the retry of that refresh. So the id is written to
        the native store with the token first, and a token that already
        carries one (a refresh whose outcome was never learned) keeps it.
        When the store cannot take the id, the refresh is not sent: the token
        is still live, and a refresh sent without a stored id could not be
        retried if its response were lost (W408 review).
        """

        if valid_refresh_attempt(token.refresh_attempt):
            return token
        attempt = secrets.token_urlsafe(32)
        try:
            async with self._custody_section(
                profile.name, operation="record_refresh_attempt"
            ) as current:
                stored = await self._in_custody(self._load_token, current)
                if (
                    current.credential_ref != profile.credential_ref
                    or stored.refresh_token != token.refresh_token
                    or stored.access_token != token.access_token
                ):
                    return token
                if valid_refresh_attempt(stored.refresh_attempt):
                    return replace(token, refresh_attempt=stored.refresh_attempt)
                await self._in_custody(
                    self._credentials.put,
                    current.credential_ref,
                    replace(stored, refresh_attempt=attempt),
                )
        except AuthorizationError:
            raise
        except Exception:
            raise AuthorizationError(
                "oauth_refresh_attempt_unstored",
                "The credential store could not record this refresh before it was sent, "
                "so the refresh was not sent. The stored credential is unchanged and still "
                "valid. Retry when the credential store is available.",
            ) from None
        return replace(token, refresh_attempt=attempt)

    async def _discover_server(self, profile: CallerProfile):
        metadata = self._require_oauth(profile)
        if metadata.protected_resource_metadata_url and metadata.resource:
            discovered = await self._discovery.discover(
                protected_resource_metadata_url=(
                    metadata.protected_resource_metadata_url
                ),
                expected_resource=metadata.resource,
            )
            server = discovered.authorization_server
        else:
            located = await self._endpoint_discovery.discover(
                profile.endpoint,
                default_scope=metadata.scope,
            )
            server = located.authorization_server
        if (
            server.issuer != metadata.issuer
            or server.token_endpoint != metadata.token_endpoint
        ):
            raise AuthorizationError(
                "oauth_profile_server_changed",
                "The OAuth server changed; browser authorization is required again.",
            )
        return server

    @staticmethod
    def _verify_reconnect_endpoint(
        profile: CallerProfile,
        located,
        *,
        compare_resource: bool,
    ) -> None:
        metadata = OAuthProfileSessionService._require_oauth(profile)
        server = located.authorization_server
        if (
            server.issuer != metadata.issuer
            or server.token_endpoint != metadata.token_endpoint
            or server.revocation_endpoint != metadata.revocation_endpoint
            or (
                compare_resource
                and (
                    located.protected_resource_metadata_url
                    != metadata.protected_resource_metadata_url
                    or located.protected_resource.resource != metadata.resource
                )
            )
        ):
            raise AuthorizationError(
                "oauth_profile_server_changed",
                "The OAuth endpoint identity changed; the recorded profile remains unchanged.",
            )

    async def _commit_reconnected_token(
        self,
        *,
        expected: CallerProfile,
        replacement: OAuthTokenSet,
        replacement_metadata: ProfileOAuthMetadata,
    ) -> CallerProfile:
        async with self._custody_section(expected.name, operation="commit_reconnected") as current:
            self._require_same_reconnect_binding(expected, current)
            # Read and replace as one custody call: a cancellation cannot fall
            # between them and leave the server's new grant unrecorded.
            await self._in_custody(
                self._replace_current_token,
                current,
                replacement,
                oauth=replacement_metadata,
            )
            return self._require_oauth_profile(current.name)

    @staticmethod
    def _require_same_reconnect_binding(
        expected: CallerProfile,
        current: CallerProfile,
    ) -> None:
        expected_binding = (
            expected.name,
            expected.endpoint,
            expected.credential_ref,
            expected.access_id,
            expected.auth_type,
            expected.oauth,
            expected.created_at,
        )
        current_binding = (
            current.name,
            current.endpoint,
            current.credential_ref,
            current.access_id,
            current.auth_type,
            current.oauth,
            current.created_at,
        )
        if current_binding != expected_binding:
            raise AuthorizationError(
                "oauth_profile_changed_during_reconnect",
                "The OAuth profile changed during browser authorization; the new grant was not stored.",
            )

    @staticmethod
    def _matching_grant_failure(
        exc: Exception,
        *,
        credential_stored: bool,
    ) -> AuthorizationError:
        if isinstance(exc, AuthorizationError):
            code = exc.code
            message = exc.message.rstrip()
            details = dict(getattr(exc, "details", {}) or {})
        else:
            code = (
                "oauth_reconnect_probe_failed"
                if credential_stored
                else "oauth_reconnect_commit_failed"
            )
            message = (
                "The reconnected OAuth credential could not be checked."
                if credential_stored
                else "The reconnected OAuth credential could not be stored."
            )
            details = {}
        if credential_stored:
            guidance = (
                " The same-Card credential was stored, but its endpoint probe failed."
                " The caller Card remains active; retry the governed operation and do"
                " not replace the Card."
            )
        else:
            guidance = (
                " The matching caller Card was not revoked. Correct the local failure"
                " and retry reconnect; do not replace the Card."
            )
        error = AuthorizationError(code, message + guidance)
        details.update(
            {
                "card_preserved": True,
                "credential_stored": credential_stored,
            }
        )
        error.details = details
        return error

    @staticmethod
    def _metadata_from_grant(
        grant: Any,
        *,
        scope: str,
    ) -> ProfileOAuthMetadata:
        card_kind = str(grant.token.card_kind or "").strip()
        if not card_kind:
            raise AuthorizationError(
                "oauth_card_kind_missing",
                "The OAuth credential did not declare its delegated Card kind.",
            )
        if card_kind not in _WHOLE_CARD_KINDS | {CARD_KIND_CONNECTOR}:
            raise AuthorizationError(
                "oauth_profile_card_kind_invalid",
                "The OAuth credential declared an invalid delegated Card kind.",
            )
        whole_card = card_kind in _WHOLE_CARD_KINDS
        return ProfileOAuthMetadata(
            protected_resource_metadata_url=(
                None if whole_card else grant.protected_resource_metadata_url
            ),
            resource=(
                None if whole_card else grant.discovered.protected_resource.resource
            ),
            issuer=grant.discovered.authorization_server.issuer,
            token_endpoint=grant.discovered.authorization_server.token_endpoint,
            revocation_endpoint=(
                grant.discovered.authorization_server.revocation_endpoint
            ),
            client_id=grant.registration.client_id,
            client_source=grant.registration.source,
            client_metadata_url=grant.registration.client_metadata_url,
            scope=scope,
            card_kind=card_kind,
        )

    @staticmethod
    def _metadata_for_refreshed_token(
        metadata: ProfileOAuthMetadata,
        token: OAuthTokenSet,
    ) -> ProfileOAuthMetadata:
        card_kind = str(token.card_kind or "").strip()
        if not card_kind:
            raise AuthorizationError(
                "oauth_card_kind_missing",
                "The refreshed OAuth credential did not declare its delegated Card kind.",
            )
        if metadata.card_kind != card_kind:
            raise AuthorizationError(
                "oauth_profile_card_kind_mismatch",
                "The refreshed OAuth credential belongs to a different Card kind.",
            )
        if card_kind in _WHOLE_CARD_KINDS:
            return replace(
                metadata,
                protected_resource_metadata_url=None,
                resource=None,
                card_kind=card_kind,
            )
        if card_kind != CARD_KIND_CONNECTOR:
            raise AuthorizationError(
                "oauth_profile_card_kind_invalid",
                "The refreshed OAuth credential declared an invalid Card kind.",
            )
        if not metadata.protected_resource_metadata_url or not metadata.resource:
            raise AuthorizationError(
                "oauth_profile_resource_missing",
                "A connector OAuth profile requires its protected resource.",
            )
        return replace(metadata, card_kind=card_kind)

    def _store_new_profile(self, profile: CallerProfile, token: OAuthTokenSet) -> None:
        """Store a new profile's credential, then the profile; roll the credential back if the profile fails."""

        self._credentials.put(profile.credential_ref, token)
        try:
            self._profiles.add(profile)
        except BaseException:
            self._credentials.remove(profile.credential_ref)
            raise

    def _replace_current_token(
        self, profile: CallerProfile, replacement: OAuthTokenSet, **kwargs: Any
    ) -> None:
        """Replace the stored token of ``profile`` with ``replacement``, reading the current one first."""

        self._replace_token(profile, self._credentials.get(profile.credential_ref), replacement, **kwargs)

    @staticmethod
    async def _in_custody(call: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        """A credential custody call (the OS keychain) on the custody thread, never the event loop.

        On 2026-10-02 a refreshed token's Keychain write blocked a relay's
        event loop for 3.5 s, and every channel sharing that loop waited
        (W461). One thread serves every custody call of the process, outside
        the default executor. A started call finishes even when its caller
        is cancelled, so a write is never observed half done; the caller's
        cancellation is raised after it.
        """

        loop = asyncio.get_running_loop()
        context = contextvars.copy_context()
        # Where the call's time goes is recorded per call (W464): waiting for
        # the one custody thread, running on it, and waiting for this loop to
        # resume the caller. Timing only; the call and its outcome are unchanged.
        seq = request_records.next_custody_call()
        marks: dict[str, float] = {}

        def timed() -> _T:
            marks["start"] = time.monotonic()
            try:
                return context.run(call, *args, **kwargs)
            finally:
                marks["end"] = time.monotonic()

        submitted = time.monotonic()
        future = loop.run_in_executor(_CUSTODY_EXECUTOR, timed)
        # Only plain assignments here: every diagnostic expression runs inside
        # _record_custody_call's fence, so none can replace the call's own
        # exception or the cancellation's failure signal (W464 review).
        ended: BaseException | None = None
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError as cancelled:
            ended = cancelled
            while not future.done():
                try:
                    await asyncio.wait({future})
                except asyncio.CancelledError:
                    continue
            failure = None if future.cancelled() else future.exception()
            if failure is not None:
                ended = failure
                # The caller is cancelled and the call failed: the failure is
                # not dropped, the caller can still run its failure cleanup
                # (W461 review: a failed profile commit must revoke its grant).
                raise _CancelledAfterFailure(failure) from failure
            raise
        except BaseException as exc:
            ended = exc
            raise
        finally:
            _record_custody_call(call, seq, ended, submitted, marks)

    @staticmethod
    async def _in_custody_read(call: Callable[..., _T], /, *args: Any) -> _T:
        """A custody READ that gives up after CUSTODY_DEADLINE_SECONDS (W558).

        Only reads: an abandoned read changes nothing, and the next one runs
        on a fresh custody thread. A write is never abandoned, because a late
        write landing after a newer one would overwrite it with an older value
        (claude-main, review of #528); writes keep `_in_custody`. Nothing waits
        on an abandoned read: no task is left behind to block a shutdown.
        """

        loop = asyncio.get_running_loop()
        context = contextvars.copy_context()
        seq = request_records.next_custody_call()
        marks: dict[str, float] = {}

        def timed() -> _T:
            marks["start"] = time.monotonic()
            try:
                return context.run(call, *args)
            finally:
                marks["end"] = time.monotonic()

        executor = _CUSTODY_EXECUTOR
        submitted = time.monotonic()
        future = loop.run_in_executor(executor, timed)
        ended: BaseException | None = None
        try:
            done, _pending = await asyncio.wait({future}, timeout=CUSTODY_DEADLINE_SECONDS)
            if not done:
                _replace_stuck_custody_executor(executor)
                # Retrieve its outcome whenever it ends, so nothing logs it as unretrieved.
                future.add_done_callback(lambda finished: finished.cancelled() or finished.exception())
                raise AuthorizationError(
                    "oauth_credential_custody_timeout",
                    "The credential store did not answer in time (a locked store waiting for a "
                    "prompt?); the next attempt uses a fresh custody thread.",
                )
            return future.result()
        except BaseException as exc:
            ended = exc
            raise
        finally:
            _record_custody_call(call, seq, ended, submitted, marks)

    def _load_token(self, profile: CallerProfile) -> OAuthTokenSet:
        custody_started = time.monotonic()
        try:
            token = self._credentials.get(profile.credential_ref)
        except BaseException as exc:
            lock_spans.record(
                "custody", operation="get", profile_name=profile.name,
                outcome=lock_spans.outcome_of(exc),
                hold_seconds=time.monotonic() - custody_started,
            )
            raise
        lock_spans.record(
            "custody", operation="get", profile_name=profile.name, outcome="ok",
            hold_seconds=time.monotonic() - custody_started,
        )
        if token is None:
            raise AuthorizationError(
                "oauth_profile_credential_missing",
                "The OAuth profile credential is missing. Revoke its recorded access_id in Connection Hub before removing local profile state.",
            )
        return self._token_for_profile(profile, token, require_explicit=True)

    def _replace_token(
        self,
        profile: CallerProfile,
        previous: OAuthTokenSet | None,
        replacement: OAuthTokenSet,
        *,
        oauth: ProfileOAuthMetadata | None = None,
    ) -> None:
        current_oauth = self._require_oauth(profile)
        replacement_oauth = oauth or self._metadata_for_refreshed_token(
            current_oauth,
            replacement,
        )
        if (
            current_oauth.card_kind
            and replacement_oauth.card_kind != current_oauth.card_kind
        ):
            raise AuthorizationError(
                "oauth_profile_card_kind_mismatch",
                "The OAuth credential belongs to a different Card kind.",
            )
        custody_started = time.monotonic()
        try:
            self._credentials.put(profile.credential_ref, replacement)
        except BaseException as exc:
            lock_spans.record(
                "custody", operation="put", profile_name=profile.name,
                outcome=lock_spans.outcome_of(exc),
                hold_seconds=time.monotonic() - custody_started,
            )
            raise
        lock_spans.record(
            "custody", operation="put", profile_name=profile.name, outcome="ok",
            hold_seconds=time.monotonic() - custody_started,
        )
        try:
            self._profiles.update(profile.with_oauth_replaced(replacement_oauth))
        except Exception:
            try:
                if previous is None:
                    self._credentials.remove(profile.credential_ref)
                else:
                    self._credentials.put(profile.credential_ref, previous)
            except Exception:  # noqa: BLE001 - rollback must contain any store failure
                raise AuthorizationError(
                    "oauth_profile_store_rollback_failed",
                    "The OAuth profile metadata update failed and its previous credential could not be restored.",
                ) from None
            raise

    @staticmethod
    def _token_for_profile(
        profile: CallerProfile,
        token: OAuthTokenSet,
        *,
        require_explicit: bool = False,
    ) -> OAuthTokenSet:
        token_access_id = validate_access_id(token.access_id)
        if token_access_id is None:
            if require_explicit:
                raise AuthorizationError(
                    "oauth_profile_access_id_mismatch",
                    "The stored OAuth credential does not match its caller card.",
                )
            return replace(token, access_id=profile.access_id)
        if token_access_id != profile.access_id:
            raise AuthorizationError(
                "oauth_profile_access_id_mismatch",
                "The OAuth credential does not match its caller card.",
            )
        profile_kind = str((profile.oauth.card_kind if profile.oauth else None) or "")
        token_kind = str(token.card_kind or "")
        if profile.auth_type == "oauth" and not token_kind:
            raise AuthorizationError(
                "oauth_card_kind_missing",
                "The OAuth credential does not declare its delegated Card kind.",
            )
        if profile_kind != token_kind:
            raise AuthorizationError(
                "oauth_profile_card_kind_mismatch",
                "The OAuth credential does not match its caller Card kind.",
            )
        return token

    @staticmethod
    def _registration(profile: CallerProfile) -> OAuthClientRegistration:
        metadata = OAuthProfileSessionService._require_oauth(profile)
        return OAuthClientRegistration(
            client_id=metadata.client_id,
            redirect_uris=(),
            source=metadata.client_source,
            client_metadata_url=metadata.client_metadata_url,
        )

    def _require_oauth_profile(self, profile_name: str) -> CallerProfile:
        return self._require_oauth_profile_record(
            self._profiles.require(validate_name(profile_name))
        )

    @staticmethod
    def _require_oauth_profile_record(profile: CallerProfile) -> CallerProfile:
        OAuthProfileSessionService._require_oauth(profile)
        return profile

    @staticmethod
    def _require_oauth(profile: CallerProfile) -> ProfileOAuthMetadata:
        if profile.auth_type != "oauth" or profile.oauth is None:
            raise ProfileError(
                "profile_not_oauth",
                f"Caller profile '{profile.name}' is not OAuth-backed.",
            )
        return profile.oauth

    async def _revoke_grant_through_cancellation(self, grant) -> None:
        """Revoke an unrecorded grant to completion while the caller is being cancelled.

        A second cancellation must not interrupt the revoke and leave a live
        grant recorded nowhere (W464 review). The revoke runs as its own task,
        and this waits for it however many cancellations arrive. A revoke
        that fails still raises its cleanup error, which names the Card to
        revoke by hand; otherwise the caller's cancellation goes on.
        """

        revoking = asyncio.ensure_future(self._revoke_grant(grant))
        while not revoking.done():
            try:
                await asyncio.wait({revoking})
            except asyncio.CancelledError:
                continue
        revoking.result()

    async def _revoke_grant(self, grant) -> None:
        try:
            await self._oauth.revoke(
                metadata=grant.discovered.authorization_server,
                client=grant.registration,
                token=grant.token.refresh_token or grant.token.access_token,
                token_type_hint=(
                    "refresh_token" if grant.token.refresh_token else "access_token"
                ),
            )
        except Exception:  # noqa: BLE001
            access_id = validate_access_id(grant.token.access_id)
            suffix = f" Recorded access_id: {access_id}." if access_id else ""
            raise AuthorizationError(
                "oauth_profile_cleanup_failed",
                "The OAuth profile could not be stored or revoked; revoke its caller card in Connection Hub."
                + suffix,
            ) from None

    @asynccontextmanager
    async def _authorization_slot(
        self,
        profile_name: str,
        *,
        require_existing: bool = False,
    ):
        lock_path = self._profiles.path.with_suffix(
            f"{self._profiles.path.suffix}.{profile_name}.oauth.authorize.lock"
        )
        self._prepare_lock(lock_path)
        lock = AsyncFileLock(str(lock_path), timeout=10, mode=0o600)
        try:
            async with lock:
                self._secure_lock(lock_path)
                exists = self._profiles.get(profile_name) is not None
                if require_existing and not exists:
                    raise ProfileError(
                        "profile_not_found",
                        f"Caller profile '{profile_name}' does not exist.",
                    )
                if not require_existing and exists:
                    raise ProfileError(
                        "profile_exists",
                        f"Caller profile '{profile_name}' already exists.",
                    )
                yield
        except Timeout:
            raise AuthorizationError(
                "oauth_profile_authorization_in_progress",
                "Another browser authorization is active for this profile.",
            ) from None

    def _prepare_lock(self, lock_path: Path) -> None:
        self._profiles.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if lock_path.is_symlink():
            raise AuthorizationError(
                "oauth_profile_lock_symlink_rejected",
                "Connection Hub refuses to use a symbolic link as a profile lock.",
            )
        try:
            os.chmod(self._profiles.path.parent, 0o700)
        except OSError:
            raise AuthorizationError(
                "oauth_profile_directory_permissions",
                "Connection Hub cannot secure its OAuth profile directory.",
            ) from None

    @staticmethod
    def _secure_lock(lock_path: Path) -> None:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            raise AuthorizationError(
                "oauth_profile_lock_failed",
                "Connection Hub cannot secure its OAuth profile lock.",
            ) from None


__all__ = [
    "credential_lock_path",
    "default_credential_lock_dir",
    "OAuthProfileAuthorizationResult",
    "OAuthProfileCredentialStore",
    "OAuthProfileSessionService",
    "drain_pending_refreshes",
]
