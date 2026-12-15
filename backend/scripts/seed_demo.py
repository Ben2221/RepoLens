"""Create a user and index a local folder for them, without GitHub or a worker.

    uv run python scripts/seed_demo.py --source . --include app --name demo/repolens \\
        --email e2e@example.com --password "correct horse battery"

Uses the production pipeline (like the benchmark) and needs a migrated database. For the
full-stack browser tests and local demos; refuses to run in production.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.security import hash_password
from app.infra.db import create_sync_engine
from app.modules.auth.models import User
from eval.run import ingest
from eval.source import LocalSource


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a demo user and repository")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--include", nargs="*", default=[], help="only these folders of it")
    parser.add_argument("--name", required=True, help="shown as the repository name: owner/name")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", required=True)
    args = parser.parse_args()

    settings = get_settings()
    if settings.env == "production":
        print("Refusing to seed a production database", file=sys.stderr)
        return 2
    engine = create_sync_engine(settings, application_name="repolens-seed")
    sf = sessionmaker(engine, expire_on_commit=False)
    try:
        with sf() as s:
            if s.scalar(select(User.id).where(User.email == args.email)) is None:
                s.add(
                    User(email=args.email, password_hash=asyncio.run(hash_password(args.password)))
                )
                s.commit()
        repo_id = 980_000_000 + zlib.crc32(args.name.encode()) % 1_000_000
        source = LocalSource(args.source, args.include, full_name=args.name, repo_id=repo_id)
        version_id = ingest(settings, sf, source, email=args.email)
        print(f"Indexed {args.source} as {args.name}, version {version_id}")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
