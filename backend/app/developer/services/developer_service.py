import asyncio
import logging
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Awaitable, Callable, Optional
from sqlalchemy.orm import Session

from app.core.config import settings
from app.developer.workspace import WorkspaceResolver
from app.developer.mcp.gateway import MCPGateway
from app.developer.mcp.servers.filesystem import (
    ReadFileTool,
    WriteFileTool,
    ListFilesTool,
    SearchFilesTool,
)
from app.developer.mcp.servers.repository import (
    RepoTreeTool,
    FileMetadataTool,
    SearchCodeTool,
)
from app.developer.mcp.servers.git import (
    GitStatusTool,
    GitDiffTool,
    GitLogTool,
)
from app.developer.mcp.utils.sandbox import resolve_safe_path
from app.developer.graph.graph import compile_developer_subgraph
from app.developer.budget import LLMCallBudget
from app.developer.schemas import (
    DeveloperRequest,
    DeveloperResponse,
    DeveloperMode,
    READ_ONLY_OPERATIONS,
    TaskStatus,
)
from app.developer.errors import TimeoutError
from app.developer.services.repository_ingestion_service import RepositoryIngestionService
from app.developer.url_validation import extract_github_url_from_prompt
from app.research.llm.base import LLMProvider
from app.research.llm.provider import get_llm_provider

logger = logging.getLogger("developer-service")


class DeveloperService:
    """
    Orchestration facade for Developer Intelligence tasks.
    Uses immutable repository snapshots for read-only analysis when connected,
    keeps writable workspaces separate, and enforces a global 45.0s deadline.
    """

    def __init__(
        self,
        db: Optional[Session] = None,
        workspace_resolver: Optional[WorkspaceResolver] = None,
        llm_provider: Optional[LLMProvider] = None,
        timeout_seconds: float = 45.0,
    ):
        self.db = db
        self.workspace_resolver = workspace_resolver or WorkspaceResolver()
        self.timeout_seconds = timeout_seconds
        if llm_provider is not None:
            self.llm_provider = llm_provider
        else:
            try:
                self.llm_provider = get_llm_provider()
            except Exception:
                self.llm_provider = None

    async def execute_task(
        self,
        project_id: int,
        request: DeveloperRequest,
        trace_id: Optional[str] = None,
        status_callback: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> DeveloperResponse:
        tid = trace_id or f"trace-dev-{uuid.uuid4().hex[:8]}"
        logger.info(
            f"Starting developer task ({request.task_type.value}) for project {project_id} in {request.mode.value} mode",
            extra={"trace_id": tid},
        )

        is_read_only_op = request.task_type in READ_ONLY_OPERATIONS
        workspace_root = self.workspace_resolver.ensure_workspace(project_id)
        ws_str = str(workspace_root)

        repo_lease_ctx = (
            RepositoryIngestionService(self.db).active_snapshot_lease(project_id)
            if (self.db is not None and is_read_only_op)
            else nullcontext(None)
        )

        with repo_lease_ctx as connected_repo:
            repo_meta = None
            tool_root = ws_str
            if connected_repo is not None and connected_repo.active_snapshot_path:
                tool_root = connected_repo.active_snapshot_path
                repo_meta = {
                    "repo_url": connected_repo.repo_url,
                    "owner": connected_repo.owner,
                    "name": connected_repo.name,
                    "branch": connected_repo.selected_ref or connected_repo.default_branch,
                    "commit_sha": connected_repo.active_commit_sha,
                    "status": connected_repo.status,
                    "file_count": connected_repo.active_file_count,
                }
            elif is_read_only_op:
                # Check if workspace has any non-hidden files; if empty, fail honestly with actionable error
                has_local_files = any(
                    not p.name.startswith(".") for p in Path(ws_str).iterdir()
                ) if Path(ws_str).is_dir() else False
                if not has_local_files:
                    detected_url = extract_github_url_from_prompt(request.prompt)
                    hint = (
                        f" Detected GitHub URL '{detected_url}' — connect it explicitly in Repository Intelligence before analyzing."
                        if detected_url
                        else " Connect a public GitHub repository in Repository Intelligence first."
                    )
                    return DeveloperResponse(
                        status=TaskStatus.ERROR,
                        task_type=request.task_type,
                        mode=DeveloperMode.PREVIEW,
                        summary=f"No repository or workspace files are available for project {project_id}.{hint}",
                        files_analyzed=[],
                        files_changed=[],
                        proposed_patches=[],
                        documentation=None,
                        repository=None,
                        analysis=None,
                        source_references=[],
                        limitations=["No connected repository snapshot or local workspace files."],
                        warnings=["Action required: Connect a public GitHub repository to this project."],
                        tool_events=[],
                        metadata={"tool_calls_made": 0, "files_read_count": 0},
                    )

            if request.target_files:
                for target_path in request.target_files:
                    resolve_safe_path(tool_root, target_path)

            gateway = MCPGateway(execution_timeout_seconds=30.0)
            if is_read_only_op:
                gateway.max_tool_calls = 25
                gateway.max_files_read = 15
            gateway.register_tool(ReadFileTool(tool_root))
            gateway.register_tool(ListFilesTool(tool_root))
            gateway.register_tool(SearchFilesTool(tool_root))
            gateway.register_tool(RepoTreeTool(tool_root))
            gateway.register_tool(FileMetadataTool(tool_root))
            gateway.register_tool(SearchCodeTool(tool_root))
            if not is_read_only_op:
                gateway.register_tool(WriteFileTool(tool_root))
                gateway.register_tool(GitStatusTool(tool_root))
                gateway.register_tool(GitDiffTool(tool_root))
                gateway.register_tool(GitLogTool(tool_root))

            budget = LLMCallBudget(max_calls=2)
            graph = compile_developer_subgraph(
                mcp_gateway=gateway,
                llm_provider=self.llm_provider,
                call_budget=budget,
            )

            initial_input = {
                "input_payload": request,
                "trace_id": tid,
                "workspace_root": tool_root,
                "mode": DeveloperMode.PREVIEW.value if is_read_only_op else request.mode.value,
                "prompt": request.prompt,
                "target_files": request.target_files,
                "expected_file_hashes": request.expected_file_hashes,
                "context_hints": request.context_hints,
                "params": {"repository_meta": repo_meta} if repo_meta else None,
                "llm_calls_made": 0,
                "tool_calls_made": 0,
                "files_read_count": 0,
            }

            effective_timeout = (
                max(self.timeout_seconds, getattr(settings, "repo_analysis_llm_timeout_seconds", 45.0) + 15.0)
                if is_read_only_op
                else self.timeout_seconds
            )
            try:
                async with asyncio.timeout(effective_timeout):
                    if status_callback:
                        await status_callback("Resolving repository snapshot...")
                        state_result = dict(initial_input)
                        async for chunk in graph.astream(initial_input):
                            for node_name, updates in chunk.items():
                                if updates and isinstance(updates, dict):
                                    state_result.update(updates)
                                if node_name == "validate":
                                    await status_callback("Inspecting repository structure & symbols...")
                                elif node_name in ("repository_agent", "coding_agent", "documentation_agent"):
                                    await status_callback(
                                        "Generating AI analysis & validating references..." if is_read_only_op else "Generating patch..."
                                    )
                                elif node_name in ("format_result", "format_error"):
                                    await status_callback("Saving conversation...")
                    else:
                        state_result = await graph.ainvoke(initial_input)
            except asyncio.TimeoutError as exc:
                logger.error(
                    f"Developer task timed out after {effective_timeout}s for project {project_id}",
                    extra={"trace_id": tid},
                )
                raise TimeoutError(f"Developer task timed out after {effective_timeout}s") from exc

            dev_response = state_result.get("developer_response")
            if isinstance(dev_response, DeveloperResponse):
                return dev_response

            output = state_result.get("output_payload")
            if isinstance(output, DeveloperResponse):
                return output

            return DeveloperResponse(
                status=TaskStatus.ERROR,
                task_type=request.task_type,
                mode=request.mode,
                summary="Developer task did not produce a structured response.",
                files_analyzed=list(gateway.files_read),
                files_changed=[],
                proposed_patches=[],
                documentation=None,
                repository=repo_meta,
                warnings=["Missing developer_response from subgraph."],
                tool_events=gateway.events,
                metadata={
                    "tool_calls_made": gateway.tool_calls_count,
                    "files_read_count": len(gateway.files_read),
                    "cumulative_read_bytes": gateway.cumulative_read_bytes,
                },
            )
