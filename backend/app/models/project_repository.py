from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship, backref

from app.database.base import Base


class RepositoryImportStatus(str, Enum):
    NOT_CONNECTED = "not_connected"
    IMPORTING = "importing"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"


class ProjectRepository(Base):
    """
    Project-to-public-GitHub repository association.
    Separates active snapshot availability (active_commit_sha, active_snapshot_path)
    from latest import/sync attempt status so failed syncs never destroy a valid snapshot.
    Uses fencing_token + import_lock_owner + import_lock_expires_at for cross-worker safety.
    """

    __tablename__ = "project_repositories"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    repo_url: Mapped[str] = mapped_column(String(512), nullable=False)
    owner: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    selected_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    default_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Latest import/sync attempt state
    status: Mapped[str] = mapped_column(
        String(32),
        default=RepositoryImportStatus.NOT_CONNECTED.value,
        nullable=False,
        index=True,
    )
    pending_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Active published snapshot (preserved across failed re-syncs)
    active_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    active_snapshot_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    active_file_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    active_total_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reserved_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    active_analysis_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    active_analysis_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Cross-worker lease & fencing token
    import_lock_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    import_lock_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fencing_token: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    imported_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    project = relationship(
        "Project",
        backref=backref("repository", uselist=False, cascade="all, delete", passive_deletes=True),
    )

    @property
    def is_ready(self) -> bool:
        return bool(self.active_commit_sha and self.active_snapshot_path)
