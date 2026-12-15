from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class JobChanges(BaseModel):
    """Files of the new version compared with the previous one, by path and content.
    A renamed file counts as one removed and one added."""

    base_commit: str
    added: int
    modified: int
    removed: int
    unchanged: int


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    version_id: uuid.UUID | None
    kind: str
    status: str
    stage: str
    attempts: int
    files_processed: int
    bytes_downloaded: int
    error_code: str | None
    error_detail: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    changes: JobChanges | None = None
