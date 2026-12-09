from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from langgraph.graph import END, START


@dataclass(frozen=True)
class BoundedCycleContract:
    """
    Declares an intentional, bounded cycle in a workflow graph
    (e.g. verify -> repair -> verify guarded by repair_count < 1).
    Static graph auditing verifies the cycle matches this contract;
    actual termination is verified by runtime tests.
    """
    nodes: FrozenSet[str]
    max_iterations: int
    guard_description: str


@dataclass
class GraphAuditFinding:
    severity: str  # "error" | "warning"
    code: str
    message: str
    nodes: List[str] = field(default_factory=list)


@dataclass
class GraphAuditReport:
    graph_name: str
    valid: bool
    node_count: int
    edge_count: int
    findings: List[GraphAuditFinding] = field(default_factory=list)
    bounded_cycles_matched: List[str] = field(default_factory=list)


class GraphAuditor:
    """
    Deterministic static topology auditor for LangGraph StateGraph / CompiledStateGraph.
    Detects:
      - Unreachable nodes from START
      - Invalid transition / conditional routing targets
      - Missing terminal paths to END
      - Dead-end nodes (no path to END)
      - Potentially unbounded cycles not covered by a BoundedCycleContract

    Note: Static topology analysis cannot mathematically prove halting for arbitrary
    runtime predicates; intentional cycles must be backed by BoundedCycleContract
    and runtime termination tests.
    """

    @staticmethod
    def _extract_topology(graph_obj: Any) -> Tuple[Set[str], List[Tuple[str, str, bool]]]:
        """Extracts (node_names, [(source, target, is_conditional)]) from compiled or uncompiled StateGraph."""
        if hasattr(graph_obj, "get_graph"):
            drawable = graph_obj.get_graph()
            nodes = set(drawable.nodes.keys())
            edges = [(e.source, e.target, bool(getattr(e, "conditional", False))) for e in drawable.edges]
            return nodes, edges

        # Uncompiled StateGraph
        nodes = set(getattr(graph_obj, "nodes", {}).keys()) | {START, END}
        edges: List[Tuple[str, str, bool]] = []
        for src, dst in getattr(graph_obj, "edges", set()):
            edges.append((src, dst, False))
        for src, branch_map in getattr(graph_obj, "branches", {}).items():
            for _name, spec in branch_map.items():
                ends = getattr(spec, "ends", None) or {}
                for target in ends.values():
                    edges.append((src, target, True))
        return nodes, edges

    @staticmethod
    def _find_sccs(nodes: Set[str], adj: Dict[str, Set[str]]) -> List[List[str]]:
        """Tarjan's strongly connected components algorithm."""
        index_counter = [0]
        indices: Dict[str, int] = {}
        lowlink: Dict[str, int] = {}
        stack: List[str] = []
        on_stack: Set[str] = set()
        sccs: List[List[str]] = []

        def strongconnect(v: str) -> None:
            indices[v] = index_counter[0]
            lowlink[v] = index_counter[0]
            index_counter[0] += 1
            stack.append(v)
            on_stack.add(v)

            for w in sorted(adj.get(v, set())):
                if w not in indices:
                    strongconnect(w)
                    lowlink[v] = min(lowlink[v], lowlink[w])
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])

            if lowlink[v] == indices[v]:
                comp: List[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    comp.append(w)
                    if w == v:
                        break
                sccs.append(comp)

        for node in sorted(nodes):
            if node not in indices:
                strongconnect(node)
        return sccs

    def audit(
        self,
        graph_obj: Any,
        graph_name: str = "langgraph",
        bounded_cycles: Optional[Iterable[BoundedCycleContract]] = None,
    ) -> GraphAuditReport:
        nodes, edges = self._extract_topology(graph_obj)
        contracts = list(bounded_cycles or [])
        findings: List[GraphAuditFinding] = []
        matched_contracts: List[str] = []

        adj: Dict[str, Set[str]] = defaultdict(set)
        rev_adj: Dict[str, Set[str]] = defaultdict(set)

        # 1. Validate transition & conditional routing targets
        for src, dst, is_cond in edges:
            if src not in nodes:
                findings.append(GraphAuditFinding(
                    severity="error",
                    code="INVALID_SOURCE_NODE",
                    message=f"Edge source '{src}' does not exist in graph.",
                    nodes=[src],
                ))
                continue
            if dst not in nodes:
                code = "INVALID_CONDITIONAL_TARGET" if is_cond else "INVALID_TRANSITION_TARGET"
                findings.append(GraphAuditFinding(
                    severity="error",
                    code=code,
                    message=f"Edge target '{dst}' from '{src}' does not exist in graph.",
                    nodes=[src, dst],
                ))
                continue
            adj[src].add(dst)
            rev_adj[dst].add(src)

        # 2. Check missing terminal path (END reachable from START)
        if START not in nodes or END not in nodes:
            findings.append(GraphAuditFinding(
                severity="error",
                code="MISSING_TERMINAL_NODES",
                message="Graph must contain both START and END nodes.",
            ))

        # Forward BFS from START -> unreachable nodes
        reachable_from_start: Set[str] = set()
        if START in nodes:
            q = deque([START])
            reachable_from_start.add(START)
            while q:
                curr = q.popleft()
                for nxt in adj.get(curr, set()):
                    if nxt not in reachable_from_start:
                        reachable_from_start.add(nxt)
                        q.append(nxt)

        for n in sorted(nodes - reachable_from_start):
            if n == END:
                findings.append(GraphAuditFinding(
                    severity="error",
                    code="MISSING_TERMINAL_PATH",
                    message="END node is not reachable from START.",
                    nodes=[END],
                ))
            else:
                findings.append(GraphAuditFinding(
                    severity="error",
                    code="UNREACHABLE_NODE",
                    message=f"Node '{n}' is unreachable from START.",
                    nodes=[n],
                ))

        # 3. Reverse BFS from END -> dead-end nodes
        can_reach_end: Set[str] = set()
        if END in nodes:
            q = deque([END])
            can_reach_end.add(END)
            while q:
                curr = q.popleft()
                for prev in rev_adj.get(curr, set()):
                    if prev not in can_reach_end:
                        can_reach_end.add(prev)
                        q.append(prev)

        for n in sorted((nodes & reachable_from_start) - can_reach_end):
            if n != START:
                findings.append(GraphAuditFinding(
                    severity="error",
                    code="DEAD_END_NODE",
                    message=f"Node '{n}' has no path to END (dead-end workflow).",
                    nodes=[n],
                ))

        # 4. Cycle detection via SCCs
        sccs = self._find_sccs(nodes, adj)
        for comp in sccs:
            is_cycle = len(comp) > 1 or (len(comp) == 1 and comp[0] in adj.get(comp[0], set()))
            if not is_cycle:
                continue
            comp_set = frozenset(comp)
            matched = next((c for c in contracts if c.nodes == comp_set), None)
            if matched:
                matched_contracts.append(
                    f"Bounded cycle {sorted(comp)} (max_iterations={matched.max_iterations}: {matched.guard_description})"
                )
            else:
                findings.append(GraphAuditFinding(
                    severity="error",
                    code="POTENTIALLY_UNBOUNDED_CYCLE",
                    message=f"Cycle detected among nodes {sorted(comp)} without a BoundedCycleContract.",
                    nodes=sorted(comp),
                ))

        has_errors = any(f.severity == "error" for f in findings)
        business_nodes = len([n for n in nodes if n not in (START, END)])
        return GraphAuditReport(
            graph_name=graph_name,
            valid=not has_errors,
            node_count=business_nodes,
            edge_count=len(edges),
            findings=findings,
            bounded_cycles_matched=matched_contracts,
        )
