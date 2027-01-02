from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
import time
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from kdcube_cli.control import DEFAULT_RUNTIME_ROOT, LocalPlatformSourceRequest
from kdcube_cli.management.errors import ManagementCliError
from kdcube_cli.management.presentation import management_view

from connection_hub.caller.services import build_caller_services
from connection_hub_cli import __version__
from connection_hub_cli.authorization import (
    BrowserAuthorizationFlow,
    DeviceAuthorizationPrompt,
    OAuthSessionRepository,
    OAuthSessionStore,
)
from connection_hub_cli.authorization.profile_session import (
    OAuthProfileSessionService,
)
from connection_hub_cli.clients import ClientService, build_client_adapters
from connection_hub_cli.credentials import CredentialStore
from connection_hub_cli.diagnostics import collect_diagnostics
from connection_hub_cli.errors import ConnectionHubCliError
from connection_hub_cli.host import HostService
from connection_hub_cli.management import (
    DEFAULT_MANAGEMENT_SCOPE,
    AuthorizedManagementService,
    BrowserSecretExportService,
    HttpxManagementTransport,
    HttpxSecretExportTransport,
    ManagementClient,
    ManagementDenial,
    ManagementRequest,
    ManagementResult,
    ManagementSecretTarget,
    SecretExportClient,
    SecretDescriptorImport,
    load_secret_descriptors,
    validate_private_secret_output,
    validate_secret_descriptor_export,
    write_private_secret,
    write_secret_descriptors,
)
from connection_hub_cli.mcp_relay import serve_profile
from connection_hub_cli.models import SUPPORTED_CLIENTS
from connection_hub_cli.paths import StatePaths, resolve_helper_launch
from connection_hub_cli.profiles import ProfileService
from connection_hub_cli.state import HostStore, InstallationStore, ProfileStore


@dataclass(slots=True)
class Services:
    profiles: ProfileStore
    installations: InstallationStore
    credentials: CredentialStore
    profile_service: ProfileService
    client_service: ClientService
    host_service: HostService
    oauth_sessions: OAuthSessionStore
    oauth_repository: OAuthSessionRepository
    authorization_flow: BrowserAuthorizationFlow
    management_service: AuthorizedManagementService
    secret_export_service: BrowserSecretExportService
    adapters: dict[str, Any]
    oauth_profile_sessions: OAuthProfileSessionService | None = None


class RemovalCancelledAfterFailure(asyncio.CancelledError):
    """A cancellation raised after a started removal failed; ``failure`` is that failure."""

    def __init__(self, failure: BaseException) -> None:
        super().__init__()
        self.failure = failure


async def _run_thread_to_completion(call, /, *args, **kwargs):
    """Run a blocking call in a worker thread and own it until it finishes.

    A caller cancelled after the call started waits for it, however many
    cancellations arrive, so a removal is never left running unowned and its
    rollback always completes first. The cancellation then goes on; a call
    that failed meanwhile is carried on it.
    """

    running = asyncio.ensure_future(asyncio.to_thread(call, *args, **kwargs))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        while not running.done():
            try:
                await asyncio.wait({running})
            except asyncio.CancelledError:
                continue
        failure = None if running.cancelled() else running.exception()
        if failure is not None:
            raise RemovalCancelledAfterFailure(failure) from failure
        raise

def build_services(*, paths: StatePaths | None = None) -> Services:
    caller = build_caller_services(paths=paths)
    selected_paths = paths or StatePaths.default()
    adapters = build_client_adapters()
    client_service = ClientService(
        profiles=caller.profiles,
        installations=caller.installations,
        credentials=caller.credentials,
        adapters=adapters,
        launch=resolve_helper_launch(),
        oauth_sessions=caller.oauth_profile_sessions,
    )
    management_service = AuthorizedManagementService(
        sessions=caller.oauth_repository,
        discovery=caller.oauth_discovery,
        oauth=caller.oauth_client,
        management=ManagementClient(transport=HttpxManagementTransport()),
    )
    secret_export_service = BrowserSecretExportService(
        client=SecretExportClient(transport=HttpxSecretExportTransport())
    )
    return Services(
        profiles=caller.profiles,
        installations=caller.installations,
        credentials=caller.credentials,
        profile_service=caller.profile_service,
        client_service=client_service,
        host_service=HostService(store=HostStore(selected_paths.host)),
        oauth_sessions=caller.oauth_sessions,
        oauth_repository=caller.oauth_repository,
        oauth_profile_sessions=caller.oauth_profile_sessions,
        authorization_flow=caller.authorization_flow,
        management_service=management_service,
        secret_export_service=secret_export_service,
        adapters=adapters,
    )


def _credential_from_input(*, stdin: bool, prompt: str) -> str:
    if stdin:
        value = sys.stdin.readline()
        if value == "":
            raise ConnectionHubCliError(
                "credential_input_missing",
                "No delegated caller credential was provided on standard input.",
            )
        return value
    return getpass.getpass(prompt)


def _secret_from_input(*, stdin: bool) -> str:
    if stdin:
        return sys.stdin.read()
    if not sys.stdin.isatty():
        raise ConnectionHubCliError(
            "secret_input_mode_required",
            "Use --value-stdin when standard input is not an interactive terminal.",
        )
    return getpass.getpass("Secret value: ")


def _new_local_auth(args: argparse.Namespace) -> tuple[str, str | None, str | None]:
    selected = str(args.auth or "google").strip().lower()
    client_id = str(args.google_client_id or "").strip()
    admin_email = str(args.bootstrap_admin_email or "").strip()
    if selected == "simple":
        if client_id or args.bootstrap_admin_email is not None:
            raise ConnectionHubCliError(
                "google_auth_option_not_applicable",
                "Google client and administrator values apply only to Google login.",
            )
        return "simple", None, None

    if not client_id:
        if not sys.stdin.isatty():
            raise ConnectionHubCliError(
                "google_client_id_required",
                "Google login requires --google-client-id when setup is not running in an interactive terminal.",
            )
        client_id = input("Google OAuth client ID (Web application): ").strip()
    if not client_id:
        raise ConnectionHubCliError(
            "google_client_id_required",
            "Google login requires a Google OAuth client ID.",
        )
    if args.bootstrap_admin_email is None and sys.stdin.isatty():
        admin_email = input(
            "Bootstrap administrator email (verified Google email; blank to skip): "
        ).strip()
    return "bundle", client_id, admin_email or None


def _print_json(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _print_manual_authorization_url(url: str) -> bool:
    sys.stderr.write("Open this authorization URL in a browser:\n")
    sys.stderr.write(f"{url}\n")
    sys.stderr.flush()
    return True


def _print_server_away(status: int, seconds: float) -> None:
    message = "The server is busy for a moment." if status == 429 else f"The server doesn't answer right now (HTTP {status})."
    sys.stderr.write(f"{message} Asking again in {seconds:g} seconds.\n")
    sys.stderr.flush()


def _print_device_authorization(prompt: DeviceAuthorizationPrompt) -> None:
    sys.stderr.write("Open this verification URL in a browser on any device:\n")
    sys.stderr.write(f"{prompt.verification_uri}\n")
    sys.stderr.write("Enter this code:\n")
    sys.stderr.write(f"{prompt.user_code}\n")
    if prompt.verification_uri_complete:
        sys.stderr.write("Direct verification URL:\n")
        sys.stderr.write(f"{prompt.verification_uri_complete}\n")
    sys.stderr.flush()


def _profile_view(services: Services, profile: Any) -> dict[str, Any]:
    value = {
        "name": profile.name,
        "endpoint": profile.endpoint,
        "access_id": profile.access_id,
        "auth_type": profile.auth_type,
        "credential": "present"
        if services.profile_service.credential_present(profile)
        else "missing",
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
    }
    if profile.auth_type == "oauth":
        if services.oauth_profile_sessions is None:
            raise ConnectionHubCliError(
                "oauth_profiles_unavailable",
                "OAuth-backed caller profiles are unavailable in this process.",
            )
        value.update(services.oauth_profile_sessions.credential_status(profile))
        oauth = {
            "issuer": profile.oauth.issuer,
            "scope": profile.oauth.scope,
            "client_source": profile.oauth.client_source,
            "card_kind": profile.oauth.card_kind,
        }
        if profile.oauth.resource is not None:
            oauth["resource"] = profile.oauth.resource
        value["oauth"] = oauth
    return value


async def _run_profile(args: argparse.Namespace, services: Services) -> int:
    if args.profile_command == "add":
        endpoint = args.endpoint or services.host_service.mcp_endpoint()
        bearer = _credential_from_input(
            stdin=args.credential_stdin,
            prompt="Delegated caller bearer: ",
        )
        profile, result = await services.profile_service.add(
            name=args.name,
            endpoint=endpoint,
            bearer=bearer,
            access_id=args.access_id,
        )
        _print_json(
            {"profile": _profile_view(services, profile), "probe": result.to_dict()}
        )
        return 0

    if args.profile_command == "authorize":
        if services.oauth_profile_sessions is None:
            raise ConnectionHubCliError(
                "oauth_profiles_unavailable",
                "OAuth-backed caller profiles are unavailable in this process.",
            )
        endpoint = args.endpoint or services.host_service.mcp_endpoint()
        use_device = bool(getattr(args, "device", False))
        if use_device and (args.callback_port is not None or args.no_open):
            raise ConnectionHubCliError(
                "oauth_device_option_conflict",
                "Device authorization does not use --callback-port or --no-open.",
            )
        authorization_options: dict[str, Any] = {}
        if args.no_open:
            authorization_options["browser_opener"] = _print_manual_authorization_url
        result = await services.oauth_profile_sessions.authorize(
            name=args.name,
            endpoint=endpoint,
            scope=args.scope,
            provisioned_client_id=args.client_id,
            client_metadata_url=args.client_metadata_url,
            whole_card=not args.resource_bound,
            callback_port=args.callback_port,
            device=use_device,
            device_presenter=(
                _print_device_authorization if use_device else None
            ),
            timeout_seconds=args.wait_seconds,
            on_server_away=_print_server_away,
            **authorization_options,
        )
        _print_json(
            {
                "authorized": True,
                "profile": _profile_view(services, result.profile),
                "probe": result.probe.to_dict(),
            }
        )
        return 0

    if args.profile_command == "reconnect":
        if services.oauth_profile_sessions is None:
            raise ConnectionHubCliError(
                "oauth_profiles_unavailable",
                "OAuth-backed caller profiles are unavailable in this process.",
            )
        use_device = bool(getattr(args, "device", False))
        if use_device and (args.callback_port is not None or args.no_open):
            raise ConnectionHubCliError(
                "oauth_device_option_conflict",
                "Device authorization does not use --callback-port or --no-open.",
            )
        authorization_options: dict[str, Any] = {}
        if args.no_open:
            authorization_options["browser_opener"] = _print_manual_authorization_url
        result = await services.oauth_profile_sessions.reconnect(
            args.name,
            callback_port=args.callback_port,
            device=use_device,
            device_presenter=(
                _print_device_authorization if use_device else None
            ),
            timeout_seconds=args.wait_seconds,
            on_server_away=_print_server_away,
            **authorization_options,
        )
        _print_json(
            {
                "reconnected": True,
                "card_preserved": True,
                "profile": _profile_view(services, result.profile),
                "probe": result.probe.to_dict(),
            }
        )
        return 0

    if args.profile_command == "list":
        values = [_profile_view(services, item) for item in services.profiles.list()]
        if args.json:
            _print_json({"profiles": values})
        elif not values:
            print("No caller profiles configured.")
        else:
            for value in values:
                print(
                    f"{value['name']}\t{value['auth_type']}\t"
                    f"{value['credential']}\t{value['endpoint']}"
                )
        return 0

    if args.profile_command == "status":
        profile = services.profiles.require(args.name)
        value = _profile_view(services, profile)
        if args.probe:
            value["probe"] = (
                await services.profile_service.probe_profile(profile.name)
            ).to_dict()
        _print_json(value)
        return 0

    if args.profile_command == "credential" and args.credential_command == "replace":
        bearer = _credential_from_input(
            stdin=args.credential_stdin,
            prompt="New delegated caller bearer: ",
        )
        profile, result = await services.profile_service.replace_credential(
            name=args.name,
            bearer=bearer,
        )
        _print_json(
            {
                "profile": _profile_view(services, profile),
                "probe": result.to_dict(),
                "client_restart_required": True,
            }
        )
        return 0

    if args.profile_command == "remove":
        # Removal waits for the profile's credential lock, so it runs in a
        # worker thread, never on this event loop, and once started it is
        # owned to completion.
        removed = await _run_thread_to_completion(
            services.profile_service.remove,
            args.name,
            force=args.force,
            server_card_revoked=args.server_card_revoked,
            access_id=args.access_id,
        )
        _print_json(
            {
                "removed": removed.profile.name,
                "dangling_client_entries": removed.dangling_installations,
                "running_helper_stopped": False,
                "server_card_revoked": False,
                "server_card_revocation_asserted_by_operator": bool(
                    args.server_card_revoked
                ),
            }
        )
        return 0

    if args.profile_command == "disconnect":
        removed = await services.profile_service.disconnect(
            args.name,
            force=args.force,
        )
        _print_json(
            {
                "disconnected": removed.profile.name,
                "access_id": removed.profile.access_id,
                "dangling_client_entries": removed.dangling_installations,
                "running_helper_stopped": False,
                "server_card_revoked": True,
                "local_credential_removed": True,
            }
        )
        return 0

    raise AssertionError("unhandled profile command")


def _run_client(args: argparse.Namespace, services: Services) -> int:
    if args.client_command == "list":
        installations = [item.to_dict() for item in services.installations.list()]
        if args.json:
            _print_json({"installations": installations})
        elif not installations:
            print("No managed client entries configured.")
        else:
            for item in installations:
                target = item["profile"] or item["endpoint"]
                print(
                    f"{item['client']}\t{item['server_name']}\t{item['mode']}\t{target}"
                )
        return 0

    if args.client_command == "install":
        result = services.client_service.install(
            client=args.client,
            profile_name=args.profile,
            endpoint=args.endpoint,
            mode=args.mode,
            server_name=args.name,
        )
        _print_json(
            {
                "changed": result.changed,
                "installation": result.installation.to_dict(),
                "requested_mode": result.requested_mode,
                "selected_mode": result.installation.mode,
                "selection_reason": result.selection_reason,
                "authorization_required": result.authorization_command is not None,
                "authorization_command": (
                    list(result.authorization_command)
                    if result.authorization_command is not None
                    else None
                ),
                "client_reload_may_be_required": result.changed,
            }
        )
        return 0

    if args.client_command == "command":
        _print_json(services.client_service.helper_entry(profile_name=args.profile))
        return 0

    if args.client_command == "remove":
        result = services.client_service.remove(
            client=args.client, server_name=args.name
        )
        _print_json(
            {
                "changed": result.changed,
                "removed": result.installation.to_dict(),
                "running_helper_stopped": False,
                "server_card_revoked": False,
            }
        )
        return 0

    raise AssertionError("unhandled client command")


def _run_setup(args: argparse.Namespace, services: Services) -> int:
    auth_options_supplied = bool(
        args.auth or args.google_client_id or args.bootstrap_admin_email is not None
    )
    if args.endpoint:
        if (
            args.release
            or args.upstream
            or args.build
            or args.runtime_root
            or args.repository
            or auth_options_supplied
        ):
            raise ConnectionHubCliError(
                "source_selector_not_applicable",
                "Platform source, authentication, and runtime-root options apply only when creating a local host.",
            )
        if not args.tenant or not args.project:
            raise ConnectionHubCliError(
                "endpoint_coordinates_required",
                "Endpoint setup requires both --tenant and --project.",
            )
        result = services.host_service.setup_endpoint(
            endpoint=args.endpoint,
            tenant=args.tenant,
            project=args.project,
            replace=args.replace,
            open_browser=not args.no_open,
        )
    elif args.local_workdir:
        if args.tenant or args.project:
            raise ConnectionHubCliError(
                "existing_local_coordinates_not_applicable",
                "An existing local runtime supplies its tenant and project coordinates.",
            )
        if args.release or args.upstream or args.build:
            raise ConnectionHubCliError(
                "source_selector_not_applicable",
                "Release, upstream, and build options apply only when creating a local host.",
            )
        if auth_options_supplied:
            raise ConnectionHubCliError(
                "auth_selector_not_applicable",
                "An existing local runtime keeps the authentication declared in its staged descriptors.",
            )
        result = services.host_service.setup_existing_local(
            workdir=Path(args.local_workdir),
            replace=args.replace,
            start=not args.no_start,
            open_browser=not args.no_open,
            timeout_seconds=args.wait_seconds,
        )
    else:
        auth_type, google_client_id, bootstrap_admin_email = _new_local_auth(args)
        result = services.host_service.setup_new_local(
            runtime_root=Path(args.runtime_root or DEFAULT_RUNTIME_ROOT),
            tenant=args.tenant or "local",
            project=args.project or "connection-hub",
            repository=args.repository or LocalPlatformSourceRequest().repository,
            release_ref=args.release,
            upstream=args.upstream,
            build=args.build,
            auth_type=auth_type,
            google_client_id=google_client_id,
            bootstrap_admin_email=bootstrap_admin_email,
            replace=args.replace,
            start=not args.no_start,
            open_browser=not args.no_open,
            timeout_seconds=args.wait_seconds,
        )
    _print_json(result)
    return 0


def _management_view(
    request: ManagementRequest,
    result: ManagementResult | ManagementDenial,
) -> dict[str, Any]:
    return management_view(
        request,
        result,
        result_schema="connection_hub_cli.management_result.v1",
        error_schema="connection_hub_cli.management_error.v1",
    )


async def _management_result_with_consent(
    args: argparse.Namespace,
    services: Services,
    request: ManagementRequest,
) -> ManagementResult | ManagementDenial:
    result = await services.management_service.execute(request)
    if isinstance(result, ManagementDenial) and result.recovery is not None:
        recovery = result.recovery
        opened = False
        if recovery.expires_at > int(time.time()) and not args.no_open:
            try:
                opened = bool(webbrowser.open(recovery.authorization_url))
            except Exception:  # noqa: BLE001
                opened = False
        if opened and not args.no_wait and _confirm_on_terminal(
            "Approve the exact operation in the browser, then press Enter: "
        ):
            result = await services.management_service.execute(request)
    return result


def _open_terminal():
    """The controlling terminal, for a prompt while stdin carries a piped value."""
    return open("/dev/tty", "r+", encoding="utf-8")


def _confirm_on_terminal(prompt: str) -> bool:
    """Wait for Enter on the person's terminal; False when there is none (the caller then returns the recovery).

    A secret piped through --value-stdin leaves stdin at its end, not a terminal, so the prompt goes to the
    controlling terminal instead: the consent is approved and the identical request retried in one command.
    """
    if sys.stdin.isatty():
        input(prompt)
        return True
    try:
        with _open_terminal() as terminal:
            terminal.write(prompt)
            terminal.flush()
            terminal.readline()
    except OSError:
        return False
    return True


async def _execute_management(
    args: argparse.Namespace,
    services: Services,
    request: ManagementRequest,
) -> int:
    result = await _management_result_with_consent(args, services, request)
    _print_json(_management_view(request, result))
    return 0 if isinstance(result, ManagementResult) else 3


async def _execute_secret_read(
    args: argparse.Namespace,
    services: Services,
    request: ManagementRequest,
) -> int:
    output_target = validate_private_secret_output(
        Path(args.output),
        replace=bool(args.replace),
    )
    result = await _management_result_with_consent(args, services, request)
    view = _management_view(request, result)
    if isinstance(result, ManagementResult):
        secret_value = result.result.get("value")
        if not isinstance(secret_value, str):
            raise ConnectionHubCliError(
                "management_secret_result_invalid",
                "KDCube did not return the requested secret value.",
            )
        output = write_private_secret(
            output_target,
            secret_value,
            replace=bool(args.replace),
        )
        view["result"] = {
            key: value
            for key, value in dict(view["result"]).items()
            if key != "disclosed"
        }
        view["result"].update(
            {
                "disclosed": True,
                "output": str(output),
                "permissions": (
                    {"file_mode": "0600"}
                    if sys.platform != "win32"
                    else {"windows_acl": "inherited_from_output_parent"}
                ),
            }
        )
    _print_json(view)
    return 0 if isinstance(result, ManagementResult) else 3


def _secret_export_targets(
    args: argparse.Namespace,
) -> tuple[ManagementSecretTarget, ...]:
    targets = [
        ManagementSecretTarget.create(scope="platform", key=key)
        for key in (args.platform_key or [])
    ]
    for value in args.bundle_key or []:
        bundle_id, separator, key = str(value or "").partition("=")
        if not separator:
            raise ConnectionHubCliError(
                "secret_export_bundle_target_invalid",
                "Each --bundle-key must use BUNDLE_ID=KEY.",
            )
        targets.append(
            ManagementSecretTarget.create(
                scope="bundle",
                bundle_id=bundle_id,
                key=key,
            )
        )
    for value in args.user_key or []:
        owner, separator, key = str(value or "").partition("=")
        if not separator:
            raise ConnectionHubCliError(
                "secret_export_user_target_invalid",
                "Each --user-key must use USER_ID=KEY or USER_ID~BUNDLE_ID=KEY.",
            )
        user_id, bundle_separator, bundle_id = owner.partition("~")
        targets.append(
            ManagementSecretTarget.create(
                scope="user",
                user_id=user_id,
                bundle_id=bundle_id if bundle_separator else "",
                key=key,
            )
        )
    if args.all_secrets and targets:
        raise ConnectionHubCliError(
            "secret_export_selection_invalid",
            "Use --all by itself or select exact keys.",
        )
    if not args.all_secrets and not targets:
        raise ConnectionHubCliError(
            "secret_export_targets_required",
            "Secret export requires --all or at least one exact key.",
        )
    ordered = tuple(sorted(targets, key=lambda item: item.identity))
    if len({item.identity for item in ordered}) != len(ordered):
        raise ConnectionHubCliError(
            "secret_export_target_duplicate",
            "Each secret export target must be named once.",
        )
    return ordered


async def _execute_secret_export(
    args: argparse.Namespace,
    services: Services,
) -> int:
    target = services.host_service.management_target()
    targets = _secret_export_targets(args)
    output_directory = validate_secret_descriptor_export(
        Path(args.output_directory),
        targets,
    )
    browser_options: dict[str, Any] = {}
    if args.no_open:
        browser_options["browser_opener"] = _print_manual_authorization_url
    result = await services.secret_export_service.export(
        target=target,
        targets=targets,
        selection="all" if args.all_secrets else "",
        timeout_seconds=args.wait_seconds,
        **browser_options,
    )
    exported = write_secret_descriptors(output_directory, result.values)
    _print_json(
        {
            "schema": "connection_hub_cli.secret_descriptor_export.v1",
            "ok": True,
            "target": {"tenant": target.tenant, "project": target.project},
            "request_digest": result.request_digest,
            "approval": {
                "assurance": result.assurance,
                "method": result.approval_method,
                "verified_at": result.approval_verified_at,
            },
            "output": {
                "directory": str(exported.directory),
                "platform_descriptor": str(exported.platform_path),
                "bundles_descriptor": str(exported.bundles_path),
                "platform_secret_count": exported.platform_count,
                "bundle_secret_count": exported.bundle_count,
                "user_secret_count": exported.user_count,
                "total_secret_count": exported.total_count,
                "permissions": (
                    {"directory_mode": "0700", "file_mode": "0600"}
                    if sys.platform != "win32"
                    else {"windows_acl": "inherited_from_output_parent"}
                ),
            },
        }
    )
    return 0


def _secret_import_view(
    imported: SecretDescriptorImport,
    *,
    tenant: str,
    project: str,
    dry_run: bool,
    applied: int,
    failed_target: ManagementSecretTarget | None = None,
    denial: dict[str, Any] | None = None,
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "schema": "connection_hub_cli.secret_descriptor_import.v1",
        "ok": failed_target is None,
        "dry_run": dry_run,
        "target": {"tenant": tenant, "project": project},
        "input": {
            "directory": str(imported.directory),
            "platform_secret_count": imported.platform_count,
            "bundle_secret_count": imported.bundle_count,
            "user_secret_count": imported.user_count,
            "total_secret_count": imported.total_count,
        },
        "applied": applied,
        "semantics": "upsert_present_values",
    }
    if failed_target is not None:
        view["failed_target"] = failed_target.to_dict()
    if denial is not None:
        view["denial"] = denial
    return view


async def _execute_secret_import(
    args: argparse.Namespace,
    services: Services,
) -> int:
    imported = load_secret_descriptors(Path(args.input_directory))
    target = services.host_service.management_target()
    if args.dry_run:
        _print_json(
            _secret_import_view(
                imported,
                tenant=target.tenant,
                project=target.project,
                dry_run=True,
                applied=0,
            )
        )
        return 0
    if not args.yes:
        raise ConnectionHubCliError(
            "secret_import_confirmation_required",
            "Secret import requires --yes after reviewing --dry-run.",
        )

    applied = 0
    for exported in imported.values:
        selected = exported.target
        request = ManagementRequest.secret_write(
            target,
            scope=selected.scope,
            key=selected.key,
            bundle_id=selected.bundle_id,
            user_id=selected.user_id,
            value=exported.value,
        )
        result = await _management_result_with_consent(args, services, request)
        if isinstance(result, ManagementDenial):
            _print_json(
                _secret_import_view(
                    imported,
                    tenant=target.tenant,
                    project=target.project,
                    dry_run=False,
                    applied=applied,
                    failed_target=selected,
                    denial=_management_view(request, result),
                )
            )
            return 3
        applied += 1

    _print_json(
        _secret_import_view(
            imported,
            tenant=target.tenant,
            project=target.project,
            dry_run=False,
            applied=applied,
        )
    )
    return 0


async def _run_host_secret(args: argparse.Namespace, services: Services) -> int:
    if args.secret_command == "export":
        return await _execute_secret_export(args, services)
    if args.secret_command == "import":
        return await _execute_secret_import(args, services)
    target = services.host_service.management_target()
    request_options = {
        "scope": args.scope,
        "key": args.key,
        "bundle_id": args.bundle_id,
        "user_id": args.user_id,
        "invocation_id": args.invocation_id,
    }
    if args.secret_command == "metadata":
        request = ManagementRequest.secret_metadata(target, **request_options)
    elif args.secret_command == "get":
        request = ManagementRequest.secret_read(target, **request_options)
        return await _execute_secret_read(args, services, request)
    elif args.secret_command == "set":
        request = ManagementRequest.secret_write(
            target,
            value=_secret_from_input(stdin=args.value_stdin),
            **request_options,
        )
    elif args.secret_command == "delete":
        request = ManagementRequest.secret_delete(target, **request_options)
    else:
        raise AssertionError("unhandled secret command")
    return await _execute_management(args, services, request)


async def _run_host(args: argparse.Namespace, services: Services) -> int:
    if args.host_command == "status":
        _print_json(services.host_service.status(probe=args.probe))
        return 0
    if args.host_command == "start":
        _print_json(
            services.host_service.start(
                build=args.build, timeout_seconds=args.wait_seconds
            )
        )
        return 0
    if args.host_command == "stop":
        _print_json(services.host_service.stop(remove_volumes=args.remove_volumes))
        return 0
    if args.host_command == "open":
        _print_json(services.host_service.open())
        return 0
    if args.host_command == "authorize":
        target = services.host_service.management_target()
        authorization_options: dict[str, Any] = {}
        if args.no_open:
            authorization_options["browser_opener"] = _print_manual_authorization_url
        result = await services.authorization_flow.authorize_and_store(
            target_key=target.session_target_key,
            protected_resource_metadata_url=(target.protected_resource_metadata_url),
            resource=target.resource,
            scope=args.scope,
            provisioned_client_id=args.client_id,
            timeout_seconds=args.wait_seconds,
            **authorization_options,
        )
        output = {
            "authorized": True,
            "target": {
                "tenant": target.tenant,
                "project": target.project,
                "resource": target.resource,
            },
            "credential": "stored",
        }
        if result.session.access_id:
            output["access_id"] = result.session.access_id
        _print_json(output)
        return 0
    if args.host_command == "disconnect":
        target = services.host_service.management_target()
        removed = await services.management_service.disconnect(
            target.session_target_key
        )
        output = {
            "disconnected": True,
            "target": {
                "tenant": target.tenant,
                "project": target.project,
                "resource": target.resource,
            },
            "server_card_revoked": True,
            "local_credential_removed": True,
        }
        if removed.access_id:
            output["access_id"] = removed.access_id
        _print_json(output)
        return 0
    if args.host_command == "inspect":
        target = services.host_service.management_target()
        return await _execute_management(
            args,
            services,
            ManagementRequest.inspect(
                target,
                invocation_id=args.invocation_id,
            ),
        )
    if args.host_command == "surfaces":
        target = services.host_service.management_target()
        return await _execute_management(
            args,
            services,
            ManagementRequest.surfaces(
                target,
                application_id=args.application_id,
                invocation_id=args.invocation_id,
            ),
        )
    if args.host_command == "reload":
        target = services.host_service.management_target()
        return await _execute_management(
            args,
            services,
            ManagementRequest.reload(
                target,
                application_id=args.application_id,
                invocation_id=args.invocation_id,
            ),
        )
    raise AssertionError("unhandled host command")


async def _run(args: argparse.Namespace) -> int:
    services = build_services()
    if args.command == "setup":
        return _run_setup(args, services)
    if args.command == "host":
        return await _run_host(args, services)
    if args.command == "secrets":
        if args.secrets_target == "host":
            return await _run_host_secret(args, services)
        raise AssertionError("unhandled secrets target")
    if args.command == "open":
        _print_json(services.host_service.open())
        return 0
    if args.command == "profile":
        return await _run_profile(args, services)
    if args.command == "client":
        return _run_client(args, services)
    if args.command == "mcp":
        if args.installation_id:
            known = any(
                item.installation_id == args.installation_id
                and item.profile == args.profile
                for item in services.installations.list()
            )
            if not known:
                raise ConnectionHubCliError(
                    "installation_not_found",
                    "This managed MCP client installation is no longer registered locally.",
                )
        await serve_profile(
            profile_name=args.profile,
            profiles=services.profiles,
            credentials=services.credentials,
            oauth_sessions=services.oauth_profile_sessions,
        )
        return 0
    if args.command == "status":
        _print_json(
            {
                "version": __version__,
                "credential_store": services.credentials.backend_name(),
                "profiles": [
                    _profile_view(services, item) for item in services.profiles.list()
                ],
                "installations": [
                    item.to_dict() for item in services.installations.list()
                ],
                "host": services.host_service.status(probe=False),
                "management_sessions": [
                    {
                        "target_key": item.target_key,
                        "resource": item.resource,
                        "access_id": item.access_id,
                        "credential": (
                            "present"
                            if services.oauth_repository.credential_present(
                                item.session_id
                            )
                            else "missing"
                        ),
                        "created_at": item.created_at,
                        "updated_at": item.updated_at,
                    }
                    for item in services.oauth_sessions.list()
                ],
            }
        )
        return 0
    if args.command == "doctor":
        diagnostics = await collect_diagnostics(
            profiles=services.profiles,
            installations=services.installations,
            credentials=services.credentials,
            profile_service=services.profile_service,
            adapters=services.adapters,
            probe=args.probe,
            oauth_sessions=services.oauth_sessions,
            oauth_repository=services.oauth_repository,
            oauth_profile_sessions=services.oauth_profile_sessions,
        )
        payload = [item.to_dict() for item in diagnostics]
        payload.extend(services.host_service.diagnostics(probe=args.probe))
        if args.json:
            _print_json({"diagnostics": payload})
        else:
            for item in payload:
                print(
                    f"{str(item['severity']).upper()}\t{item['code']}\t{item['summary']}"
                )
                if item.get("recovery"):
                    print(f"  {item['recovery']}")
        return 1 if any(item["severity"] == "error" for item in payload) else 0
    raise AssertionError("unhandled command")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="connection-hub")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    setup = commands.add_parser(
        "setup", help="Create or select the KDCube host for Connection Hub."
    )
    setup_target = setup.add_mutually_exclusive_group()
    setup_target.add_argument(
        "--create-local",
        action="store_true",
        help="Create the dedicated local host (the default).",
    )
    setup_target.add_argument(
        "--local-workdir", help="Select an existing initialized KDCube workdir."
    )
    setup_target.add_argument(
        "--endpoint",
        help="Select an existing KDCube endpoint by loopback, IP, or DNS address.",
    )
    setup.add_argument("--tenant")
    setup.add_argument("--project")
    setup.add_argument(
        "--auth",
        choices=("google", "simple"),
        help="Login for a new local host (default: google; simple is for development).",
    )
    setup.add_argument(
        "--google-client-id",
        help="Google OAuth Web application client ID for the default login.",
    )
    setup.add_argument(
        "--bootstrap-admin-email",
        help="Verified Google email granted bootstrap platform administration.",
    )
    setup.add_argument(
        "--runtime-root",
        help="Parent directory for a newly created namespaced local runtime.",
    )
    setup.add_argument(
        "--repository",
        help=(
            "KDCube platform repository used for a new local runtime "
            "(default: https://github.com/kdcube/kdcube.git)."
        ),
    )
    setup_source = setup.add_mutually_exclusive_group()
    setup_source.add_argument("--release", help="Use one KDCube release ref.")
    setup_source.add_argument(
        "--upstream", action="store_true", help="Build the current upstream source."
    )
    setup.add_argument(
        "--build", action="store_true", help="Build local platform images from source."
    )
    setup.add_argument(
        "--no-start", action="store_true", help="Prepare without starting a local host."
    )
    setup.add_argument(
        "--no-open", action="store_true", help="Do not open the browser application."
    )
    setup.add_argument(
        "--replace", action="store_true", help="Replace another selected host."
    )
    setup.add_argument("--wait-seconds", type=float, default=180.0)

    commands.add_parser("open", help="Open the selected Connection Hub application.")

    host = commands.add_parser("host", help="Operate the selected application host.")
    host_commands = host.add_subparsers(dest="host_command", required=True)
    host_status = host_commands.add_parser("status", help="Inspect the selected host.")
    host_status.add_argument("--probe", action="store_true")
    host_start = host_commands.add_parser(
        "start", help="Start the selected local host."
    )
    host_start.add_argument("--build", action="store_true")
    host_start.add_argument("--wait-seconds", type=float, default=180.0)
    host_stop = host_commands.add_parser("stop", help="Stop the selected local host.")
    host_stop.add_argument("--remove-volumes", action="store_true")
    host_commands.add_parser("open", help="Open the selected application.")
    host_authorize = host_commands.add_parser(
        "authorize",
        help="Authorize this CLI through the selected KDCube login.",
    )
    host_authorize.add_argument(
        "--client-id",
        help="Provisioned public OAuth client ID when registration is unavailable.",
    )
    host_authorize.add_argument(
        "--scope",
        default=DEFAULT_MANAGEMENT_SCOPE,
        help=(
            "OAuth scopes requested from the selected KDCube deployment "
            "(default: inspect deployment and read application surfaces)."
        ),
    )
    host_authorize.add_argument(
        "--no-open",
        action="store_true",
        help="Print the authorization URL and wait for a browser callback.",
    )
    host_authorize.add_argument("--wait-seconds", type=float, default=300.0)
    host_commands.add_parser(
        "disconnect",
        help="Revoke this CLI's delegated card and remove its local OAuth session.",
    )

    def add_management_options(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--invocation-id",
            help="Reuse this exact idempotency key after approving a denied request.",
        )
        command.add_argument(
            "--no-open",
            action="store_true",
            help="Return consent recovery without opening its browser page.",
        )
        command.add_argument(
            "--no-wait",
            action="store_true",
            help="Open consent without waiting for an interactive retry.",
        )

    host_inspect = host_commands.add_parser(
        "inspect",
        help="Inspect the running deployment through delegated authority.",
    )
    add_management_options(host_inspect)
    host_surfaces = host_commands.add_parser(
        "surfaces",
        help="Read one application's declared public surfaces.",
    )
    host_surfaces.add_argument("application_id")
    add_management_options(host_surfaces)
    host_reload = host_commands.add_parser(
        "reload",
        help="Reload one exact application through delegated authority.",
    )
    host_reload.add_argument("application_id")
    add_management_options(host_reload)

    def add_host_secret_commands(command: argparse.ArgumentParser) -> None:
        secret_commands = command.add_subparsers(
            dest="secret_command",
            required=True,
        )

        secret_export = secret_commands.add_parser(
            "export",
            help=(
                "Export exact secrets once after explicit browser confirmation; "
                "this does not use or change delegated Card authority."
            ),
        )
        secret_export.add_argument(
            "--all",
            action="store_true",
            dest="all_secrets",
            help="Export the selected provider's complete deployment inventory.",
        )
        secret_export.add_argument(
            "--platform-key",
            action="append",
            default=[],
            help="Exact platform secret key; repeat for each key.",
        )
        secret_export.add_argument(
            "--bundle-key",
            action="append",
            default=[],
            metavar="BUNDLE_ID=KEY",
            help="Exact bundle id and secret key; repeat for each key.",
        )
        secret_export.add_argument(
            "--user-key",
            action="append",
            default=[],
            metavar="USER_ID[~BUNDLE_ID]=KEY",
            help="Exact user or user-application secret; repeat for each key.",
        )
        secret_export.add_argument(
            "--output-directory",
            required=True,
            help=(
                "New directory that will receive secrets.yaml and "
                "bundles.secrets.yaml."
            ),
        )
        secret_export.add_argument(
            "--no-open",
            action="store_true",
            help="Print the approval URL and wait for the browser callback.",
        )
        secret_export.add_argument("--wait-seconds", type=float, default=300.0)

        secret_import = secret_commands.add_parser(
            "import",
            help=(
                "Upsert values from canonical secrets.yaml and "
                "bundles.secrets.yaml through the selected host."
            ),
        )
        secret_import.add_argument(
            "--input-directory",
            required=True,
            help="Directory containing the literal secret descriptor pair.",
        )
        secret_import.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate and count values without contacting the management API.",
        )
        secret_import.add_argument(
            "--yes",
            action="store_true",
            help="Confirm provider upserts after reviewing --dry-run.",
        )
        secret_import.add_argument(
            "--no-open",
            action="store_true",
            help="Return consent recovery without opening its browser page.",
        )
        secret_import.add_argument(
            "--no-wait",
            action="store_true",
            help="Open consent without waiting for an interactive retry.",
        )

        def add_secret_target(target_command: argparse.ArgumentParser) -> None:
            target_command.add_argument(
                "key", help="Exact provider-relative secret key."
            )
            target_command.add_argument(
                "--scope",
                choices=("platform", "bundle", "user"),
                required=True,
                help=(
                    "Deployment platform, application bundle, or user-owned scope."
                ),
            )
            target_command.add_argument(
                "--bundle-id",
                default="",
                help="Exact application id; required for --scope bundle.",
            )
            target_command.add_argument(
                "--user-id",
                default="",
                help="Exact user id; required for --scope user.",
            )
            add_management_options(target_command)

        secret_metadata = secret_commands.add_parser(
            "metadata",
            help="Check existence and provider capability without reading a value.",
        )
        add_secret_target(secret_metadata)
        secret_get = secret_commands.add_parser(
            "get",
            help="Disclose one exact value into a local file without printing it.",
        )
        add_secret_target(secret_get)
        secret_get.add_argument("--output", required=True)
        secret_get.add_argument(
            "--replace",
            action="store_true",
            help="Atomically replace an existing output file.",
        )
        secret_set = secret_commands.add_parser(
            "set",
            help="Set one exact value from a hidden prompt or standard input.",
        )
        add_secret_target(secret_set)
        secret_set.add_argument(
            "--value-stdin",
            action="store_true",
            help="Read the exact value from standard input without trimming it.",
        )
        secret_delete = secret_commands.add_parser(
            "delete",
            help="Delete one exact secret through the selected provider.",
        )
        add_secret_target(secret_delete)

    secrets = commands.add_parser(
        "secrets",
        help="Manage secrets associated with Connection Hub and its selected host.",
    )
    secrets_targets = secrets.add_subparsers(
        dest="secrets_target",
        required=True,
    )
    secrets_host = secrets_targets.add_parser(
        "host",
        help="Manage exact secrets through the selected KDCube host.",
    )
    add_host_secret_commands(secrets_host)

    commands.add_parser(
        "status", help="Show non-secret local Connection Hub client state."
    )
    doctor = commands.add_parser(
        "doctor", help="Check local profiles, credentials, and client entries."
    )
    doctor.add_argument(
        "--probe", action="store_true", help="Connect to every configured MCP endpoint."
    )
    doctor.add_argument(
        "--json", action="store_true", help="Write structured diagnostics."
    )

    profile = commands.add_parser("profile", help="Manage delegated caller profiles.")
    profile_commands = profile.add_subparsers(dest="profile_command", required=True)
    profile_add = profile_commands.add_parser(
        "add", help="Validate and store a delegated caller profile."
    )
    profile_add.add_argument("name")
    profile_add.add_argument(
        "--endpoint",
        help="Governed MCP endpoint; defaults to the selected application host.",
    )
    profile_add.add_argument("--access-id")
    profile_add.add_argument("--credential-stdin", action="store_true")
    profile_authorize = profile_commands.add_parser(
        "authorize",
        help="Create an OAuth-backed profile through the MCP endpoint's login.",
    )
    profile_authorize.add_argument("name")
    profile_authorize.add_argument(
        "--endpoint",
        help="Governed MCP endpoint; defaults to the selected application host.",
    )
    profile_authorize.add_argument(
        "--scope",
        default="",
        help="OAuth scopes; defaults to the MCP endpoint's advertised scope.",
    )
    client_registration = profile_authorize.add_mutually_exclusive_group()
    client_registration.add_argument(
        "--client-id",
        help="Provisioned public OAuth client ID when registration is unavailable.",
    )
    client_registration.add_argument(
        "--client-metadata-url",
        help="HTTPS OAuth Client ID Metadata Document URL for CIMD-capable servers.",
    )
    profile_authorize.add_argument(
        "--callback-port",
        type=int,
        help="Fixed loopback port published by the selected Client ID Metadata Document.",
    )
    profile_authorize.add_argument(
        "--device",
        action="store_true",
        help="Authorize in a browser on another device without a callback listener.",
    )
    profile_authorize.add_argument(
        "--resource-bound",
        action="store_true",
        help="Create a connector profile bound to this one protected resource.",
    )
    profile_authorize.add_argument(
        "--no-open",
        action="store_true",
        help="Print the authorization URL and wait for a browser callback.",
    )
    profile_authorize.add_argument("--wait-seconds", type=float, default=300.0)
    profile_reconnect = profile_commands.add_parser(
        "reconnect",
        help="Refresh an OAuth profile through browser login while preserving its caller Card.",
    )
    profile_reconnect.add_argument("name")
    profile_reconnect.add_argument(
        "--callback-port",
        type=int,
        help="Fixed loopback port registered for the profile's OAuth client.",
    )
    profile_reconnect.add_argument(
        "--device",
        action="store_true",
        help="Reconnect in a browser on another device without a callback listener.",
    )
    profile_reconnect.add_argument(
        "--no-open",
        action="store_true",
        help="Print the authorization URL and wait for a browser callback.",
    )
    profile_reconnect.add_argument("--wait-seconds", type=float, default=300.0)
    profile_list = profile_commands.add_parser(
        "list", help="List caller profiles without credentials."
    )
    profile_list.add_argument("--json", action="store_true")
    profile_status = profile_commands.add_parser(
        "status", help="Inspect one caller profile."
    )
    profile_status.add_argument("name")
    profile_status.add_argument("--probe", action="store_true")
    profile_remove = profile_commands.add_parser(
        "remove", help="Remove local profile state and native credential custody."
    )
    profile_remove.add_argument("name")
    profile_remove.add_argument("--force", action="store_true")
    profile_remove.add_argument(
        "--server-card-revoked",
        action="store_true",
        help="Confirm that the recorded OAuth caller card was already revoked.",
    )
    profile_remove.add_argument(
        "--access-id",
        help="Exact recorded access_id required with --server-card-revoked.",
    )
    profile_disconnect = profile_commands.add_parser(
        "disconnect",
        help="Revoke an OAuth profile's caller card, then remove local custody.",
    )
    profile_disconnect.add_argument("name")
    profile_disconnect.add_argument("--force", action="store_true")
    profile_credential = profile_commands.add_parser(
        "credential", help="Manage a profile's local credential."
    )
    credential_commands = profile_credential.add_subparsers(
        dest="credential_command", required=True
    )
    credential_replace = credential_commands.add_parser(
        "replace",
        help="Validate a candidate before replacing the native-store credential.",
    )
    credential_replace.add_argument("name")
    credential_replace.add_argument("--credential-stdin", action="store_true")

    client = commands.add_parser(
        "client", help="Install the local helper into MCP clients."
    )
    client_commands = client.add_subparsers(dest="client_command", required=True)
    client_list = client_commands.add_parser(
        "list", help="List entries managed by Connection Hub."
    )
    client_list.add_argument("--json", action="store_true")
    client_install = client_commands.add_parser(
        "install", help="Install a native OAuth or local bridge MCP entry."
    )
    client_install.add_argument("client", choices=SUPPORTED_CLIENTS)
    client_install.add_argument(
        "--mode",
        choices=("auto", "oauth", "bridge"),
        default="auto",
        help="Prefer native OAuth, require native OAuth, or use local OS-store custody.",
    )
    client_install.add_argument(
        "--profile",
        help="Local caller profile used by bridge mode or as auto fallback.",
    )
    client_install.add_argument(
        "--endpoint",
        help="Governed MCP URL used by native OAuth mode.",
    )
    client_install.add_argument("--name", help="Override the MCP server entry name.")
    client_command = client_commands.add_parser(
        "command",
        help="Print the non-secret stdio command for another MCP client.",
    )
    client_command.add_argument("--profile", required=True)
    client_remove = client_commands.add_parser(
        "remove", help="Remove one managed MCP client entry."
    )
    client_remove.add_argument("client", choices=SUPPORTED_CLIENTS)
    client_remove.add_argument("name", help="The managed MCP server entry name.")

    mcp = commands.add_parser("mcp", help="Run the local MCP helper.")
    mcp_commands = mcp.add_subparsers(dest="mcp_command", required=True)
    mcp_serve = mcp_commands.add_parser(
        "serve", help="Relay stdio MCP to one governed caller profile."
    )
    mcp_serve.add_argument("--profile", required=True)
    mcp_serve.add_argument("--installation-id", help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return anyio.run(_run, args)
    except (ConnectionHubCliError, ManagementCliError) as exc:
        sys.stderr.write(f"error[{exc.code}]: {exc.message}\n")
        return exc.exit_code
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001
        sys.stderr.write(
            "error[internal_error]: Connection Hub could not complete the command.\n"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
