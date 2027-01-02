"""Install, show or remove the dev-main watch as a per-user launchd agent.

    python install.py            # print what would be installed (nothing changes)
    python install.py --apply    # write ~/Library/LaunchAgents/tech.kdcube.devmain-watch.plist and load it
    python install.py --apply --live   # the same, with the watch allowed to act (default: --dry-run passes)
    python install.py --remove   # unload and delete the agent; state and incident records stay

The agent runs ``python -m devmain_watch.run`` every 60 seconds from this source folder, under the user who
installs it. It needs no credential: it uses the host's existing ``docker``, ``kdcube``, ``pb`` and ``openssl``.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "tech.kdcube.devmain-watch"
HERE = Path(__file__).resolve().parent


def plist(live: bool, python: str, home: Path, board_url: str | None = None) -> dict:
    args = [python, "-m", "devmain_watch.run", "--home", str(home)]
    if not live:
        args.append("--dry-run")
    if board_url is not None:
        args.extend(("--board-url", board_url))
    # `go` is for the Go build cache reading and its cap: without it on the agent's PATH the cap never acts.
    path_dirs = [str(Path(p).parent) for p in (shutil.which("docker"), shutil.which("kdcube"),
                                               shutil.which("pb"), shutil.which("openssl"), shutil.which("go")) if p]
    return {
        "Label": LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(HERE),
        "StartInterval": 60,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(path_dirs + ["/usr/bin", "/bin", "/usr/sbin"]))},
        "StandardOutPath": str(home / "watch.log"),
        "StandardErrorPath": str(home / "watch.err"),
    }


def may_load(run=subprocess.run) -> bool:
    """Whether this program may load a start item. A program inside a sandbox may unload one but not load one, so
    without this question an install would leave the watch off. ``launchctl list`` changes nothing and fails there."""
    return run(["launchctl", "list"], capture_output=True).returncode == 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true")
    group.add_argument("--remove", action="store_true")
    parser.add_argument("--live", action="store_true", help="allow the safe actions (default: dry-run passes)")
    parser.add_argument("--home", type=Path, default=Path.home() / ".kdcube/devmain-watch")
    parser.add_argument("--board-url", help="public health probe URL (defaults to the runtime's bundled setting)")
    args = parser.parse_args(argv)
    target = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"

    if (args.apply or args.remove) and not may_load():
        print("macOS lets this terminal load no start item (an agent's terminal, in a sandbox). Nothing was changed. "
              "See README, Install.")
        return 1

    if args.remove:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        target.unlink(missing_ok=True)
        print(f"removed {target}; {args.home} kept")
        return 0

    content = plist(args.live, sys.executable, args.home, args.board_url)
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
