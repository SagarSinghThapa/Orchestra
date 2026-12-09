import contextvars
from typing import Any, Callable, Dict, Optional

from fastapi.responses import JSONResponse
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from jose import JWTError
from sqlalchemy.orm import Session

from app.auth.jwt import decode_token
from app.core.config import settings
from app.core.token_blocklist import TokenRevocationError, is_token_revoked
from app.database.connection import SessionLocal
from app.developer.logging import scrub_secrets
from app.developer.mcp.gateway import MCPGateway
from app.developer.mcp.servers.filesystem import (
    ListFilesTool,
    ReadFileTool,
    SearchFilesTool,
)
from app.developer.mcp.servers.git import GitDiffTool, GitLogTool, GitStatusTool
from app.developer.mcp.servers.repository import FileMetadataTool, RepoTreeTool, SearchCodeTool
from app.developer.schemas import ToolRequest, ToolResponseStatus
from app.developer.workspace import WorkspaceResolver
from app.models.project import Project
from app.models.user import User

MAX_MCP_HTTP_BODY_BYTES = 1024 * 1024  # 1 MB HTTP transport ceiling

_current_http_gateway: contextvars.ContextVar[Optional[MCPGateway]] = contextvars.ContextVar(
    "current_http_mcp_gateway", default=None
)
_current_http_trace_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_http_mcp_trace_id", default="fastmcp-http"
)


def create_http_fastmcp_server() -> FastMCP:
    """
    Creates the FastMCP server for authenticated Streamable HTTP transport.
    Network-accessible write_file is strictly disabled by default.
    Every tool call dispatches through the request-scoped MCPGateway bound
    after JWT, token revocation, project ownership, and RBAC checks.
    """
    mcp = FastMCP(name="orchestra-developer-http")

    async def _dispatch(tool_name: str, arguments: Dict[str, Any]) -> Any:
        gw = _current_http_gateway.get()
        if gw is None:
            raise ToolError("[E300] Unauthorized: no authenticated workspace gateway bound to request.")
        tid = _current_http_trace_id.get()
        res = await gw.dispatch(ToolRequest(tool_name=tool_name, arguments=arguments, request_id=tid))
        if res.status == ToolResponseStatus.ERROR:
            raise ToolError(f"[{res.error_code or 'E200'}] {scrub_secrets(str(res.result))}")
        return res.result

    @mcp.tool(name="read_file")
    async def read_file(path: str) -> str:
        return await _dispatch("read_file", {"path": path})

    @mcp.tool(name="list_files")
    async def list_files(path: str) -> list:
        return await _dispatch("list_files", {"path": path})

    @mcp.tool(name="search_files")
    async def search_files(pattern: str, path: str = "") -> list:
        args: Dict[str, Any] = {"pattern": pattern}
        if path:
            args["path"] = path
        return await _dispatch("search_files", args)

    @mcp.tool(name="repo_tree")
    async def repo_tree(path: str = "") -> str:
        return await _dispatch("repo_tree", {"path": path} if path else {})

    @mcp.tool(name="file_metadata")
    async def file_metadata(path: str) -> dict:
        return await _dispatch("file_metadata", {"path": path})

    @mcp.tool(name="search_code")
    async def search_code(pattern: str) -> list:
        return await _dispatch("search_code", {"pattern": pattern})

    @mcp.tool(name="git_status")
    async def git_status() -> str:
        return await _dispatch("git_status", {})

    @mcp.tool(name="git_diff")
    async def git_diff(file: Optional[str] = None, staged: bool = False) -> str:
        args: Dict[str, Any] = {"staged": staged}
        if file is not None:
            args["file"] = file
        return await _dispatch("git_diff", args)

    @mcp.tool(name="git_log")
    async def git_log(limit: int = 10) -> str:
        return await _dispatch("git_log", {"limit": limit})

    return mcp


class AuthenticatedFastMCPASGI:
    """
    ASGI security wrapper protecting the mounted FastMCP Streamable HTTP app.
    Enforces JWT auth, token revocation, origin validation, payload size limits,
    project ownership (IDOR defense), and per-request workspace/gateway binding.
    """

    def __init__(
        self,
        mcp_server: FastMCP,
        db_session_factory: Optional[Callable[[], Session]] = None,
        workspace_resolver: Optional[WorkspaceResolver] = None,
    ) -> None:
        self.mcp_server = mcp_server
        self.inner_app = mcp_server.http_app(path="/")
        self.db_session_factory = db_session_factory or SessionLocal
        self.workspace_resolver = workspace_resolver or WorkspaceResolver()

    @property
    def lifespan(self):
        return self.inner_app.lifespan

    @staticmethod
    def _parse_headers(scope: dict) -> Dict[str, str]:
        return {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }

    @staticmethod
    def _parse_cookies(cookie_header: str) -> Dict[str, str]:
        cookies: Dict[str, str] = {}
        for part in cookie_header.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                cookies[k.strip()] = v.strip()
        return cookies

    async def _send_json_error(self, scope, receive, send, status_code: int, detail: str) -> None:
        resp = JSONResponse(status_code=status_code, content={"detail": detail})
        await resp(scope, receive, send)

    def _build_read_only_gateway(self, workspace_root: str) -> MCPGateway:
        gw = MCPGateway(execution_timeout_seconds=30.0)
        for cls in (
            ReadFileTool,
            ListFilesTool,
            SearchFilesTool,
            RepoTreeTool,
            FileMetadataTool,
            SearchCodeTool,
            GitStatusTool,
            GitDiffTool,
            GitLogTool,
        ):
            gw.register_tool(cls(workspace_root))
        return gw

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.inner_app(scope, receive, send)
            return

        headers = self._parse_headers(scope)

        # 1. Payload size check
        content_len = headers.get("content-length")
        if content_len:
            try:
                if int(content_len) > MAX_MCP_HTTP_BODY_BYTES:
                    await self._send_json_error(scope, receive, send, 413, "MCP request payload exceeds maximum size.")
                    return
            except ValueError:
                await self._send_json_error(scope, receive, send, 400, "Invalid Content-Length header.")
                return

        # 2. Origin validation when Origin header is present
        origin = headers.get("origin")
        if origin and origin not in settings.cors_allowed_origins:
            await self._send_json_error(scope, receive, send, 403, "Untrusted Origin for MCP endpoint.")
            return

        # 3. Extract JWT (Bearer header or access_token cookie)
        raw_token: Optional[str] = None
        auth_header = headers.get("authorization")
        if auth_header:
            parts = auth_header.split()
            if len(parts) != 2 or parts[0].lower() != "bearer":
                await self._send_json_error(scope, receive, send, 401, "Could not validate credentials.")
                return
            raw_token = parts[1]
        elif "cookie" in headers:
            raw_token = self._parse_cookies(headers["cookie"]).get("access_token")

        if not raw_token:
            await self._send_json_error(scope, receive, send, 401, "Not authenticated.")
            return

        # 4. Decode JWT & check token revocation
        try:
            payload = decode_token(raw_token, expected_type="access")
            user_id = payload.get("sub")
            if user_id is None:
                await self._send_json_error(scope, receive, send, 401, "Invalid token subject.")
                return
            jti = payload.get("jti")
            if jti and await is_token_revoked(jti):
                await self._send_json_error(scope, receive, send, 401, "Token has been revoked.")
                return
        except (JWTError, TokenRevocationError):
            await self._send_json_error(scope, receive, send, 401, "Could not validate credentials.")
            return

        # 5. Require X-Project-ID and verify user + project ownership
        raw_proj = headers.get("x-project-id")
        if not raw_proj:
            await self._send_json_error(scope, receive, send, 400, "X-Project-ID header is required.")
            return
        try:
            project_id = int(raw_proj)
        except ValueError:
            await self._send_json_error(scope, receive, send, 400, "Invalid X-Project-ID header.")
            return

        db = self.db_session_factory()
        try:
            user = db.query(User).filter(User.id == int(user_id)).first()
            if not user:
                await self._send_json_error(scope, receive, send, 401, "User not found.")
                return
            project = (
                db.query(Project)
                .filter(Project.id == project_id, Project.owner_id == user.id)
                .first()
            )
            if not project:
                await self._send_json_error(scope, receive, send, 404, "Project not found.")
                return
        finally:
            db.close()

        # 6. Bind request-scoped read-only workspace gateway
        ws_root = str(self.workspace_resolver.ensure_workspace(project_id))
        gw = self._build_read_only_gateway(ws_root)
        gw_token = _current_http_gateway.set(gw)
        tid_token = _current_http_trace_id.set(headers.get("x-request-id", f"mcp-http-{project_id}"))
        try:
            await self.inner_app(scope, receive, send)
        finally:
            _current_http_gateway.reset(gw_token)
            _current_http_trace_id.reset(tid_token)
