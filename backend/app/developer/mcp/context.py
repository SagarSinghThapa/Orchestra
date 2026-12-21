import asyncio
from dataclasses import dataclass, field
from typing import Dict, Optional

from app.developer.budget import LLMCallBudget
from app.developer.mcp.gateway import MCPGateway
from app.developer.schemas import DeveloperMode


@dataclass(frozen=True)
class RequestExecutionContext:
    """
    Immutable, request-scoped execution context isolating user identity,
    project tenancy, workspace root, RBAC permissions, and execution budgets.
    Never derived from LLM or untrusted client flags.
    """
    trace_id: str
    user_id: Optional[int]
    user_role: str
    project_id: int
    workspace_root: str
    mode: DeveloperMode
    llm_budget: LLMCallBudget
    gateway: MCPGateway
    expected_file_hashes: Optional[Dict[str, str]] = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def is_write_authorized(self) -> bool:
        """
        Derives write authorization strictly from trusted server-side state:
        explicit APPLY mode AND non-viewer RBAC role.
        """
        role_norm = (self.user_role or "").strip().lower()
        return self.mode == DeveloperMode.APPLY and role_norm not in ("viewer", "")
