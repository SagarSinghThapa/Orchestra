from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.jwt import create_access_token
from app.core.config import settings
from app.database.base import Base
from app.developer.mcp.http_app import AuthenticatedFastMCPASGI, create_http_fastmcp_server
from app.developer.workspace import WorkspaceResolver
from app.main import app as main_app
from app.models.project import Project
from app.models.user import User, UserRole


def test_fastmcp_http_disabled_by_default():
    assert settings.fastmcp_http_enabled is False
    assert settings.fastmcp_http_allow_writes is False
    mount_paths = [getattr(r, "path", None) for r in main_app.routes]
    assert "/mcp" not in mount_paths


@pytest.fixture
def http_mcp_env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "database_url", "sqlite:///:memory:")
    monkeypatch.setattr(settings, "jwt_secret", "test-jwt-secret-key-for-testing-only-12345")
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    u1 = User(email="owner@mcp.com", password_hash="x", role=UserRole.MEMBER.value)
    u2 = User(email="other@mcp.com", password_hash="x", role=UserRole.MEMBER.value)
    db.add_all([u1, u2])
    db.commit()
    db.refresh(u1)
    db.refresh(u2)

    p1 = Project(name="OwnerProj", owner_id=u1.id)
    p2 = Project(name="OtherProj", owner_id=u2.id)
    db.add_all([p1, p2])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)

    ws_root = tmp_path / "workspaces"
    proj_ws = ws_root / f"project_{p1.id}"
    proj_ws.mkdir(parents=True)
    (proj_ws / "hello.py").write_text("GREETING = 'hello_mcp_http'\n", encoding="utf-8")

    mcp_asgi = AuthenticatedFastMCPASGI(
        create_http_fastmcp_server(),
        db_session_factory=Session,
        workspace_resolver=WorkspaceResolver(base_dir=str(ws_root)),
    )
    test_app = FastAPI(lifespan=mcp_asgi.lifespan)
    test_app.mount("/mcp", mcp_asgi)

    tok1 = create_access_token({"sub": str(u1.id)})
    tok2 = create_access_token({"sub": str(u2.id)})
    return {
        "app": test_app,
        "p1_id": p1.id,
        "p2_id": p2.id,
        "tok1": tok1,
        "tok2": tok2,
    }


@pytest.mark.asyncio
async def test_mounted_http_mcp_security_boundaries(http_mcp_env):
    app = http_mcp_env["app"]
    p1 = http_mcp_env["p1_id"]
    p2 = http_mcp_env["p2_id"]
    tok1 = http_mcp_env["tok1"]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Unauthenticated -> 401
            r_unauth = await client.post("/mcp/", json={})
            assert r_unauth.status_code == 401

            # 2. Untrusted Origin -> 403
            r_origin = await client.post(
                "/mcp/",
                headers={"Authorization": f"Bearer {tok1}", "Origin": "https://evil.example.com", "X-Project-ID": str(p1)},
                json={},
            )
            assert r_origin.status_code == 403

            # 3. Missing X-Project-ID -> 400
            r_noproj = await client.post("/mcp/", headers={"Authorization": f"Bearer {tok1}"}, json={})
            assert r_noproj.status_code == 400

            # 4. Cross-project IDOR -> 404
            r_idor = await client.post(
                "/mcp/",
                headers={"Authorization": f"Bearer {tok1}", "X-Project-ID": str(p2)},
                json={},
            )
            assert r_idor.status_code == 404

            # 5. Revoked token -> 401
            with patch("app.developer.mcp.http_app.is_token_revoked", new=AsyncMock(return_value=True)):
                r_rev = await client.post(
                    "/mcp/",
                    headers={"Authorization": f"Bearer {tok1}", "X-Project-ID": str(p1)},
                    json={},
                )
                assert r_rev.status_code == 401

            # 6. Oversized payload -> 413
            r_big = await client.post(
                "/mcp/",
                headers={
                    "Authorization": f"Bearer {tok1}",
                    "X-Project-ID": str(p1),
                    "Content-Length": str(2 * 1024 * 1024),
                },
                content=b"{}",
            )
            assert r_big.status_code == 413


@pytest.mark.asyncio
async def test_mounted_http_mcp_genuine_streamable_http_client(http_mcp_env):
    app = http_mcp_env["app"]
    p1 = http_mcp_env["p1_id"]
    tok1 = http_mcp_env["tok1"]

    def _asgi_factory(**kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=app)
        return httpx.AsyncClient(**kwargs)

    async with app.router.lifespan_context(app):
        transport = StreamableHttpTransport(
            url="http://testserver/mcp/",
            headers={
                "Authorization": f"Bearer {tok1}",
                "X-Project-ID": str(p1),
            },
            httpx_client_factory=_asgi_factory,
        )
        async with Client(transport) as mcp_client:
            tools = await mcp_client.list_tools()
            names = {t.name for t in tools}
            assert "read_file" in names
            assert "write_file" not in names
            assert len(names) == 9

            res = await mcp_client.call_tool("read_file", {"path": "hello.py"})
            assert "hello_mcp_http" in str(res.data)
