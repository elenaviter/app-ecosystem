"""Entry point: ``python -m devmain_tidy.run record``, ``report``, ``tidy [--live]`` or ``scheduled [--live]``."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from devmain_tidy import record as recorder
from devmain_tidy import tidy as tidier


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Record where a dev-main host's disk goes, and tidy what nobody uses.")
    parser.add_argument("--home", type=Path, default=Path.home() / ".kdcube/devmain-tidy", help="where records are kept")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("record", help="measure now and append one record")
    rep = sub.add_parser("report", help="what grew most over the last N days")
    rep.add_argument("--days", type=int, default=7)
    rep.add_argument("--top", type=int, default=15)
    tid = sub.add_parser("tidy", help="remove, by rule, what nobody uses (a dry run unless --live)")
    tid.add_argument("--live", action="store_true", help="remove; without it nothing changes")
    sch = sub.add_parser("scheduled", help="what the launchd agent runs: record, then tidy")
    sch.add_argument("--live", action="store_true")
    for one in (tid, sch):
        one.add_argument("--window-project", default=tidier.WINDOW_PROJECT, help="the project field of its WINDOW line")
        one.add_argument("--window-item", default=tidier.WINDOW_ITEM, help="the item field of its WINDOW line")
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command == "record":
        recorder.record(args.home)
        return 0
    if args.command in ("tidy", "scheduled"):
        if args.command == "scheduled":
            recorder.record(args.home)
        print(tidier.summary(tidier.tidy(args.home, live=args.live, project=args.window_project, item=args.window_item)))
        return 0
    print(recorder.report(args.home, args.days, args.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
