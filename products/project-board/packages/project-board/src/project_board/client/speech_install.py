"""Where this machine's transcription programs are, and whether the model is ready.

The ``kdcube-speech`` package ships the built ``speech`` and ``whisper-server``
(and ``ffmpeg`` when its build bundles it) with the pb install. This module
finds them, names any missing piece, and builds the exact command lines the
relay runs. It passes every path to ``speech`` explicitly: nothing is copied
or linked, and ``~/.kdcube/speech`` holds only data (``models/``, ``logs/``,
``tmp/``).

Model readiness is ``speech models ensure --download=false``: speech owns its
model catalog and verification, so this module never reads model files.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import platform as _platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from ..contract.errors import DomainError
from .transcribe_job import redact

PACKAGE = "kdcube_speech"
DEFAULT_MODEL = "large-v3-turbo"
# The platforms kdcube-speech has wheels for: (sys.platform prefix, machine).
SUPPORTED = (("darwin", "arm64"), ("linux", "x86_64"), ("linux", "aarch64"))
# A relay started by launchd or systemd often has a minimal PATH.
FFMPEG_FALLBACK_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
PROBE_TIMEOUT_SECONDS = 300  # a present but unverified model is hashed: ~20 s for 1.6 GB
DOWNLOAD_TIMEOUT_SECONDS = 3 * 3600


def default_data_dir() -> Path:
    return Path.home() / ".kdcube" / "speech"


@dataclass(frozen=True)
class SpeechInstall:
    """The resolved programs and data directory for one model."""

    speech: str
    whisper_server: str
    ffmpeg: str
    data_dir: Path
    model: str = DEFAULT_MODEL

    def flags(self) -> list[str]:
        return [
            "--data-dir",
            str(self.data_dir),
            "--model",
            self.model,
            "--whisper-server",
            self.whisper_server,
            "--ffmpeg",
            self.ffmpeg,
        ]

    def job_command(self) -> list[str]:
        """Run one ``speech.job.v1`` read from stdin; never downloads a model."""

        return [self.speech, "transcribe-job", *self.flags(), "--download=false", "-"]

    def ensure_command(self, *, download: bool) -> list[str]:
        return [self.speech, "models", "ensure", *self.flags(), f"--download={'true' if download else 'false'}"]


def _machine(machine: str | None) -> str:
    value = (machine or _platform.machine()).lower()
    return {"amd64": "x86_64", "arm64": "arm64", "aarch64": "aarch64"}.get(value, value)


def platform_supported(system: str | None = None, machine: str | None = None) -> bool:
    system = system or sys.platform
    machine = _machine(machine)
    if system.startswith("linux") and machine == "arm64":
        machine = "aarch64"
    return any(system.startswith(prefix) and machine == arch for prefix, arch in SUPPORTED)


def find_ffmpeg(which: Callable[[str], str | None] = shutil.which, fallback_dirs=FFMPEG_FALLBACK_DIRS) -> str | None:
    found = which("ffmpeg")
    if found:
        return found
    for directory in fallback_dirs:
        candidate = Path(directory) / "ffmpeg"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def resolve(
    *,
    data_dir: Path | None = None,
    model: str = DEFAULT_MODEL,
    system: str | None = None,
    machine: str | None = None,
    importer: Callable[[str], Any] = importlib.import_module,
    which: Callable[[str], str | None] = shutil.which,
    ffmpeg_fallback_dirs=FFMPEG_FALLBACK_DIRS,
) -> SpeechInstall:
    """The installed programs, or a :class:`DomainError` naming the missing piece."""

    if not platform_supported(system, machine):
        raise DomainError(
            "speech_platform_unsupported",
            f"Transcription runs on macOS arm64 and Linux x86_64 or aarch64, not {system or sys.platform} "
            f"{_machine(machine)}.",
            status=409,
        )
    try:
        package = importer(PACKAGE)
    except ImportError:
        raise DomainError(
            "speech_package_missing",
            "The kdcube-speech package is not installed with this pb; reinstall pb on a supported platform.",
            status=409,
        ) from None
    try:
        programs = dict(package.paths())
    except Exception as exc:  # the package's SpeechUnavailable carries the code
        code = str(getattr(exc, "code", "") or "speech_package_broken")
        raise DomainError(code, redact(str(exc)) or code, status=409) from None
    ffmpeg = programs.get("ffmpeg") or find_ffmpeg(which, ffmpeg_fallback_dirs)
    if not ffmpeg:
        raise DomainError(
            "ffmpeg_missing",
            "ffmpeg is not on PATH or in " + ", ".join(ffmpeg_fallback_dirs) + "; install it (brew or apt install ffmpeg).",
            status=409,
        )
    return SpeechInstall(
        speech=str(programs["speech"]),
        whisper_server=str(programs["whisper_server"]),
        ffmpeg=str(ffmpeg),
        data_dir=Path(data_dir) if data_dir else default_data_dir(),
        model=model,
    )


def model_ready(install: SpeechInstall, *, run: Callable[..., Any] = subprocess.run) -> bool:
    """Whether the model is present and verified. Downloads nothing."""

    try:
        completed = run(
            install.ensure_command(download=False),
            capture_output=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


@contextlib.contextmanager
def _ensure_lock(data_dir: Path) -> Iterator[None]:
    """One model download per machine at a time, across processes."""

    data_dir.mkdir(parents=True, exist_ok=True)
    with open(data_dir / ".models-ensure.lock", "a+b") as handle:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - the supported platforms are POSIX
            yield
            return
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ensure_model(install: SpeechInstall, *, run: Callable[..., Any] = subprocess.run) -> None:
    """Download and verify the model when missing; blocks, so call it off the event loop."""

    with _ensure_lock(install.data_dir):
        try:
            completed = run(
                install.ensure_command(download=True),
                capture_output=True,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise DomainError("speech_model_download_failed", "The model download timed out.", status=502) from None
        except OSError as exc:
            raise DomainError(
                "speech_model_download_failed", redact(f"speech could not start: {exc.strerror or exc}"), status=502
            ) from None
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace") if completed.stderr else ""
        raise DomainError(
            "speech_model_download_failed",
            redact(detail) or f"speech models ensure exited {completed.returncode}",
            status=502,
        )
