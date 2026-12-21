from pathlib import Path
from typing import Any, Optional

import pytest

from app.core.config import settings
from app.developer.agents.repository import RepositoryAgent
from app.developer.mcp.gateway import MCPGateway
from app.developer.mcp.servers.filesystem import ListFilesTool, ReadFileTool, SearchFilesTool
from app.developer.mcp.servers.repository import FileMetadataTool, RepoTreeTool, SearchCodeTool
from app.developer.operation_router import classify_developer_operation
from app.developer.schemas import TaskStatus, TaskType
from app.research.exceptions import LLMTimeoutError
from app.research.llm.mock import DeterministicTestLLMProvider


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("Explain document retrieval", TaskType.CODE_EXPLANATION),
        ("Explain the document ingestion pipeline", TaskType.CODE_EXPLANATION),
        ("Explain the LLM provider configuration and document retrieval pipeline.", TaskType.CODE_EXPLANATION),
        ("Document this module", TaskType.DOC_GEN),
        ("Generate documentation for this API", TaskType.DOC_GEN),
        ("Write a README for this repository", TaskType.DOC_GEN),
        ("Identify potential bugs and architectural limitations", TaskType.BUG_INVESTIGATION),
        ("Find defects in the optimizer", TaskType.BUG_INVESTIGATION),
        ("Explain the application architecture", TaskType.ARCHITECTURE_ANALYSIS),
        ("Trace the main application entry point through the relevant Python modules.", TaskType.ARCHITECTURE_ANALYSIS),
        ("Review the authentication implementation", TaskType.CODE_REVIEW),
        ("Generate unit tests", TaskType.TEST_GENERATION),
        ("Generate a FastAPI endpoint", TaskType.CODE_GEN),
        ("Analyze the complete architecture and execution flow of this repository.", TaskType.REPO_ANALYSIS),
    ],
)
def test_operation_classification_matrix(prompt: str, expected: TaskType):
    assert classify_developer_operation(prompt) == expected


class CapturingGroundedLLM(DeterministicTestLLMProvider):
    def __init__(self, should_timeout: bool = False):
        super().__init__(mode="normal")
        self.should_timeout = should_timeout
        self.seen_timeout: Optional[float] = None
        self.seen_max_tokens: Optional[int] = None

    async def generate_structured(
        self,
        prompt: str,
        schema: Any,
        system_prompt: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: float = 0.0,
        timeout_seconds: Optional[float] = None,
    ) -> Any:
        self.last_prompt = prompt
        self.seen_timeout = timeout_seconds
        self.seen_max_tokens = max_tokens
        if self.should_timeout:
            raise LLMTimeoutError("Simulated 45s NVIDIA timeout")
        return schema.model_validate({
            "summary": "### Judge & Optimizer\n`evaluate_agent` calls `critic_step`.",
            "analysis": {
                "languages": ["Python"],
                "frameworks": ["FastAPI"],
                "architecture": {"pattern": "Pipeline"},
                "important_files": ["forge/evaluator.py"],
                "dependencies": [],
                "entry_points": ["main.py"],
                "modules": ["forge.evaluator"],
                "tests": {"has_tests": True},
                "risks": [],
                "recommendations": [],
            },
            "references": [
                {"path": "forge/evaluator.py", "symbol": "evaluate_agent", "line_start": 5, "line_end": 12},
                # Out-of-range / unretrieved file must be dropped
                {"path": "artifacts/quality_report.json", "symbol": "fake", "line_start": 1, "line_end": 10},
            ],
            "limitations": [],
        })


def _setup_gateway(ws: Path) -> MCPGateway:
    gw = MCPGateway()
    ws_s = str(ws)
    gw.register_tool(RepoTreeTool(ws_s))
    gw.register_tool(ReadFileTool(ws_s))
    gw.register_tool(ListFilesTool(ws_s))
    gw.register_tool(SearchFilesTool(ws_s))
    gw.register_tool(FileMetadataTool(ws_s))
    gw.register_tool(SearchCodeTool(ws_s))
    return gw


@pytest.mark.asyncio
async def test_relevance_ranking_ast_extraction_and_compact_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "repo_analysis_context_budget_chars", 8000)
    monkeypatch.setattr(settings, "repo_analysis_llm_timeout_seconds", 45.0)
    monkeypatch.setattr(settings, "repo_analysis_max_output_tokens", 1200)

    (tmp_path / "artifacts" / "reports").mkdir(parents=True)
    (tmp_path / "artifacts" / "reports" / "quality_report.json").write_text('{"score": 1.0}' * 200, encoding="utf-8")
    (tmp_path / "README.md").write_text("# Generic Docs\n" + ("hello\n" * 100), encoding="utf-8")
    (tmp_path / "SECURITY.md").write_text("# Security\n" + ("policy\n" * 100), encoding="utf-8")
    (tmp_path / "main.py").write_text("from forge.evaluator import evaluate_agent\n\ndef main():\n    return evaluate_agent()\n", encoding="utf-8")
    (tmp_path / "forge").mkdir()
    (tmp_path / "forge" / "evaluator.py").write_text(
        "def helper_unused():\n" + ("    x = 1\n" * 20) + "\ndef evaluate_agent(critic_step=None):\n    # evaluation judge\n    return 'ok'\n",
        encoding="utf-8",
    )

    llm = CapturingGroundedLLM(should_timeout=False)
    agent = RepositoryAgent(mcp_gateway=_setup_gateway(tmp_path), llm_provider=llm)
    res = await agent.execute(
        {
            "prompt": "Explain how the evaluation judge and critic interact",
            "task_type": TaskType.CODE_EXPLANATION.value,
            "repository_meta": {"repo_url": "https://github.com/o/r", "commit_sha": "a" * 40},
        },
        trace_id="w61-ast",
    )

    assert res["status"] == TaskStatus.SUCCESS.value
    # Prompt stayed compact (~<= 10KB), timeout was 45.0s, max_tokens was 1200
    assert len(llm.last_prompt) <= 10500
    assert llm.seen_timeout == 45.0
    assert llm.seen_max_tokens == 1200
    # Python implementation files prioritized over quality_report.json and SECURITY.md
    assert "forge/evaluator.py" in res["analysis"]["important_files"]
    assert "artifacts/reports/quality_report.json" not in res["analysis"]["important_files"]
    # AST extracted evaluate_agent function body with exact line range, hallucinated/uninspected ref dropped
    refs = res["source_references"]
    assert any(r["path"] == "forge/evaluator.py" and r["line_start"] >= 5 for r in refs)
    assert not any(r["path"] == "artifacts/quality_report.json" for r in refs)


@pytest.mark.asyncio
async def test_nvidia_timeout_degrades_honestly_to_partial(tmp_path):
    (tmp_path / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    llm = CapturingGroundedLLM(should_timeout=True)
    agent = RepositoryAgent(mcp_gateway=_setup_gateway(tmp_path), llm_provider=llm)
    res = await agent.execute(
        {
            "prompt": "Analyze this repository",
            "task_type": TaskType.REPO_ANALYSIS.value,
            "repository_meta": {"repo_url": "https://github.com/o/r", "commit_sha": "b" * 40},
        },
        trace_id="w61-timeout",
    )
    assert res["status"] == TaskStatus.PARTIAL.value
    assert "Deterministic Repository Inspection" in res["summary"]
    assert any("LLMTimeoutError" in lim for lim in res["limitations"])
