"""Explicit legacy import and JSONL compatibility export. Use the project virtual environment."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from kama_claude.core.config import get_config
from kama_claude.core.persistence.database import InstanceLock
from kama_claude.core.persistence.migration import migrate_legacy
from kama_claude.core.session.store import SessionStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["migrate", "export"])
    parser.add_argument("--root", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--session")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    config = get_config()
    root = (
        (args.root or Path(os.environ.get("KAMA_SESSIONS_DIR", "~/.kama/sessions")))
        .expanduser()
        .resolve()
    )
    path = args.database or (
        Path(config.storage.database).expanduser()
        if config.storage.database
        else root / "state.sqlite3"
    )
    store = SessionStore(root, database=path)
    assert store.db is not None
    lock = None
    try:
        if args.operation == "migrate":
            lock = InstanceLock(Path(str(store.db.path) + ".lock"))
            print(json.dumps(migrate_legacy(store.db, root), ensure_ascii=False, indent=2))
        else:
            if not args.session or args.output is None:
                parser.error("export requires --session and --output")
            if args.output.resolve().is_relative_to(root):
                parser.error(
                    "export outside the live sessions directory to preserve legacy sources"
                )
            store.export(args.session, args.output)
            print(f"Exported {args.session} to {args.output.resolve()}")
    finally:
        store.db.close()
        if lock:
            lock.close()


if __name__ == "__main__":
    main()
