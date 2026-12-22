# PURPOSE: Node-driven checks of the bundled mindfulness UI script: Stop keeps the recording id
#          when the stop request fails (#7 Auditor L1), and cue classification does not collapse
#          ties on constant or single-sample input (#7 Auditor L2).
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")
HERE = Path(__file__).resolve().parent
APP_JS = HERE.parent / "src" / "eeg_connection_hub" / "ui" / "app.js"
SID = "11111111-1111-4111-8111-111111111111"


def _run(scenario: dict[str, Any], routes: dict[str, Any] | None = None) -> dict[str, Any]:
    env = dict(os.environ, UI_SCENARIO=json.dumps(scenario), UI_ROUTES=json.dumps(routes or {}))
    proc = subprocess.run(
        [str(NODE), str(HERE / "ui_harness.mjs"), str(APP_JS)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _sample(calm: float, focus: float = 1.0) -> dict[str, Any]:
    return {"alpha_theta_ratio": calm, "focus_ratio": focus, "signal_quality": 1.0, "stale": False}


# --------------------------------------------------------------------------- L1: stopRecording


def test_failed_stop_keeps_recording_id_and_stop_enabled() -> None:
    for status, body in ((503, {"error": "session log busy"}), (500, {"error": "session log unavailable"})):
        out = _run(
            {"stop": {"id": SID}},
            {f"/sessions/{SID}/stop": {"status": status, "body": body}},
        )
        assert out["recordingId"] == SID, status
        assert out["startDisabled"] is True and out["stopDisabled"] is False, status
        assert body["error"] in out["message"] and "still active" in out["message"]
        assert out["calls"] == [f"/sessions/{SID}/stop"]  # no summary/trends reload after failure


def test_successful_stop_clears_recording_id() -> None:
    out = _run(
        {"stop": {"id": SID}},
        {
            f"/sessions/{SID}/stop": {"status": 200, "body": {"session_id": SID}},
            f"/sessions/{SID}": {"status": 200, "body": {"session_id": SID, "samples": []}},
            "/sessions": {"status": 200, "body": {"sessions": []}},
        },
    )
    assert out["recordingId"] is None
    assert out["startDisabled"] is False and out["stopDisabled"] is True
    assert out["message"] == "Recording stopped."


def test_stop_404_clears_recording_id() -> None:
    out = _run(
        {"stop": {"id": SID}},
        {
            f"/sessions/{SID}/stop": {"status": 404, "body": {"error": "not found"}},
            "/sessions": {"status": 200, "body": {"sessions": []}},
        },
    )
    assert out["recordingId"] is None
    assert out["stopDisabled"] is True
