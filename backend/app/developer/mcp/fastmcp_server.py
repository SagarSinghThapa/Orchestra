from typing import Any, Dict, List, Optional

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from app.developer.mcp.gateway import MCPGateway
from app.developer.schemas import ToolRequest, ToolResponseStatus


READ_ONLY_TOOL_NAMES = (
    "read_file",
    "list_files",
    "search_files",
    "repo_tree",
    "file_metadata",
    "search_code",
    "git_status",
    "git_diff",
    "git_log",
)


def create_developer_fastmcp_server(
    gateway: MCPGateway,
    trace_id: str = "fastmcp-trace",
    allow_writes: bool = False,
    server_name: str = "orchestra-developer-tools",
) -> FastMCP:
    """
    Creates a genuine FastMCP server wrapping the request-scoped MCPGateway.

    In Wave 5.1 (allow_writes=False), ONLY the 9 read-only tools are registered.
    All tool calls delegate downward to gateway.dispatch(ToolRequest) so existing
    JSON Schema validation, path-traversal sandboxing, payload limits, timeouts,
    and execution budgets are preserved without duplicating business logic.
    """
    mcp = FastMCP(name=server_name)

    async def _dispatch(tool_name: str, arguments: Dict[str, Any]) -> Any:
        req = ToolRequest(
            tool_name=tool_name,
            arguments=arguments,
            request_id=trace_id,
        )
        res = await gateway.dispatch(req)
        if res.status == ToolResponseStatus.ERROR:
            code = res.error_code or "E200"
            raise ToolError(f"[{code}] {res.result}")
        return res.result

    @mcp.tool(
        name="read_file",
        description="Reads the contents of a file safely with size and binary checks.",
    )
    async def read_file(path: str) -> str:
        return await _dispatch("read_file", {"path": path})

    @mcp.tool(
        name="list_files",
        description="Lists files in a directory up to the maximum entry limit.",
    )
    async def list_files(path: str) -> List[Dict[str, Any]]:
        return await _dispatch("list_files", {"path": path})

    @mcp.tool(
        name="search_files",
        description="Searches for files by name with depth and result limits.",
    )
    async def search_files(pattern: str, path: str = "") -> List[str]:
        args: Dict[str, Any] = {"pattern": pattern}
        if path:
            args["path"] = path
        return await _dispatch("search_files", args)

    @mcp.tool(
        name="repo_tree",
        description="Generates a tree view of the repository directory with depth and line bounds.",
    )
    async def repo_tree(path: str = "") -> str:
        args: Dict[str, Any] = {}
        if path:
            args["path"] = path
        return await _dispatch("repo_tree", args)

    @mcp.tool(
        name="file_metadata",
        description="Gets metadata for a specific file safely.",
    )
    async def file_metadata(path: str) -> Dict[str, Any]:
        return await _dispatch("file_metadata", {"path": path})

    @mcp.tool(
        name="search_code",
        description="Regex search across repository files with ReDoS and match limits.",
    )
    async def search_code(pattern: str) -> List[Dict[str, Any]]:
        return await _dispatch("search_code", {"pattern": pattern})

    @mcp.tool(
        name="git_status",
        description="Gets the current git status (short format).",
    )
    async def git_status() -> str:
        return await _dispatch("git_status", {})

    @mcp.tool(
        name="git_diff",
        description="Gets the git diff with argument injection and external execution protection.",
    )
    async def git_diff(file: Optional[str] = None, staged: bool = False) -> str:
        args: Dict[str, Any] = {"staged": staged}
        if file is not None:
            args["file"] = file
        return await _dispatch("git_diff", args)

    @mcp.tool(
        name="git_log",
        description="Gets recent git commit log with bounded limit.",
    )
    async def git_log(limit: int = 10) -> str:
        return await _dispatch("git_log", {"limit": limit})

    if allow_writes:
        @mcp.tool(
            name="write_file",
            description="Writes content to a file atomically with size limits and optimistic concurrency hash checks.",
        )
        async def write_file(
            path: str,
            content: str,
            expected_hash: Optional[str] = None,
        ) -> Dict[str, Any]:
            args: Dict[str, Any] = {"path": path, "content": content}
            if expected_hash is not None:
                args["expected_hash"] = expected_hash
            return await _dispatch("write_file", args)

    return mcp
