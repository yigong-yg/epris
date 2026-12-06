"""Command-line entry point for the research journal."""

import argparse
import json
import math
from pathlib import Path
import sqlite3
import time

from .capture import capture
from .recording import load, record, record_snapshot
from .replay import replay


def _manifest(path: Path) -> dict:
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="epris", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    journal = commands.add_parser("record", help="import paired snapshots from NDJSON")
    journal.add_argument("source", type=Path)
    journal.add_argument("--db", required=True, type=Path)

    collect = commands.add_parser("capture", help="journal public books from one market")
    collect.add_argument("manifest", type=Path)
    collect.add_argument("--db", required=True, type=Path)
    collect.add_argument("--count", type=int, default=1, help="number of paired snapshots")
    collect.add_argument("--interval", type=float, default=1, help="seconds between requests")

    run = commands.add_parser("replay", help="measure persistence of paired quotes")
    run.add_argument("--db", required=True, type=Path)
    run.add_argument("--public-market", type=Path, help="use the specified public capture manifest")
    run.add_argument("--quantity", default="10", help="outcome units per leg")
    run.add_argument("--conversion-cost", default="0", help="collateral units per pair attempt")
    run.add_argument("--min-edge", default="0", help="minimum net collateral units per attempt")
    run.add_argument("--delay-ms", type=int, default=100)
    run.add_argument("--max-age-ms", type=int, default=1000)
    run.add_argument("--max-skew-ms", type=int, default=100)
    run.add_argument("--max-wait-ms", type=int, default=1000)
    args = parser.parse_args(argv)
    try:
        if args.command == "replay":
            result = replay(
                load(args.db), quantity=args.quantity, conversion_cost=args.conversion_cost,
                min_edge=args.min_edge, delay_ms=args.delay_ms, max_age_ms=args.max_age_ms,
                max_skew_ms=args.max_skew_ms, max_wait_ms=args.max_wait_ms,
                public_market=_manifest(args.public_market) if args.public_market else None,
            )
        elif args.command == "record":
            args.db.parent.mkdir(parents=True, exist_ok=True)
            result = {"inserted": record(args.source, args.db)}
        else:
            if args.count < 1 or not math.isfinite(args.interval) or args.interval < 0:
                raise ValueError("count must be positive and interval finite and nonnegative")
            market = _manifest(args.manifest)
            args.db.parent.mkdir(parents=True, exist_ok=True)
            inserted = 0
            for index in range(args.count):
                if index:
                    time.sleep(args.interval)
                inserted += record_snapshot(capture(market), args.db)
            result = {"inserted": inserted}
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"epris: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
