# GSD Implementation Plan — Wave 5: FastMCP Protocol Integration, Agent Tool Execution & Workflow Reliability

> **Status:** REFINED PLAN — AWAITING EXPLICIT APPROVAL FOR WAVE 5.1  
> **Repository:** `Multi-Agent-AI-Research-system`  
> **Target Branch:** Dedicated feature branch `feat/wave5-fastmcp-integration` (branched from `develop`; never commit/merge directly to `develop` or `main`, and do not deploy to Azure without separate approval)

---

## 1. Revised Wave Structure

### Wave 5.1 — FastMCP Protocol Core (First Milestone)
* **Scope:**
  * **WP01:** Dependency compatibility & exact reproducible pinning (`fastmcp==3.4.13`).
  * **WP02:** Genuine `FastMCP` server (`create_developer_fastmcp_server`) exposing **only the 9 read-only tools** (`read_file`, `list_files`, `search_files`, `repo_tree`, `file_metadata`, `search_code`, `git_status`, `git_diff`, `git_log`). **No `write_file` exposure** and **no public HTTP mount** in Wave 5.1.
  * **WP03:** `FastMCPClientAdapter` + LangGraph `DeveloperSubgraph` integration (`RepositoryAgent`, `CodingAgent` preview-only reads, `DocumentationAgent` reads), using in-process `fastmcp.Client` protocol transport.
  * **Protocol-Level & Targeted Regression Tests:** Real MCP `initialize`, `list_tools`, `call_tool`, invalid-argument rejection, timeout/cancellation, session cleanup, plus end-to-end flow:
    `LangGraph RepositoryAgent -> FastMCPClientAdapter -> genuine MCP protocol -> FastMCP server -> existing MCPGateway -> sandboxed repository tool -> structured response`

### Wave 5.2 — Agent Reliability, Controlled Writes & Evaluation
* **Scope:**
  * **WP04:** Deterministic `GraphAuditor` utility verifying all 3 compiled LangGraph workflows (`Orchestrator`, `ResearchSubgraph`, `DeveloperSubgraph`) with explicit bounded-cycle contracts.
  * **WP05:** Deterministic multi-turn FastMCP evaluation harness (`fastmcp_multiturn_v1.json`, `FastMCPMultiTurnEvaluator`) using `DeterministicTestLLMProvider` (zero external paid LLM calls) while executing genuine FastMCP protocol calls.
  * **Controlled Write Operations (`write_file`):** Exposed only after explicit Wave 5.2 approval and security sign-off, gated by server-side JWT, RBAC (`role != viewer`), project ownership, explicit `mode="apply"` approval, and `expected_file_hashes` SHA-256 verification.
  * **Comprehensive Regression Testing:** Full 662-test backend suite + evaluation suites.

### Wave 5.3 — Production Readiness & Authenticated Network Transport
* **Scope:**
  * **Authenticated Streamable HTTP Transport:** Mount `mcp.http_app()` behind FastAPI ASGI lifespan composition with per-request JWT auth, project ownership, RBAC, session isolation, token revocation, origin validation, payload caps, rate limiting, and secret redaction.
  * **Verification & Packaging:** Independent ASGI/HTTP MCP endpoint security tests, multi-stage `Dockerfile.backend` build verification, and deployment readiness checklist.
  * **Azure Deployment:** Deferred; executed only after separate explicit approval.

---

## 2. Architecture Diagram (Circular-Integration-Safe)

```mermaid
flowchart LR
    LG["LangGraph DeveloperSubgraph<br/>(RepositoryAgent / CodingAgent / DocumentationAgent)"]
    FCA["FastMCPClientAdapter<br/>(fastmcp.Client: initialize, list_tools, call_tool)"]
    FMS["FastMCP Server<br/>(app/developer/mcp/fastmcp_server.py)<br/>9 RO Tools in W5.1 | Gated write_file in W5.2"]
    GW["Existing MCPGateway<br/>(Allowlist, JSON Schema, Budgets, Timeouts, Scrubbing)"]
    BT["Existing BaseTool Implementations<br/>(ReadFileTool, RepoTreeTool, GitStatusTool, etc.)"]
    SB["Sandbox & Workspace<br/>(resolve_safe_path, SHA-256, Git env isolation)"]

    LG -->|"ToolExecutor Protocol"| FCA
    FCA <-->|"Genuine MCP Protocol<br/>(In-Process in W5.1 / Auth Streamable HTTP in W5.3)"| FMS
    FMS -->|"Delegates via RequestContext"| GW
    GW -->|"Validated Dispatch"| BT
    BT -->|"Enforces Boundaries"| SB
```

**Anti-Circular Boundary Rules:**
1. Agents depend on a narrow `ToolExecutor` protocol (`list_tools()`, `execute_tool(name, args, trace_id)`), implemented by `FastMCPClientAdapter` when executing over FastMCP.
2. `FastMCP` server tools delegate **downward** to the request-scoped `MCPGateway.dispatch(ToolRequest)` and existing `BaseTool` instances.
3. `MCPGateway` **never** calls `FastMCPClientAdapter` or `fastmcp.Client`.
4. **No Silent Fallback:** If `FastMCPClientAdapter` fails handshake, discovery, or protocol dispatch, it raises a structured `DeveloperBaseException` / `InternalError`—never silently falling back to direct `MCPGateway` calls.

---

## 3. Dependency Compatibility Strategy (WP01)

* **Verified Current Environment (`.venv` & `Dockerfile.backend`):**
  * Python `3.13.3` (`python:3.13-slim`)
  * `fastapi==0.139.2` (`>=0.115.0`)
  * `starlette==1.3.1`
  * `pydantic==2.13.4` (`>=2.10.0`)
  * `anyio==4.12.1` (`>=4.0.0`)
  * `httpx==0.28.1` (`>=0.27.0`)
  * `langgraph==1.2.11` (`>=1.2.0`)
* **Selected Exact Pin:** `fastmcp==3.4.13` (released Dec 4, 2026; targets Python `>=3.11`, Pydantic `>=2.12.0`, `mcp-types>=2.0.0,<3.0.0`, `anyio`, `httpx`).
* **Reproducible Resolution Gate (First step of Wave 5.1):**
  1. Run a dry-run resolution check (`pip install --dry-run fastmcp==3.4.13` or `uv pip compile`) in an isolated check before committing `pyproject.toml`.
  2. Confirm `fastapi`, `starlette`, `pydantic`, `anyio`, `httpx`, and `langgraph` require **zero unrelated upgrades**.
  3. If `3.4.13` introduces any unexpected transitive conflict with `starlette==1.3.1` or `fastapi==0.139.2`, fall back to `fastmcp==2.14.7` (also verified against `pydantic>=2.10`, `anyio>=4.0`, `httpx>=0.27`) and record the exact resolved lock output.

---

## 4. Request-Scoped Execution Context Design

Every developer agent request constructs an immutable-identity `RequestExecutionContext` (stored in request-local scope / Python `contextvars.ContextVar`, never module globals):

| Field | Source | Isolation Guarantee |
| :--- | :--- | :--- |
| `user_id` & `user_role` | Trusted FastAPI JWT (`get_current_user`) | Cannot be overridden by LLM or prompt |
| `project_id` | Validated via `get_user_project(project_id, current_user, db)` | Prevents cross-project IDOR |
| `workspace_root` | `WorkspaceResolver.ensure_workspace(project_id)` | Scoped strictly to `project_{id}` |
| `mode` | Server-validated `DeveloperRequest.mode` (`preview` default) | `viewer` role blocked from `apply` |
| `llm_budget` | Request-local `LLMCallBudget(max_calls=2)` | Isolated per request |
| `gateway` | Request-local `MCPGateway` (`max_tool_calls=20`, `max_files_read=10`, `max_files_modified=5`, `max_cumulative_read_bytes=5MB`, `timeout=30s`) | Fresh instance per `execute_task` call |
| `cancel_event` | `asyncio.Event` / `asyncio.timeout(45.0)` | Propagates cancellation cleanly |

Concurrent requests for different users/projects get independent `MCPGateway`, `FastMCP` server/client instances, and `LLMCallBudget` objects—zero shared mutable state.

---

## 5. Tool Authorization Matrix

| Tool | Wave 5.1 | Wave 5.2 | Wave 5.3 (HTTP) | Required Server-Side Checks |
| :--- | :--- | :--- | :--- | :--- |
| `read_file`, `list_files`, `search_files`, `repo_tree`, `file_metadata`, `search_code` | **Allowed (RO)** | **Allowed (RO)** | **JWT + Owner + Any Role** | `resolve_safe_path`, binary/null-byte check, 1 MB/file, 5 MB total, 10 files max |
| `git_status`, `git_diff`, `git_log` | **Allowed (RO)** | **Allowed (RO)** | **JWT + Owner + Any Role** | `.git` in workspace root, sanitized env, `GIT_CEILING_DIRECTORIES`, 10s timeout, 1 MB output cap |
| `write_file` | **NOT EXPOSED** | **Gated** | **JWT + Owner + Non-Viewer + Apply + SHA-256** | Derived strictly from server auth + RBAC + `mode=="apply"` + `expected_file_hashes` (never trusts client/LLM `allow_writes` flags) |

---

## 6. Protocol Integration Acceptance Criteria (WP02 & WP03)

1. **Server Initialization:** `FastMCP("orchestra-developer-tools")` initializes cleanly with 9 read-only tools in Wave 5.1 (`write_file` absent from `list_tools()`).
2. **Client Handshake & Discovery:** `fastmcp.Client` completes MCP `initialize` and `list_tools()` returning typed JSON Schemas matching `ToolRegistration.input_schema`.
3. **Protocol Execution:** `call_tool()` executes `repo_tree`, `read_file`, `search_code`, and `git_status` through `MCPGateway.dispatch()`, returning structured results.
4. **Error, Timeout & Cancellation Handling:** Invalid arguments fail schema validation; `asyncio.TimeoutError` and `asyncio.CancelledError` propagate cleanly without hanging tasks; client sessions close cleanly via `async with`.
5. **E2E LangGraph Flow:** `DeveloperService.execute_task(TaskType.REPO_ANALYSIS)` runs `RepositoryAgent` exclusively via `FastMCPClientAdapter` (verified by asserting `FastMCPClientAdapter.call_count > 0` and zero direct gateway bypass).

---

## 7. Security Threat Model

* **Prompt Injection Triggering Writes:** Mitigated by omitting `write_file` in Wave 5.1 and deriving write capability strictly from server-side JWT + RBAC + explicit HTTP `mode="apply"` + `expected_file_hashes` in Wave 5.2+.
* **Mounted ASGI Auth Bypass (Wave 5.3):** FastAPI route `Depends()` does not automatically protect `app.mount()`. Wave 5.3 will wrap the mounted `mcp.http_app()` with dedicated ASGI auth/RBAC/CSRF-origin/rate-limit middleware and test unauthenticated requests directly against the mounted path.
* **Path Traversal / Symlink / ReDoS / Secret Leakage:** Preserved 100% by routing every FastMCP tool call through `MCPGateway` -> `sandbox.py` -> `scrub_secrets()`.
* **Cross-Request Budget/Workspace Bleed:** Prevented by instantiating `MCPGateway`, `FastMCP` server, and `LLMCallBudget` per request.

---

## 8. Test Matrix

| Suite | Target | Mode | Key Assertions |
| :--- | :--- | :--- | :--- |
| `test_fastmcp_server.py` (W5.1) | `fastmcp_server.py` | Genuine in-process MCP | Handshake, 9 RO tools discovered, `write_file` absent, schema rejection, sandbox blocks |
| `test_fastmcp_client_integration.py` (W5.1) | `FastMCPClientAdapter` + `DeveloperSubgraph` | Genuine MCP + `DeterministicTestLLMProvider` | E2E `RepositoryAgent` flow, timeout/cancellation, no silent fallback on failure |
| `test_graph_auditor.py` (W5.2) | `GraphAuditor` | Static + runtime | All 3 Orchestra graphs pass; synthetic unreachable/dead-end/unbounded-cycle graphs fail; bounded repair loop passes |
| `test_fastmcp_multiturn_eval.py` (W5.2) | `FastMCPMultiTurnEvaluator` | Genuine MCP + mocked LLM | 11+ deterministic scenarios (discovery, selection, context retention, session restore, budget, RBAC, injection, HITL) |
| `test_fastmcp_http_security.py` (W5.3) | Mounted `/mcp` ASGI app | Genuine Streamable HTTP over ASGI | `401` unauth, `403` viewer write, `404` IDOR, token revocation, origin check, lifespan health |

---

## 9. Non-Regression Gates

Before completing any sub-wave, all baseline metrics must remain green (counted without summing overlapping suites):
* **Backend Pytest:** `>= 646 passed`, `0 failed` (`pytest tests/ -m "not load and not integration"`, 662+ collected, 3 Windows-skipped POSIX tests, 13 deselected integration/load tests).
* **Existing Tool/Sandbox/Eval Baselines:** 88 gateway/tool tests passing, 74 sandbox tests passing, 31 multi-turn/checkpoint tests, 4 golden datasets (25 cases), `20/20` `full_system` passing, `100%` routing accuracy on 10 golden cases.
* **Infrastructure & API Surface:** 3 LangGraph workflows (19 nodes), 43 business API endpoints, 6 Alembic migrations (0 new migrations needed), existing Azure HTTPS deployment untouched.

---

## 10. Rollback Strategy

* **Branch Isolation:** Develop on `feat/wave5-fastmcp-integration`. `develop`, `main`, and the Azure VM (`deb8067`) remain untouched until explicit merge/deploy approval.
* **Feature-Flag Kill Switches:** `FASTMCP_HTTP_ENABLED=false` (Wave 5.3) and `allow_writes=False` (Wave 5.2) allow instant runtime rollback without DB changes.
* **Zero Schema Migrations:** Wave 5 requires 0 Alembic migrations.

---

## 11. GSD Execution Plan & Effort Estimate

| Sub-Wave | Work Packages | Deliverables | Est. Effort |
| :--- | :--- | :--- | :--- |
| **Wave 5.1** | WP01, WP02 (RO), WP03 | Exact `fastmcp` pin, 9-tool RO `FastMCP` server, `FastMCPClientAdapter`, E2E `RepositoryAgent` over MCP, protocol & regression tests | **5–6 hours** |
| **Wave 5.2** | WP04, WP05, Gated `write_file` | `GraphAuditor` (3 graphs), `FastMCPMultiTurnEvaluator` + dataset, gated `write_file` + security tests | **5–6 hours** |
| **Wave 5.3** | Authenticated HTTP Mount, Docker | ASGI-authenticated Streamable HTTP `/mcp`, lifespan integration, `Dockerfile.backend` build verification | **3–4 hours** |
| **Total** | **WP01–WP07** | Full genuine FastMCP integration + workflow auditing + evaluation | **13–16 hours** |
