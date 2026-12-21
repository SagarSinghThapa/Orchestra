import io
import json
import tarfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.jwt import create_access_token
from app.auth.password import hash_password
from app.core.config import settings
from app.database.base import Base
from app.database.connection import get_db
from app.developer.errors import ValidationError
from app.developer.services.repository_ingestion_service import (
    RepositoryConflictError,
    RepositoryIngestionService,
)
from app.developer.url_validation import (
    extract_github_url_from_prompt,
    parse_canonical_github_url,
    validate_github_redirect_url,
)
from app.main import app
from app.models.project import Project
from app.models.project_repository import ProjectRepository, RepositoryImportStatus
from app.models.user import User, UserRole


def _build_tar_gz(entries: list[tuple[str, bytes | str, str]]) -> bytes:
    """entries: list of (tar_member_name, content_or_linktarget, kind: file|symlink|hardlink|dir|fifo)"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(content)
                tf.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = str(content)
                tf.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tf.addfile(info)
            else:
                raw = content.encode("utf-8") if isinstance(content, str) else content
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    u1 = User(id=1, email="owner@orchestra.ai", password_hash=hash_password("pw"), role=UserRole.MEMBER.value)
    u2 = User(id=2, email="other@orchestra.ai", password_hash=hash_password("pw"), role=UserRole.MEMBER.value)
    u3 = User(id=3, email="viewer@orchestra.ai", password_hash=hash_password("pw"), role=UserRole.VIEWER.value)
    session.add_all([u1, u2, u3])
    session.commit()
    p1 = Project(id=1, name="ForgeAI", description="Test", owner_id=1)
    p2 = Project(id=2, name="Other", description="Test", owner_id=2)
    p3 = Project(id=3, name="ViewerProj", description="Test", owner_id=3)
    session.add_all([p1, p2, p3])
    session.commit()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def test_migration_007_upgrade_and_downgrade(tmp_path, monkeypatch):
    db_file = tmp_path / "mig_test.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setattr(settings, "database_url", db_url)
    alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
    cfg = Config(str(alembic_ini))
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(cfg, "006_add_evaluations")
    eng = create_engine(f"sqlite:///{db_file}")
    assert "project_repositories" not in inspect(eng).get_table_names()

    command.upgrade(cfg, "007_add_project_repositories")
    eng = create_engine(f"sqlite:///{db_file}")
    tables = inspect(eng).get_table_names()
    assert "project_repositories" in tables
    assert "projects" in tables

    command.downgrade(cfg, "006_add_evaluations")
    eng = create_engine(f"sqlite:///{db_file}")
    assert "project_repositories" not in inspect(eng).get_table_names()
    assert "projects" in inspect(eng).get_table_names()


def test_url_and_redirect_validation():
    res = parse_canonical_github_url("https://github.com/SagarSinghThapa/ForgeAI-Agent-Factory-.git")
    assert res.canonical_url == "https://github.com/SagarSinghThapa/ForgeAI-Agent-Factory-"
    assert res.owner == "SagarSinghThapa"
    assert res.name == "ForgeAI-Agent-Factory-"

    for bad in [
        "http://github.com/a/b",
        "https://user:pass@github.com/a/b",
        "https://169.254.169.254/latest/meta-data",
        "https://github.com:8443/a/b",
        "https://evil.com/a/b",
        "https://github.com/a/b?token=1",
        "https://github.com/a/../b",
    ]:
        with pytest.raises(ValidationError):
            parse_canonical_github_url(bad)

    for bad_redir in [
        "http://codeload.github.com/a/b",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/payload.tar.gz",
        "https://user:pass@codeload.github.com/a/b",
    ]:
        with pytest.raises(ValidationError):
            validate_github_redirect_url(bad_redir)

    assert extract_github_url_from_prompt("Check https://github.com/SagarSinghThapa/ForgeAI-Agent-Factory- please.") == (
        "https://github.com/SagarSinghThapa/ForgeAI-Agent-Factory-"
    )


@pytest.mark.asyncio
async def test_secure_ingestion_and_failed_sync_preserves_snapshot(db_session, tmp_path):
    sha1 = "a" * 40
    sha2 = "b" * 40
    good_tar = _build_tar_gz([
        (f"o-r-{sha1}/main.py", "def run():\n    return 42\n", "file"),
        (f"o-r-{sha1}/.env", "SECRET=leaked\n", "file"),
        (f"o-r-{sha1}/.env.example", "OPENAI_API_KEY=your_key_here\n", "file"),
        (f"o-r-{sha1}/node_modules/pkg/index.js", "console.log(1)", "file"),
        (f"o-r-{sha1}/id_rsa", "private", "file"),
    ])

    mode = {"fail_sync": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/o/r":
            return httpx.Response(200, json={"default_branch": "main", "private": False})
        if request.url.path == "/repos/o/r/commits/main":
            if mode["fail_sync"]:
                return httpx.Response(503, json={"message": "upstream down"})
            return httpx.Response(200, json={"sha": sha1})
        if request.url.path == f"/o/r/tar.gz/{sha1}":
            return httpx.Response(200, content=good_tar)
        if request.url.path == f"/o/r/tar.gz/{sha2}":
            return httpx.Response(500)
        return httpx.Response(404)

    svc = RepositoryIngestionService(
        db=db_session,
        snapshots_base_dir=tmp_path / "snapshots",
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    repo = await svc.connect_or_sync(1, "https://github.com/o/r")
    assert repo.status == RepositoryImportStatus.READY.value
    assert repo.active_commit_sha == sha1
    assert repo.active_file_count == 2  # main.py + .env.example
    snap_dir = Path(repo.active_snapshot_path)
    assert (snap_dir / "main.py").is_file()
    assert (snap_dir / ".env.example").is_file()
    assert not (snap_dir / ".env").exists()
    assert not (snap_dir / "id_rsa").exists()
    assert not (snap_dir / "node_modules").exists()

    # Now simulate failed re-sync: must preserve previous READY active_commit_sha & snapshot!
    mode["fail_sync"] = True
    with pytest.raises(Exception):
        await svc.connect_or_sync(1, "https://github.com/o/r")

    refreshed = svc.get_repository(1)
    assert refreshed.status == RepositoryImportStatus.FAILED.value
    assert refreshed.active_commit_sha == sha1
    assert refreshed.is_ready is True
    assert Path(refreshed.active_snapshot_path).is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entries",
    [
        [("o-r-sha/../../evil.py", "x", "file")],
        [("o-r-sha/link.py", "/etc/passwd", "symlink")],
        [("o-r-sha/hlink.py", "o-r-sha/main.py", "hardlink")],
        [("o-r-sha/pipe", "", "fifo")],
        [("o-r-sha/Dup.py", "a", "file"), ("o-r-sha/dup.py", "b", "file")],
    ],
)
async def test_archive_attacks_rejected(db_session, tmp_path, entries):
    sha = "c" * 40
    bad_tar = _build_tar_gz(entries)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/o/r":
            return httpx.Response(200, json={"default_branch": "main", "private": False})
        if request.url.path == "/repos/o/r/commits/main":
            return httpx.Response(200, json={"sha": sha})
        return httpx.Response(200, content=bad_tar)

    svc = RepositoryIngestionService(
        db=db_session,
        snapshots_base_dir=tmp_path / "snapshots",
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ValidationError):
        await svc.connect_or_sync(1, "https://github.com/o/r")


def test_cross_worker_lease_and_fencing(db_session, tmp_path):
    svc = RepositoryIngestionService(db=db_session, snapshots_base_dir=tmp_path / "snapshots")
    row, owner1, tok1 = svc._acquire_lease(1, "https://github.com/o/r", "o", "r", "main")
    assert tok1 == 1

    # Even if status moves to INDEXING, a second worker cannot steal active lease
    db_session.execute(
        text("UPDATE project_repositories SET status = 'indexing' WHERE project_id = 1")
    )
    db_session.commit()
    with pytest.raises(RepositoryConflictError):
        svc._acquire_lease(1, "https://github.com/o/r", "o", "r", "main")

    # Simulate lease expiration -> worker 2 steals with fencing token 2 -> worker 1 is fenced!
    db_session.execute(
        text("UPDATE project_repositories SET import_lock_expires_at = :past WHERE project_id = 1"),
        {"past": datetime.utcnow() - timedelta(seconds=10)},
    )
    db_session.commit()
    _, owner2, tok2 = svc._acquire_lease(1, "https://github.com/o/r", "o", "r", "main")
    assert tok2 == 2
    assert owner2 != owner1

    with pytest.raises(RepositoryConflictError):
        svc._assert_lease_held(1, owner1, tok1)


def test_repository_api_idor_and_rbac(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret-key-at-least-32-chars-long")
    monkeypatch.setattr(settings, "rate_limit_backend", "memory")

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        tok_owner = create_access_token(1, role=UserRole.MEMBER.value)
        tok_other = create_access_token(2, role=UserRole.MEMBER.value)
        tok_viewer = create_access_token(3, role=UserRole.VIEWER.value)

        # Cross-account access returns 404
        r_idor = client.get(
            "/projects/1/repository",
            headers={"Authorization": f"Bearer {tok_other}"},
        )
        assert r_idor.status_code == 404

        # Viewer cannot connect
        r_viewer = client.post(
            "/projects/3/repository",
            json={"repo_url": "https://github.com/o/r"},
            headers={"Authorization": f"Bearer {tok_viewer}"},
        )
        assert r_viewer.status_code == 403

        # Owner gets not_connected cleanly
        r_get = client.get(
            "/projects/1/repository",
            headers={"Authorization": f"Bearer {tok_owner}"},
        )
        assert r_get.status_code == 200
        assert r_get.json()["status"] == "not_connected"
        assert r_get.json()["is_ready"] is False
    finally:
        app.dependency_overrides.clear()


def test_atomic_global_quota_reservation_and_crashed_analysis_recovery(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "repo_global_storage_quota_bytes", 1000)
    svc = RepositoryIngestionService(db=db_session, snapshots_base_dir=tmp_path / "snapshots")

    # Project 2 holds an active reservation of 800 bytes
    _, owner2, tok2 = svc._acquire_lease(2, "https://github.com/o/r2", "o", "r2", "main")
    svc._reserve_global_storage_quota(800, project_id=2, lease_owner=owner2, fencing_token=tok2)

    # Project 1 attempts to reserve 300 bytes -> 800 + 300 > 1000 -> rejected atomically
    _, owner1, tok1 = svc._acquire_lease(1, "https://github.com/o/r1", "o", "r1", "main")
    with pytest.raises(ValidationError, match="quota exceeded"):
        svc._reserve_global_storage_quota(300, project_id=1, lease_owner=owner1, fencing_token=tok1)

    # Simulate active analysis blocking disconnect, then expired crashed analysis allowing disconnect
    snap1 = tmp_path / "snapshots" / "project_1" / ("sha_" + "a" * 40)
    snap1.mkdir(parents=True, exist_ok=True)
    db_session.execute(
        text(
            "UPDATE project_repositories "
            "SET status='ready', active_commit_sha=:sha, active_snapshot_path=:sp, "
            "import_lock_owner=NULL, import_lock_expires_at=NULL, "
            "active_analysis_count=1, active_analysis_expires_at=:future "
            "WHERE project_id=1"
        ),
        {"sha": "a" * 40, "sp": str(snap1), "future": datetime.utcnow() + timedelta(seconds=60)},
    )
    db_session.commit()
    with pytest.raises(RepositoryConflictError, match="active repository analysis"):
        svc.disconnect_repository(1)

    # Expire crashed worker lease -> disconnect succeeds cleanly
    db_session.execute(
        text("UPDATE project_repositories SET active_analysis_expires_at=:past WHERE project_id=1"),
        {"past": datetime.utcnow() - timedelta(seconds=10)},
    )
    db_session.commit()
    assert svc.disconnect_repository(1) is True
    assert not snap1.exists()
