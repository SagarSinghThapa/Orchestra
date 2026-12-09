import pytest
from langgraph.graph import END, START, StateGraph

from app.core.graph_auditor import BoundedCycleContract, GraphAuditor
from app.developer.graph.graph import compile_developer_subgraph
from app.developer.mcp.gateway import MCPGateway
from app.orchestrator.classifier import IntentClassifier
from app.orchestrator.direct_qa import DirectQAEngine
from app.orchestrator.graph import compile_orchestrator_graph
from app.research.agents.aggregator import AggregatedEvidence, EvidenceAggregator, EvidenceSelector
from app.research.agents.planner import ResearchPlanner
from app.research.agents.synthesizer import ResearchSynthesizer
from app.research.agents.verifier import CitationVerifier
from app.research.graph.subgraph import compile_research_subgraph
from app.research.llm.mock import DeterministicTestLLMProvider


def test_audit_all_three_production_langgraph_workflows():
    auditor = GraphAuditor()

    # 1. Main Orchestrator (5 business nodes, DAG)
    llm = DeterministicTestLLMProvider()
    orch_graph = compile_orchestrator_graph(
        classifier=IntentClassifier(llm_provider=llm),
        research_service=None,  # type: ignore[arg-type]
        developer_service=None,  # type: ignore[arg-type]
        direct_qa_engine=DirectQAEngine(llm_provider=llm),
    )
    orch_report = auditor.audit(orch_graph, graph_name="orchestrator")
    assert orch_report.valid is True, orch_report.findings
    assert orch_report.node_count == 5

    # 2. Developer Subgraph (6 business nodes, DAG)
    dev_graph = compile_developer_subgraph(mcp_gateway=MCPGateway(), llm_provider=llm)
    dev_report = auditor.audit(dev_graph, graph_name="developer_subgraph")
    assert dev_report.valid is True, dev_report.findings
    assert dev_report.node_count == 6

    # 3. Research Subgraph (8 business nodes, 1 intentional bounded verify->repair cycle)
    class _DummyAggregator:
        async def aggregate(self, **kwargs):
            return []

    res_graph = compile_research_subgraph(
        planner=ResearchPlanner(llm_provider=llm),
        aggregator=_DummyAggregator(),  # type: ignore[arg-type]
        selector=EvidenceSelector(),
        synthesizer=ResearchSynthesizer(llm_provider=llm),
        verifier=CitationVerifier(db=None),  # type: ignore[arg-type]
    )
    # Without contract, verify<->repair cycle is flagged as potentially unbounded
    unbounded_report = auditor.audit(res_graph, graph_name="research_subgraph_no_contract")
    assert unbounded_report.valid is False
    assert any(f.code == "POTENTIALLY_UNBOUNDED_CYCLE" for f in unbounded_report.findings)

    # With explicit BoundedCycleContract, ResearchSubgraph passes audit
    contract = BoundedCycleContract(
        nodes=frozenset({"verify", "repair"}),
        max_iterations=1,
        guard_description="route_after_verification enforces repair_count < 1",
    )
    res_report = auditor.audit(res_graph, graph_name="research_subgraph", bounded_cycles=[contract])
    assert res_report.valid is True, res_report.findings
    assert res_report.node_count == 8
    assert len(res_report.bounded_cycles_matched) == 1


def test_audit_detects_unreachable_dead_end_and_invalid_targets():
    auditor = GraphAuditor()

    # Unreachable + dead-end + missing END path
    g = StateGraph(dict)
    g.add_node("entry", lambda s: s)
    g.add_node("orphan", lambda s: s)
    g.add_node("dead_end", lambda s: s)
    g.add_edge(START, "entry")
    g.add_edge("entry", "dead_end")
    g.add_edge("orphan", END)

    report = auditor.audit(g, graph_name="broken_graph")
    assert report.valid is False
    codes = {f.code for f in report.findings}
    assert "UNREACHABLE_NODE" in codes
    assert "DEAD_END_NODE" in codes
    assert "MISSING_TERMINAL_PATH" in codes

    # Invalid conditional routing target on uncompiled StateGraph
    g2 = StateGraph(dict)
    g2.add_node("start_node", lambda s: s)
    g2.add_edge(START, "start_node")
    g2.add_conditional_edges("start_node", lambda s: "ghost", {"ok": END, "bad": "nonexistent_node"})
    report2 = auditor.audit(g2, graph_name="bad_cond_graph")
    assert report2.valid is False
    assert any(f.code == "INVALID_CONDITIONAL_TARGET" for f in report2.findings)


@pytest.mark.asyncio
async def test_research_subgraph_bounded_repair_runtime_termination():
    """Runtime verification complementing static BoundedCycleContract."""
    llm = DeterministicTestLLMProvider()

    class _FakeAgg:
        async def aggregate(self, **kwargs):
            return [
                AggregatedEvidence(
                    evidence_id="evidence_0",
                    chunk_id="c1",
                    document_id=1,
                    document_filename="doc.md",
                    chunk_index=0,
                    page_number=1,
                    start_char=0,
                    end_char=20,
                    text="Evidence text",
                    score=0.9,
                    aggregated_score=0.9,
                )
            ]

    class _AlwaysFailVerifier:
        def verify(self, **kwargs):
            return ([], [], "insufficient", False)

    graph = compile_research_subgraph(
        planner=ResearchPlanner(llm_provider=llm),
        aggregator=_FakeAgg(),  # type: ignore[arg-type]
        selector=EvidenceSelector(),
        synthesizer=ResearchSynthesizer(llm_provider=llm),
        verifier=_AlwaysFailVerifier(),  # type: ignore[arg-type]
    )
    final = await graph.ainvoke({
        "project_id": 1,
        "question": "What is X?",
        "max_subqueries": 1,
        "max_evidence": 3,
        "response_depth": "brief",
        "repair_count": 0,
    })
    assert final["repair_count"] == 1
    assert final["status"] == "insufficient_evidence"
