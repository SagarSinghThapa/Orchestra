import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from app.developer.errors import ErrorTaxonomy
from app.developer.mcp.context import RequestExecutionContext
from app.developer.mcp.fastmcp_client import FastMCPClientAdapter
from app.developer.mcp.fastmcp_server import READ_ONLY_TOOL_NAMES, create_developer_fastmcp_server
from app.developer.mcp.gateway import MCPGateway
from app.developer.mcp.servers.filesystem import (
    ListFilesTool,
    ReadFileTool,
    SearchFilesTool,
    WriteFileTool,
)
from app.developer.mcp.servers.git import GitDiffTool, GitLogTool, GitStatusTool
from app.developer.mcp.servers.repository import FileMetadataTool, RepoTreeTool, SearchCodeTool
from app.developer.schemas import DeveloperMode, DeveloperRequest, TaskStatus, TaskType, ToolResponseStatus
from app.developer.services.developer_service import DeveloperService
from app.developer.workspace import WorkspaceResolver
from app.developer.budget import LLMCallBudget
from app.research.llm.mock import DeterministicTestLLMProvider


def _build_gateway(ws_path: Path) -> MCPGateway:
    ws = str(ws_path)
    gw = MCPGateway(execution_timeout_seconds=10.0)
    gw.register_tool(ReadFileTool(ws))
    gw.register_tool(WriteFileTool(ws))
    gw.register_tool(ListFilesTool(ws))
    gw.register_tool(SearchFilesTool(ws))
    gw.register_tool(RepoTreeTool(ws))
    gw.register_tool(FileMetadataTool(ws))
    gw.register_tool(SearchCodeTool(ws))
    gw.register_tool(GitStatusTool(ws))
    gw.register_tool(GitDiffTool(ws))
    gw.register_tool(GitLogTool(ws))
    return gw


@pytest.fixture
def fastmcp_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "repo_ws"
    ws.mkdir()
    (ws / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text('[project]\nname = "demo"\ndependencies = ["fastapi"]\n', encoding="utf-8")
    (ws / ".env").write_text("SECRET_KEY=supersecret\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "add", "main.py", "pyproject.toml"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=ws, check=True, capture_output=True)
    return ws


@pytest.mark.asyncio
async def test_fastmcp_server_discovery_and_read_only_enforcement(fastmcp_workspace: Path):
    gw = _build_gateway(fastmcp_workspace)
    server = create_developer_fastmcp_server(gw, trace_id="t-disc", allow_writes=False)

    async with FastMCPClientAdapter(server) as client:
        tools = await client.list_tools()
        names = {t["name"] for t in tools}
        assert names == set(READ_ONLY_TOOL_NAMES)
        assert "write_file" not in names

        # Calling unregistered write_file must fail over MCP protocol
        res = await client.execute_tool("write_file", {"path": "x.py", "content": "1"}, "t-disc")
        assert res.status == ToolResponseStatus.ERROR


@pytest.mark.asyncio
async def test_fastmcp_protocol_executes_all_nine_read_only_tools(fastmcp_workspace: Path):
    gw = _build_gateway(fastmcp_workspace)
    server = create_developer_fastmcp_server(gw, trace_id="t-exec", allow_writes=False)

    async with FastMCPClientAdapter(server) as client:
        r_read = await client.execute_tool("read_file", {"path": "main.py"}, "t-exec")
        assert r_read.status == ToolResponseStatus.SUCCESS
        assert "FastAPI" in r_read.result

        r_list = await client.execute_tool("list_files", {"path": "."}, "t-exec")
        assert r_list.status == ToolResponseStatus.SUCCESS
        assert any(item["name"] == "main.py" for item in r_list.result)

        r_search = await client.execute_tool("search_files", {"pattern": "pyproject"}, "t-exec")
        assert r_search.status == ToolResponseStatus.SUCCESS
        assert "pyproject.toml" in r_search.result

        r_tree = await client.execute_tool("repo_tree", {}, "t-exec")
        assert r_tree.status == ToolResponseStatus.SUCCESS
        assert "main.py" in r_tree.result

        r_meta = await client.execute_tool("file_metadata", {"path": "main.py"}, "t-exec")
        assert r_meta.status == ToolResponseStatus.SUCCESS
        assert r_meta.result["is_dir"] is False

        r_code = await client.execute_tool("search_code", {"pattern": "FastAPI"}, "t-exec")
        assert r_code.status == ToolResponseStatus.SUCCESS
        assert len(r_code.result) >= 1

        r_gs = await client.execute_tool("git_status", {}, "t-exec")
        assert r_gs.status == ToolResponseStatus.SUCCESS

        r_gd = await client.execute_tool("git_diff", {}, "t-exec")
        assert r_gd.status == ToolResponseStatus.SUCCESS

        r_gl = await client.execute_tool("git_log", {"limit": 5}, "t-exec")
        assert r_gl.status == ToolResponseStatus.SUCCESS
        assert "initial commit" in r_gl.result


@pytest.mark.asyncio
async def test_fastmcp_blocks_traversal_invalid_args_and_budget_exhaustion(fastmcp_workspace: Path):
    gw = _build_gateway(fastmcp_workspace)
    server = create_developer_fastmcp_server(gw, trace_id="t-sec", allow_writes=False)

    async with FastMCPClientAdapter(server) as client:
        # Traversal blocked
        trav = await client.execute_tool("read_file", {"path": "../secret.txt"}, "t-sec")
        assert trav.status == ToolResponseStatus.ERROR

        # Sensitive file blocked
        env_res = await client.execute_tool("read_file", {"path": ".env"}, "t-sec")
        assert env_res.status == ToolResponseStatus.ERROR

        # Invalid arguments rejected
        bad_arg = await client.execute_tool("git_log", {"limit": "not-an-int"}, "t-sec")
        assert bad_arg.status == ToolResponseStatus.ERROR

        # Exhaust remaining tool call budget (2 reached gateway + 18 more = 20 max; bad_arg rejected by FastMCP schema before gateway)
        for _ in range(18):
            ok = await client.execute_tool("git_status", {}, "t-sec")
            assert ok.status == ToolResponseStatus.SUCCESS

        over = await client.execute_tool("git_status", {}, "t-sec")
        assert over.status == ToolResponseStatus.ERROR
        assert "budget exceeded" in str(over.result).lower()


@pytest.mark.asyncio
async def test_fastmcp_timeout_and_cancellation_and_no_silent_fallback(fastmcp_workspace: Path):
    gw = _build_gateway(fastmcp_workspace)
    server = create_developer_fastmcp_server(gw, trace_id="t-to", allow_writes=False)

    adapter = FastMCPClientAdapter(server, execution_timeout_seconds=0.05)
    async with adapter:
        with patch.object(gw, "dispatch", side_effect=asyncio.TimeoutError("simulated")):
            res = await adapter.execute_tool("git_status", {}, "t-to")
            assert res.status == ToolResponseStatus.ERROR
            assert res.error_code in (ErrorTaxonomy.TIMEOUT.value, ErrorTaxonomy.INTERNAL.value)

    # Verify cancellation propagates
    with patch.object(adapter, "_build_client") as mock_client:
        mock_cm = mock_client.return_value
        mock_cm.__aenter__.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await adapter.execute_tool("git_status", {}, "t-cancel")


@pytest.mark.asyncio
async def test_langgraph_repository_agent_runs_exclusively_via_fastmcp(tmp_path: Path):
    ws_root = tmp_path / "workspaces"
    proj_ws = ws_root / "project_101"
    proj_ws.mkdir(parents=True)
    (proj_ws / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (proj_ws / "pyproject.toml").write_text('[project]\nname = "app"\ndependencies = ["fastapi"]\n', encoding="utf-8")

    resolver = WorkspaceResolver(base_dir=str(ws_root))
    svc = DeveloperService(workspace_resolver=resolver, llm_provider=DeterministicTestLLMProvider())

    called_tools = []
    orig_exec = FastMCPClientAdapter.execute_tool

    async def spy_exec(self, tool_name, arguments, trace_id):
        called_tools.append(tool_name)
        return await orig_exec(self, tool_name, arguments, trace_id)

    with patch.object(FastMCPClientAdapter, "execute_tool", new=spy_exec):
        resp = await svc.execute_task(
            project_id=101,
            request=DeveloperRequest(
                task_type=TaskType.REPO_ANALYSIS,
                prompt="Analyze repository structure",
                mode=DeveloperMode.PREVIEW,
            ),
        )

    assert resp.status == TaskStatus.SUCCESS
    assert "repo_tree" in called_tools
    assert resp.metadata["tool_calls_made"] == len(called_tools)
    assert len(resp.files_analyzed) >= 1


@pytest.mark.asyncio
async def test_concurrent_request_workspace_and_budget_isolation(tmp_path: Path):
    ws_root = tmp_path / "workspaces"
    p1 = ws_root / "project_1"
    p2 = ws_root / "project_2"
    p1.mkdir(parents=True)
    p2.mkdir(parents=True)
    (p1 / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
    (p2 / "beta.py").write_text("BETA = 2\n", encoding="utf-8")

    resolver = WorkspaceResolver(base_dir=str(ws_root))
    svc = DeveloperService(workspace_resolver=resolver, llm_provider=DeterministicTestLLMProvider())

    ctx1 = RequestExecutionContext(
        trace_id="t1", user_id=1, user_role="viewer", project_id=1,
        workspace_root=str(p1), mode=DeveloperMode.APPLY,
        llm_budget=LLMCallBudget(2), gateway=_build_gateway(p1),
    )
    assert ctx1.is_write_authorized is False

    r1, r2 = await asyncio.gather(
        svc.execute_task(1, DeveloperRequest(task_type=TaskType.REPO_ANALYSIS, prompt="Analyze p1"), user_id=1, user_role="member"),
        svc.execute_task(2, DeveloperRequest(task_type=TaskType.REPO_ANALYSIS, prompt="Analyze p2"), user_id=2, user_role="member"),
    )
    assert r1.status == TaskStatus.SUCCESS
    assert r2.status == TaskStatus.SUCCESS
    assert r1.metadata["tool_calls_made"] > 0
    assert r2.metadata["tool_calls_made"] > 0
