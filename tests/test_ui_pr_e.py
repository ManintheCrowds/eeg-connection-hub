# PURPOSE: Node-driven checks for PR E (UI trust and organic/synth control strip): recording
#          hydration after reload, baseline confirm/countdown, clearing stale panels, stream
#          list refresh, visible control and config errors, non-colour contact glyphs, the
#          data-path strip, the agent-outlet pause toggle, and eyes-closed mode.
from __future__ import annotations

from typing import Any

from test_ui_js import SID, _run

S1 = "stream-a"
S2 = "stream-b"
SNAP = [
    "page-status",
    "auth-panel",
    "session-msg",
    "session-start",
    "session-stop",
    "stream-select",
    "cal-start",
    "cal-cancel",
    "cal-status",
    "cal-progress",
    "cal-phase-prompt",
    "cal-skipped",
    "contact-summary",
    "contact-list",
    "m-calm",
    "m-zscores",
    "cue-status",
    "breath-phase",
    "orb",
    "orb-core",
    "dp-source",
    "dp-stream",
    "dp-drive",
    "dp-dose",
    "dp-mcp",
    "dp-mcp-read",
    "mcp-gate",
    "mcp-gate-msg",
    "eyes-closed-toggle",
    "conn-status",
]


def run(
    steps: list[dict[str, Any]] | None = None, routes: dict[str, Any] | None = None, boot: bool = True
) -> dict:
    scenario: dict[str, Any] = {"boot": boot, "steps": steps or [], "snapshot": SNAP}
    base = {
        "/ui/config.json": {
            "status": 200,
            "body": {
                "ws_port": 1,
                "auth_required": False,
                "session_logging": True,
                "mcp": {"enabled": False, "bind": None, "port": None},
            },
        },
        "/sessions": {"status": 200, "body": {"sessions": []}},
        "/streams": {
            "status": 200,
            "body": {"streams": [{"stream_id": S1, "lsl_name": "Muse", "stale": False}]},
        },
        "/mcp/gate": {"status": 200, "body": {"mcp": {"enabled": False, "paused": False}}},
    }
    base.update(routes or {})
    return _run(scenario, base)


def frame(
    stream: str = S1,
    *,
    mind: bool = True,
    status: str = "safe",
    source: str = "lsl-live",
    contact: str = "good",
    phase: str = "idle",
    message: str = "",
) -> dict[str, Any]:
    env: dict[str, Any] = {
        "stream_id": stream,
        "features": {
            "bands": {"delta": 0.2, "theta": 0.2, "alpha": 0.4, "beta": 0.2},
            "quality": {"status": status, "message": message},
            "artifact": False,
            "source": source,
            "drive_safe": status == "safe",
            "controls": {"dose": 0.5, "speed": 1.1, "cplx": 0.6, "pulse": 0.2},
        },
    }
    if mind:
        env["mindfulness"] = {
            "contact_quality": {
                "overall_status": contact,
                "overall_score": 0.9,
                "channels": {
                    ch: {"status": st}
                    for ch, st in zip(("TP9", "AF7", "AF8", "TP10"), (contact, "fair", "poor", "off"))
                },
            },
            "artifacts": {},
            "cues": {"iaf_hz": 10.0},
            "z_scores": {"calm": 0.5, "focus": -0.2, "alpha": 0.1},
            "calibration": {"phase": phase, "progress": 0.0},
            "spectrogram": {"bins": [0.1] * 30},
        }
    return env


# --------------------------------------------------------------------------- P1-1 recording hydration


def test_reload_restores_active_recording_and_enables_stop() -> None:
    out = run(
        routes={
            "/sessions": {
                "status": 200,
                "body": {
                    "sessions": [
                        {"session_id": "old", "stream_id": S1, "recording": False},
                        {"session_id": SID, "stream_id": S1, "recording": True},
                    ]
                },
            }
        }
    )
    assert out["state"]["recordingId"] == SID
    assert out["elements"]["session-stop"]["disabled"] is False
    assert out["elements"]["session-start"]["disabled"] is True
    assert "restored" in out["elements"]["session-msg"]["text"]
    assert S1 in out["elements"]["session-msg"]["text"]


def test_reload_without_active_recording_leaves_start_enabled() -> None:
    out = run()
    assert out["state"]["recordingId"] is None
    assert out["elements"]["session-start"]["disabled"] is False
    assert out["elements"]["session-stop"]["disabled"] is True


def test_start_conflict_recovers_running_recording() -> None:
    routes = {
        "POST /sessions/start": {
            "status": 409,
            "body": {"error": "a session is already recording for this stream"},
        }
    }
    out = run([{"clickSessionStart": True}], routes)
    # /sessions still reports nothing active, so the 409 text is shown and nothing is invented.
    assert "already recording" in out["elements"]["session-msg"]["text"]


def test_logging_off_disables_recording_up_front() -> None:
    out = run(
        routes={
            "/ui/config.json": {
                "status": 200,
                "body": {"ws_port": 1, "auth_required": False, "session_logging": False},
            }
        }
    )
    assert out["elements"]["session-start"]["disabled"] is True
    assert "--log-sessions" in out["elements"]["session-msg"]["text"]


# --------------------------------------------------------------------------- P1-2 baseline confirm


COMPLETE = {"phase": "complete", "baseline_ready": True, "progress": 1.0}


def test_completed_baseline_relabels_cancel_to_reset_and_requires_confirm() -> None:
    out = run([{"envelope": frame()}, {"calibration": COMPLETE}])
    assert out["elements"]["cal-cancel"]["text"] == "Reset baseline"
    assert out["elements"]["cal-cancel"]["disabled"] is False
    assert out["elements"]["cal-start"]["text"] == "Restart 2-min baseline"

    out = run([{"envelope": frame()}, {"calibration": COMPLETE}, {"clickCalCancel": True}])
    assert out["elements"]["cal-cancel"]["text"] == "Confirm reset baseline"
    assert "POST /calibration/cancel" not in [r["method"] + " " + r["path"] for r in out["requests"]]

    out = run(
        [
            {"envelope": frame()},
            {"calibration": COMPLETE},
            {"clickCalCancel": True},
            {"clickCalCancel": True},
        ],
        {"/calibration/cancel": {"status": 200, "body": {"calibration": {"phase": "idle"}}}},
    )
    assert any(r["method"] == "POST" and r["path"] == "/calibration/cancel" for r in out["requests"])
    assert out["elements"]["cal-cancel"]["text"] == "Cancel baseline"
    assert out["elements"]["cal-cancel"]["disabled"] is True


def test_restarting_completed_baseline_requires_confirm() -> None:
    out = run([{"envelope": frame()}, {"calibration": COMPLETE}, {"clickCalStart": True}])
    assert out["elements"]["cal-start"]["text"] == "Confirm restart baseline"
    assert not any(r["path"] == "/calibration/start" for r in out["requests"])
    out = run(
        [{"envelope": frame()}, {"calibration": COMPLETE}, {"clickCalStart": True}, {"clickCalStart": True}],
        {"/calibration/start": {"status": 200, "body": {"calibration": {"phase": "eyes_open"}}}},
    )
    assert any(r["path"] == "/calibration/start" for r in out["requests"])


def test_cancel_during_baseline_needs_no_confirm() -> None:
    out = run(
        [
            {"envelope": frame()},
            {"calibration": {"phase": "eyes_open", "elapsed_sec": 5}},
            {"clickCalCancel": True},
        ],
        {"/calibration/cancel": {"status": 200, "body": {"calibration": {"phase": "idle"}}}},
    )
    assert any(r["path"] == "/calibration/cancel" for r in out["requests"])


# --------------------------------------------------------------------------- P1-3 + P2-3 countdown


def test_baseline_countdown_is_per_phase_with_progress_prompt_and_skipped() -> None:
    eo = {
        "phase": "eyes_open",
        "eyes_open_sec": 60,
        "eyes_closed_sec": 60,
        "elapsed_sec": 10,
        "remaining_sec": 110,
        "progress": 10 / 120,
        "artifact_skipped": 3,
        "eyes_open_samples": 7,
        "eyes_closed_samples": 0,
    }
    out = run([{"envelope": frame()}, {"calibration": eo}])
    text = out["elements"]["cal-status"]["text"]
    assert "50s left in this phase" in text and "110s total left" in text
    assert abs(float(out["elements"]["cal-progress"]["value"]) - 10 / 120) < 1e-9
    assert "eyes open" in out["elements"]["cal-phase-prompt"]["text"]
    assert out["elements"]["cal-skipped"]["text"].startswith("3 windows skipped (blink/jaw/motion)")

    ec = dict(eo, phase="eyes_closed", elapsed_sec=75, remaining_sec=45, progress=75 / 120)
    out = run([{"envelope": frame()}, {"calibration": ec}])
    assert "45s left in this phase" in out["elements"]["cal-status"]["text"]
    assert out["elements"]["cal-phase-prompt"]["text"] == "Now close your eyes and keep them closed."
    assert "switch" in out["elements"]["cal-phase-prompt"]["classes"]


# --------------------------------------------------------------------------- P1-4 / P1-5 clearing


def test_error_frame_without_mindfulness_clears_live_panels() -> None:
    out = run([{"envelope": frame()}, {"envelope": frame(mind=False, status="error")}])
    assert out["state"]["noLive"] is True
    assert out["elements"]["contact-summary"]["text"] == "Contact: off (no live data)"
    assert all(g["glyph"] == "×" and "q-off" in g["classes"] for g in out["glyphs"].values())
    assert out["elements"]["m-zscores"]["text"] == "–"
    assert "No live data" in out["elements"]["cue-status"]["text"]
    assert "stale" in out["elements"]["orb"]["classes"]
    assert out["elements"]["dp-drive"]["text"] == "Drive gate: closed"


def test_charging_message_is_surfaced() -> None:
    out = run(
        [{"envelope": frame()}, {"envelope": frame(mind=False, status="error", message="headset charging")}]
    )
    assert "charging" in out["elements"]["cue-status"]["text"]
    assert "charging" in out["elements"]["dp-stream"]["text"]


def test_stream_switch_clears_previous_stream_and_resets_stale_timer() -> None:
    routes = {
        "/streams": {
            "status": 200,
            "body": {"streams": [{"stream_id": S1, "stale": False}, {"stream_id": S2, "stale": False}]},
        },
        "/calibration?stream_id=stream-b": {"status": 200, "body": {"calibration": {"phase": "idle"}}},
    }
    out = run([{"envelope": frame(S1)}, {"envelope": frame(S2)}, {"selectStream": S2}], routes)
    assert out["state"]["streamId"] == S2
    assert out["state"]["latestAt"] == 0
    assert out["elements"]["m-calm"]["text"] == "–"
    assert "Waiting for data" in out["elements"]["cue-status"]["text"]
    assert "/calibration?stream_id=stream-b" in out["calls"]


# --------------------------------------------------------------------------- P1-6 stream list


def test_stream_list_comes_from_catalog_and_marks_stale() -> None:
    routes = {
        "/streams": {
            "status": 200,
            "body": {
                "streams": [
                    {"stream_id": S1, "lsl_name": "Muse A", "stale": False},
                    {"stream_id": S2, "lsl_name": "Muse B", "stale": True},
                ]
            },
        }
    }
    out = run([{"envelope": frame(S1)}, {"envelope": frame(S2)}], routes)
    labels = {o["value"]: o["text"] for o in out["elements"]["stream-select"]["options"]}
    assert labels[S1] == "Muse A (stream-a)"
    assert labels[S2].endswith("· stale")


def test_single_active_stream_is_auto_selected() -> None:
    routes = {
        "/streams": {
            "status": 200,
            "body": {"streams": [{"stream_id": S1, "stale": True}, {"stream_id": S2, "stale": False}]},
        }
    }
    out = run([{"envelope": frame(S1)}], routes)
    assert out["state"]["streamId"] == S2


# --------------------------------------------------------------------------- P1-7 / P1-8 errors


def test_network_failure_on_baseline_start_is_visible() -> None:
    out = run(
        [{"envelope": frame()}, {"clickCalStart": True}], {"/calibration/start": {"networkError": True}}
    )
    assert out["elements"]["cal-status"]["text"].startswith("Could not reach the hub")


def test_baseline_401_reopens_unlock_panel() -> None:
    out = run(
        [{"envelope": frame()}, {"clickCalStart": True}],
        {"/calibration/start": {"status": 401, "body": {"error": "unauthorized"}}},
    )
    assert "hidden" not in out["elements"]["auth-panel"]["classes"]
    assert "unlock" in out["elements"]["cal-status"]["text"]


def test_baseline_403_explains_loopback_only() -> None:
    out = run(
        [
            {"envelope": frame()},
            {"clickCalCancel": False},
            {"calibration": {"phase": "eyes_open"}},
            {"clickCalCancel": True},
        ],
        {"/calibration/cancel": {"status": 403, "body": {"error": "calibration is loopback-only"}}},
    )
    assert out["elements"]["cal-status"]["text"] == "Baseline controls work only on this computer."


def test_network_failure_on_recording_start_is_visible() -> None:
    out = run([{"clickSessionStart": True}], {"/sessions/start": {"networkError": True}})
    assert out["elements"]["session-msg"]["text"].startswith("Could not reach the hub")


def test_config_load_failure_is_shown_outside_hidden_app() -> None:
    out = run(routes={"/ui/config.json": {"networkError": True}})
    assert "hidden" not in out["elements"]["page-status"]["classes"]
    assert "Could not reach the hub" in out["elements"]["page-status"]["text"]


# --------------------------------------------------------------------------- P1-10 contact glyphs


def test_contact_ring_uses_glyphs_and_accessible_text() -> None:
    out = run([{"envelope": frame(contact="good")}])
    assert out["glyphs"]["TP9"]["glyph"] == "✓"
    assert out["glyphs"]["AF7"]["glyph"] == "~"
    assert out["glyphs"]["AF8"]["glyph"] == "!"
    assert out["glyphs"]["TP10"]["glyph"] == "×"
    summary = out["elements"]["contact-summary"]["text"]
    assert "left ear TP9 good" in summary and "right ear TP10 off" in summary
    assert "left forehead AF7: fair" in out["elements"]["contact-list"]["children"]


# --------------------------------------------------------------------------- strip + MCP gate


def test_strip_shows_live_source_controls_and_drive_gate() -> None:
    out = run([{"envelope": frame()}])
    assert out["elements"]["dp-source"]["text"].startswith("LIVE")
    assert out["elements"]["dp-dose"]["text"] == "0.50"
    assert out["elements"]["dp-drive"]["text"] == "Drive gate: open"
    out = run([{"envelope": frame(source="synth")}])
    assert out["elements"]["dp-source"]["text"].startswith("SYNTH")


def test_strip_marks_stale_after_watchdog() -> None:
    out = run([{"envelope": frame()}, {"advanceMs": 4000}, {"animateOrb": 5000}])
    assert "stale" in out["elements"]["dp-stream"]["text"]
    assert "stale" in out["elements"]["orb"]["classes"]
    assert out["elements"]["dp-drive"]["text"] == "Drive gate: closed"


def test_mcp_gate_toggle_posts_paused_json() -> None:
    mcp_on = {
        "enabled": True,
        "bind": "127.0.0.1",
        "port": 8765,
        "paused": False,
        "last_read_at": None,
        "active_connections": 0,
    }
    routes = {
        "/mcp/gate": {"status": 200, "body": {"mcp": mcp_on}},
        "POST /mcp/gate": {"status": 200, "body": {"mcp": dict(mcp_on, paused=True)}},
    }
    out = run([{"clickMcpGate": True}], routes)
    posts = [r for r in out["requests"] if r["method"] == "POST" and r["path"] == "/mcp/gate"]
    assert posts and posts[0]["body"] == {"paused": True}
    assert out["elements"]["dp-mcp"]["text"].startswith("Agent outlet: paused")
    assert out["elements"]["mcp-gate"]["text"] == "Resume agent outlet"
    assert out["elements"]["mcp-gate"]["pressed"] == "true"


def test_mcp_disabled_disables_gate_button() -> None:
    out = run()
    assert out["elements"]["dp-mcp"]["text"] == "Agent outlet: off"
    assert out["elements"]["mcp-gate"]["disabled"] is True


def test_eyes_closed_mode_toggles_body_class() -> None:
    out = run([{"eyesClosed": True}])
    assert "eyes-closed" in out["bodyClasses"]
    assert out["elements"]["eyes-closed-toggle"]["pressed"] == "true"
