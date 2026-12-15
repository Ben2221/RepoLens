"""Does the owner of a private repository in RepoLens still have access to it on GitHub?

Asked before every sync, and for all private repositories every few hours: somebody who
leaves a company should not keep its code here. A lost repository is locked, not deleted,
and opens again by itself when access is back.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.logging import get_logger
from app.modules.github.app_client import GitHubApp
from app.modules.github.models import GitHubAccount
from app.modules.ingestion.errors import IngestionError
from app.modules.ingestion.github import GitHubClient, parse_github_url
from app.modules.repositories.models import Repository

log = get_logger(__name__)


def open_private(session: Session, app: GitHubApp | None, repo: Repository) -> GitHubClient | None:
    account = session.get(GitHubAccount, repo.owner_id)
    github_user_id = account.github_user_id if account else None
    session.commit()  # no transaction stays open during the requests to GitHub
    if app is None or github_user_id is None:
        return None
    return app.open_repository(
        parse_github_url(repo.full_name),
        github_user_id=github_user_id,
        repository_id=repo.external_id,
    )


def set_access(session: Session, repository_id: uuid.UUID, lost_at: datetime | None) -> None:
    stmt = update(Repository).where(Repository.id == repository_id)
    if lost_at is not None:  # keep the time of the first failure
        stmt = stmt.where(Repository.access_lost_at.is_(None))
    session.execute(stmt.values(access_lost_at=lost_at))


def check_private_access(
    session_factory: sessionmaker[Session], app: GitHubApp | None, now: datetime
) -> int:
    """Check every private repository; returns how many are locked now."""
    if app is None:
        return 0
    locked = 0
    with session_factory() as session:
        repos = list(session.scalars(select(Repository).where(Repository.private)))
        for repo in repos:
            try:
                client = open_private(session, app, repo)
            except IngestionError as exc:
                # GitHub is down or limits us: that says nothing about the user's access.
                log.warning("access_check_failed", repository_id=str(repo.id), code=exc.code)
                continue
            if client is not None:
                client.close()
            set_access(session, repo.id, None if client is not None else now)
            session.commit()
            locked += client is None
    if locked:
        log.info("private_repositories_locked", count=locked)
    return locked
