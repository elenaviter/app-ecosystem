"""Native per-user secret-value custody."""

from app_foundation.secrets.macos_security import MacOSSecurityToolBackend
from app_foundation.secrets.native import (
    MAX_NATIVE_SECRET_VALUE_BYTES,
    NativeSecretError,
    NativeSecretValueStore,
    accepted_native_backend,
    secret_service_lock_state,
)

__all__ = [
    "MAX_NATIVE_SECRET_VALUE_BYTES",
    "MacOSSecurityToolBackend",
    "NativeSecretError",
    "NativeSecretValueStore",
    "accepted_native_backend",
    "secret_service_lock_state",
]
