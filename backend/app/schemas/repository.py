from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class RepositoryConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_url: str = Field(..., min_length=15, max_length=512, description="Canonical public GitHub repository URL")
    branch: Optional[str] = Field(default=None, max_length=255, description="Optional branch or tag ref")


class RepositorySyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch: Optional[str] = Field(default=None, max_length=255, description="Optional branch or tag override")


class RepositoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = None
    project_id: int
    repo_url: Optional[str] = None
    owner: Optional[str] = None
    name: Optional[str] = None
    selected_ref: Optional[str] = None
    default_branch: Optional[str] = None
    status: str = "not_connected"
    is_ready: bool = False
    active_commit_sha: Optional[str] = None
    active_file_count: int = 0
    active_total_bytes: int = 0
    error_message: Optional[str] = None
    imported_at: Optional[datetime] = None
    last_synced_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
