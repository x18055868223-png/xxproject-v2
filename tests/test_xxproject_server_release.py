"""Step 6c tests: reproducible server release build, preflight/install/upgrade/rollback, and server health checks."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
import tarfile
import time
from typing import Any

import pytest

from tools import astra_signal_producer_v1 as sp
from tools import xxproject_server_health_v1 as health_check


ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = ROOT / "deploy" / "xxproject_server" / "build_release.py"
DEPLOY_SCRIPT = ROOT / "deploy" / "xxproject_server" / "deploy_release.py"


def _load_script(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_reproducible_release_build_and_security_hygiene(tmp_path: Path):
    builder = _load_script("xxproject_build_release", BUILD_SCRIPT)
    pkg_a = tmp_path / "out_a" / "release.tar.gz"
    pkg_b = tmp_path / "out_b" / "release.tar.gz"

    fixed_commit = "607d66fe111fcae67f05a82cced9347e67058847"
    res_a = builder.build_release(
        ROOT,
        pkg_a,
        source_commit=fixed_commit,
        release_tag="v-test-repro",
        allow_dirty=True,
    )
    res_b = builder.build_release(
        ROOT,
        pkg_b,
        source_commit=fixed_commit,
        release_tag="v-test-repro",
        allow_dirty=True,
    )
    assert res_a["package_sha256"] == res_b["package_sha256"]
    assert res_a["files_sha256"] == res_b["files_sha256"]
    assert pkg_a.read_bytes() == pkg_b.read_bytes()

    with tarfile.open(pkg_a, "r:gz") as tf:
        names = tf.getnames()
        assert "RELEASE_MANIFEST.json" in names
        assert "signal_core/neutral_regulation_demo_fmz.py" in names
        assert "tools/astra_signal_producer_v1.py" in names
        assert "tools/xxproject_server_health_v1.py" in names
        assert "deploy/player_dossier/plan.daily_r16.v7_financial_interface.json" in names
        assert "deploy/player_dossier/plan.daily_r16.v8_financial_instruction.json" in names
        assert "tools/astra_financial_instruction.py" in names
        assert "deploy/player_dossier/plan.daily_r16.v5_p5_native_types.json" in names
        assert "deploy/player_dossier/plan.daily_r16.v3_p5.json" in names
        assert "deploy/player_dossier/plan.daily_r16.v2.json" in names
        for name in names:
            lower = name.lower()
            assert not lower.endswith(".env"), f"forbidden .env in tarball: {name}"
            assert not lower.endswith(".db3"), f"forbidden .db3 in tarball: {name}"
            assert not lower.endswith(".jsonl"), f"forbidden .jsonl in tarball: {name}"
            assert ".artifacts" not in lower
            assert "spm_manual_gate_execution" not in lower
            assert "fmz-password" not in lower

        manifest = json.loads(tf.extractfile("RELEASE_MANIFEST.json").read().decode("utf-8"))
        assert manifest["module_versions"]["player_plan"] == "daily_r16@8"
        inv = manifest["security_invariants"]
        assert inv["fmz_robot_bundled"] is False
        assert inv["fmz_execution_bundled"] is False
        assert inv["signal_core_read_only_demo"] is True
        assert inv["ai_player_mode"] == "SHADOW_ONLY"
        assert inv["ai_player_execution_allowed"] is False
        assert inv["secrets_or_runtime_data_bundled"] is False


def test_install_upgrade_rollback_preserves_state_and_secrets(tmp_path: Path):
    builder = _load_script("xxproject_build_release_deploy", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_release", DEPLOY_SCRIPT)

    pkg_v1 = tmp_path / "pkg_v1.tar.gz"
    pkg_v2 = tmp_path / "pkg_v2.tar.gz"
    r1 = builder.build_release(
        ROOT,
        pkg_v1,
        source_commit="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        release_tag="v1",
        allow_dirty=True,
    )
    r2 = builder.build_release(
        ROOT,
        pkg_v2,
        source_commit="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        release_tag="v2",
        allow_dirty=True,
    )
    assert r1["release_id"] != r2["release_id"]

    prefix = tmp_path / "prefix_root"

    # 1. Preflight + install v1 + verify
    pre1 = deployer.cmd_preflight(pkg_v1, prefix)
    assert pre1["ok"] is True
    inst1 = deployer.cmd_install(pkg_v1, prefix, apply_units=True, no_systemd=True)
    assert inst1["ok"] is True
    assert "astra-signal-producer.service" in inst1["installed_units"]
    assert "astra-player-deal.service" not in inst1["installed_units"]
    assert "astra-player-prewarm.service" not in inst1["installed_units"]
    assert "astra-player-sync.service" not in inst1["installed_units"]
    assert "astra-player-check.service" not in inst1["installed_units"]
    assert "astra-player-settle.service" in inst1["installed_units"]
    assert "signal-audit-materialize.service" in inst1["installed_units"]
    assert "signal-audit-materialize.timer" in inst1["installed_units"]
    assert "astra-deal-runner.service" in inst1["installed_units"]
    assert "astra-hold-reviewer.service" not in inst1["installed_units"]
    assert "astra-hold-reviewer.timer" not in inst1["installed_units"]
    assert "astra-dossier-maintenance.service" in inst1["installed_units"]
    assert len(inst1["installed_units"]) == 19
    ver1 = deployer.cmd_verify(prefix)
    assert ver1["ok"] is True
    assert ver1["release_id"] == r1["release_id"]
    assert ver1["fmz_robot_bundled"] is False
    assert ver1["ai_player_mode"] == "SHADOW_ONLY"

    # 2. Seed host secrets & mutable runtime state that must survive upgrade + rollback
    secret_path = prefix / "etc" / "signal-audit" / "llm.env"
    secret_bytes = b"OPENAI_API_KEY=do-not-clobber-secret\n"
    secret_path.write_bytes(secret_bytes)

    state_path = prefix / "var" / "lib" / "xxproject" / "workbench" / "shadow_dossiers" / "keep.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_bytes = b'{"hand":"preserved","mode":"SHADOW_ONLY"}\n'
    state_path.write_bytes(state_bytes)

    # 3. Install v2 -> verify -> check status pointers
    inst2 = deployer.cmd_install(pkg_v2, prefix, apply_units=True, no_systemd=True)
    assert inst2["ok"] is True
    assert inst2["previous_release_id"] == r1["release_id"]
    ver2 = deployer.cmd_verify(prefix)
    assert ver2["release_id"] == r2["release_id"]
    st2 = deployer.cmd_status(prefix)
    assert st2["current"] == r2["release_id"]
    assert st2["previous"] == r1["release_id"]
    assert secret_path.read_bytes() == secret_bytes
    assert state_path.read_bytes() == state_bytes

    # 4. Rollback to v1 -> verify -> check state, secrets, receipts, zero FMZ dependency
    rb = deployer.cmd_rollback(prefix, apply_units=True, no_systemd=True)
    assert rb["ok"] is True
    assert rb["release_id"] == r1["release_id"]
    assert rb["runtime_state_preserved"] is True
    assert rb["etc_configs_preserved"] is True
    ver_rb = deployer.cmd_verify(prefix)
    assert ver_rb["release_id"] == r1["release_id"]
    assert ver_rb["fmz_robot_bundled"] is False
    assert secret_path.read_bytes() == secret_bytes
    assert state_path.read_bytes() == state_bytes

    receipts = [
        json.loads(line)
        for line in (prefix / "opt" / "xxproject" / "deployments.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [r["action"] for r in receipts] == ["install", "install", "rollback"]


def test_server_health_checker_green_and_failure_paths(tmp_path: Path):
    import datetime as dt

    builder = _load_script("xxproject_build_release_health", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_release_health", DEPLOY_SCRIPT)

    pkg = tmp_path / "pkg.tar.gz"
    builder.build_release(ROOT, pkg, source_commit="607d66fe111fcae67f05a82cced9347e67058847", allow_dirty=True)
    prefix = tmp_path / "host"
    deployer.cmd_install(pkg, prefix, apply_units=False, no_systemd=True)
    release_dir = prefix / "opt" / "xxproject" / "current"

    # Generate valid live_public_read_only native producer artifacts + fixed-round signal_review card
    tick_ms = int(dt.datetime(2026, 10, 15, 15, 1, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    core = sp.load_signal_core(unique_module=True)[0]
    core.now_ms = lambda: tick_ms
    sig_logs = tmp_path / "signal_native" / "logs"
    sig_state = tmp_path / "signal_native" / "state"
    runner = sp.NativeSignalRuntime(
        logs_dir=sig_logs,
        state_dir=sig_state,
        core_mod=core,
        core_sha256=sp.compute_lf_sha256(ROOT / "demo" / "\u6700\u65b0\u4ea4\u4ed8\u7269" / "neutral_regulation_demo_fmz.py"),
        overrides={"gex_info_base_url": "http://127.0.0.1:8000"},
    )

    def _mock_live_http(url: str, params=None, **_kw):
        params = params or {}

        def ok(data: Any) -> dict[str, Any]:
            return {"quality": core.QUALITY_OK, "data": data, "error": None, "fetched_at_ms": tick_ms}

        if "/api/v3/klines" in url or "/fapi/v1/klines" in url:
            step = 60_000 if "/api/v3/" in url else 900_000
            limit = int(params.get("limit", 48))
            return ok([
                [tick_ms - (limit - i + 1) * step, "100000", "100010", "99990", "100002", "10", tick_ms - (limit - i) * step - 1, "1000000", 50, "5.5", "550000", "0"]
                for i in range(limit)
            ])
        if "/api/v3/aggTrades" in url or "/fapi/v1/aggTrades" in url:
            return ok([{"a": i + 1, "p": "100000.0", "q": "1.0", "T": tick_ms - 1000, "m": False} for i in range(6)])
        if "/api/v3/depth" in url:
            return ok({"lastUpdateId": 1, "bids": [["99995.0", "5.0"]], "asks": [["100005.0", "5.0"]]})
        if "/fapi/v1/premiumIndex" in url:
            return ok({"symbol": "BTCUSDT", "markPrice": "100005", "indexPrice": "100000", "lastFundingRate": "0.0001", "time": tick_ms - 1000})
        if "/fapi/v1/fundingRate" in url:
            return ok([{"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingTime": tick_ms - 28_800_000}])
        if "/v1/info" in url:
            return ok({
                "asset": "BTC",
                "quality": "OK",
                "stale": False,
                "data_state": "live",
                "availability": "ready",
                "market_state": "positive_gamma",
                "gex_board": {"total_net_gex": 250_000_000.0, "dvol": 45.0, "spot": 100000.0},
                "gex_time_semantics": {"schema_version": "gex_time_semantics@1.0.0", "fields": {"gex_board.total_net_gex": {"observed_at_ms": tick_ms - 10_000, "time_errors": []}}},
            })
        if "gex" in url:
            return ok({"flip_point": 100010.0, "spot": 100000.0, "spring": 200.0, "timestamp": tick_ms - 10_000})
        if "public/get_instruments" in url:
            return ok({"jsonrpc": "2.0", "result": []})
        if "public/get_index_price" in url:
            return ok({"jsonrpc": "2.0", "result": {"index_price": 100000.0}})
        if "finance.yahoo.com" in url:
            ts_list = [int((tick_ms - (10 - i) * 86_400_000) // 1000) for i in range(10)]
            return ok({"chart": {"result": [{"timestamp": ts_list, "indicators": {"quote": [{"close": [100.0 + i * 0.1 for i in range(10)]}]}}]}})
        return {"quality": core.QUALITY_ERROR, "data": None, "error": f"unexpected:{url}"}

    runner.runtime.http.get_json = _mock_live_http
    snap, _ = runner.tick(live_fetch=True)
    now_ms = int(snap["ts_ms"]) + 5_000
    health_data = json.loads((sig_state / "producer_health.json").read_text(encoding="utf-8"))
    health_data["updated_at_ms"] = now_ms - 1_000
    (sig_state / "producer_health.json").write_text(json.dumps(health_data), encoding="utf-8")

    map_current = tmp_path / "map" / "current_map.json"
    map_current.parent.mkdir(parents=True)
    map_current.write_text(
        json.dumps({
            "schema": "astra_map_data_server@2.4.2",
            "generated_at_ms": now_ms - 5_000,
            "completeness": {"complete": True},
            "fmz": {"status": "current"},
        }),
        encoding="utf-8",
    )

    kpf_current = tmp_path / "kpf" / "current.json"
    kpf_current.parent.mkdir(parents=True)
    kpf_current.write_text(
        json.dumps({"generated_at_ms": now_ms - 5_000, "status": "READY", "version_id": "kpf-test"}),
        encoding="utf-8",
    )

    archive_root = tmp_path / "archive"
    for sub in ("cases", "structure", "levels", "band_snapshots"):
        (archive_root / sub).mkdir(parents=True)
    (archive_root / "_state").mkdir(parents=True)
    (archive_root / "_state" / "state.json").write_text(
        json.dumps({"last_tick_ms": now_ms - 5_000, "last_tick_summary": {"at_ms": now_ms - 5_000, "errors_count": 0}}),
        encoding="utf-8",
    )

    plan_copy = tmp_path / "plan.json"
    plan_copy.write_text((ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v3_p5.json").read_text(encoding="utf-8"), encoding="utf-8")
    assert health_check._check_player_plan(ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v2.json")["ok"] is True

    def run_check(*, now_override: int | None = None):
        return health_check.run_health_check(
            signal_logs_dir=sig_logs,
            signal_state_dir=sig_state,
            gex_url="http://127.0.0.1:8000",
            workbench_url="http://127.0.0.1:8895",
            workbench_env=None,
            map_current=map_current,
            kpf_current=kpf_current,
            archive_root=archive_root,
            player_plan=plan_copy,
            release_dir=release_dir,
            expected_core_version="2.0.7",
            skip_network=True,
            require_release_manifest=True,
            now_ms=now_ms if now_override is None else now_override,
        )

    green = run_check()
    assert green["ok"] is True, f"unexpected health failure: {green}"

    # Daily closed-day KPF bundles stay valid up to 48h (172,800,000 ms), then fail kpf_stale
    kpf_12h = {"generated_at_ms": now_ms - (12 * 3_600_000), "status": "READY", "version_id": "kpf-test"}
    kpf_current.write_text(json.dumps(kpf_12h), encoding="utf-8")
    assert run_check()["ok"] is True

    kpf_72h = {"generated_at_ms": now_ms - (72 * 3_600_000), "status": "READY", "version_id": "kpf-test"}
    kpf_current.write_text(json.dumps(kpf_72h), encoding="utf-8")
    r_kpf_stale = run_check()
    assert r_kpf_stale["core_ok"] is True
    assert r_kpf_stale["ok"] is True
    assert r_kpf_stale["observation_ok"] is False
    assert r_kpf_stale["checks"]["kpf_light"]["reason"] == "kpf_stale"
    assert health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=None,
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=release_dir,
        skip_network=True,
        require_release_manifest=True,
        require_observation=True,
        now_ms=now_ms,
    )["ok"] is False

    kpf_current.write_text(
        json.dumps({"generated_at_ms": now_ms - 5_000, "status": "READY", "version_id": "kpf-test"}),
        encoding="utf-8",
    )

    # Failure 1: stale producer health
    bad_health = dict(health_data, updated_at_ms=now_ms - 600_000)
    (sig_state / "producer_health.json").write_text(json.dumps(bad_health), encoding="utf-8")
    r_stale = run_check()
    assert r_stale["ok"] is False
    assert r_stale["checks"]["signal_producer"]["reason"] == "producer_health_stale"

    # Failure 2: fmz_platform_used=True flag violation
    bad_flag = dict(health_data, fmz_platform_used=True)
    (sig_state / "producer_health.json").write_text(json.dumps(bad_flag), encoding="utf-8")
    r_flag = run_check()
    assert r_flag["ok"] is False
    assert r_flag["checks"]["signal_producer"]["reason"] == "fmz_platform_flag_must_be_false"

    # Restore valid health & check Failure 3: player plan execution_allowed violation
    (sig_state / "producer_health.json").write_text(json.dumps(health_data), encoding="utf-8")
    bad_plan = json.loads(plan_copy.read_text(encoding="utf-8"))
    bad_plan["execution_allowed"] = True
    plan_copy.write_text(json.dumps(bad_plan), encoding="utf-8")
    r_plan = run_check()
    assert r_plan["ok"] is False
    assert r_plan["checks"]["player_plan"]["reason"] == "player_plan_safety_boundary_violated"

    # Restore valid plan & check Failure 4: release manifest tampering
    plan_copy.write_text((ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v3_p5.json").read_text(encoding="utf-8"), encoding="utf-8")
    (release_dir / "tools" / "astra_signal_producer_v1.py").write_text("# tampered\n", encoding="utf-8")
    r_tamper = run_check()
    assert r_tamper["ok"] is False
    assert r_tamper["checks"]["release_manifest"]["reason"] == "release_integrity_failed"


def test_workbench_unit_env_precedence_and_network_health_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    unit_text = (
        ROOT / "deploy" / "xxproject_server" / "systemd_units_unified" / "astra-workbench-v20.service"
    ).read_text(encoding="utf-8")
    assert "EnvironmentFile=-/etc/signal-audit/llm.env" in unit_text
    assert "EnvironmentFile=/etc/signal-audit/workbench-v20.env" in unit_text
    assert unit_text.index("EnvironmentFile=-/etc/signal-audit/llm.env") < unit_text.index(
        "EnvironmentFile=/etc/signal-audit/workbench-v20.env"
    )
    assert (
        "ExecStart=/usr/bin/env ASTRA_WORKBENCH_FRONTEND_DIR=/opt/xxproject/current/deploy/astra_workbench_v3 "
        "/usr/bin/python3 /opt/xxproject/current/tools/astra_workbench_v20.py"
    ) in unit_text
    deal_runner_text = (
        ROOT / "deploy" / "xxproject_server" / "systemd_units_unified" / "astra-deal-runner.service"
    ).read_text(encoding="utf-8")
    assert not (
        ROOT / "deploy" / "xxproject_server" / "systemd_units_unified" / "astra-hold-reviewer.service"
    ).exists()
    assert "astra_deal_runner_v1.py" in deal_runner_text
    assert "--plan /opt/xxproject/current/deploy/player_dossier/plan.daily_r16.v8_financial_instruction.json" in deal_runner_text

    # Seed offline health/data files and valid live_public_read_only snapshot
    sig_logs = tmp_path / "logs"
    sig_state = tmp_path / "state"
    import datetime as dt
    tick_ms = int(dt.datetime(2026, 10, 15, 15, 1, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    core = sp.load_signal_core(unique_module=True)[0]
    core.now_ms = lambda: tick_ms
    runner = sp.NativeSignalRuntime(
        logs_dir=sig_logs,
        state_dir=sig_state,
        core_mod=core,
        core_sha256="sha-test",
        overrides={"live_fetch_enabled": False, "offline_fixture_enabled": True},
    )
    runner.tick(live_fetch=False)
    # Rewrite snapshots.jsonl line as live_public_read_only for health check
    snap_row = json.loads((sig_logs / "snapshots.jsonl").read_text(encoding="utf-8").splitlines()[0])
    snap_row["decision"]["runtime_facts"]["runtime_mode"] = "live_public_read_only"
    (sig_logs / "snapshots.jsonl").write_text(json.dumps(snap_row) + "\n", encoding="utf-8")
    now_ms = int(snap_row["decision"]["ts_ms"]) + 5_000

    map_current = tmp_path / "current_map.json"
    map_current.write_text(
        json.dumps({"schema": "astra_map_data_server@2.4.2", "generated_at_ms": now_ms - 1000, "fmz": {"status": "current"}}),
        encoding="utf-8",
    )
    kpf_current = tmp_path / "kpf_current.json"
    kpf_current.write_text(json.dumps({"generated_at_ms": now_ms - 1000, "status": "READY"}), encoding="utf-8")
    archive_root = tmp_path / "archive"
    for sub in ("cases", "structure", "levels", "band_snapshots"):
        (archive_root / sub).mkdir(parents=True)
    (archive_root / "_state").mkdir(parents=True, exist_ok=True)
    (archive_root / "_state" / "state.json").write_text(
        json.dumps({"last_tick_ms": now_ms - 1000, "last_tick_summary": {"at_ms": now_ms - 1000, "errors_count": 0}}),
        encoding="utf-8",
    )
    plan_copy = tmp_path / "plan.json"
    plan_copy.write_text(
        (ROOT / "deploy" / "player_dossier" / "plan.daily_r16.v2.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    wb_env = tmp_path / "workbench-v20.env"
    wb_env.write_text("ASTRA_WORKBENCH_TOKEN=secret-tok-123\n", encoding="utf-8")
    monkeypatch.delenv("ASTRA_WORKBENCH_TOKEN", raising=False)

    gex_stale = [False]
    wb_exec_allowed = [False]

    def fake_http(url: str, *, headers=None, timeout_s=5.0):
        del timeout_s
        if url.endswith("/health"):
            return 200, {"status": "ok", "version": "0.2.1"}
        if url.endswith("/v1/info"):
            return 200, {"availability": "ready", "stale": gex_stale[0], "data_age_ms": 1000}
        if url.endswith("/api/workbench/session"):
            return 200, {"ok": True}
        if url.endswith("/api/workbench"):
            assert (headers or {}).get("Authorization") == "Bearer secret-tok-123"
            return 200, {
                "market_context": {"status": "current", "strategy_version": "2.0.7"},
                "discovery": {"candidates": {"c1": {"execution_allowed": wb_exec_allowed[0]}}},
            }
        raise AssertionError(f"unexpected URL: {url}")

    # 1. Mocked network + auth green path
    ok_res = health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        now_ms=now_ms,
        http_get=fake_http,
    )
    assert ok_res["ok"] is True
    assert ok_res["checks"]["workbench"]["authenticated_check"] is True
    assert ok_res["checks"]["gexmonitorapi"]["ok"] is True

    # 2. Fail closed when require_workbench_auth=True and env file missing/unreadable
    no_auth = health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=tmp_path / "missing.env",
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        now_ms=now_ms,
        http_get=fake_http,
    )
    assert no_auth["core_ok"] is True
    assert no_auth["ok"] is True
    assert no_auth["observation_ok"] is False
    assert no_auth["checks"]["workbench"]["reason"] == "workbench_token_unreadable_or_missing"
    assert health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=tmp_path / "missing.env",
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        require_observation=True,
        now_ms=now_ms,
        http_get=fake_http,
    )["ok"] is False

    # 3. Fail on execution_allowed=True or stale GEX /v1/info
    wb_exec_allowed[0] = True
    bad_wb = health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        now_ms=now_ms,
        http_get=fake_http,
    )
    assert bad_wb["ok"] is False
    assert bad_wb["core_ok"] is False
    assert bad_wb["checks"]["workbench"]["reason"] == "workbench_execution_allowed_must_be_false"

    wb_exec_allowed[0] = False
    gex_stale[0] = True
    bad_gex = health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        now_ms=now_ms,
        http_get=fake_http,
    )
    assert bad_gex["core_ok"] is True
    assert bad_gex["ok"] is True
    assert bad_gex["observation_ok"] is False
    assert bad_gex["checks"]["gexmonitorapi"]["reason"] == "gexmonitorapi_not_ready_or_stale"
    assert health_check.run_health_check(
        signal_logs_dir=sig_logs,
        signal_state_dir=sig_state,
        gex_url="http://127.0.0.1:8000",
        workbench_url="http://127.0.0.1:8895",
        workbench_env=wb_env,
        map_current=map_current,
        kpf_current=kpf_current,
        archive_root=archive_root,
        player_plan=plan_copy,
        release_dir=None,
        skip_network=False,
        require_workbench_auth=True,
        require_observation=True,
        now_ms=now_ms,
        http_get=fake_http,
    )["ok"] is False


def test_deploy_release_fail_before_mutate_dropin_backup_and_window_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import datetime as dt

    builder = _load_script("xxproject_build_release_guards", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_release_guards", DEPLOY_SCRIPT)

    pkg_v1 = tmp_path / "pkg_v1.tar.gz"
    pkg_v2 = tmp_path / "pkg_v2.tar.gz"
    r1 = builder.build_release(
        ROOT, pkg_v1, source_commit="cccccccccccccccccccccccccccccccccccccccc", release_tag="v1", allow_dirty=True
    )
    r2 = builder.build_release(
        ROOT, pkg_v2, source_commit="dddddddddddddddddddddddddddddddddddddddd", release_tag="v2", allow_dirty=True
    )

    prefix = tmp_path / "host"
    dropin = prefix / "etc" / "systemd" / "system" / "astra-workbench-v20.service.d" / "50-legacy.conf"
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text("[Service]\nMemoryMax=2G\n", encoding="utf-8")

    # 1. Legacy drop-ins are archived into release unit_backups and removed from systemd dir
    inst1 = deployer.cmd_install(pkg_v1, prefix, apply_units=True, no_systemd=True)
    assert "astra-workbench-v20.service.d/50-legacy.conf" in inst1["backed_up_dropins"]
    assert not dropin.exists()
    archived = prefix / "opt" / "xxproject" / "unit_backups" / r1["release_id"] / "astra-workbench-v20.service.d" / "50-legacy.conf"
    assert archived.is_file()

    # 2. Missing host GEX venv fails under require_observation=True BEFORE mutating releases/, current pointer, or units
    monkeypatch.setattr(deployer.os, "name", "posix")
    with pytest.raises(RuntimeError, match="MISSING_HOST_GEX_RUNTIME_VENV"):
        deployer.cmd_install(pkg_v2, prefix, apply_units=True, no_systemd=False, require_observation=True)
    assert deployer.cmd_status(prefix)["current"] == r1["release_id"]
    assert r2["release_id"] not in deployer.cmd_status(prefix)["available_releases"]

    with pytest.raises(RuntimeError, match="MISSING_HOST_GEX_RUNTIME_VENV"):
        deployer.cmd_rollback(prefix, to_release=r1["release_id"], apply_units=True, no_systemd=False, require_observation=True)
    assert deployer.cmd_status(prefix)["current"] == r1["release_id"]

    # 3. Root settlement (08:00 UTC) and auto-deal (16:00 UTC) windows refuse un-overridden deploy
    monkeypatch.setattr(deployer, "_is_system_root", lambda _p: True)
    settle_ms = int(dt.datetime(2026, 11, 23, 8, 5, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    deal_ms = int(dt.datetime(2026, 11, 23, 16, 10, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    safe_ms = int(dt.datetime(2026, 11, 23, 10, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)

    with pytest.raises(RuntimeError, match="UNSAFE_DEPLOY_WINDOW_UTC"):
        deployer.cmd_install(pkg_v2, prefix, apply_units=False, no_systemd=True, now_ms=settle_ms)
    with pytest.raises(RuntimeError, match="UNSAFE_DEPLOY_WINDOW_UTC"):
        deployer.cmd_rollback(prefix, to_release=r1["release_id"], apply_units=False, no_systemd=True, now_ms=deal_ms)
    deployer._validate_deploy_window(prefix, allow_window_override=False, now_ms=safe_ms)
    deployer._validate_deploy_window(prefix, allow_window_override=True, now_ms=deal_ms)


def test_deploy_release_mutual_exclusion_lock_blocks_concurrent_install_and_rollback(tmp_path: Path):
    builder = _load_script("xxproject_build_release_lock", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_release_lock", DEPLOY_SCRIPT)

    pkg_v1 = tmp_path / "pkg_v1.tar.gz"
    pkg_v2 = tmp_path / "pkg_v2.tar.gz"
    r1 = builder.build_release(
        ROOT, pkg_v1, source_commit="eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee", release_tag="v1", allow_dirty=True
    )
    r2 = builder.build_release(
        ROOT, pkg_v2, source_commit="ffffffffffffffffffffffffffffffffffffffff", release_tag="v2", allow_dirty=True
    )

    prefix = tmp_path / "host"
    inst1 = deployer.cmd_install(pkg_v1, prefix, apply_units=False, no_systemd=True)
    app_root = prefix / "opt" / "xxproject"
    expected_lock = app_root / deployer.DEPLOY_LOCK_FILENAME
    assert inst1["deploy_lock"] == str(expected_lock)
    assert expected_lock.is_file()

    with deployer._deploy_lock(app_root, action="install"):
        with pytest.raises(RuntimeError, match="DEPLOY_LOCK_HELD"):
            deployer.cmd_install(pkg_v2, prefix, apply_units=False, no_systemd=True)
        with pytest.raises(RuntimeError, match="DEPLOY_LOCK_HELD"):
            deployer.cmd_rollback(prefix, to_release=r1["release_id"], apply_units=False, no_systemd=True)

    status_mid = deployer.cmd_status(prefix)
    assert status_mid["current"] == r1["release_id"]
    assert r2["release_id"] not in status_mid["available_releases"]

    inst2 = deployer.cmd_install(pkg_v2, prefix, apply_units=False, no_systemd=True)
    assert inst2["deploy_lock"] == str(expected_lock)
    assert deployer.cmd_status(prefix)["current"] == r2["release_id"]

    rb = deployer.cmd_rollback(prefix, apply_units=False, no_systemd=True)
    assert rb["deploy_lock"] == str(expected_lock)
    assert rb["release_id"] == r1["release_id"]
    assert deployer.cmd_status(prefix)["current"] == r1["release_id"]


def test_execution_health_checks_and_rollback_unit_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. _check_execution_status validates facts_asof_ms, v1.2.0 critical alerts, cleared 10009, and expected_mode
    st_path = tmp_path / "public_status.json"
    now_ms = 1_795_450_500_000
    base_status = {
        "schema": "astra_execution_status@1.0.0",
        "generated_at_ms": now_ms - 5_000,
        "facts_asof_ms": now_ms - 5_000,
        "stale": False,
        "mode": "SHADOW_ONLY",
        "cockpit_mode": "READ_ONLY",
        "writes_enabled": False,
        "health": "OK",
        "manual_takeover_required": False,
        "active_episode": {
            "episode_id": "ep_h1",
            "cashflow_settled": False,
            "alerts": ["RX_MARGIN_OR_CASH_EXHAUSTED_SPREAD_HEDGED_MANUAL_DECISION"],
            "revoke": {"cash_wall_10009": False},
        },
    }
    st_path.write_text(json.dumps(base_status), encoding="utf-8")
    ok_cleared = health_check._check_execution_status(st_path, now_ms=now_ms, max_age_ms=120_000)
    assert ok_cleared["ok"] is True

    # Stale facts_asof_ms triggers execution_facts_stale
    stale_facts = {**base_status, "facts_asof_ms": now_ms - 60_000}
    st_path.write_text(json.dumps(stale_facts), encoding="utf-8")
    bad_facts = health_check._check_execution_status(st_path, now_ms=now_ms, max_age_ms=120_000, max_facts_age_ms=45_000)
    assert bad_facts["ok"] is False and bad_facts["reason"] == "execution_facts_stale"

    # v1.2.0 critical alert prefix fails closed
    bad_alert = {
        **base_status,
        "active_episode": {**base_status["active_episode"], "alerts": ["ORDER_TRADES_EXCEED_ORDER_FILLED:cmd1"]},
    }
    st_path.write_text(json.dumps(bad_alert), encoding="utf-8")
    res_alert = health_check._check_execution_status(st_path, now_ms=now_ms, max_age_ms=120_000)
    assert res_alert["ok"] is False and "ORDER_TRADES_EXCEED_ORDER_FILLED" in res_alert["reason"]

    # --expected-exec-mode TESTNET allows TESTNET; LIVE allows LIVE and fails on mismatch
    tn_ok_payload = {**base_status, "mode": "TESTNET", "writes_enabled": True, "active_episode": None}
    st_path.write_text(json.dumps(tn_ok_payload), encoding="utf-8")
    res_tn = health_check._check_execution_status(
        st_path, now_ms=now_ms, max_age_ms=120_000, require_shadow_only=False, expected_mode="TESTNET"
    )
    assert res_tn["ok"] is True and res_tn["mode"] == "TESTNET"

    live_ok_payload = {**base_status, "mode": "LIVE", "writes_enabled": True, "active_episode": None}
    st_path.write_text(json.dumps(live_ok_payload), encoding="utf-8")
    res_live = health_check._check_execution_status(
        st_path, now_ms=now_ms, max_age_ms=120_000, require_shadow_only=False, expected_mode="LIVE"
    )
    assert res_live["ok"] is True and res_live["mode"] == "LIVE"
    res_live_mis = health_check._check_execution_status(
        st_path, now_ms=now_ms, max_age_ms=120_000, require_shadow_only=False, expected_mode="SHADOW_ONLY"
    )
    assert res_live_mis["ok"] is False and res_live_mis["reason"] == "execution_mode_mismatch"

    # 2. Rolling back to a release without with_execution stops/cleans up astra-execution-coordinator.service & 60-exec-control.conf
    builder = _load_script("xxproject_build_rb_exec", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_rb_exec", DEPLOY_SCRIPT)
    pkg1 = tmp_path / "pkg_pre.tar.gz"
    pkg2 = tmp_path / "pkg_exec.tar.gz"
    r1 = builder.build_release(ROOT, pkg1, source_commit="1111111111111111111111111111111111111111", release_tag="pre", allow_dirty=True)
    builder.build_release(ROOT, pkg2, source_commit="2222222222222222222222222222222222222222", release_tag="exec", allow_dirty=True)
    prefix = tmp_path / "host_rb"
    monkeypatch.setattr(deployer, "_validate_execution_os_isolation", lambda _p: None)
    monkeypatch.setattr(deployer, "_migrate_exec_shared_permissions", lambda _p: None)
    import shutil
    deployer.cmd_install(pkg1, prefix, apply_units=True, no_systemd=True, with_execution=False)
    r1_dir = prefix / "opt" / "xxproject" / "releases" / r1["release_id"]
    pre_exec_units_dir = r1_dir / "deploy" / "xxproject_server" / "systemd_units_execution"
    if pre_exec_units_dir.exists():
        shutil.rmtree(pre_exec_units_dir)
    mf_path = r1_dir / "RELEASE_MANIFEST.json"
    mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
    mf_data["files"] = {
        k: v for k, v in mf_data["files"].items()
        if not k.startswith("deploy/xxproject_server/systemd_units_execution/")
    }
    mf_path.write_text(json.dumps(mf_data, indent=2, sort_keys=True), encoding="utf-8")
    deployer.cmd_install(pkg2, prefix, apply_units=True, no_systemd=True, with_execution=True)
    exec_unit = prefix / "etc" / "systemd" / "system" / "astra-execution-coordinator.service"
    exec_dropin = prefix / "etc" / "systemd" / "system" / "astra-workbench-v20.service.d" / "60-exec-control.conf"
    assert exec_unit.is_file() and exec_dropin.is_file()

    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    tok_file = tmp_path / "ctrl_tok.txt"
    tok_file.write_text("ctrl_rb_secret", encoding="utf-8")

    class _IdleCtrlHandler(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            return

        def do_GET(self) -> None:
            assert self.headers.get("Authorization") == "Bearer ctrl_rb_secret"
            body = json.dumps({
                "ok": True,
                "safe_for_deploy": True,
                "open_positions_count": 0,
                "open_orders_count": 0,
                "active_or_unknown_commands_count": 0,
                "active_unsettled_episode": False,
                "status": {"writes_enabled": False, "active_episode": None},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _IdleCtrlHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        deployer.cmd_rollback(
            prefix,
            to_release=r1["release_id"],
            apply_units=True,
            no_systemd=True,
            exec_control_url=f"http://127.0.0.1:{srv.server_port}",
            exec_control_token_file=tok_file,
        )
    finally:
        srv.shutdown()
        srv.server_close()
    assert not exec_unit.exists() and not exec_dropin.exists()


def test_closure_ops_b4_preexec_rollback_rel_w5_and_health_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    builder = _load_script("xxproject_build_b4", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_b4", DEPLOY_SCRIPT)

    # 1. build_release forbids deploy/astra_workbench_v3/fixtures/
    assert (
        deployer._sha256(b"x")
        and any("deploy/astra_workbench_v3/fixtures/" in line for line in BUILD_SCRIPT.read_text(encoding="utf-8").splitlines())
    )

    pkg_pre = tmp_path / "pkg_pre.tar.gz"
    pkg_exec = tmp_path / "pkg_exec.tar.gz"
    with monkeypatch.context() as mp_dirty:
        mp_dirty.setattr(
            builder,
            "_resolve_commit",
            lambda _root, explicit_commit, *, allow_dirty: (
                str(explicit_commit or "1" * 40).strip().lower(),
                "dirty",
            ),
        )
        r1 = builder.build_release(ROOT, pkg_pre, source_commit="1111111111111111111111111111111111111111", release_tag="pre", allow_dirty=True)
        builder.build_release(ROOT, pkg_exec, source_commit="2222222222222222222222222222222222222222", release_tag="exec", allow_dirty=True)

    # 2. REL-W5: strict_clean rejects dirty builds unless allow_dirty_release=True; worktree_state propagates
    prefix = tmp_path / "host_b4"
    monkeypatch.setattr(deployer, "_validate_execution_os_isolation", lambda _p: None)
    monkeypatch.setattr(deployer, "_migrate_exec_shared_permissions", lambda _p: None)
    with pytest.raises(RuntimeError, match="DIRTY_RELEASE_PACKAGE_REJECTED"):
        deployer.cmd_install(pkg_pre, prefix, apply_units=False, no_systemd=True, strict_clean=True)

    inst1 = deployer.cmd_install(pkg_pre, prefix, apply_units=True, no_systemd=True, with_execution=False, strict_clean=True, allow_dirty_release=True)
    assert inst1["worktree_state"] == "dirty"
    assert deployer.cmd_verify(prefix)["worktree_state"] == "dirty"

    # Strip BOTH systemd_units_execution AND astra_execution_coordinator_v1.py from r1 to simulate a true pre-exec P5 release (53f1db86/87e9cab8)
    import shutil
    r1_dir = prefix / "opt" / "xxproject" / "releases" / r1["release_id"]
    shutil.rmtree(r1_dir / "deploy" / "xxproject_server" / "systemd_units_execution")
    coord_py = r1_dir / "tools" / "astra_execution_coordinator_v1.py"
    if coord_py.exists():
        coord_py.unlink()
    mf_path = r1_dir / "RELEASE_MANIFEST.json"
    mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
    mf_data["files"] = {
        k: v for k, v in mf_data["files"].items()
        if not k.startswith("deploy/xxproject_server/systemd_units_execution/")
        and k != "tools/astra_execution_coordinator_v1.py"
    }
    mf_path.write_text(json.dumps(mf_data, indent=2, sort_keys=True), encoding="utf-8")

    # Install execution release + create workbench sessions.json + llm usage.json + stale public_status.json + settled exec_store.sqlite
    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    import astra_exec_store_v1 as exec_store_mod

    deployer.cmd_install(pkg_exec, prefix, apply_units=True, no_systemd=True, with_execution=True)
    wb_dir = prefix / "var" / "lib" / "xxproject" / "workbench"
    wb_dir.mkdir(parents=True, exist_ok=True)
    (wb_dir / "sessions.json").write_text("{}", encoding="utf-8")
    llm_dir = prefix / "var" / "lib" / "xxproject" / "llm"
    llm_dir.mkdir(parents=True, exist_ok=True)
    (llm_dir / "usage.json").write_text("{}", encoding="utf-8")
    exec_dir = prefix / "var" / "lib" / "xxproject" / "execution"
    exec_dir.mkdir(parents=True, exist_ok=True)
    (exec_dir / "public_status.json").write_text('{"mode":"SHADOW_ONLY"}', encoding="utf-8")
    st_settled = exec_store_mod.ExecutionStore(exec_dir / "exec_store.sqlite")
    st_settled.close()

    restored_calls: list[Path] = []
    orig_restore = deployer._restore_pre_execution_workbench_permissions
    def _spy_restore(p: Path) -> list[str]:
        restored_calls.append(p)
        return orig_restore(p)
    monkeypatch.setattr(deployer, "_restore_pre_execution_workbench_permissions", _spy_restore)

    # Notice _check_execution_deploy_safety fails closed without live /health-fresh when execution footprint exists; verify CLI rollback works end-to-end!
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    tok_file = tmp_path / "b4_ctrl_tok.txt"
    tok_file.write_text("b4_ctrl_secret", encoding="utf-8")

    class _B4IdleCtrlHandler(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            return

        def do_GET(self) -> None:
            assert self.headers.get("Authorization") == "Bearer b4_ctrl_secret"
            body = json.dumps({
                "ok": True,
                "safe_for_deploy": True,
                "open_positions_count": 0,
                "open_orders_count": 0,
                "active_or_unknown_commands_count": 0,
                "active_unsettled_episode": False,
                "status": {"writes_enabled": False, "active_episode": None},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv_b4 = HTTPServer(("127.0.0.1", 0), _B4IdleCtrlHandler)
    threading.Thread(target=srv_b4.serve_forever, daemon=True).start()
    try:
        rc_rb = deployer.main([
            "rollback",
            "--root-prefix", str(prefix),
            "--to-release", r1["release_id"],
            "--apply-units",
            "--no-systemd",
            "--exec-control-url", f"http://127.0.0.1:{srv_b4.server_port}",
            "--exec-control-token-file", str(tok_file),
        ])
    finally:
        srv_b4.shutdown()
        srv_b4.server_close()
    assert rc_rb == 0
    assert restored_calls == [prefix]
    assert not (exec_dir / "public_status.json").exists()
    assert any(p.name.startswith("public_status.pre_rollback.") for p in exec_dir.iterdir())
    assert (exec_dir / "exec_store.sqlite").is_file()

    # Subsequent CLI install after clean cross-boundary rollback (only settled exec_store.sqlite retained, coordinator stopped) MUST succeed!
    rc_reinst = deployer.main([
        "install",
        "--root-prefix", str(prefix),
        "--package", str(pkg_exec),
        "--apply-units",
        "--no-systemd",
        "--with-execution",
    ])
    assert rc_reinst == 0

    # 3. Info-2 & Info-3: _check_execution_status rejects future clocks and empty/unrecognized health
    st_path = tmp_path / "hc_st.json"
    now_ms = 1_795_450_500_000
    st_path.write_text(json.dumps({"generated_at_ms": now_ms + 10_000, "mode": "SHADOW_ONLY", "writes_enabled": False, "health": "SHADOW_IDLE"}), encoding="utf-8")
    assert health_check._check_execution_status(st_path, now_ms=now_ms, max_age_ms=120_000)["reason"] == "execution_status_clock_future"
    st_path.write_text(json.dumps({"generated_at_ms": now_ms, "mode": "SHADOW_ONLY", "writes_enabled": False, "health": ""}), encoding="utf-8")
    assert health_check._check_execution_status(st_path, now_ms=now_ms, max_age_ms=120_000)["reason"].startswith("execution_health_unrecognized")

    # 4. repair_shadow_dossier_permissions is idempotent and scoped ONLY to dossier_root
    dossier_root = tmp_path / "var" / "lib" / "xxproject" / "workbench" / "shadow_dossiers"
    d28_hand = dossier_root / "dossiers" / "Deribit_BTC_20261128T080000Z" / "hands" / "hand_4d50e57d6ceb569a28738fbd"
    (d28_hand / "evidence").mkdir(parents=True, exist_ok=True)
    (d28_hand / "expected.json").write_text("{}", encoding="utf-8")
    (d28_hand / "evidence" / "identity.json").write_text("{}", encoding="utf-8")
    exec_sentinel = exec_dir / "sentinel.txt"
    exec_sentinel.write_text("keep", encoding="utf-8")
    res_rep1 = deployer.repair_shadow_dossier_permissions(dossier_root, group="bitnami")
    res_rep2 = deployer.repair_shadow_dossier_permissions(dossier_root, group="bitnami")
    assert res_rep1["ok"] is True and res_rep1["dirs"] >= 4 and res_rep1["files"] >= 2
    assert res_rep2 == res_rep1
    assert exec_sentinel.read_text(encoding="utf-8") == "keep"
    assert deployer.main(["repair-dossier-perms", "--root-prefix", str(tmp_path), "--group", "bitnami"]) == 0


def test_active_episode_hotfix_gate_fail_closed_and_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    builder = _load_script("xxproject_build_hf", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_hf", DEPLOY_SCRIPT)
    pkg = tmp_path / "pkg_hf.tar.gz"
    builder.build_release(ROOT, pkg, source_commit="3333333333333333333333333333333333333333", allow_dirty=True)

    prefix = tmp_path / "host_hf"
    exec_dir = prefix / "var" / "lib" / "xxproject" / "execution"
    exec_dir.mkdir(parents=True, exist_ok=True)
    tok_path = prefix / "etc" / "signal-audit" / "exec-control.token"
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text("hf-token", encoding="utf-8")
    (exec_dir / "public_status.json").write_text('{"mode":"LIVE"}', encoding="utf-8")

    sys.path.insert(0, str(ROOT / "tools"))
    import astra_exec_contracts_v1 as ec
    import astra_exec_store_v1 as exec_store_mod

    db_path = exec_dir / "exec_store.sqlite"
    st = exec_store_mod.ExecutionStore(db_path)
    st.create_episode(
        ec.EpisodeState(
            episode_id="ep_hf_1",
            env="live",
            subaccount_id="280095",
            dossier_id="Deribit_BTC_20261129T080000Z",
            hand_id="hand_hf_1",
            p5_episode_id="episode_hf_1",
            side="put",
            short_instrument="BTC-29NOV26-59000-P",
            long_instrument="BTC-29NOV26-57000-P",
            short_strike_usd=ec.D("59000"),
            long_strike_usd=ec.D("57000"),
            expiry_ms=1_795_939_200_000,
            contract_hash="abc",
            phase=ec.LifecyclePhase.ENTRY,
            created_at_ms=1_795_888_779_722,
        )
    )
    st.close()

    health_payload: dict[str, object] = {
        "ok": True,
        "mode": "LIVE",
        "health": "OK",
        "writes_enabled": True,
        "stale": False,
        "safe_for_deploy": False,
        "open_positions_count": 1,
        "open_orders_count": 0,
        "active_or_unknown_commands_count": 0,
        "open_or_unknown_commands": [],
        "active_unsettled_episode": "ep_hf_1",
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            raw = json.dumps(health_payload).encode("utf-8")
            self.send_response(200 if health_payload.get("ok") else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # 1) Default (allow_active_episode_hotfix=False) MUST fail closed
        with pytest.raises(RuntimeError, match="active_live_exposure_or_commands"):
            deployer.cmd_install(
                pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
                exec_control_url=url, exec_control_token_file=tok_path,
            )

        # 2) Non-int/missing open_orders_count or non-zero open_orders_count MUST still fail even with flag=True
        health_payload["open_orders_count"] = None
        with pytest.raises(RuntimeError, match="incomplete or invalid execution inventory"):
            deployer.cmd_install(
                pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
                allow_active_episode_hotfix=True, exec_control_url=url, exec_control_token_file=tok_path,
            )
        health_payload["open_orders_count"] = 1
        with pytest.raises(RuntimeError, match="active_live_exposure_or_commands"):
            deployer.cmd_install(
                pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
                allow_active_episode_hotfix=True, exec_control_url=url, exec_control_token_file=tok_path,
            )

        # 3) SQLite in-flight command (SUBMIT_UNKNOWN / OPEN) MUST fail even if health_payload looks clean
        health_payload["open_orders_count"] = 0
        st2 = exec_store_mod.ExecutionStore(db_path)
        st2.create_command_intent(
            ec.ExecCommand(
                cmd_id="ep_hf_1:cmd_0001_TP",
                episode_id="ep_hf_1",
                purpose="TP",
                label="ax1:live:ep_hf_1:TP:0001",
                instrument_name="BTC-29NOV26-59000-P",
                direction="buy",
                amount=ec.D("0.1"),
                limit_price=ec.D("0.0005"),
                time_in_force="GTC",
                reduce_only=True,
                post_only=True,
                reject_post_only=False,
                valid_until_ms=1_795_889_000_000,
                created_at_ms=1_795_888_800_000,
                status=ec.CommandStatus.SUBMIT_UNKNOWN,
            ),
            now_ms=1_795_888_800_000,
        )
        st2.close()
        with pytest.raises(RuntimeError, match="active_live_exposure_or_commands"):
            deployer.cmd_install(
                pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
                allow_active_episode_hotfix=True, exec_control_url=url, exec_control_token_file=tok_path,
            )

        # 4) When tp_open_count == 0, non-OK health / writes_disabled / stale MUST still fail closed!
        st3 = exec_store_mod.ExecutionStore(db_path)
        st3.update_command_state("ep_hf_1:cmd_0001_TP", status=ec.CommandStatus.EXPIRED_UNFILLED, now_ms=1_795_888_805_000)
        st3.close()
        health_payload["writes_enabled"] = False
        with pytest.raises(RuntimeError, match="active_live_exposure_or_commands"):
            deployer.cmd_install(
                pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
                allow_active_episode_hotfix=True, exec_control_url=url, exec_control_token_file=tok_path,
            )
        health_payload["writes_enabled"] = True

        # 5) Once SQLite has 0 in-flight commands, counts are 0, and health/writes_enabled OK, allow_active_episode_hotfix=True succeeds and records override
        monkeypatch.setattr(deployer, "_validate_execution_os_isolation", lambda _p: None)
        monkeypatch.setattr(deployer, "_migrate_exec_shared_permissions", lambda _p: None)
        rc_cli = deployer.main([
            "install",
            "--root-prefix", str(prefix),
            "--package", str(pkg),
            "--no-systemd",
            "--allow-dirty-release",
            "--allow-active-episode-hotfix",
            "--exec-control-url", url,
            "--exec-control-token-file", str(tok_path),
        ])
        assert rc_cli == 0
        ledger = [json.loads(ln) for ln in (prefix / "opt" / "xxproject" / "deployments.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert ledger[-1].get("active_episode_hotfix_override") is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_allow_active_episode_hotfix_allows_calm_resting_tp_and_blocks_non_tp_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    builder = _load_script("xxproject_build_tp", BUILD_SCRIPT)
    deployer = _load_script("xxproject_deploy_tp", DEPLOY_SCRIPT)
    pkg = tmp_path / "pkg_tp.tar.gz"
    builder.build_release(ROOT, pkg, source_commit="4444444444444444444444444444444444444444", allow_dirty=True)

    sys.path.insert(0, str(ROOT / "tools"))
    import astra_exec_contracts_v1 as ec
    import astra_exec_store_v1 as exec_store_mod

    prefix = tmp_path / "root_tp"
    tok_path = prefix / "etc" / "signal-audit" / "exec-control.token"
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text("tp-hotfix-tok\n", encoding="utf-8")
    db_path = prefix / "var" / "lib" / "xxproject" / "execution" / "exec_store.sqlite"
    pub_status_path = prefix / "var" / "lib" / "xxproject" / "execution" / "public_status.json"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    st = exec_store_mod.ExecutionStore(db_path)
    st.create_episode(
        ec.EpisodeState(
            episode_id="ep_tp_1",
            env="live",
            subaccount_id="280095",
            dossier_id="Deribit_BTC_20261129T080000Z",
            hand_id="hand_tp_1",
            p5_episode_id="episode_tp_1",
            side="put",
            short_instrument="BTC-29NOV26-59000-P",
            long_instrument="BTC-29NOV26-57000-P",
            short_strike_usd=ec.D("59000"),
            long_strike_usd=ec.D("57000"),
            expiry_ms=1_796_000_000_000,
            contract_hash="abc",
            phase=ec.LifecyclePhase.TP_MANAGED,
            created_at_ms=1_795_888_000_000,
        )
    )
    st.create_command_intent(
        ec.ExecCommand(
            cmd_id="ep_tp_1:cmd_0001_TP",
            episode_id="ep_tp_1",
            purpose="TP",
            label="ax1:live:ep_tp_1:TP:0001",
            instrument_name="BTC-29NOV26-59000-P",
            direction="buy",
            amount=ec.D("0.1"),
            limit_price=ec.D("0.0005"),
            time_in_force="GTC",
            reduce_only=True,
            post_only=True,
            reject_post_only=False,
            valid_until_ms=1_795_889_000_000,
            created_at_ms=1_795_888_800_000,
            status=ec.CommandStatus.OPEN,
        ),
        now_ms=1_795_888_800_000,
    )
    st.close()

    pub_status_path.write_text(json.dumps({
        "mode": "LIVE",
        "health": "OK",
        "writes_enabled": True,
        "stale": False,
        "generated_at_ms": int(time.time() * 1000),
        "active_episode": {
            "episode_id": "ep_tp_1",
            "phase": "TP_MANAGED",
            "open_or_unknown_commands": [
                {"cmd_id": "ep_tp_1:cmd_0001_TP", "purpose": "TP", "status": "OPEN"}
            ],
        },
    }), encoding="utf-8")

    health_payload: dict[str, object] = {
        "ok": True,
        "mode": "LIVE",
        "safe_for_deploy": False,
        "open_positions_count": 2,
        "open_orders_count": 1,
        "active_or_unknown_commands_count": 1,
        "active_unsettled_episode": "ep_tp_1",
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            raw = json.dumps(health_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        monkeypatch.setattr(deployer, "_validate_execution_os_isolation", lambda _p: None)
        monkeypatch.setattr(deployer, "_migrate_exec_shared_permissions", lambda _p: None)
        receipt = deployer.cmd_install(
            pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
            allow_active_episode_hotfix=True, exec_control_url=url, exec_control_token_file=tok_path,
        )
        assert receipt["active_episode_hotfix_override"] is True
        assert receipt["tp_open_orders_count"] == 1

        # Non-TP OPEN command (e.g. EP) MUST still fail closed!
        st2 = exec_store_mod.ExecutionStore(db_path)
        st2.create_command_intent(
            ec.ExecCommand(
                cmd_id="ep_tp_1:cmd_0002_EP",
                episode_id="ep_tp_1",
                purpose="EP",
                label="ax1:live:ep_tp_1:EP:0002",
                instrument_name="BTC-29NOV26-57000-P",
                direction="buy",
                amount=ec.D("0.1"),
                limit_price=ec.D("0.0005"),
                time_in_force="IOC",
                reduce_only=False,
                post_only=False,
                reject_post_only=False,
                valid_until_ms=1_795_889_000_000,
                created_at_ms=1_795_888_900_000,
                status=ec.CommandStatus.OPEN,
            ),
            now_ms=1_795_888_900_000,
        )
        st2.close()
        health_payload["open_orders_count"] = 2
        health_payload["active_or_unknown_commands_count"] = 2
        with pytest.raises(RuntimeError, match="active_live_exposure_or_commands"):
            deployer.cmd_install(
                pkg, prefix, apply_units=False, no_systemd=True, allow_dirty_release=True,
                allow_active_episode_hotfix=True, exec_control_url=url, exec_control_token_file=tok_path,
            )
    finally:
        srv.shutdown()
        srv.server_close()


def test_health_live_mode_and_deploy_timers_for_astra_player_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import xxproject_server_health_v1 as health_v1

    deployer = _load_script("xxproject_deploy_timer", DEPLOY_SCRIPT)

    class _FakeCompleted:
        def __init__(self, stdout: str, returncode: int = 0) -> None:
            self.stdout = stdout
            self.returncode = returncode

    settle_status = ["active"]

    def _fake_health_run(cmd, **_kw):
        if cmd[:2] == ["systemctl", "is-active"]:
            unit = cmd[2]
            if unit == "astra-player-settle.timer":
                return _FakeCompleted(f"{settle_status[0]}\n")
            if (
                unit in health_v1.V21_RETIRED_TIMERS
                or unit in health_v1.V21_RETIRED_SERVICES
                or unit in health_v1.P5_RETIRED_TIMERS
                or unit in health_v1.P5_RETIRED_SERVICES
            ):
                return _FakeCompleted("inactive\n")
            return _FakeCompleted("active\n")
        if cmd[:2] == ["systemctl", "show"]:
            return _FakeCompleted("12345\n")
        return _FakeCompleted("")

    monkeypatch.setattr(health_v1.os, "name", "posix")
    monkeypatch.setattr(health_v1.subprocess, "run", _fake_health_run)
    # Official research expiry settle timer must be active in LIVE mode as well
    res_ok = health_v1._check_systemd_units(None, include_execution=True)
    assert res_ok["ok"] is True

    # Fail when astra-player-settle.timer is inactive in LIVE mode
    settle_status[0] = "inactive"
    res_bad = health_v1._check_systemd_units(None, include_execution=True)
    assert res_bad["ok"] is False
    assert "timer_inactive:astra-player-settle.timer:inactive" in res_bad["failures"]

    # Fail when any retired V2.1 timer is still active on a V2.2 host
    settle_status[0] = "active"
    monkeypatch.setattr(
        health_v1.subprocess,
        "run",
        lambda cmd, **_kw: _FakeCompleted(
            "active\n" if (cmd[:2] == ["systemctl", "is-active"]) else "12345\n"
        ),
    )
    res_retired_active = health_v1._check_systemd_units(None, include_execution=True)
    assert res_retired_active["ok"] is False
    assert "retired_timer_still_active:astra-player-deal.timer:active" in res_retired_active["failures"]
    assert "retired_timer_still_active:astra-hold-reviewer.timer:active" in res_retired_active["failures"]
    monkeypatch.setattr(health_v1.subprocess, "run", _fake_health_run)

    # _sync_managed_timers enables/keeps astra-player-settle.timer active on a LIVE host
    prefix = tmp_path / "live_host"
    dropin = prefix / "etc" / "systemd" / "system" / "astra-execution-coordinator.service.d" / "90-live-mainnet.conf"
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text("[Service]\nExecStart=/usr/bin/python3 --mode LIVE\n", encoding="utf-8")
    rel_dir = tmp_path / "rel"
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_unified").mkdir(parents=True, exist_ok=True)
    sys_calls: list[list[str]] = []

    def _fake_deploy_run(cmd, **_kw):
        sys_calls.append(list(cmd))
        if cmd[:2] == ["systemctl", "is-active"]:
            return _FakeCompleted("active\n")
        return _FakeCompleted("")

    monkeypatch.setattr(deployer.subprocess, "run", _fake_deploy_run)
    synced = deployer._sync_managed_timers(
        ["astra-player-sync.timer", "astra-player-settle.timer"], rel_dir, prefix=prefix
    )
    assert synced == ["astra-player-settle.timer", "astra-player-sync.timer"]
    assert ["systemctl", "enable", "astra-player-settle.timer"] in sys_calls
    assert ["systemctl", "disable", "--now", "astra-player-settle.timer"] not in sys_calls

    # _install_systemd_units preserves 90-live-production.conf across player-sync, player-deal, player-check, and workbench-v20!
    unit_src = rel_dir / "deploy" / "xxproject_server" / "systemd_units_unified"
    unit_src.mkdir(parents=True, exist_ok=True)
    for uname in ("astra-player-sync.service", "astra-player-deal.service", "astra-player-check.service", "astra-workbench-v20.service"):
        (unit_src / uname).write_text(f"[Service]\nDescription={uname}\n", encoding="utf-8")
        drop_d = prefix / "etc" / "systemd" / "system" / f"{uname}.d"
        drop_d.mkdir(parents=True, exist_ok=True)
        (drop_d / "90-live-production.conf").write_text("[Service]\nEnvironment=ASTRA_PLAYER_EXECUTION_MODE=LIVE\n", encoding="utf-8")
    exec_src = rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution"
    exec_src.mkdir(parents=True, exist_ok=True)
    (exec_src / "astra-execution-coordinator.service").write_text("[Service]\nDescription=coord\n", encoding="utf-8")
    _, backed_up = deployer._install_systemd_units(
        rel_dir, prefix, prefix / "opt" / "xxproject", "rel-test", apply_units=True, no_systemd=True, with_execution=True
    )
    assert backed_up == []
    for uname in ("astra-player-sync.service", "astra-player-deal.service", "astra-player-check.service", "astra-workbench-v20.service"):
        assert (prefix / "etc" / "systemd" / "system" / f"{uname}.d" / "90-live-production.conf").is_file()






def test_player_check_units_install_upgrade_restart_and_rollback(tmp_path, monkeypatch):
    builder = _load_script("xxproject_split_build", BUILD_SCRIPT)
    deployer = _load_script("xxproject_split_lifecycle", DEPLOY_SCRIPT)
    prefix = tmp_path / "root"
    units_dir = prefix / "etc" / "systemd" / "system"
    old, new = tmp_path / "old.tar.gz", tmp_path / "new.tar.gz"
    base = "deploy/xxproject_server/systemd_units_unified/"
    collect_entries = builder._collect_entries

    def _v21_unit_bytes(unit_name: str) -> bytes:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), "show", f"v2.1.1-ec70314:{base}{unit_name}"]
        )

    def collect_v21_with_check(root):
        files, transformations, versions = collect_entries(root)
        for u in deployer.V22_ONLY_UNITS:
            files.pop(base + u, None)
        for u in ("astra-player-deal.service", "astra-player-deal.timer", "astra-player-prewarm.service",
                  "astra-player-prewarm.timer", "astra-player-sync.service", "astra-player-sync.timer",
                  "astra-player-check.service", "astra-player-check.timer"):
            files[base + u] = _v21_unit_bytes(u)
        return files, transformations, versions

    def collect_single_worker(root):
        files, transformations, versions = collect_v21_with_check(root)
        for name in deployer.PLAYER_CHECK_UNITS:
            del files[base + name]
        name = base + "astra-player-sync.service"
        files[name] = files[name].replace(b"Environment=ASTRA_PLAYER_SEPARATE_M1_CHECKS=1\n", b"")
        files[name] = files[name].replace(b" --review", b" --check-due --review")
        return files, transformations, versions

    with monkeypatch.context() as patch:
        patch.setattr(builder, "_collect_entries", collect_single_worker)
        before = builder.build_release(ROOT, old, source_commit="a" * 40, allow_dirty=True)["release_id"]
    with monkeypatch.context() as patch:
        patch.setattr(builder, "_collect_entries", collect_v21_with_check)
        after = builder.build_release(ROOT, new, source_commit="b" * 40, allow_dirty=True)["release_id"]
    active, enabled = set(), set()
    calls = []
    sync, check = "astra-player-sync.timer", "astra-player-check.timer"
    player_timers = {sync, check}
    inject = {"stop": False, "restart": False, "pointer": False, "reload": False, "after_start": False}
    switch_link = deployer._switch_link
    install_units = deployer._install_systemd_units

    def fail_current_pointer(path, target):
        if inject["pointer"] and path.name == "current":
            raise OSError("switch current failed")
        return switch_link(path, target)

    def stage_units(*args, **kwargs):
        result = install_units(*args, **kwargs)
        if deployer.os.name == "nt" and not kwargs["no_systemd"]:
            systemctl(["systemctl", "daemon-reload"], check=True)
        return result

    def systemctl(args, **kw):
        calls.append(args[1:])
        assert args[0] == "systemctl"
        action, unit = args[1], args[-1]
        if action == "start":
            active.update(args[2:])
        elif action == "stop":
            active.difference_update(args[2:])
            if any(name.endswith(".service") and (inject["stop"] or not (units_dir / name).is_file())
                   for name in args[2:]):
                raise subprocess.CalledProcessError(1, args)
        elif action == "enable":
            enabled.add(unit)
        elif action == "disable":
            enabled.discard(unit)
        elif action == "daemon-reload" and inject["reload"]:
            inject["reload"] = False
            raise subprocess.CalledProcessError(1, args)
        if action == "is-active" and unit == sync and sync in active and inject["after_start"] and "--quiet" not in args:
            assert not (units_dir / check).exists()
            inject["after_start"] = False
            raise KeyboardInterrupt
        rc = int((action == "is-active" and unit not in active) or (action == "is-enabled" and unit not in enabled))
        if rc and kw.get("check"):
            raise subprocess.CalledProcessError(rc, args)
        return subprocess.CompletedProcess(args, rc, stdout="active" if unit in active else "inactive")

    def restart(*_a, **_kw):
        if (units_dir / check).exists():
            assert active & player_timers == {sync, check}
        if inject["restart"]:
            assert active & player_timers == ({sync, check} if (units_dir / check).exists() else {sync})
            raise RuntimeError("daemon restart failed")
        return [], {}

    monkeypatch.setattr(deployer, "_is_system_root", lambda _: True)
    monkeypatch.setattr(deployer, "_validate_systemd_prereqs", lambda *_a, **_kw: None)
    monkeypatch.setattr(deployer, "_check_execution_deploy_safety", lambda *_a, **_kw: {})
    monkeypatch.setattr(deployer, "_ensure_materialize_bitnami_writable", lambda *_a, **_kw: None)
    monkeypatch.setattr(deployer, "_run_import_smoke", lambda _root: None)
    monkeypatch.setattr(deployer, "_restart_managed_daemons", restart)
    monkeypatch.setattr(deployer, "_switch_link", fail_current_pointer)
    monkeypatch.setattr(deployer, "_install_systemd_units", stage_units)
    monkeypatch.setattr(deployer, "subprocess", type("Systemd", (), {
        "run": staticmethod(systemctl), "CalledProcessError": subprocess.CalledProcessError,
    }))
    flags = dict(apply_units=True, now_ms=1795687200000)
    deployer.cmd_install(old, prefix, strict_clean=False, **flags)
    assert active & player_timers == {sync}
    with pytest.raises(RuntimeError, match="PLAYER_CHECK_SWITCH_REQUIRES_SYSTEMD_RESTART"):
        deployer.cmd_install(new, prefix, restart_services=False, strict_clean=False, **flags)
    assert deployer.cmd_status(prefix)["current"] == before and active & player_timers == {sync}
    inject["stop"] = True
    with pytest.raises(subprocess.CalledProcessError):
        deployer.cmd_install(new, prefix, strict_clean=False, **flags)
    assert deployer.cmd_status(prefix)["current"] == before and active & player_timers == {sync}
    inject["stop"] = False
    inject["pointer"] = True
    first_pointer_failure = len(calls)
    with pytest.raises(OSError, match="switch current failed"):
        deployer.cmd_install(new, prefix, strict_clean=False, **flags)
    assert ["daemon-reload"] not in calls[first_pointer_failure:]
    inject["pointer"] = False
    assert deployer.cmd_status(prefix)["current"] == before
    assert active & player_timers == enabled & player_timers == {sync}
    assert "--check-due --review" in (units_dir / "astra-player-sync.service").read_text()

    inject["restart"] = True
    with pytest.raises(RuntimeError, match="daemon restart failed"):
        deployer.cmd_install(new, prefix, strict_clean=False, **flags)
    assert deployer.cmd_status(prefix)["current"] == after and active & player_timers == {sync, check}
    assert [x for x in calls if x == ["start", check]] == [["start", check]]
    inject["restart"] = False
    deployer.cmd_install(new, prefix, strict_clean=False, **flags)
    assert active & player_timers == enabled & player_timers == {sync, check}

    with pytest.raises(RuntimeError, match="PLAYER_CHECK_SWITCH_REQUIRES_SYSTEMD_RESTART"):
        deployer.cmd_rollback(prefix, to_release=before, now_ms=flags["now_ms"])
    assert deployer.cmd_status(prefix)["current"] == after and active & player_timers == {sync, check}
    inject["reload"] = True
    with pytest.raises(subprocess.CalledProcessError):
        deployer.cmd_rollback(prefix, to_release=before, **flags)
    assert deployer.cmd_status(prefix)["current"] == after
    assert active & player_timers == enabled & player_timers == {sync, check}
    assert all((units_dir / unit).is_file() for unit in deployer.PLAYER_CHECK_UNITS)
    assert "ASTRA_PLAYER_SEPARATE_M1_CHECKS=1" in (units_dir / "astra-player-sync.service").read_text()
    inject["after_start"] = True
    with pytest.raises(KeyboardInterrupt):
        deployer.cmd_rollback(prefix, to_release=before, **flags)
    assert deployer.cmd_status(prefix)["current"] == after
    assert active & player_timers == enabled & player_timers == {sync, check}
    assert all((units_dir / unit).is_file() for unit in deployer.PLAYER_CHECK_UNITS)

    inject["restart"] = True
    with pytest.raises(RuntimeError, match="daemon restart failed"):
        deployer.cmd_rollback(prefix, to_release=before, **flags)
    assert deployer.cmd_status(prefix)["current"] == before
    assert active & player_timers == enabled & player_timers == {sync}
    assert all(not (units_dir / unit).exists() for unit in deployer.PLAYER_CHECK_UNITS)
    assert any(
        cmd[:1] == ["stop"] and {"astra-player-sync.service", "astra-player-check.service"}.issubset(cmd[1:])
        for cmd in calls
    )
    assert ["disable", check] in calls
    assert "--check-due --review" in (units_dir / "astra-player-sync.service").read_text()
    assert not any(x[:1] == ["start"] and any(u.endswith(".service") for u in x[1:]) for x in calls)


def test_restart_managed_daemons_bounded_settle_retry_and_fail_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """_restart_managed_daemons tolerates transient systemd/proc/status init lag within settle window, and fails fast on failed unit or persistent bad cwd."""
    deployer = _load_script("xxproject_deploy_restart_retry", DEPLOY_SCRIPT)
    prefix = tmp_path / "srv"
    app_root = prefix / "opt" / "xxproject"
    rel_id = "rel-retry-1"
    rel_dir = app_root / "releases" / rel_id
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution").mkdir(parents=True, exist_ok=True)
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution" / "astra-execution-coordinator.service").write_text("[Unit]\n", encoding="utf-8")
    exec_dir = prefix / "var" / "lib" / "xxproject" / "execution"
    exec_dir.mkdir(parents=True, exist_ok=True)

    proc_cwd_dir = rel_dir
    orig_resolve = Path.resolve

    def fake_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        s = str(self).replace("\\", "/")
        if s == "/proc/4242/cwd":
            return proc_cwd_dir
        if s == "/proc/9999/cwd":
            return (tmp_path / "wrong_release").resolve()
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)

    # 1. Transient activating -> active, MainPID 0 -> 4242, delayed public_status.json
    unit_polls: dict[str, int] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        act = cmd[1]
        unit = cmd[2]
        if act in {"enable", "restart"}:
            unit_polls[unit] = 0
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if act == "is-active":
            unit_polls[unit] = unit_polls.get(unit, 0) + 1
            if unit == "gexmonitorapi.service" and unit_polls[unit] == 1:
                return subprocess.CompletedProcess(cmd, 3, "activating\n", "")
            return subprocess.CompletedProcess(cmd, 0, "active\n", "")
        if act == "show":
            if unit == "astra-signal-producer.service" and unit_polls.get(unit, 0) < 2:
                return subprocess.CompletedProcess(cmd, 0, "0\n", "")
            if unit == "astra-execution-coordinator.service" and not (exec_dir / "public_status.json").exists():
                (exec_dir / "public_status.json").write_text(
                    json.dumps({"generated_at_ms": int(time.time() * 1000) + 500, "health": "SHADOW_IDLE"}),
                    encoding="utf-8",
                )
            return subprocess.CompletedProcess(cmd, 0, "4242\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(deployer.subprocess, "run", fake_run)
    restarted, pids = deployer._restart_managed_daemons(
        app_root, rel_id, prefix=prefix, with_execution=True, settle_timeout_s=2.0, poll_interval_s=0.01
    )
    assert "astra-execution-coordinator.service" in restarted
    assert pids["astra-execution-coordinator.service"] == 4242

    # 2. Immediate fail-fast when systemd reports failed
    def fail_fast_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        if cmd[1] == "is-active":
            return subprocess.CompletedProcess(cmd, 3, "failed\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(deployer.subprocess, "run", fail_fast_run)
    with pytest.raises(RuntimeError, match="SERVICE_NOT_ACTIVE_AFTER_RESTART"):
        deployer._restart_managed_daemons(app_root, rel_id, prefix=prefix, settle_timeout_s=2.0, poll_interval_s=0.01)

    # 3. Persistent wrong /proc/<pid>/cwd times out and raises SERVICE_CWD_MISMATCH
    (tmp_path / "wrong_release").mkdir(exist_ok=True)

    def bad_cwd_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        if cmd[1] == "is-active":
            return subprocess.CompletedProcess(cmd, 0, "active\n", "")
        if cmd[1] == "show":
            return subprocess.CompletedProcess(cmd, 0, "9999\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(deployer.subprocess, "run", bad_cwd_run)
    with pytest.raises(RuntimeError, match="SERVICE_CWD_MISMATCH"):
        deployer._restart_managed_daemons(app_root, rel_id, prefix=prefix, settle_timeout_s=0.05, poll_interval_s=0.01)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX ownership and ACLs")
def test_same_execution_generation_preserves_runtime_permissions_and_dropins(tmp_path, monkeypatch):
    import errno
    import pwd
    import struct

    deployer = _load_script("permissions_deployer", DEPLOY_SCRIPT)
    prefix = tmp_path / "prefix"
    units = prefix / "etc/systemd/system"
    units.mkdir(parents=True)
    coordinator = units / "astra-execution-coordinator.service"
    coordinator.write_text("[Service]\nUser=astra-exec\n", encoding="utf-8")
    workbench = units / "astra-workbench-v20.service"
    workbench.write_text("[Service]\nUser=astra-workbench\n", encoding="utf-8")
    dropin = units / "astra-workbench-v20.service.d/60-exec-control.conf"
    dropin.parent.mkdir()
    dropin.write_text("[Service]\nSupplementaryGroups=bitnami research\n", encoding="utf-8")
    custom_dropin = dropin.with_name("95-site.conf")
    custom_dropin.write_text("[Service]\nMemoryMax=2G\n", encoding="utf-8")
    runtime = prefix / "var/lib/xxproject"
    state = runtime / "workbench/shadow_dossiers/historical.json"
    llm_state = runtime / "llm/usage.json"
    exec_store = runtime / "execution/exec_store.sqlite"
    map_state = prefix / "opt/astra-map-data/state"
    for path in (state, llm_state, exec_store):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"existing state")
        path.chmod(0o640)
    map_state.mkdir(parents=True)
    map_state.chmod(0o2750)

    acl = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, mode, ident)
        for tag, mode, ident in ((1, 6, 0xffffffff), (2, 4, 65534), (4, 0, 0xffffffff),
                                 (16, 4, 0xffffffff), (32, 0, 0xffffffff))
    )
    try:
        os.setxattr(state, "system.posix_acl_access", acl)
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        acl = None

    watched = [runtime / "workbench", state.parent, state, llm_state.parent, llm_state,
               exec_store.parent, exec_store, map_state.parent, map_state, dropin, custom_dropin]

    def permission_snapshot():
        return {path: (stat.st_uid, stat.st_gid, stat.st_mode)
                for path in watched for stat in [path.stat()]}

    expected = permission_snapshot()
    dropins = [path.read_bytes() for path in (dropin, custom_dropin)]
    monkeypatch.setattr(deployer, "_is_system_root", lambda _p: True)
    monkeypatch.setattr(deployer, "_validate_systemd_prereqs", lambda *args, **kwargs: None)
    monkeypatch.setattr(pwd, "getpwnam", lambda _n: None)
    monkeypatch.setattr(deployer, "_chown_safe", lambda path, **kwargs: (
        pytest.fail(f"attempted chown of existing runtime path {path}") if path in watched else None
    ))
    monkeypatch.setattr(deployer, "_migrate_exec_shared_permissions",
                        lambda _p: pytest.fail("same-generation upgrade tried to migrate data"))
    systemd = deployer.subprocess.run

    def run(cmd, **kwargs):
        if cmd[:1] == ["systemctl"]:
            assert cmd == ["systemctl", "daemon-reload"]
            return None
        return systemd(cmd, **kwargs)

    monkeypatch.setattr(deployer.subprocess, "run", run)
    app = prefix / "opt/xxproject"
    for release in ("upgrade", "rollback"):
        installed, backed_up = deployer._install_systemd_units(
            ROOT, prefix, app, release, apply_units=True, no_systemd=False, with_execution=True,
        )
        assert coordinator.name in installed and workbench.name in installed and backed_up == []
        assert permission_snapshot() == expected
        assert [path.read_bytes() for path in (dropin, custom_dropin)] == dropins
        if acl is not None:
            assert os.getxattr(state, "system.posix_acl_access") == acl


def test_cross_platform_posix_permission_bit_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lock 0o600 / 0o644 / 0o755 / UMask=0077 permission contracts across platforms even without WSL."""
    builder = _load_script("perm_matrix_builder", BUILD_SCRIPT)
    deployer = _load_script("perm_matrix_deployer", DEPLOY_SCRIPT)

    # 1. Tarball mode invariants + UMask=0077 on coordinator unit + build_release rejects retired V2.1 units
    pkg = tmp_path / "matrix.tar.gz"
    builder.build_release(ROOT, pkg, source_commit="c" * 40, allow_dirty=True)
    with tarfile.open(pkg, "r:gz") as tf:
        sh_member = tf.getmember("tools/server_self_check_signal_stack.sh")
        py_member = tf.getmember("tools/astra_deal_runner_v1.py")
        assert (sh_member.mode & 0o777) == 0o755
        assert (py_member.mode & 0o777) == 0o644
        coord_txt = tf.extractfile("deploy/xxproject_server/systemd_units_execution/astra-execution-coordinator.service").read().decode("utf-8")
        assert "UMask=0077" in coord_txt

    orig_collect = builder._collect_entries

    def bad_entries(root_dir):
        files, tr, vers = orig_collect(root_dir)
        files["deploy/xxproject_server/systemd_units_unified/astra-player-deal.service"] = b"[Service]\n"
        return files, tr, vers

    with monkeypatch.context() as mp:
        mp.setattr(builder, "_collect_entries", bad_entries)
        with pytest.raises(ValueError, match="RETIRED_V21_UNIT_PACKAGED_IN_V22"):
            builder.build_release(ROOT, tmp_path / "bad.tar.gz", source_commit="c" * 40, allow_dirty=True)

    # 2. Deployer mode map for 0o600 secrets, 0o644 config, 0o755 execution dir
    assert deployer._expected_env_file_mode("llm.env") == 0o600
    assert deployer._expected_env_file_mode("workbench-v20.env") == 0o600
    assert deployer._expected_env_file_mode("exec-coordinator.env") == 0o600
    assert deployer._expected_env_file_mode("config.json") == 0o644
    assert deployer._expected_env_file_mode("gexmonitorapi.env") == 0o640

    import types

    def _posix_os_proxy(*, chmod_fn, open_fn=None):
        ns = {k: getattr(os, k) for k in dir(os) if not k.startswith("__")}
        ns["name"] = "posix"
        ns["chmod"] = chmod_fn
        if open_fn is not None:
            ns["open"] = open_fn
        return types.SimpleNamespace(**ns)

    chmod_calls: list[tuple[str, int]] = []
    monkeypatch.setattr(deployer, "os", _posix_os_proxy(chmod_fn=lambda p, m: chmod_calls.append((Path(p).name, int(m)))))
    rel_dir = tmp_path / "rel_perm"
    (rel_dir / "deploy" / "signal_audit").mkdir(parents=True)
    (rel_dir / "deploy" / "signal_audit" / "signal-audit-llm.env.example").write_text("KEY=1\n", encoding="utf-8")
    (rel_dir / "deploy" / "signal_audit" / "workbench-v20.env.example").write_text("TOK=1\n", encoding="utf-8")
    (rel_dir / "deploy" / "astra_map_data").mkdir(parents=True)
    (rel_dir / "deploy" / "astra_map_data" / "config.example.json").write_text("{}\n", encoding="utf-8")
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_unified").mkdir(parents=True)
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution").mkdir(parents=True)
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution" / "astra-execution-coordinator.service").write_text("[Unit]\n", encoding="utf-8")
    (rel_dir / "deploy" / "xxproject_server" / "systemd_units_execution" / "exec-coordinator.env.example").write_text("X=1\n", encoding="utf-8")

    pref = tmp_path / "perm_prefix"
    deployer._install_env_examples(rel_dir, pref)
    assert ("llm.env", 0o600) in chmod_calls
    assert ("workbench-v20.env", 0o600) in chmod_calls
    assert ("config.json", 0o644) in chmod_calls

    chmod_calls.clear()
    monkeypatch.setattr(deployer, "_validate_systemd_prereqs", lambda *_a, **_kw: None)
    monkeypatch.setattr(deployer, "_ensure_materialize_bitnami_writable", lambda *_a, **_kw: None)
    deployer._install_systemd_units(
        rel_dir, pref, pref / "opt" / "xxproject", "rel-perm", apply_units=True, no_systemd=True, with_execution=True
    )
    assert ("exec-coordinator.env", 0o600) in chmod_calls

    # 3. Runtime ExecutionStore (0o600 sqlite) and Coordinator _atomic_write_json (0o644 public_status/ledgers)
    from tools import astra_exec_store_v1 as store_mod
    from tools import astra_execution_coordinator_v1 as coord_mod

    rt_chmod: list[tuple[str, int]] = []
    monkeypatch.setattr(
        store_mod,
        "os",
        _posix_os_proxy(
            chmod_fn=lambda p, m: rt_chmod.append((Path(p).name, int(m))),
            open_fn=lambda path, flags, mode=0o777: (rt_chmod.append((Path(path).name, int(mode))), os.open(path, flags))[1] if os.name == "nt" else os.open(path, flags, mode),
        ),
    )
    st = store_mod.ExecutionStore(tmp_path / "exec_perm.sqlite")
    try:
        assert ("exec_perm.writer.lock", 0o600) in rt_chmod
        assert ("exec_perm.sqlite", 0o600) in rt_chmod
    finally:
        st.close()

    coord_chmod: list[tuple[str, int]] = []
    monkeypatch.setattr(
        coord_mod,
        "os",
        _posix_os_proxy(chmod_fn=lambda p, m: coord_chmod.append((Path(p).name, int(m)))),
    )
    pub_p = tmp_path / "public_status.json"
    coord_mod._atomic_write_json(pub_p, {"ok": True}, mode=0o644)
    assert any(name.startswith(".public_status.json.tmp-") and mode == 0o644 for name, mode in coord_chmod)
