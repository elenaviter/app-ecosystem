"""The installer unloads nothing where it could not load it again."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install  # noqa: E402


class InstallTest(unittest.TestCase):
    def run_with(self, list_rc, *args):
        calls = []

        def fake(argv, **kw):
            calls.append(argv[1])
            return subprocess.CompletedProcess(argv, list_rc if argv[1] == "list" else 0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as home, mock.patch.object(install.subprocess, "run", fake), \
                mock.patch.object(install, "may_load", lambda: fake(["launchctl", "list"]).returncode == 0), \
                mock.patch.object(install.Path, "home", staticmethod(lambda: Path(home))):
            rc = install.main([*args, "--home", home + "/watch"])
            left = (Path(home) / "Library/LaunchAgents" / f"{install.LABEL}.plist").exists()
        return rc, calls, left

    def test_in_a_sandbox_nothing_is_unloaded_or_written(self):
        for action in ("--apply", "--remove"):
            self.assertEqual(self.run_with(1, action), (1, ["list"], False))

    def test_elsewhere_it_installs_as_before(self):
        self.assertEqual(self.run_with(0, "--apply", "--live"), (0, ["list", "bootout", "bootstrap"], True))
        self.assertEqual(self.run_with(0, "--remove"), (0, ["list", "bootout"], False))

    def test_custom_probe_is_passed_to_the_watch(self):
        url = "https://service.example/ready"
        default = install.plist(False, sys.executable, Path("/watch"))
        with_probe = install.plist(False, sys.executable, Path("/watch"), board_url=url)
        self.assertEqual(with_probe["ProgramArguments"], [*default["ProgramArguments"], "--board-url", url])

    def test_the_question_changes_nothing(self):
        asked = []
        for rc, may in ((0, True), (1, False)):
            self.assertEqual(install.may_load(lambda a, **k: asked.append(a) or subprocess.CompletedProcess(a, rc)), may)
        self.assertEqual(asked, [["launchctl", "list"]] * 2)


if __name__ == "__main__":
    unittest.main()
