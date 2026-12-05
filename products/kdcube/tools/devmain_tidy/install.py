"""Install, show or remove the dev-main tidy as a per-user launchd agent.

    python install.py            # print what would be installed (nothing changes)
    python install.py --apply    # write ~/Library/LaunchAgents/tech.kdcube.devmain-tidy.plist and load it
    python install.py --remove   # unload and delete the agent; the records stay

The agent runs ``python -m devmain_tidy.run record`` at 07:00 and 19:00 local time, and once at load, from this
source folder, under the user who installs it. Phase 1 only records; it removes nothing. It needs no credential.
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


def plist(python: str, home: Path) -> dict:
    docker = shutil.which("docker")
    path_dirs = [str(Path(docker).parent)] if docker else []
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "devmain_tidy.run", "--home", str(home), "record"],
        "WorkingDirectory": str(HERE),
        "StartCalendarInterval": [{"Hour": hour, "Minute": minute} for hour, minute in TIMES],
        "RunAtLoad": True,
        "LowPriorityIO": True,
        "Nice": 10,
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
    args = parser.parse_args(argv)
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"

    if args.remove:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        target.unlink(missing_ok=True)
        print(f"removed {target}; {args.home} kept")
        return 0

    content = plist(sys.executable, args.home)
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
