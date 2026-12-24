# PURPOSE: Verify LSL hardware contract alignment, read-only loopback passive-BCI MCP
#          state outlet, fail-closed raw_eeg/loopback guardrails, and <200 ms DSP latency
#          under concurrent MCP reads.
"""Deterministic tests for LSL hardware contract and passive-BCI MCP state outlet."""

from __future__ import annotations

import http.client
import io
import json
import pathlib
import socket
import threading
import time
from typing import Any

import numpy as np
import pytest

from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.features import EEG_CHANNELS, features_from_buffer, synth_features
from eeg_connection_hub.hub_server import EEGConnectionHub
from eeg_connection_hub.mcp_state_outlet import (
    DEFAULT_MCP_MAX_CONCURRENT_CONNECTIONS,
    DEFAULT_MCP_REQUEST_TIMEOUT_S,
    MAX_HTTP_BODY_BYTES,
    MCP_PROTOCOL_VERSION,
    PASSIVE_BCI_SCHEMA,
    DerivedStateStore,
    LoopbackMCPHTTPServer,
    PassiveBCIMCPServer,
    RawEEGForbiddenError,
    extract_passive_bci_state,
    require_loopback_host,
    serve_stdio,
)
from eeg_connection_hub.mcp_state_outlet import main as mcp_main
from eeg_connection_hub.mindfulness_dsp import (
    BaselineCalibrator,
    analyze_eeg_window,
    synth_mindfulness_state,
)
from eeg_connection_hub.schemas import build_envelope
from eeg_connection_hub.stream_mapping import (
    EEG_SAMPLE_RATE_HZ,
    IMU_SAMPLE_RATE_HZ,
    MAX_TIMESTAMP_AGE_SEC,
    MAX_TIMESTAMP_FUTURE_SKEW_SEC,
    PPG_SAMPLE_RATE_HZ,
    REQUIRED_EEG_CHANNELS,
    validate_lsl_chunk_timestamps,
)


def _make_calibrated_envelope(
    stream_id: str = "muse-synth-1",
    *,
    blink: bool = False,
    jaw_clench: bool = False,
    motion: bool = False,
    motion_available: bool = False,
    contact_override: dict[str, str] | None = None,
    clipping: bool = False,
) -> dict[str, Any]:
    calibrator = BaselineCalibrator()
    calibrator.start(eyes_open_sec=1.0, eyes_closed_sec=1.0, now=0.0)
    for step in range(25):
        t = step * 0.1
        f = synth_features(t, stream_index=1)
        synth_mindfulness_state(t, stream_index=1, bands=f["bands"], calibrator=calibrator, now=t)
    feats = synth_features(3.0, stream_index=1)
    mind = synth_mindfulness_state(
        3.0, stream_index=1, bands=feats["bands"], calibrator=calibrator, now=3.0
    ).to_dict()
    mind["artifacts"]["blink"] = blink
    mind["artifacts"]["jaw_clench"] = jaw_clench
    mind["artifacts"]["motion"] = motion
    mind["artifacts"]["motion_available"] = motion_available
    mind["artifacts"]["clipping"] = clipping
    mind["artifacts"]["any_artifact"] = bool(blink or jaw_clench or motion or clipping)
    if contact_override:
        for ch, status in contact_override.items():
            mind["contact_quality"]["channels"][ch]["status"] = status
    return build_envelope(
        stream_id=stream_id,
        session_id="0123456789abcdef",
        session_label="participant-001",
        features=feats,
        mindfulness=mind,
    )


def _synthetic_eeg_window(seed: int, n_samples: int = 512, sfreq: float = 256.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(n_samples, dtype=np.float64) / sfreq
    alpha = 18.0 * np.sin(2.0 * np.pi * 10.0 * t)
    theta = 8.0 * np.sin(2.0 * np.pi * 6.0 * t)
    beta = 5.0 * np.sin(2.0 * np.pi * 18.0 * t)
    cols = [
        alpha + theta + beta + rng.normal(0.0, 2.0, size=n_samples)
        for _ in range(len(EEG_CHANNELS))
    ]
    return np.column_stack(cols)


class TestLSLHardwareContract:
    def test_contract_constants_and_timestamp_rules(self) -> None:
        assert REQUIRED_EEG_CHANNELS == ("TP9", "AF7", "AF8", "TP10")
        assert EEG_SAMPLE_RATE_HZ == 256.0
        assert IMU_SAMPLE_RATE_HZ == 52.0
        assert PPG_SAMPLE_RATE_HZ == 64.0
        assert MAX_TIMESTAMP_FUTURE_SKEW_SEC == 0.25
        assert MAX_TIMESTAMP_AGE_SEC == 1.0

        now = 500.0
        # Exact boundary passes.
        assert validate_lsl_chunk_timestamps([now - 0.1, now + 0.25], sample_count=2, now=now) == 500.25
        # > 0.25 s future skew fails closed.
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps([now, now + 0.251], sample_count=2, now=now)
        # Unix epoch wall-clock timestamps (e.g. muselsl without --lsltime) fail closed.
        with pytest.raises(ValueError, match="future LSL sample timestamps"):
            validate_lsl_chunk_timestamps([1_700_000_000.0], sample_count=1, now=now)
        # > 1.0 s stale timestamps fail closed.
        with pytest.raises(ValueError, match="stale LSL sample timestamps"):
            validate_lsl_chunk_timestamps([now - 1.001], sample_count=1, now=now)

    def test_contract_doc_present_and_accurate(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        doc = (repo_root / "docs" / "LSL_HARDWARE_CONTRACT.md").read_text(encoding="utf-8")
        for token in (
            "TP9",
            "AF7",
            "AF8",
            "TP10",
            "256 Hz",
            "52 Hz",
            "64 Hz",
            "--lsltime",
            "0.25",
            "ADS1299",
            "not cleared for clinical or diagnostic use",
        ):
            assert token in doc


class TestPassiveBCIMCPState:
    def test_read_only_tools_and_resources(self) -> None:
        store = DerivedStateStore()
        store.update_from_envelope(
            _make_calibrated_envelope(
                "muse-synth-1",
                blink=True,
                motion=True,
                motion_available=True,
            )
        )
        mcp = PassiveBCIMCPServer(store)

        init_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp is not None
        assert init_resp["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION

        assert mcp.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
        assert mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {},
        }

        tools_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert tools_resp is not None
        tools = tools_resp["result"]["tools"]
        assert {t["name"] for t in tools} == {
            "list_streams",
            "get_passive_bci_state",
            "get_contact_quality",
            "get_cue_flags",
        }
        for tool in tools:
            assert tool["annotations"]["readOnlyHint"] is True
            assert tool["annotations"]["destructiveHint"] is False

        state_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_passive_bci_state", "arguments": {"stream_id": "muse-synth-1"}},
            }
        )
        assert state_resp is not None
        payload = state_resp["result"]["structuredContent"]
        assert payload["schema"] == PASSIVE_BCI_SCHEMA
        stream = payload["streams"]["muse-synth-1"]
        assert "raw_eeg" not in json.dumps(payload)
        assert stream["calibration"]["baseline_ready"] is True
        assert isinstance(stream["z_scores"]["calm"], float)
        assert isinstance(stream["z_scores"]["focus"], float)
        assert set(stream["contact_quality"]["channels"]) == set(EEG_CHANNELS)
        assert stream["cue_flags"]["high_snr_blink"] is True
        assert stream["cue_flags"]["high_snr_imu_motion"] is True

        cq_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_contact_quality", "arguments": {}},
            }
        )
        assert cq_resp is not None
        assert "muse-synth-1" in cq_resp["result"]["structuredContent"]["streams"]

        cue_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "get_cue_flags", "arguments": {"stream_id": "muse-synth-1"}},
            }
        )
        assert cue_resp is not None
        flags = cue_resp["result"]["structuredContent"]["streams"]["muse-synth-1"]["cue_flags"]
        assert flags["high_snr_blink"] is True
        assert flags["high_snr_imu_motion"] is True

        res_list = mcp.handle_message({"jsonrpc": "2.0", "id": 7, "method": "resources/list"})
        assert res_list is not None
        uris = {r["uri"] for r in res_list["result"]["resources"]}
        assert {"eeg://streams", "eeg://state/latest", "eeg://streams/muse-synth-1/state"} <= uris

        res_read = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "resources/read",
                "params": {"uri": "eeg://streams/muse-synth-1/state"},
            }
        )
        assert res_read is not None
        decoded = json.loads(res_read["result"]["contents"][0]["text"])
        assert decoded["stream_id"] == "muse-synth-1"
        assert "raw_eeg" not in decoded

    def test_high_snr_cue_flags_require_clean_contact(self) -> None:
        env_poor_frontal = _make_calibrated_envelope(
            blink=True,
            contact_override={"AF7": "poor"},
        )
        st1 = extract_passive_bci_state(env_poor_frontal)
        assert st1["cue_flags"]["blink"] is True
        assert st1["cue_flags"]["high_snr_blink"] is False

        env_clipping = _make_calibrated_envelope(blink=True, clipping=True)
        st2 = extract_passive_bci_state(env_clipping)
        assert st2["cue_flags"]["high_snr_blink"] is False

        env_jaw_good = _make_calibrated_envelope(jaw_clench=True)
        assert extract_passive_bci_state(env_jaw_good)["cue_flags"]["high_snr_jaw_clench"] is True

        env_jaw_poor = _make_calibrated_envelope(jaw_clench=True, contact_override={"TP10": "off"})
        assert extract_passive_bci_state(env_jaw_poor)["cue_flags"]["high_snr_jaw_clench"] is False

        env_imu_unavailable = _make_calibrated_envelope(motion=True, motion_available=False)
        assert extract_passive_bci_state(env_imu_unavailable)["cue_flags"]["high_snr_imu_motion"] is False

    def test_fail_closed_raw_eeg_rejection(self) -> None:
        store = DerivedStateStore()
        env = _make_calibrated_envelope()
        env["features"]["raw_eeg"] = [[1.0, 2.0, 3.0, 4.0]]
        with pytest.raises(RawEEGForbiddenError):
            extract_passive_bci_state(env)
        with pytest.raises(RawEEGForbiddenError):
            store.update_from_envelope(env)

        # Nested raw_eeg is also rejected fail-closed.
        env2 = _make_calibrated_envelope()
        env2["mindfulness"]["raw_eeg"] = [0.1, 0.2]
        with pytest.raises(RawEEGForbiddenError):
            extract_passive_bci_state(env2)

        # White-box fault injection: corrupted store entry fails closed at MCP response boundary.
        clean_env = _make_calibrated_envelope()
        store.update_from_envelope(clean_env)
        store._states["muse-synth-1"]["raw_eeg"] = [[9.9, 9.9, 9.9, 9.9]]
        mcp = PassiveBCIMCPServer(store)
        resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "get_passive_bci_state", "arguments": {"stream_id": "muse-synth-1"}},
            }
        )
        assert resp is not None
        assert resp["error"]["code"] == -32603
        assert "9.9" not in json.dumps(resp)

    def test_hub_strips_raw_eeg_before_updating_mcp_store(self) -> None:
        hub = EEGConnectionHub(HubConfig(enable_raw_eeg=True, synth_streams=0))
        hub.registry.register("muse-live-1", "Muse-DIY-EEG")
        buf = _synthetic_eeg_window(seed=7)
        feats = features_from_buffer(buf, 256.0)
        feats_with_raw = hub._attach_raw_if_enabled(feats, buf)
        assert "raw_eeg" in feats_with_raw
        mind = analyze_eeg_window(buf, 256.0).to_dict()
        env = hub._wrap("muse-live-1", feats_with_raw, mindfulness=mind)
        assert "raw_eeg" in env["features"]

        stored = hub.derived_state_store.get_state("muse-live-1")
        assert stored is not None
        assert "raw_eeg" not in json.dumps(stored)

    def test_fail_closed_unknown_and_mutating_methods_and_tools(self) -> None:
        store = DerivedStateStore()
        store.update_from_envelope(_make_calibrated_envelope())
        mcp = PassiveBCIMCPServer(store)

        for method in (
            "calibration/start",
            "sessions/delete",
            "tools/create",
            "resources/write",
            "sampling/createMessage",
        ):
            resp = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": {}})
            assert resp is not None
            assert resp["error"]["code"] == -32601

        for tool_name in ("start_calibration", "delete_sessions", "write_state"):
            resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {}},
                }
            )
            assert resp is not None
            assert resp["error"]["code"] == -32602

        bad_arg = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_passive_bci_state", "arguments": {"raw": True}},
            }
        )
        assert bad_arg is not None
        assert bad_arg["error"]["code"] == -32602

        bad_uri = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": "file:///etc/passwd"},
            }
        )
        assert bad_uri is not None
        assert bad_uri["error"]["code"] == -32602

    def test_stdio_transport_round_trip(self) -> None:
        store = DerivedStateStore()
        store.update_from_envelope(_make_calibrated_envelope())
        mcp = PassiveBCIMCPServer(store)
        stdin = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "list_streams", "arguments": {}},
                }
            )
            + "\n"
        )
        stdout = io.StringIO()
        assert serve_stdio(mcp, stdin=stdin, stdout=stdout) == 0
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        assert len(lines) == 2
        assert lines[0]["id"] == 1
        assert lines[1]["id"] == 2
        assert lines[1]["result"]["structuredContent"]["streams"][0]["stream_id"] == "muse-synth-1"


class TestLoopbackHTTPGuardrails:
    def test_refuses_non_loopback_hosts(self) -> None:
        for ok in ("127.0.0.1", "localhost", "::1"):
            assert require_loopback_host(ok) == ok
        for bad in ("0.0.0.0", "::", "192.168.1.5", "10.0.0.2", "example.com", ""):
            with pytest.raises(ValueError, match="loopback-only"):
                require_loopback_host(bad)
        store = DerivedStateStore()
        with pytest.raises(ValueError, match="loopback-only"):
            LoopbackMCPHTTPServer(PassiveBCIMCPServer(store), host="0.0.0.0", port=0)
        assert mcp_main(["--transport", "http", "--host", "0.0.0.0"]) == 2
        for bad_port in (-1, 70000, True):
            with pytest.raises(ValueError, match="mcp_port"):
                HubConfig(mcp_port=bad_port)  # type: ignore[arg-type]

    def test_http_endpoint_and_security_headers(self) -> None:
        store = DerivedStateStore()
        store.update_from_envelope(_make_calibrated_envelope())
        server = LoopbackMCPHTTPServer(PassiveBCIMCPServer(store), host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            # GET /health
            conn.request("GET", "/health")
            r = conn.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200
            assert body["read_only"] is True
            assert body["loopback_only"] is True
            assert r.getheader("Cache-Control") == "no-store"
            assert r.getheader("X-Content-Type-Options") == "nosniff"
            assert r.getheader("X-Frame-Options") == "DENY"

            # Valid POST /mcp
            req_body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "get_passive_bci_state", "arguments": {}},
                }
            ).encode("utf-8")
            conn.request("POST", "/mcp", body=req_body, headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            resp = json.loads(r.read().decode("utf-8"))
            assert r.status == 200
            assert "muse-synth-1" in resp["result"]["structuredContent"]["streams"]

            # Non-JSON Content-Type -> 415
            conn.request("POST", "/mcp", body=req_body, headers={"Content-Type": "text/plain"})
            r = conn.getresponse()
            r.read()
            assert r.status == 415

            # Non-POST on /mcp -> 405
            conn.request("GET", "/mcp")
            r = conn.getresponse()
            r.read()
            assert r.status == 405

            conn.request("DELETE", "/mcp")
            r = conn.getresponse()
            r.read()
            assert r.status == 405

            # Foreign Origin and opaque null Origin -> 403
            for bad_origin in ("https://evil.example", "null"):
                conn.request(
                    "POST",
                    "/mcp",
                    body=req_body,
                    headers={"Content-Type": "application/json", "Origin": bad_origin},
                )
                r = conn.getresponse()
                r.read()
                assert r.status == 403

            # Non-loopback Host (DNS rebinding) -> 403
            conn.request(
                "POST",
                "/mcp",
                body=req_body,
                headers={"Content-Type": "application/json", "Host": f"evil.example:{port}"},
            )
            r = conn.getresponse()
            r.read()
            assert r.status == 403

            # Oversized body -> 413
            oversized = b" " * (MAX_HTTP_BODY_BYTES + 1)
            conn.request("POST", "/mcp", body=oversized, headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            r.read()
            assert r.status == 413

            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class TestConcurrentMCPAndDSPLatency:
    def test_deterministic_dsp_under_200ms_with_concurrent_mcp_reads(self) -> None:
        store = DerivedStateStore()
        mcp = PassiveBCIMCPServer(store)
        windows = [_synthetic_eeg_window(seed=100 + i) for i in range(50)]

        # Seed initial state so reader threads read real snapshots immediately.
        cal_ref = BaselineCalibrator()
        cal_conc = BaselineCalibrator()
        ref_outputs: list[dict[str, Any]] = []
        for idx, win in enumerate(windows):
            mind = analyze_eeg_window(win, 256.0, calibrator=cal_ref, now=float(idx) * 0.1).to_dict()
            feats = features_from_buffer(win, 256.0)
            env = build_envelope(
                stream_id="muse-replay-1",
                session_id="replay-0001",
                session_label="participant-001",
                features=feats,
                mindfulness=mind,
            )
            ref_outputs.append(extract_passive_bci_state(env))

        store.update_from_envelope(
            build_envelope(
                stream_id="muse-replay-1",
                session_id="replay-0001",
                session_label="participant-001",
                features=features_from_buffer(windows[0], 256.0),
                mindfulness=analyze_eeg_window(windows[0], 256.0).to_dict(),
            )
        )

        stop_event = threading.Event()
        read_counts = [0, 0, 0, 0]
        reader_errors: list[str] = []

        def _reader(worker_idx: int) -> None:
            methods = (
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_passive_bci_state"},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_contact_quality"},
                },
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_cue_flags"}},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "eeg://state/latest"}},
            )
            req = methods[worker_idx % len(methods)]
            while not stop_event.is_set():
                resp = mcp.handle_message(req)
                if resp is None or "error" in resp:
                    reader_errors.append(f"worker {worker_idx}: {resp}")
                    return
                if "raw_eeg" in json.dumps(resp):
                    reader_errors.append(f"worker {worker_idx}: raw_eeg leaked")
                    return
                read_counts[worker_idx] += 1
                time.sleep(0.001)

        readers = [threading.Thread(target=_reader, args=(i,), daemon=True) for i in range(4)]
        for t in readers:
            t.start()

        latencies_ms: list[float] = []
        conc_outputs: list[dict[str, Any]] = []
        try:
            for idx, win in enumerate(windows):
                t0 = time.perf_counter()
                mind = analyze_eeg_window(win, 256.0, calibrator=cal_conc, now=float(idx) * 0.1).to_dict()
                feats = features_from_buffer(win, 256.0)
                env = build_envelope(
                    stream_id="muse-replay-1",
                    session_id="replay-0001",
                    session_label="participant-001",
                    features=feats,
                    mindfulness=mind,
                )
                state = store.update_from_envelope(env)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                conc_outputs.append(state)
        finally:
            stop_event.set()
            for t in readers:
                t.join(timeout=2.0)

        assert not reader_errors
        assert sum(read_counts) > 0
        # Deterministic DSP: cues, contact_quality, z_scores, and cue_flags match exactly.
        for ref, got in zip(ref_outputs, conc_outputs, strict=True):
            assert got["cues"] == ref["cues"]
            assert got["contact_quality"] == ref["contact_quality"]
            assert got["z_scores"] == ref["z_scores"]
            assert got["cue_flags"] == ref["cue_flags"]

        max_ms = max(latencies_ms)
        assert max_ms < 200.0, f"DSP + snapshot update exceeded 200 ms: max={max_ms:.2f} ms"


def _start_http_server(server: LoopbackMCPHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def _stop_http_server(server: LoopbackMCPHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def _wait_until(predicate: Any, timeout: float = 3.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _open_stalled_socket(port: int) -> socket.socket:
    """Connect and send an incomplete request (no terminating blank line)."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
    sock.sendall(b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n")
    return sock


def _mcp_worker_threads() -> int:
    return sum(1 for t in threading.enumerate() if t.name == "mcp-http-client")


def _post_mcp_tools_list(port: int) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
        conn.request("POST", "/mcp", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


class TestLoopbackHTTPMCPResourceLimits:
    def test_defaults_and_validation(self) -> None:
        store = DerivedStateStore()
        server = LoopbackMCPHTTPServer(PassiveBCIMCPServer(store), host="127.0.0.1", port=0)
        try:
            assert server.request_timeout == DEFAULT_MCP_REQUEST_TIMEOUT_S == 5.0
            assert server.max_concurrent_connections == DEFAULT_MCP_MAX_CONCURRENT_CONNECTIONS == 32
            assert server.active_connections == 0
        finally:
            server.server_close()
        for bad_timeout in (0, -1.0, float("nan"), float("inf"), True, "5"):
            with pytest.raises(ValueError, match="request_timeout"):
                LoopbackMCPHTTPServer(
                    PassiveBCIMCPServer(store),
                    port=0,
                    request_timeout=bad_timeout,  # type: ignore[arg-type]
                )
        for bad_cap in (0, -3, 1.5, True, "2"):
            with pytest.raises(ValueError, match="max_concurrent_connections"):
                LoopbackMCPHTTPServer(
                    PassiveBCIMCPServer(store),
                    port=0,
                    max_concurrent_connections=bad_cap,  # type: ignore[arg-type]
                )

    def test_stalled_connection_times_out_and_releases_slot(self) -> None:
        store = DerivedStateStore()
        store.update_from_envelope(_make_calibrated_envelope())
        server = LoopbackMCPHTTPServer(
            PassiveBCIMCPServer(store),
            host="127.0.0.1",
            port=0,
            request_timeout=0.25,
            max_concurrent_connections=1,
        )
        port = server.server_address[1]
        thread = _start_http_server(server)
        stalled: socket.socket | None = None
        try:
            t0 = time.monotonic()
            stalled = _open_stalled_socket(port)
            assert _wait_until(lambda: server.active_connections == 1)
            stalled.settimeout(3.0)
            # Server closes the stalled socket once the request timeout elapses.
            assert stalled.recv(4096) == b""
            elapsed = time.monotonic() - t0
            assert 0.2 <= elapsed < 2.5, f"stalled socket closed after {elapsed:.2f}s"
            assert _wait_until(lambda: server.active_connections == 0)
            # Slot is free again: with a cap of 1, a valid request succeeds.
            status, payload = _post_mcp_tools_list(port)
            assert status == 200
            assert payload["id"] == 1
            assert _wait_until(lambda: server.active_connections == 0)
        finally:
            if stalled is not None:
                stalled.close()
            _stop_http_server(server, thread)

    def test_connection_cap_returns_503_without_extra_threads(self) -> None:
        store = DerivedStateStore()
        store.update_from_envelope(_make_calibrated_envelope())
        server = LoopbackMCPHTTPServer(
            PassiveBCIMCPServer(store),
            host="127.0.0.1",
            port=0,
            request_timeout=5.0,
            max_concurrent_connections=2,
        )
        port = server.server_address[1]
        thread = _start_http_server(server)
        stalled: list[socket.socket] = []
        baseline_workers = _mcp_worker_threads()
        try:
            for _ in range(2):
                stalled.append(_open_stalled_socket(port))
            assert _wait_until(lambda: server.active_connections == 2)
            assert _wait_until(lambda: _mcp_worker_threads() == baseline_workers + 2)

            third = socket.create_connection(("127.0.0.1", port), timeout=3.0)
            try:
                t0 = time.monotonic()
                chunks: list[bytes] = []
                while True:
                    chunk = third.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                elapsed = time.monotonic() - t0
            finally:
                third.close()
            response = b"".join(chunks)
            assert response.startswith(b"HTTP/1.1 503 Service Unavailable\r\n")
            assert b"\r\nConnection: close\r\n" in response
            assert b"\r\nX-Content-Type-Options: nosniff\r\n" in response
            assert b"\r\nCache-Control: no-store\r\n" in response
            assert elapsed < 2.0, f"503 rejection took {elapsed:.2f}s"
            # Rejected connection never spawned a worker thread or took a slot.
            assert _mcp_worker_threads() == baseline_workers + 2
            assert server.active_connections == 2

            # Release the stalled sockets; their slots must be freed.
            for sock in stalled:
                sock.close()
            stalled.clear()
            assert _wait_until(lambda: server.active_connections == 0)
            assert _wait_until(lambda: _mcp_worker_threads() == baseline_workers)

            status, payload = _post_mcp_tools_list(port)
            assert status == 200
            assert payload["id"] == 1
        finally:
            for sock in stalled:
                sock.close()
            _stop_http_server(server, thread)
