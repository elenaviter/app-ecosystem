#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Say which tests a change needs: its own part's, and those of every part that imports it.

  changed_parts.py <base commit>     what differs from there to HEAD
  changed_parts.py                   everything

Prints three lines for the workflow: ``python=`` with the jobs for the Python tests, ``page=`` and ``go=`` with true or
false.
"""
import json
import subprocess
import sys

HUB = "products/connection-hub"
PAGE = f"{HUB}/apps/connection-hub@1-0/ui/widgets/connections"
GO = f"{HUB}/packages/connection-hub-go"

# name: the folders that hold its code and tests, the parts it imports, whether its tests need the platform's source,
# and in how many jobs they run
PARTS = {
    "app-foundation": (["packages/app-foundation"], [], False, 1),
    "service-foundation": (["packages/service-foundation"], [], False, 1),
    "Connection Hub package": ([f"{HUB}/packages/connection-hub"], ["app-foundation", "service-foundation"], True, 3),
    "Connection Hub command line": ([f"{HUB}/packages/connection-hub-cli"], ["Connection Hub package"], True, 1),
    "Connection Hub app": ([f"{HUB}/apps/connection-hub@1-0"], ["Connection Hub package"], True, 1),
    "KDCube services app": (["products/kdcube/apps/kdcube-services@1-0"], ["Connection Hub package"], True, 1),
    "maintainer tools": (["products/kdcube/tools"], [], False, 1),
    "examples": (["examples/connection-hub/direct-admission-service"], ["Connection Hub package"], False, 1),
}
# A change here can change the result of every test.
EVERYTHING = (".github/ci/", ".github/workflows/tests.yml")


def under(path, folder):
    return path.startswith(folder + "/")


def touched(changed):
    if changed is None or any(path.startswith(EVERYTHING) for path in changed):
        return set(PARTS)
    found = {name for name, (folders, *_) in PARTS.items() if any(under(p, f) for p in changed for f in folders)}
    if any(under(p, HUB) for p in changed):  # its package, app and command line read each other's files
        found |= {name for name in PARTS if name.startswith("Connection Hub")}
    while more := {name for name, (_, imports, *_) in PARTS.items() if found & set(imports)} - found:
        found |= more
    return found


def jobs(names):
    for name, (folders, _, platform, shares) in PARTS.items():
        if name in names:
            for share in range(shares):
                yield {"name": name + (f" {share + 1}/{shares}" if shares > 1 else ""), "folders": " ".join(folders),
                       "platform": platform, "share": share, "shares": shares}


def main(base=None):
    changed = None
    if base:
        changed = subprocess.run(["git", "diff", "--name-only", "-z", f"{base}...HEAD"], check=True, text=True,
                                 capture_output=True).stdout.split("\0")
    names = touched(changed)
    print("python=" + json.dumps(list(jobs(names))))
    print("page=" + json.dumps("Connection Hub app" in names))
    print("go=" + json.dumps(changed is None or any(under(p, GO) or p.startswith(EVERYTHING) for p in changed)))


if __name__ == "__main__":
    main(*sys.argv[1:])
