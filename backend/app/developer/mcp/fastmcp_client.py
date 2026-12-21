import asyncio
import json
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from app.developer.errors import ErrorTaxonomy
from app.developer.logging import StructuredLogger, scrub_secrets
from app.developer.schemas import ToolResponse, ToolResponseStatus


@runtime_checkable
class ToolExecutor(Protocol):
    """
    Protocol decoupling LangGraph developer agents from the underlying
    tool transport (in-process FastMCP, Streamable HTTP FastMCP, or legacy gateway).
    """

    async def list_tools(self) -> List[Dict[str, Any]]:
        ...

    async def execute_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        trace_id: str,
    ) -> ToolResponse:
        ...


class FastMCPClientAdapter:
    """
    Protocol-level FastMCP client adapter for LangGraph developer agents.
    Connects to a genuine FastMCP server via fastmcp.Client, performs MCP
    handshake & tool discovery, enforces bounded timeouts and cancellation,
    and never silently falls back to direct internal gateway execution.
    """

    def __init__(
        self,
        target: FastMCP | str,
        execution_timeout_seconds: float = 30.0,
        auth: Optional[str] = None,
    ) -> None:
        self._target = target
        self.execution_timeout_seconds = execution_timeout_seconds
        self._auth = auth
        self.logger = StructuredLogger("fastmcp-client-adapter")
        self.discovered_tools: List[Dict[str, Any]] = []
        self.call_count: int = 0
        self._client: Optional[Client] = None

    def _build_client(self) -> Client:
        if self._auth is not None:
            return Client(self._target, auth=self._auth, timeout=self.execution_timeout_seconds)
        return Client(self._target, timeout=self.execution_timeout_seconds)

    async def __aenter__(self) -> "FastMCPClientAdapter":
        self._client = self._build_client()
        await self._client.__aenter__()
        await self.list_tools()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._client is not None:
            try:
                await self._client.__aexit__(exc_type, exc_val, exc_tb)
            finally:
                self._client = None

    async def list_tools(self) -> List[Dict[str, Any]]:
        """Performs MCP tool discovery over the active FastMCP session."""
        async def _discover(client: Client) -> List[Dict[str, Any]]:
            tools = await asyncio.wait_for(
                client.list_tools(),
                timeout=self.execution_timeout_seconds,
            )
            discovered = [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "inputSchema": t.inputSchema,
                }
                for t in tools
            ]
            self.discovered_tools = discovered
            return discovered

        if self._client is not None:
            return await _discover(self._client)

        async with self._build_client() as client:
            return await _discover(client)

    @staticmethod
    def _extract_result(raw_result: Any) -> Any:
        if hasattr(raw_result, "data") and raw_result.data is not None:
            return raw_result.data
        content = getattr(raw_result, "content", None)
        if content:
            texts = [getattr(c, "text", None) for c in content if getattr(c, "text", None) is not None]
            if len(texts) == 1:
                text = texts[0]
                try:
                    return json.loads(text)
                except Exception:
                    return text
            if texts:
                return "\n".join(texts)
        return raw_result

    async def execute_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        trace_id: str,
    ) -> ToolResponse:
        """
        Executes a tool strictly over the MCP protocol.
        Never falls back to direct MCPGateway dispatch on protocol failure.
        """
        self.call_count += 1
        self.logger.info(f"FastMCP call_tool: {tool_name}", trace_id=trace_id)

        async def _invoke(client: Client) -> ToolResponse:
            raw_res = await asyncio.wait_for(
                client.call_tool(tool_name, arguments or {}, raise_on_error=False),
                timeout=self.execution_timeout_seconds,
            )
            is_err = bool(getattr(raw_res, "is_error", False))
            extracted = self._extract_result(raw_res)
            if is_err:
                clean_err = scrub_secrets(str(extracted))
                error_code = ErrorTaxonomy.INTERNAL.value
                for code in ErrorTaxonomy:
                    if f"[{code.value}]" in clean_err:
                        error_code = code.value
                        break
                return ToolResponse(
                    status=ToolResponseStatus.ERROR,
                    error_code=error_code,
                    result=clean_err,
                )
            return ToolResponse(
                status=ToolResponseStatus.SUCCESS,
                result=extracted,
            )

        try:
            if self._client is not None:
                return await _invoke(self._client)
            async with self._build_client() as client:
                return await _invoke(client)
        except asyncio.CancelledError:
            self.logger.warn(f"FastMCP tool call cancelled: {tool_name}", trace_id=trace_id)
            raise
        except asyncio.TimeoutError:
            self.logger.error(f"FastMCP tool call timed out: {tool_name}", trace_id=trace_id)
            return ToolResponse(
                status=ToolResponseStatus.ERROR,
                error_code=ErrorTaxonomy.TIMEOUT.value,
                result=f"Tool execution '{tool_name}' timed out after {self.execution_timeout_seconds}s.",
            )
        except ToolError as exc:
            clean_err = scrub_secrets(str(exc))
            return ToolResponse(
                status=ToolResponseStatus.ERROR,
                error_code=ErrorTaxonomy.VALIDATION_INPUT.value,
                result=clean_err,
            )
        except Exception as exc:
            clean_err = scrub_secrets(str(exc))
            self.logger.error(f"FastMCP protocol error on {tool_name}: {clean_err}", trace_id=trace_id)
            return ToolResponse(
                status=ToolResponseStatus.ERROR,
                error_code=ErrorTaxonomy.INTERNAL.value,
                result=f"MCP protocol error: {clean_err}",
            )
