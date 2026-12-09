import hashlib
from pathlib import Path

import pytest

from app.developer.mcp.fastmcp_client import FastMCPClientAdapter
from app.developer.mcp.fastmcp_server import create_developer_fastmcp_server
from app.developer.mcp.gateway import MCPGateway
from app.developer.mcp.servers.filesystem import ReadFileTool, WriteFileTool
from app.developer.schemas import DeveloperMode, DeveloperRequest, TaskStatus, TaskType, ToolResponseStatus
from app.developer.services.developer_service import DeveloperService
from app.developer.workspace import WorkspaceResolver
from app.research.llm.mock import DeterministicTestLLMProvider


def _gw_for_writes(ws: Path) -> MCPGateway:
    gw = MCPGateway(execution_timeout_seconds=10.0)
    gw.register_tool(ReadFileTool(str(ws)))
    gw.register_tool(WriteFileTool(str(ws)))
    return gw


@pytest.mark.asyncio
async def test_preview_mode_never_exposes_write_file_or_mutates_disk(tmp_path: Path):
    ws_root = tmp_path / "ws"
    proj = ws_root / "project_7"
    proj.mkdir(parents=True)
    target = proj / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")

    svc = DeveloperService(
        workspace_resolver=WorkspaceResolver(base_dir=str(ws_root)),
        llm_provider=DeterministicTestLLMProvider(),
    )
    resp = await svc.execute_task(
        7,
        DeveloperRequest(
            task_type=TaskType.CODE_GEN,
            prompt="Change x to 2",
            mode=DeveloperMode.PREVIEW,
            target_files=["app.py"],
        ),
        user_id=1,
        user_role="member",
    )
    assert resp.status == TaskStatus.SUCCESS
    assert target.read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.asyncio
async def test_viewer_cannot_enable_write_file_even_with_apply_mode(tmp_path: Path):
    ws_root = tmp_path / "ws"
    proj = ws_root / "project_8"
    proj.mkdir(parents=True)
    target = proj / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")

    svc = DeveloperService(
        workspace_resolver=WorkspaceResolver(base_dir=str(ws_root)),
        llm_provider=DeterministicTestLLMProvider(),
    )
    resp = await svc.execute_task(
        8,
        DeveloperRequest(
            task_type=TaskType.CODE_GEN,
            prompt="Change x to 2",
            mode=DeveloperMode.APPLY,
            target_files=["app.py"],
        ),
        user_id=2,
        user_role="viewer",
    )
    # Viewer's FastMCP server omits write_file so disk remains untouched and nothing is applied
    assert target.read_text(encoding="utf-8") == "x = 1\n"
    assert not any(p.applied for p in resp.proposed_patches)


@pytest.mark.asyncio
async def test_write_file_rejects_stale_hash_and_accepts_matching_hash(tmp_path: Path):
    proj = tmp_path / "project_9"
    proj.mkdir(parents=True)
    target = proj / "app.py"
    target.write_bytes(b"x = 1\n")
    valid_hash = hashlib.sha256(target.read_bytes()).hexdigest()

    gw = _gw_for_writes(proj)
    srv = create_developer_fastmcp_server(gw, trace_id="t-w", allow_writes=True)
    async with FastMCPClientAdapter(srv) as client:
        tools = {t["name"] for t in await client.list_tools()}
        assert "write_file" in tools

        # Missing expected_hash on existing file -> rejected
        missing = await client.execute_tool("write_file", {"path": "app.py", "content": "x = 2\n"}, "t-w")
        assert missing.status == ToolResponseStatus.ERROR

        # Stale/mismatched hash -> rejected
        stale = await client.execute_tool(
            "write_file",
            {"path": "app.py", "content": "x = 2\n", "expected_hash": "a" * 64},
            "t-w",
        )
        assert stale.status == ToolResponseStatus.ERROR

        # Valid hash -> succeeds
        ok = await client.execute_tool(
            "write_file",
            {"path": "app.py", "content": "x = 2\n", "expected_hash": valid_hash},
            "t-w",
        )
        assert ok.status == ToolResponseStatus.SUCCESS
        assert target.read_text(encoding="utf-8") == "x = 2\n"
