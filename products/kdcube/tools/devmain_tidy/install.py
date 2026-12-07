"""Install, show or remove the dev-main tidy as a per-user launchd agent.

    python install.py            # print what would be installed (nothing changes)
    python install.py --apply    # write ~/Library/LaunchAgents/tech.kdcube.devmain-tidy.plist and load it
    python install.py --remove   # unload and delete the agent; the records stay
    python install.py --apply --live   # the same, and the tidy removes (without --live it is a dry run)
    python install.py --apply --live --window <project> <item>   # how its WINDOW line names it while it acts

The agent runs ``python -m devmain_tidy.run scheduled`` at 07:00 and 19:00 local time, and once at load, from this
source folder, under the user who installs it: one record, then one tidy (a dry run unless installed with ``--live``).
It needs no credential.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "tech.kdcube.devmain-tidy"
HERE = Path(__file__).resolve().parent
TIMES = ((7, 0), (19, 0))


def plist(python: str, home: Path, live: bool = False, window: tuple[str, str] = ()) -> dict:
    docker = shutil.which("docker")
    path_dirs = [str(Path(docker).parent)] if docker else []
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "devmain_tidy.run", "--home", str(home), "scheduled",
                             *(["--live"] if live else []),
                             *(["--window-project", window[0], "--window-item", window[1]] if window else [])],
        "WorkingDirectory": str(HERE),
        "StartCalendarInterval": [{"Hour": hour, "Minute": minute} for hour, minute in TIMES],
        "RunAtLoad": True,
        "LowPriorityIO": True,
        "Nice": 10,
        # lsof is in /usr/sbin; docker beside the docker binary found at install
        "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(path_dirs + ["/usr/bin", "/bin", "/usr/sbin"]))},
        "StandardOutPath": str(home / "tidy.log"),
        "StandardErrorPath": str(home / "tidy.err"),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true")
    group.add_argument("--remove", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home() / ".kdcube/devmain-tidy")
    parser.add_argument("--live", action="store_true", help="the scheduled tidy removes (default: a dry run)")
    parser.add_argument("--window", nargs=2, metavar=("PROJECT", "ITEM"), default=(),
                        help="the project and item its WINDOW line names while it acts")
    args = parser.parse_args(argv)
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"

    if args.remove:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        target.unlink(missing_ok=True)
        print(f"removed {target}; {args.home} kept")
        return 0

    content = plist(sys.executable, args.home, args.live, tuple(args.window))
    print(f"{'installing' if args.apply else 'would install'} {target}")
    print(plistlib.dumps(content).decode())
    if not args.apply:
        return 0
    args.home.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    target.write_bytes(plistlib.dumps(content))
    done = subprocess.run(["launchctl", "bootstrap", domain, str(target)], capture_output=True, text=True)
    print("loaded" if done.returncode == 0 else f"launchctl bootstrap failed rc={done.returncode}")
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
