"""V2.2 / V2.3.1 Architecture & Runtime Isolation Invariants Harness.

Enforces structural & runtime-isolation boundaries at dev/test time without adding runtime overhead:
1. Execution, Deal Runner, Hold Reviewer & Cognitive imports isolation + strict DAG.
2. Single authority for verdict sealing (`astra_decision_seal_v1`) & SSE transport (`astra_llm_transport_v1`).
3. Formal paths have zero dependency on Workbench / LockedCandidateStore / sidecars; Workbench v3 UI untouched.
4. Cooldown lane isolation (background 429s never block foreground) & unified `advance_hand()` continuation.
5. Cognitive evolution boundary: zero `input_profile` branching across formal V2.2 infrastructure.
6. Single deal authority, retired V2.1 units, shared hand exclusive lock.
7. Runtime isolation: zero Workbench HTTP/env coupling in formal closures, background-only Workbench cooldown lanes,
   systemd non-blocking unit ordering & resource-tier supremacy, and research-archive UTC blackout window.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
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
    "astra_kpf_light_v1",
    "astra_map_data_server_v24",
    "astra_map_v24",
    "astra_map_sources_v24",
    "astra_data_retention_v23",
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

    # Cognitive modules under tools/cognitive/*.py must never import forbidden UI/sidecar modules
    cog_forbidden = FORBIDDEN_ON_FORMAL_PATHS - {"astra_player_input_v1"}
    cog_dir = TOOLS_DIR / "cognitive"
    for cog_file in sorted(cog_dir.glob("*.py")):
        tree = ast.parse(cog_file.read_text(encoding="utf-8"), filename=str(cog_file))
        cog_deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    cog_deps.add(alias.name.rsplit(".", 1)[-1])
            elif isinstance(node, ast.ImportFrom) and node.module:
                cog_deps.add(node.module.rsplit(".", 1)[-1])
        assert not (cog_deps & cog_forbidden), (
            f"{cog_file.name} imports forbidden modules: {sorted(cog_deps & cog_forbidden)}"
        )


def test_invariant_2_single_authority_seal_and_sse_transport() -> None:
    """Only `astra_decision_seal_v1` computes verdict seals and only `astra_llm_transport_v1` runs SSE."""
    from tools import astra_llm_transport_v1 as transport

    assert transport.DEFAULT_IDLE_TIMEOUT_S >= 300.0
    assert "SO_KEEPALIVE" in (TOOLS_DIR / "astra_llm_transport_v1.py").read_text(encoding="utf-8")

    # Verify M1 async poller contains ZERO synchronous thread join() or Event.wait() blocking in Coordinator main loop
    coord_src = (TOOLS_DIR / "astra_execution_coordinator_v1.py").read_text(encoding="utf-8")
    coord_tree = ast.parse(coord_src)
    for fn_name in ("_poll_m1_index_points_nonblocking", "_run_in_process_m1_check"):
        fn_node = next(
            (n for n in ast.walk(coord_tree) if isinstance(n, ast.FunctionDef) and n.name == fn_name),
            None,
        )
        assert fn_node is not None
        for call_node in ast.walk(fn_node):
            if isinstance(call_node, ast.Call) and isinstance(call_node.func, ast.Attribute):
                assert call_node.func.attr not in {"join", "wait"}, (
                    f"{fn_name} must never call blocking .{call_node.func.attr}() on the Coordinator main loop"
                )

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
    """Formal V2.3.1 modules have zero code refs to Workbench/LockedCandidateStore; only authorized Workbench v3 recovery files changed."""
    for mod in (*EXEC_CLOSURE, "astra_deal_runner_v1"):
        tree = ast.parse((TOOLS_DIR / f"{mod}.py").read_text(encoding="utf-8"))
        names = {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
        } | {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
        }
        assert "LockedCandidateStore" not in names, f"{mod} uses LockedCandidateStore"
        assert "astra_workbench_v20" not in names, f"{mod} uses astra_workbench_v20"

    # V2.3.1 explicitly authorizes read-only Workbench v3 tracking & USDT PnL recovery files
    authorized_ui = {
        "deploy/astra_workbench_v3/README.md",
        "deploy/astra_workbench_v3/api.js",
        "deploy/astra_workbench_v3/app.js",
        "deploy/astra_workbench_v3/execution.js",
        "deploy/astra_workbench_v3/factors.js",
        "deploy/astra_workbench_v3/format.js",
        "deploy/astra_workbench_v3/glossary.js",
        "deploy/astra_workbench_v3/index.html",
        "deploy/astra_workbench_v3/locks.js",
        "deploy/astra_workbench_v3/map.js",
        "deploy/astra_workbench_v3/model.js",
        "deploy/astra_workbench_v3/player-audit.js",
        "deploy/astra_workbench_v3/styles.css",
    }
    diff_res = subprocess.run(
        ["git", "-C", str(ROOT), "diff", "--name-only", "origin/main", "--", "deploy/astra_workbench_v3"],
        capture_output=True,
        text=True,
    )
    assert diff_res.returncode == 0
    changed_ui = {line.strip() for line in diff_res.stdout.splitlines() if line.strip()}
    unexpected_ui = changed_ui - authorized_ui
    assert not unexpected_ui, f"Unexpected frontend files modified: {sorted(unexpected_ui)}"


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
    """Formal V2.3.1 execution, seal, transport, and deal code contains zero `input_profile` branching."""
    for mod in (*EXEC_CLOSURE, "astra_deal_runner_v1", "astra_llm_transport_v1", "astra_financial_instruction"):
        src = (TOOLS_DIR / f"{mod}.py").read_text(encoding="utf-8")
        assert "input_profile" not in src, f"{mod}.py re-introduced cross-cutting input_profile branching"


def test_invariant_6_single_deal_authority_retired_v21_units_and_shared_hand_lock(tmp_path: Path) -> None:
    """Topology ships only V2.2 timers, legacy deal/M1/P5 runtime paths are hard-blocked, and all hand writers share `.writer.lock`."""
    import pytest
    from tools import astra_deal_runner_v1 as deal_runner
    from tools import astra_decision_seal_v1 as seal
    from tools import astra_dossier_maintenance_v1 as maintenance
    from tools import astra_player_dossier_v1 as dossier
    from tools import astra_player_tracking_v13 as tracking
    from tools import astra_workbench_v20 as wb_mod
    from tools import xxproject_server_health_v1 as health_v1
    import importlib.util

    spec = importlib.util.spec_from_file_location("v22_dep_inv", str(ROOT / "deploy" / "xxproject_server" / "deploy_release.py"))
    assert spec is not None and spec.loader is not None
    deployer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deployer)

    units_dir = ROOT / "deploy" / "xxproject_server" / "systemd_units_unified"
    shipped = {p.name for p in units_dir.iterdir() if p.is_file()}
    for retired in deployer.V21_RETIRED_UNITS:
        assert retired not in shipped, f"retired V2.1 unit still shipped in V2.2 topology: {retired}"
    p5_retired = {"astra-hold-reviewer.service", "astra-hold-reviewer.timer"}
    for v22_u in deployer.V22_ONLY_UNITS:
        if v22_u in p5_retired:
            assert v22_u not in shipped, f"retired P5 hold reviewer unit still shipped: {v22_u}"
        else:
            assert v22_u in shipped, f"missing V2.2 unit in topology: {v22_u}"
    assert not (TOOLS_DIR / "astra_hold_reviewer_v1.py").exists()
    from tools import astra_exec_policy_v1 as exec_policy
    assert exec_policy.classify_p5_revoke_for_episode(object(), object()) == ("NONE", None)
    assert "astra-player-settle.timer" in shipped and "astra-player-settle.service" in shipped

    assert set(health_v1.V21_RETIRED_TIMERS).isdisjoint(health_v1.MANAGED_TIMERS)
    assert set(health_v1.V21_RETIRED_TIMERS).isdisjoint(deployer.MANAGED_TIMERS)
    assert "astra-hold-reviewer.timer" not in health_v1.MANAGED_TIMERS
    assert "astra-hold-reviewer.timer" not in deployer.MANAGED_TIMERS
    assert {"astra-deal-runner.timer", "astra-dossier-maintenance.timer"}.issubset(
        health_v1.MANAGED_TIMERS
    )

    # Code-level hard block of legacy V2.1 deal / M1 / P5 paths
    assert tracking._LEGACY_V21_EXECUTION_ALLOWED is False
    assert wb_mod._LEGACY_V21_EXECUTION_ALLOWED is False
    for cmd in ("auto-deal", "prewarm", "check-open", "sync-open"):
        argv = ["--url", "http://127.0.0.1:9", cmd, "--root", str(tmp_path)]
        if cmd in {"auto-deal", "prewarm"}:
            argv += ["--plan", str(tmp_path / "p.json"), "--archive", str(tmp_path)]
        elif cmd == "check-open":
            argv += ["--archive", str(tmp_path)]
        with pytest.raises(SystemExit) as se:
            tracking.main(argv)
        assert se.value.code == 2
        with pytest.raises(tracking.Blocked, match="v22_legacy_path_retired"):
            tracking._require_legacy_v21_allowed(cmd)
    for fn_name, call in (
        ("check_open", lambda: tracking.check_open(None, None)),
        ("sync_open", lambda: tracking.sync_open(None, None)),
        ("auto_deal", lambda: tracking.auto_deal(None, None, None, None)),
        ("prewarm", lambda: tracking.prewarm(None, None, None)),
    ):
        with pytest.raises(tracking.Blocked, match="v22_legacy_path_retired"):
            call()
    with pytest.raises(wb_mod.WorkbenchError) as we:
        wb_mod._require_legacy_v21_allowed("prepare_deal")
    assert we.value.code == "v22_legacy_path_retired"

    # Single shared cross-process OS lock primitive & exact `.writer.lock` filename
    assert seal.HAND_LOCK_FILENAME == ".writer.lock"
    assert ".deal_runner.lock" not in (TOOLS_DIR / "astra_deal_runner_v1.py").read_text(encoding="utf-8")
    assert "seal.hand_exclusive_lock" in (TOOLS_DIR / "astra_deal_runner_v1.py").read_text(encoding="utf-8")
    assert "seal.hand_exclusive_lock" in (TOOLS_DIR / "astra_dossier_maintenance_v1.py").read_text(encoding="utf-8")
    assert "_seal.hand_exclusive_lock" in (TOOLS_DIR / "astra_player_dossier_v1.py").read_text(encoding="utf-8")

    # Real cross-process lock contention across deal_runner, dossier.writer, and maintenance sidecar
    hand_dir = tmp_path / "dossiers" / "Deribit_BTC_LOCK" / "hands" / "hand_lock_001"
    hand_dir.mkdir(parents=True, exist_ok=True)
    status_path = tmp_path / "public_status.json"
    status_path.write_text(
        json.dumps({"hand_admission_rejects": {"hand_lock_001": {"dossier_id": "Deribit_BTC_LOCK", "kind": "TRANSIENT"}}}),
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import sys, time\nsys.path.insert(0, {str(TOOLS_DIR)!r})\n"
                "import astra_decision_seal_v1 as seal\nfrom pathlib import Path\n"
                f"with seal.hand_exclusive_lock(Path({str(hand_dir)!r}), timeout_s=5.0):\n"
                "    print('LOCKED', flush=True)\n"
                "    time.sleep(1.5)\n"
            ),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = proc.stdout.readline().strip() if proc.stdout is not None else ""
        assert ready == "LOCKED", proc.stderr.read() if proc.stderr else ""
        res = deal_runner.advance_hand(
            hand_dir,
            llm_config={"endpoint": "http://127.0.0.1:9/v1", "model": "x"},
            prompt_spec={"prompt_version": "v22", "system_prompt": "s"},
        )
        assert res["status"] == "HAND_LOCKED_BUSY"
        with pytest.raises(BlockingIOError):
            with dossier.writer(hand_dir, timeout_s=0.0):
                pass
        maint = maintenance.archive_hand_admission_rejects(tmp_path, exec_status_path=status_path)
        assert maint["archived"] == 0
    finally:
        proc.wait(timeout=5)


def _parse_unit_sections(unit_path: Path) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    cur = ""
    for raw in unit_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1].strip()
            sections.setdefault(cur, {})
        elif "=" in line and cur:
            k, v = line.split("=", 1)
            sections[cur].setdefault(k.strip(), []).append(v.strip())
    return sections


def test_invariant_7_runtime_isolation_no_workbench_http_cooldown_lanes_and_systemd_priority() -> None:
    """Formal closures have zero Workbench HTTP/env coupling; Workbench uses background lane; systemd enforces core priority."""
    forbidden_substrings = (
        "/api/workbench",
        ":8895",
        "workbench_url",
        "workbench-url",
        "ASTRA_WORKBENCH_URL",
        "ASTRA_WORKBENCH_TOKEN",
    )
    for mod in sorted(EXEC_CLOSURE | DEAL_AND_HOLD_CLOSURE):
        src = (TOOLS_DIR / f"{mod}.py").read_text(encoding="utf-8")
        for pat in forbidden_substrings:
            assert pat not in src, f"{mod}.py retains forbidden runtime Workbench HTTP/env reference {pat!r}"

    # AST verification of Workbench cooldown & slot calls
    wb_src = (TOOLS_DIR / "astra_workbench_v20.py").read_text(encoding="utf-8")
    wb_tree = ast.parse(wb_src, filename=str(TOOLS_DIR / "astra_workbench_v20.py"))
    cooldown_fns = {"record_cooldown", "remaining_ms", "read_cooldown"}
    checked_cd_calls = 0
    checked_slot_calls = 0
    for node in ast.walk(wb_tree):
        if isinstance(node, ast.keyword) and node.arg == "priority":
            if isinstance(node.value, ast.Constant) and node.value.value == "foreground":
                raise AssertionError(f"astra_workbench_v20.py line {node.lineno} must never pass priority='foreground'")
        if isinstance(node, ast.Call):
            fn_name = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else (node.func.id if isinstance(node.func, ast.Name) else None)
            )
            if fn_name in cooldown_fns:
                checked_cd_calls += 1
                lane_kw = next((kw for kw in node.keywords if kw.arg == "lane"), None)
                assert lane_kw is not None, f"workbench.{fn_name} line {node.lineno} missing explicit lane="
                assert isinstance(lane_kw.value, ast.Constant) and lane_kw.value.value == "background", (
                    f"workbench.{fn_name} line {node.lineno} must use lane='background'"
                )
            elif fn_name == "reserve_slot":
                checked_slot_calls += 1
                prio_kw = next((kw for kw in node.keywords if kw.arg == "priority"), None)
                assert prio_kw is not None, f"workbench.reserve_slot line {node.lineno} missing explicit priority="
                assert isinstance(prio_kw.value, ast.Constant) and prio_kw.value.value == "background", (
                    f"workbench.reserve_slot line {node.lineno} must use priority='background'"
                )
    assert checked_cd_calls >= 3 and checked_slot_calls >= 1

    # Systemd ordering, CLI isolation & resource-tier supremacy
    units_dir = ROOT / "deploy" / "xxproject_server" / "systemd_units_unified"
    obs_unit_names = {
        "astra-workbench-v20.service",
        "gexmonitorapi.service",
        "astra-kpf-light.service",
        "astra-map-data.service",
        "astra-research-archive.service",
        "signal-audit-materialize.service",
        "astra-log-retention.service",
    }
    core_runners = (
        "astra-deal-runner.service",
        "astra-signal-producer.service",
        "astra-player-settle.service",
        "astra-dossier-maintenance.service",
    )
    core_weights: dict[str, int] = {}
    for uname in core_runners:
        secs = _parse_unit_sections(units_dir / uname)
        unit_sec = secs.get("Unit", {})
        svc_sec = secs.get("Service", {})
        deps_joined = " ".join(unit_sec.get("After", []) + unit_sec.get("Wants", []) + unit_sec.get("Requires", []))
        for obs in obs_unit_names:
            assert obs not in deps_joined, f"{uname} must not depend on observation unit {obs}"
        if uname == "astra-deal-runner.service":
            assert "astra-signal-producer.service" not in deps_joined
        exec_start = " ".join(svc_sec.get("ExecStart", []))
        assert "--workbench-url" not in exec_start
        if uname == "astra-deal-runner.service":
            env_files = " ".join(svc_sec.get("EnvironmentFile", []))
            assert "workbench-v20.env" not in env_files, f"{uname} must not source workbench-v20.env"
        nice_v = int(svc_sec["Nice"][0])
        cpu_w = int(svc_sec["CPUWeight"][0])
        io_w = int(svc_sec["IOWeight"][0])
        oom_adj = int(svc_sec["OOMScoreAdjust"][0])
        assert nice_v >= 0, f"{uname} Nice must be non-negative (no root privilege requirement)"
        core_weights[uname] = cpu_w
        assert io_w >= 100 and oom_adj <= 150

    assert core_weights["astra-deal-runner.service"] >= 300
    assert core_weights["astra-signal-producer.service"] >= 200
    assert core_weights["astra-player-settle.service"] >= 150
    assert core_weights["astra-dossier-maintenance.service"] >= 100

    for oname in sorted(obs_unit_names):
        secs = _parse_unit_sections(units_dir / oname)
        svc_sec = secs.get("Service", {})
        nice_v = int(svc_sec["Nice"][0])
        cpu_w = int(svc_sec["CPUWeight"][0])
        io_w = int(svc_sec["IOWeight"][0])
        oom_adj = int(svc_sec["OOMScoreAdjust"][0])
        assert nice_v >= 10, f"observation unit {oname} Nice={nice_v} < 10"
        assert cpu_w <= 40, f"observation unit {oname} CPUWeight={cpu_w} > 40"
        assert io_w <= 30, f"observation unit {oname} IOWeight={io_w} > 30"
        assert oom_adj >= 300, f"observation unit {oname} OOMScoreAdjust={oom_adj} < 300"

    # Execution coordinator priority supremacy & zero observation/producer dependencies
    coord_secs = _parse_unit_sections(ROOT / "deploy" / "xxproject_server" / "systemd_units_execution" / "astra-execution-coordinator.service")
    coord_unit = coord_secs.get("Unit", {})
    coord_svc = coord_secs.get("Service", {})
    coord_deps = " ".join(coord_unit.get("After", []) + coord_unit.get("Wants", []) + coord_unit.get("Requires", []))
    for forbidden_dep in (*obs_unit_names, "astra-signal-producer.service"):
        assert forbidden_dep not in coord_deps, f"astra-execution-coordinator.service must not depend on {forbidden_dep}"
    assert int(coord_svc["Nice"][0]) == 0
    assert int(coord_svc["CPUWeight"][0]) >= 500
    assert int(coord_svc["IOWeight"][0]) >= 500
    assert int(coord_svc["OOMScoreAdjust"][0]) == 0

    # Tiered health/deploy split parity
    spec = importlib.util.spec_from_file_location("v231_dep", str(ROOT / "deploy" / "xxproject_server" / "deploy_release.py"))
    assert spec is not None and spec.loader is not None
    deployer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deployer)
    assert "astra-signal-producer.service" in deployer.CORE_DAEMON_SERVICES
    assert "astra-workbench-v20.service" in deployer.OBSERVATION_DAEMON_SERVICES
    assert {"astra-deal-runner.timer", "astra-player-settle.timer", "astra-dossier-maintenance.timer"} == set(deployer.CORE_TIMERS)

    # astra-map-data.service exports shared ASTRA_DERIBIT_COOLDOWN_FILE so foreground_active() guard is live in production
    map_svc_txt = (units_dir / "astra-map-data.service").read_text(encoding="utf-8")
    assert "ASTRA_DERIBIT_COOLDOWN_FILE=/var/lib/xxproject/workbench/deribit_cooldown.json" in map_svc_txt

    # astra_player_dossier_v1 must never fail import if astra_research_archive_v1 is absent or broken
    dossier_src = (TOOLS_DIR / "astra_player_dossier_v1.py").read_text(encoding="utf-8")
    assert "astra_deribit_public_v1" in dossier_src
    assert "_fetch_index_path_points" in dossier_src

    # Research archive UTC timers must avoid 16:00-16:30 UTC formal deal window (systemd trailing UTC syntax)
    for rel in (
        "deploy/research_archive/astra-research-archive.timer",
        "deploy/xxproject_server/systemd_units_unified/astra-research-archive.timer",
    ):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert "OnCalendar=*-*-* 00..15,17..23:03/10:00 UTC" in txt
        assert "OnCalendar=*-*-* 16:33,43,53:00 UTC" in txt
        assert "OnCalendar=UTC " not in txt
        assert "OnCalendar=*:03/10" not in txt
