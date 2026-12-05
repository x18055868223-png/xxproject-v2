"""Fail-closed release checks for an incomplete execution inventory."""

from pathlib import Path

import pytest

from deploy.xxproject_server import deploy_release


HEALTH = {
    "ok": True,
    "safe_for_deploy": True,
    "open_positions_count": 0,
    "open_orders_count": 0,
    "active_or_unknown_commands_count": 0,
    "active_unsettled_episode": None,
}


@pytest.mark.parametrize("field", [
    "open_positions_count", "open_orders_count", "active_or_unknown_commands_count", "active_unsettled_episode",
])
def test_omitted_inventory_stops_install_and_rollback_before_switch(tmp_path, monkeypatch, field):
    contents = {key: value for key, value in HEALTH.items() if key != field}
    monkeypatch.setattr(deploy_release, "_load_exec_control_token", lambda *_args: "")
    monkeypatch.setattr(deploy_release, "_http_get_control_json", lambda *_args, **_kwargs: (200, contents))
    flags = {"no_systemd": True, "exec_control_url": "http://127.0.0.1:9"}
    with pytest.raises(RuntimeError, match="incomplete or invalid execution inventory"):
        deploy_release.cmd_install(Path("unused-package.tar.gz"), tmp_path, **flags)
    with pytest.raises(RuntimeError, match="incomplete or invalid execution inventory"):
        deploy_release.cmd_rollback(tmp_path, **flags)
    assert deploy_release.cmd_status(tmp_path)["current"] is None


@pytest.mark.parametrize("bad_value", [None, False, "0", 0.0, -1])
def test_invalid_inventory_count_does_not_become_zero(tmp_path, monkeypatch, bad_value):
    contents = dict(HEALTH, active_or_unknown_commands_count=bad_value)
    monkeypatch.setattr(deploy_release, "_load_exec_control_token", lambda *_args: "")
    monkeypatch.setattr(deploy_release, "_http_get_control_json", lambda *_args, **_kwargs: (200, contents))
    with pytest.raises(RuntimeError, match="incomplete or invalid execution inventory"):
        deploy_release._check_execution_deploy_safety(tmp_path, exec_control_url="http://127.0.0.1:9")


def test_explicit_quiet_inventory_allows_same_gate_for_install_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_release, "_load_exec_control_token", lambda *_args: "")
    monkeypatch.setattr(deploy_release, "_http_get_control_json", lambda *_args, **_kwargs: (200, HEALTH))
    assert deploy_release._check_execution_deploy_safety(tmp_path, exec_control_url="http://127.0.0.1:9") == HEALTH
