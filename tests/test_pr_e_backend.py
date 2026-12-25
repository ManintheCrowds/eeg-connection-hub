# PURPOSE: PR E backend checks: JSON Content-Type enforcement (415) on calibration and the
#          agent-outlet gate, loopback/auth guards on /mcp/gate, fail-closed paused MCP reads,
#          read receipts, and read-only MCP status in /ui/config.json and /health.
from __future__ import annotations

import asyncio
import json
import socket
import urllib.request
from typing import Any

import pytest
from test_integration import _free_port, running_hub
from test_ui_guardrails import _raw

from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.mcp_state_outlet import DerivedStateStore, PassiveBCIMCPServer

TOKEN = "pr-e-test-token-0123456789abcdef"  # synthetic test value, not a real secret


def _envelope(stream_id: str = "muse-1") -> dict[str, Any]:
    return {
        "stream_id": stream_id,
        "session_id": "s",
        "session_label": "label",
        "features": {
            "ts": 1.0,
            "bands": {"delta": 0.2, "theta": 0.2, "alpha": 0.4, "beta": 0.2},
            "quality": {"status": "safe"},
            "drive_safe": True,
            "artifact": False,
        },
        "mindfulness": {
            "contact_quality": {"overall_status": "good", "overall_score": 0.9, "channels": {}},
            "cues": {"calm_ratio": 2.0, "focus_ratio": 0.5},
            "calibration": {"phase": "complete", "baseline_ready": True, "progress": 1.0},
        },
    }


def _call(mcp: PassiveBCIMCPServer, name: str) -> dict[str, Any]:
    resp = mcp.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}
    )
    assert resp is not None and "result" in resp, resp
    return resp["result"]["structuredContent"]


# --------------------------------------------------------------------------- store gate


def test_store_pause_gates_every_read_and_tracks_reads() -> None:
    store = DerivedStateStore()
    store.update_from_envelope(_envelope())
    assert store.gate_status()["last_read_at"] is None
    assert store.get_state("muse-1")["cues"]["calm_ratio"] == 2.0
    before = store.gate_status()
    assert before["read_count"] == 1 and before["last_read_at"] is not None
    assert store.gate_status()["read_count"] == 1  # status polling is not an agent read

    assert store.set_paused(True) is True
    gated = store.get_state("muse-1")
    assert gated is not None
    assert gated["gated"] is True and gated["paused"] is True and gated["status"] == "paused"
    for leaked in ("cues", "z_scores", "bands", "contact_quality", "cue_flags", "calibration"):
        assert leaked not in gated
    assert gated["quality"]["drive_safe"] is False
    assert store.get_state("missing") is None
    listed = store.list_streams()
    assert listed == [{"stream_id": "muse-1", "gated": True, "paused": True, "status": "paused"}]
    assert "cues" not in store.get_all_states()["muse-1"]

    store.set_paused(False)
    assert store.get_state("muse-1")["cues"]["calm_ratio"] == 2.0
    with pytest.raises(TypeError):
        store.set_paused("yes")  # type: ignore[arg-type]


def test_mcp_tools_and_resources_report_gated_without_cue_values() -> None:
    store = DerivedStateStore()
    store.update_from_envelope(_envelope())
    mcp = PassiveBCIMCPServer(store)
    store.set_paused(True)
    for tool in ("list_streams", "get_passive_bci_state", "get_contact_quality", "get_cue_flags"):
        payload = _call(mcp, tool)
        assert payload["gated"] is True and payload["paused"] is True, tool
        text = json.dumps(payload)
        for leaked in ("calm_ratio", '"contact_quality"', '"cue_flags"', '"z_scores"', '"bands"'):
            assert leaked not in text, (tool, leaked)
    for uri in ("eeg://streams", "eeg://state/latest", "eeg://streams/muse-1/state"):
        resp = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": uri}}
        )
        assert resp is not None
        body = json.loads(resp["result"]["contents"][0]["text"])
        assert body.get("gated") is True, uri
        assert "calm_ratio" not in json.dumps(body)
    # Still strictly read-only: no tool can change the gate.
    resp = mcp.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "resume_outlet"}}
    )
    assert resp is not None and resp["error"]["code"] == -32602
    store.set_paused(False)
    assert _call(mcp, "get_passive_bci_state")["streams"]["muse-1"]["cues"]["calm_ratio"] == 2.0


# --------------------------------------------------------------------------- HTTP


def _cfg(**kw: Any) -> HubConfig:
    kw.setdefault("host", "127.0.0.1")
    return HubConfig(ws_port=_free_port(), http_port=_free_port(), synth_streams=1, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/calibration/start", "/calibration/cancel"])
@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"}],
)
async def test_calibration_posts_require_json_content_type(path: str, headers: dict[str, str]) -> None:
    cfg = _cfg()
    async with running_hub(cfg):
        status, hdrs, body = await _raw(cfg.http_port, "POST", path, headers=headers, body="{}")
        assert status == 415, (path, headers, status)
        assert json.loads(body)["error"] == "Content-Type: application/json required"
        assert hdrs.get("x-content-type-options") == ["nosniff"]
        # The rejected request did not change calibration.
        _, _, cal = await _raw(cfg.http_port, "GET", "/calibration")
        assert all(v["phase"] == "idle" for v in json.loads(cal)["streams"].values())


@pytest.mark.asyncio
async def test_calibration_accepts_json_with_charset() -> None:
    cfg = _cfg()
    async with running_hub(cfg):
        status, _, _ = await _raw(
            cfg.http_port,
            "POST",
            "/calibration/start",
            headers={"Content-Type": "application/json; charset=utf-8"},
            body="{}",
        )
        assert status == 200


@pytest.mark.asyncio
async def test_mcp_gate_status_pause_resume_and_validation() -> None:
    cfg = _cfg(mcp_port=_free_port())
    async with running_hub(cfg) as hub:
        status, _, body = await _raw(cfg.http_port, "GET", "/mcp/gate")
        assert status == 200
        mcp = json.loads(body)["mcp"]
        assert mcp["enabled"] is True and mcp["bind"] == "127.0.0.1" and mcp["port"] == cfg.mcp_port
        assert mcp["paused"] is False and mcp["read_only"] is True and mcp["last_read_at"] is None

        # An agent read through the MCP outlet shows up as a read receipt.
        req = urllib.request.Request(
            f"http://127.0.0.1:{cfg.mcp_port}/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "list_streams", "arguments": {}},
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        await asyncio.to_thread(lambda: urllib.request.urlopen(req, timeout=5).read())
        _, _, body = await _raw(cfg.http_port, "GET", "/mcp/gate")
        assert json.loads(body)["mcp"]["last_read_at"] is not None

        status, _, body = await _raw(cfg.http_port, "POST", "/mcp/gate", body='{"paused": true}')
        assert status == 415
        status, _, _ = await _raw(
            cfg.http_port,
            "POST",
            "/mcp/gate",
            headers={"Content-Type": "text/plain"},
            body='{"paused": true}',
        )
        assert status == 415
        assert hub.derived_state_store.is_paused() is False

        for bad in ('{"paused": "yes"}', "{}", "[]", "not json", '{"paused": true, "x": 1}'):
            status, _, _ = await _raw(
                cfg.http_port, "POST", "/mcp/gate", headers={"Content-Type": "application/json"}, body=bad
            )
            assert status == 400, bad

        status, _, body = await _raw(
            cfg.http_port,
            "POST",
            "/mcp/gate",
            headers={"Content-Type": "application/json"},
            body='{"paused": true}',
        )
        assert status == 200 and json.loads(body)["mcp"]["paused"] is True
        assert hub.derived_state_store.is_paused() is True

        # Agents now get the gated status.
        resp = await asyncio.to_thread(lambda: urllib.request.urlopen(req, timeout=5).read())
        payload = json.loads(resp)["result"]["structuredContent"]
        assert payload["gated"] is True

        status, _, _ = await _raw(cfg.http_port, "DELETE", "/mcp/gate")
        assert status == 405

        status, _, body = await _raw(
            cfg.http_port,
            "POST",
            "/mcp/gate",
            headers={"Content-Type": "application/json"},
            body='{"paused": false}',
        )
        assert status == 200 and json.loads(body)["mcp"]["paused"] is False

        _, _, health = await _raw(cfg.http_port, "GET", "/health")
        assert json.loads(health)["mcp"]["enabled"] is True
        _, _, ui = await _raw(cfg.http_port, "GET", "/ui/config.json")
        assert json.loads(ui)["mcp"] == {"enabled": True, "bind": "127.0.0.1", "port": cfg.mcp_port}


@pytest.mark.asyncio
async def test_mcp_status_when_outlet_disabled() -> None:
    cfg = _cfg()
    async with running_hub(cfg):
        _, _, body = await _raw(cfg.http_port, "GET", "/mcp/gate")
        mcp = json.loads(body)["mcp"]
        assert mcp["enabled"] is False and mcp["port"] is None and mcp["bind"] is None
        _, _, ui = await _raw(cfg.http_port, "GET", "/ui/config.json")
        assert json.loads(ui)["mcp"] == {"enabled": False, "bind": None, "port": None}


@pytest.mark.asyncio
async def test_mcp_gate_requires_token_when_configured() -> None:
    cfg = _cfg(host="0.0.0.0", allow_lan=True, access_token=TOKEN)
    async with running_hub(cfg):
        status, _, _ = await _raw(cfg.http_port, "GET", "/mcp/gate")
        assert status == 401
        status, _, _ = await _raw(
            cfg.http_port,
            "POST",
            "/mcp/gate",
            headers={"Content-Type": "application/json"},
            body='{"paused": true}',
        )
        assert status == 401
        status, _, _ = await _raw(
            cfg.http_port, "GET", "/mcp/gate", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert status == 200


def test_mcp_gate_loopback_helper_rejects_lan_peer() -> None:
    from eeg_connection_hub.hub_server import is_loopback_peer

    assert is_loopback_peer(("127.0.0.1", 1)) is True
    assert is_loopback_peer(("192.0.2.10", 1)) is False
    assert socket is not None
