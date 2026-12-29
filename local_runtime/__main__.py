"""Management commands for a private DataQnA PostgreSQL database."""

import argparse
import os
import sys

import psycopg

from . import migration


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("init")
    subcommands.add_parser("copy")
    subcommands.add_parser("verify-copy")
    fence = subcommands.add_parser("fence")
    fence.add_argument("state", choices=("open", "close"))
    purge = subcommands.add_parser("purge")
    purge.add_argument("--limit", type=int, default=500)
    journal = subcommands.add_parser("verify-watermark")
    journal.add_argument("watermark", type=int)
    args = parser.parse_args()
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
            if args.command == "init":
                migration.install(conn)
                print("Schema ready")
            elif args.command == "copy":
                print(f"Copied rows {migration.import_baseline(conn, sys.stdin)}")
            elif args.command == "verify-copy":
                print(f"Verified rows {migration.verify_baseline(conn, sys.stdin)}")
            elif args.command == "fence":
                print(f"Journal watermark {migration.set_writer(conn, args.state == 'open')}")
            elif args.command == "purge":
                print(f"Expired rows purged {migration.purge_expired(conn, args.limit)}")
            else:
                changes = migration.rollback_plan(conn, args.watermark)
                print(f"Journal keys at watermark {len(changes)}")
    except Exception as error:
        print(f"DataQnA operation failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
