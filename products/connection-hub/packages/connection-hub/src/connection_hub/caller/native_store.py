"""Which native credential store one caller state root uses.

A state root may carry ``native-store.json`` beside ``profiles.json``:

    {"format": "connection_hub.native_store.v1", "backend": "macos-security-tool"}

- No file: the platform's default store, exactly as before.
- ``"backend": "default"``: the same default, written down.
- ``"backend": "macos-security-tool"``: on macOS only, the Keychain through ``/usr/bin/security`` (the tool the
  Go caller uses), and every service name moves into its own namespace by appending
  ``SECURITY_TOOL_SERVICE_SUFFIX``. A Keychain lookup is not scoped by state root; the namespace makes sure that
  a root with this selection never reads, replaces or removes an item the default store wrote, and the other way
  round.
- Anything else (unreadable, not this exact shape, an unknown backend, a backend this platform lacks) is refused.
  Nothing falls back to the default.

The Go caller reads the same file with the same rules.
"""

from __future__ import annotations

import json
import platform
from dataclasses import dataclass
from pathlib import Path

from app_foundation.secrets import MacOSSecurityToolBackend

from connection_hub.caller.errors import CredentialError

NATIVE_STORE_FILE = "native-store.json"
NATIVE_STORE_FORMAT = "connection_hub.native_store.v1"
DEFAULT_BACKEND = "default"
MACOS_SECURITY_TOOL_BACKEND = "macos-security-tool"
SECURITY_TOOL_SERVICE_SUFFIX = ".macos-security-tool"
_MAX_FILE_BYTES = 4096


@dataclass(frozen=True, slots=True)
class NativeStoreSelection:
    backend: str = DEFAULT_BACKEND

    @property
    def is_default(self) -> bool:
        return self.backend == DEFAULT_BACKEND

    def service(self, base: str) -> str:
        """The service name a store uses under this selection."""

        return base if self.is_default else base + SECURITY_TOOL_SERVICE_SUFFIX

    def native_backend(self) -> MacOSSecurityToolBackend | None:
        """The backend to hand the stores; None keeps the platform default."""

        return None if self.is_default else MacOSSecurityToolBackend()


def _invalid(path: Path, reason: str) -> CredentialError:
    return CredentialError(
        "native_store_selection_invalid",
        f"The native store selection {path} is invalid ({reason}). Fix or remove the file; nothing falls back to "
        "the default store while it is there.",
    )


def read_native_store_selection(root: Path, *, platform_name: str | None = None) -> NativeStoreSelection:
    """Read the state root's selection; absent means the default. Raises CredentialError when it is unusable."""

    path = root / NATIVE_STORE_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return NativeStoreSelection()
    except OSError:
        raise _invalid(path, "it cannot be read") from None
    if len(raw) > _MAX_FILE_BYTES:
        raise _invalid(path, "it is too large")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _invalid(path, "it is not JSON") from None
    if not isinstance(document, dict) or set(document) != {"format", "backend"}:
        raise _invalid(path, 'it must hold exactly "format" and "backend"')
    if document["format"] != NATIVE_STORE_FORMAT:
        raise _invalid(path, f'"format" must be "{NATIVE_STORE_FORMAT}"')
    backend = document["backend"]
    if backend == DEFAULT_BACKEND:
        return NativeStoreSelection()
    if backend != MACOS_SECURITY_TOOL_BACKEND:
        raise _invalid(path, f'"backend" must be "{DEFAULT_BACKEND}" or "{MACOS_SECURITY_TOOL_BACKEND}"')
    if (platform_name or platform.system()) != "Darwin":
        raise CredentialError(
            "native_store_selection_unsupported",
            f'The native store selection {path} names "{MACOS_SECURITY_TOOL_BACKEND}", which exists only on macOS. '
            "Remove the file on this machine.",
        )
    return NativeStoreSelection(backend=MACOS_SECURITY_TOOL_BACKEND)


__all__ = [
    "MACOS_SECURITY_TOOL_BACKEND",
    "NATIVE_STORE_FILE",
    "NATIVE_STORE_FORMAT",
    "NativeStoreSelection",
    "SECURITY_TOOL_SERVICE_SUFFIX",
    "read_native_store_selection",
]
