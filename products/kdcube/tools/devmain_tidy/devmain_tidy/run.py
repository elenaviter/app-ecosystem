"""Entry point: ``python -m devmain_tidy.run record`` or ``report``."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from devmain_tidy import record as recorder


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Record and report where a dev-main host's disk goes (read-only).")
    parser.add_argument("--home", type=Path, default=Path.home() / ".kdcube/devmain-tidy", help="where records are kept")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("record", help="measure now and append one record")
    rep = sub.add_parser("report", help="what grew most over the last N days")
    rep.add_argument("--days", type=int, default=7)
    rep.add_argument("--top", type=int, default=15)
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command == "record":
        recorder.record(args.home)
        return 0
    print(recorder.report(args.home, args.days, args.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
