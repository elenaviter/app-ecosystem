"""W1051 slice 4: finding the kdcube-speech programs and the model's state."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from project_board.client import speech_install
from project_board.contract.errors import DomainError


class _Unavailable(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _package(programs=None, error=None):
    def paths():
        if error is not None:
            raise error
        return dict(programs or {})

    return types.SimpleNamespace(paths=paths)


def _importer(package):
    def load(name):
        assert name == "kdcube_speech"
        if package is None:
            raise ImportError(name)
        return package

    return load


PROGRAMS = {"speech": "/pkg/bin/speech", "whisper_server": "/pkg/bin/whisper-server"}


def _resolve(tmp_path, package, *, which=lambda name: "/usr/bin/ffmpeg", fallback=(), system="darwin", machine="arm64"):
    return speech_install.resolve(
        data_dir=tmp_path / "speech",
        system=system,
        machine=machine,
        importer=_importer(package),
        which=which,
        ffmpeg_fallback_dirs=fallback,
    )


@pytest.mark.parametrize(
    ("system", "machine", "supported"),
    [
        ("darwin", "arm64", True),
        ("linux", "x86_64", True),
        ("linux", "amd64", True),
        ("linux", "aarch64", True),
        ("linux", "arm64", True),
        ("darwin", "x86_64", False),
        ("win32", "AMD64", False),
        ("linux", "armv7l", False),
    ],
)
def test_supported_platforms_match_the_wheels(system, machine, supported):
    assert speech_install.platform_supported(system, machine) is supported


def test_an_unsupported_platform_is_refused_before_the_package_is_imported(tmp_path):
    with pytest.raises(DomainError) as caught:
        _resolve(tmp_path, None, system="darwin", machine="x86_64")
    assert caught.value.code == "speech_platform_unsupported"


def test_a_missing_package_is_named(tmp_path):
    with pytest.raises(DomainError) as caught:
        _resolve(tmp_path, None)
    assert caught.value.code == "speech_package_missing"


@pytest.mark.parametrize("code", ["speech_binary_missing:whisper-server", "speech_cpu_unsupported"])
def test_the_package_refusal_keeps_its_code(tmp_path, code):
    with pytest.raises(DomainError) as caught:
        _resolve(tmp_path, _package(error=_Unavailable(code, "see https://example.test/secret?sig=1")))
    assert caught.value.code == code
    assert "sig=1" not in str(caught.value)


def test_the_resolved_install_passes_every_path_explicitly(tmp_path):
    install = _resolve(tmp_path, _package(PROGRAMS))
    assert install == speech_install.SpeechInstall(
        speech="/pkg/bin/speech",
        whisper_server="/pkg/bin/whisper-server",
        ffmpeg="/usr/bin/ffmpeg",
        data_dir=tmp_path / "speech",
        model="large-v3-turbo",
    )
    flags = [
        "--data-dir", str(tmp_path / "speech"), "--model", "large-v3-turbo",
        "--whisper-server", "/pkg/bin/whisper-server", "--ffmpeg", "/usr/bin/ffmpeg",
    ]
    assert install.job_command() == ["/pkg/bin/speech", "transcribe-job", *flags, "--download=false", "-"]
    assert install.ensure_command(download=True) == ["/pkg/bin/speech", "models", "ensure", *flags, "--download=true"]
    assert install.ensure_command(download=False)[-1] == "--download=false"


def test_a_bundled_ffmpeg_wins_over_the_path(tmp_path):
    install = _resolve(tmp_path, _package({**PROGRAMS, "ffmpeg": "/pkg/bin/ffmpeg"}))
    assert install.ffmpeg == "/pkg/bin/ffmpeg"


def test_ffmpeg_is_found_outside_a_minimal_path(tmp_path):
    folder = tmp_path / "homebrew-bin"
    folder.mkdir()
    ffmpeg = folder / "ffmpeg"
    ffmpeg.write_text("#!/bin/sh\n")
    ffmpeg.chmod(0o755)
    install = _resolve(tmp_path, _package(PROGRAMS), which=lambda name: None, fallback=(str(folder),))
    assert install.ffmpeg == str(ffmpeg)


def test_no_ffmpeg_anywhere_is_named(tmp_path):
    with pytest.raises(DomainError) as caught:
        _resolve(tmp_path, _package(PROGRAMS), which=lambda name: None, fallback=(str(tmp_path / "none"),))
    assert caught.value.code == "ffmpeg_missing"


def _install(tmp_path):
    return speech_install.SpeechInstall(
        speech="/pkg/bin/speech", whisper_server="/pkg/bin/ws", ffmpeg="/usr/bin/ffmpeg", data_dir=tmp_path / "speech"
    )


def test_model_ready_asks_speech_without_downloading(tmp_path):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0 if len(calls) == 1 else 1, b"", b"")

    install = _install(tmp_path)
    assert speech_install.model_ready(install, run=run) is True
    assert speech_install.model_ready(install, run=run) is False
    assert all(command[-1] == "--download=false" for command in calls)


def test_model_ready_is_false_when_speech_cannot_run(tmp_path):
    def run(command, **kwargs):
        raise FileNotFoundError(command[0])

    assert speech_install.model_ready(_install(tmp_path), run=run) is False


def test_ensure_model_downloads_under_the_machine_lock(tmp_path):
    seen = {}

    def run(command, **kwargs):
        seen["command"] = command
        seen["lock"] = (tmp_path / "speech" / ".models-ensure.lock").exists()
        return subprocess.CompletedProcess(command, 0, b"/models/x\n", b"")

    speech_install.ensure_model(_install(tmp_path), run=run)
    assert seen["command"][-1] == "--download=true"
    assert seen["lock"] is True


def test_a_failed_download_is_named_and_redacted(tmp_path):
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, b"", b"download model: GET https://models.example/x.bin?token=abc: 403")

    with pytest.raises(DomainError) as caught:
        speech_install.ensure_model(_install(tmp_path), run=run)
    assert caught.value.code == "speech_model_download_failed"
    assert "token=abc" not in str(caught.value)


SITE = os.environ.get("PB_SPEECH_SITE", "")


@pytest.mark.skipif(not SITE, reason="set PB_SPEECH_SITE to an unpacked kdcube-speech wheel to run against real programs")
def test_against_an_unpacked_kdcube_speech_wheel(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(SITE)
    sys.modules.pop("kdcube_speech", None)
    install = speech_install.resolve(data_dir=tmp_path / "speech")
    assert Path(install.speech).is_file() and Path(install.whisper_server).is_file()
    assert speech_install.model_ready(install) is False  # an empty data directory: nothing downloaded
    assert not (tmp_path / "speech" / "models").exists() or not any((tmp_path / "speech" / "models").iterdir())
