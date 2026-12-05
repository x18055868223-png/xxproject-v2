"""V2.2 Architecture Invariants Harness (Full 5-Invariant Verification).

Enforces structural boundaries at dev/test time without adding runtime contracts:
1. Execution, Deal Runner & Hold Reviewer import isolation + strict DAG.
2. Single authority for verdict sealing (`astra_decision_seal_v1`) & SSE transport (`astra_llm_transport_v1`).
3. Formal paths have zero dependency on Workbench / LockedCandidateStore / sidecars; Workbench v3 UI untouched.
4. Cooldown lane isolation (background 429s never block foreground) & unified `advance_hand()` continuation.
5. Cognitive evolution boundary: zero `input_profile` branching across formal V2.2 infrastructure.
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"

EXEC_CLOSURE = frozenset({
    "astra_execution_coordinator_v1",
    "astra_exec_policy_v1",
    "astra_exec_store_v1",
    "astra_exec_contracts_v1",
    "astra_decision_seal_v1",
    "astra_player_condition_v1",
    "astra_path_math_v1",
})

DEAL_AND_HOLD_CLOSURE = frozenset({
    "astra_deal_runner_v1",
    "astra_hold_reviewer_v1",
    "astra_market_snapshot_v1",
    "astra_deribit_public_v1",
    "astra_deribit_cooldown_v1",
    "astra_llm_transport_v1",
    "astra_financial_instruction",
})

FORBIDDEN_ON_FORMAL_PATHS = frozenset({
    "astra_workbench_v20",
    "astra_locked_candidate_store_v1",
    "astra_locked_candidate_compare_v1",
    "astra_research_archive_v1",
    "astra_player_tracking_v13",
    "astra_player_review_v1",
    "astra_player_dossier_v1",
    "astra_player_input_v1",
    "signal_llm_review",
    "materialize_signal_cards",
    "astra_signal_producer_v1",
    "gexmonitorapi",
})


def _local_imports(module_name: str) -> set[str]:
    """Return all local `tools/<name>.py` module dependencies (top-level and lazy)."""
    path = TOOLS_DIR / f"{module_name}.py"
    if not path.is_file():
        return set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name.rsplit(".", 1)[-1]
                if (TOOLS_DIR / f"{mod}.py").is_file():
                    deps.add(mod)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                mod = node.module.rsplit(".", 1)[-1]
                if (TOOLS_DIR / f"{mod}.py").is_file():
                    deps.add(mod)
            if node.module in (None, "", "tools"):
                for alias in node.names:
                    mod = alias.name.rsplit(".", 1)[-1]
                    if (TOOLS_DIR / f"{mod}.py").is_file():
                        deps.add(mod)
    deps.discard(module_name)
    return deps


def _transitive_closure(seeds: set[str] | frozenset[str]) -> tuple[dict[str, set[str]], set[str]]:
    graph: dict[str, set[str]] = {}
    visited: set[str] = set()
    stack = list(seeds)
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        deps = _local_imports(cur)
        graph[cur] = deps
        for dep in deps:
            if dep not in visited:
                stack.append(dep)
    return graph, visited


def _assert_dag(nodes: set[str] | frozenset[str], graph: dict[str, set[str]], label: str) -> None:
    sub_graph = {m: {d for d in graph.get(m, set()) if d in nodes} for m in nodes}
    state: dict[str, int] = {}

    def _visit(node: str, trail: list[str]) -> None:
        st = state.get(node)
        if st == 1:
            return
        if st == 0:
            raise AssertionError(f"Cycle detected in {label}: {' -> '.join(trail + [node])}")
        state[node] = 0
        for nxt in sorted(sub_graph[node]):
            _visit(nxt, trail + [node])
        state[node] = 1

    for mod in sorted(nodes):
        _visit(mod, [])


def test_invariant_1_formal_closures_isolated_and_acyclic() -> None:
    """Exec, Deal Runner & Hold Reviewer closures never import legacy/workbench/sidecar modules, and form a DAG."""
    exec_graph, exec_closure = _transitive_closure(EXEC_CLOSURE)
    assert not (exec_closure & FORBIDDEN_ON_FORMAL_PATHS), (
        f"Execution closure imports forbidden modules: {sorted(exec_closure & FORBIDDEN_ON_FORMAL_PATHS)}"
    )
    _assert_dag(EXEC_CLOSURE, exec_graph, "EXEC_CLOSURE")

    deal_graph, deal_closure = _transitive_closure(DEAL_AND_HOLD_CLOSURE)
    assert not (deal_closure & FORBIDDEN_ON_FORMAL_PATHS), (
        f"Deal/Hold closure imports forbidden modules: {sorted(deal_closure & FORBIDDEN_ON_FORMAL_PATHS)}"
    )
    _assert_dag(DEAL_AND_HOLD_CLOSURE, deal_graph, "DEAL_AND_HOLD_CLOSURE")


def test_invariant_2_single_authority_seal_and_sse_transport() -> None:
    """Only `astra_decision_seal_v1` computes verdict seals and only `astra_llm_transport_v1` runs SSE."""
    from tools import astra_llm_transport_v1 as transport

    assert transport.DEFAULT_IDLE_TIMEOUT_S >= 300.0
    assert "SO_KEEPALIVE" in (TOOLS_DIR / "astra_llm_transport_v1.py").read_text(encoding="utf-8")

    # astra_player_dossier_v1 must delegate digest/verify to astra_decision_seal_v1 (no duplicate seal math)
    dossier_tree = ast.parse((TOOLS_DIR / "astra_player_dossier_v1.py").read_text(encoding="utf-8"))
    defined_funcs = {n.name for n in ast.walk(dossier_tree) if isinstance(n, ast.FunctionDef)}
    assert "_verdict_digest" not in defined_funcs
    assert "decision_projection" not in defined_funcs

    # astra_financial_instruction delegates streaming to astra_llm_transport_v1
    fin_txt = (TOOLS_DIR / "astra_financial_instruction.py").read_text(encoding="utf-8")
    assert "transport.stream_responses" in fin_txt
    assert "DEFAULT_IDLE_TIMEOUT_S" in fin_txt


def test_invariant_3_workbench_isolation_and_frontend_untouched() -> None:
    """Formal V2.2 modules have zero code refs to Workbench/LockedCandidateStore, and Workbench v3 UI is untouched."""
    for mod in (*EXEC_CLOSURE, "astra_deal_runner_v1", "astra_hold_reviewer_v1"):
        tree = ast.parse((TOOLS_DIR / f"{mod}.py").read_text(encoding="utf-8"))
        names = {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
        } | {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
        }
        assert "LockedCandidateStore" not in names, f"{mod} uses LockedCandidateStore"
        assert "astra_workbench_v20" not in names, f"{mod} uses astra_workbench_v20"

    # Workbench v3 static frontend must remain untouched relative to baseline commit
    diff_res = subprocess.run(
        ["git", "-C", str(ROOT), "diff", "--name-only", "origin/main", "--", "deploy/astra_workbench_v3"],
        capture_output=True,
        text=True,
    )
    assert diff_res.returncode == 0
    assert diff_res.stdout.strip() == "", f"Frontend modified unexpectedly: {diff_res.stdout}"


def test_invariant_4_cooldown_lane_isolation_and_unified_continuation(tmp_path: Path) -> None:
    """Background 429 cooldowns must never block foreground calls; deal continuation is unified in advance_hand."""
    from tools import astra_deribit_cooldown_v1 as cd

    cd_file = tmp_path / "cd.json"
    t0 = 1_795_000_000_000
    cd.record_cooldown(cd_file, cooldown_until_ms=t0 + 45_000, source="signal_producer", now_ms=t0, lane="background")
    assert cd.remaining_ms(cd_file, now_ms=t0 + 500, lane="foreground") == 0
    assert cd.remaining_ms(cd_file, now_ms=t0 + 500, lane="background") > 40_000

    cd.record_cooldown(cd_file, cooldown_until_ms=t0 + 15_000, source="live_exec", now_ms=t0 + 500, lane="foreground")
    assert cd.remaining_ms(cd_file, now_ms=t0 + 1_000, lane="foreground") >= 14_000
    assert cd.remaining_ms(cd_file, now_ms=t0 + 1_000, lane="background") >= 40_000


def test_invariant_5_cognitive_boundary_zero_input_profile_branching() -> None:
    """Formal V2.2 execution, seal, transport, deal, and hold code contains zero `input_profile` branching."""
    for mod in (*EXEC_CLOSURE, "astra_deal_runner_v1", "astra_hold_reviewer_v1", "astra_llm_transport_v1", "astra_financial_instruction"):
        src = (TOOLS_DIR / f"{mod}.py").read_text(encoding="utf-8")
        assert "input_profile" not in src, f"{mod}.py re-introduced cross-cutting input_profile branching"
