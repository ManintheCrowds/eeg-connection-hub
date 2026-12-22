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


# --------------------------------------------------------------------------- L2: classify ties


def _counts(samples: list[dict[str, Any]], history: list[dict[str, Any]], exclude: str | None = None) -> dict:
    out = _run({"classify": [{"samples": samples, "history": history, "excludeId": exclude}]})
    return out["counts"][0]


def test_constant_self_comparison_is_steady_not_all_settled() -> None:
    flat = [_sample(1.0) for _ in range(10)]
    assert _counts(flat, [{"session_id": "x", "samples": flat}]) == {
        "settled": 0,
        "steady": 10,
        "active": 0,
        "noisy": 0,
    }


def test_single_sample_session_is_steady() -> None:
    one = [_sample(1.0)]
    assert _counts(one, [{"session_id": "x", "samples": one}]) == {
        "settled": 0,
        "steady": 1,
        "active": 0,
        "noisy": 0,
    }


def test_constant_focus_history_does_not_label_everything_active() -> None:
    hist = [_sample(1 + (i % 5) * 0.1, 1.0) for i in range(40)]
    cur = [_sample(1 + (i % 5) * 0.1, 1.0) for i in range(20)]
    counts = _counts(cur, [{"session_id": "h", "samples": hist}], "cur")
    assert counts["active"] == 0
    assert counts["settled"] + counts["steady"] == 20
    assert counts["steady"] > 0


def test_constant_calm_with_varying_focus_still_uses_focus() -> None:
    samples = [_sample(1.0, 1.0 + (i % 4) * 0.5) for i in range(20)]
    counts = _counts(samples, [{"session_id": "x", "samples": samples}])
    assert counts["settled"] == 0
    assert counts["active"] > 0 and counts["steady"] > 0


def test_varying_baseline_classification_is_unchanged() -> None:
    varied = [_sample(1 + i * 0.1, 1 + (i % 3) * 0.5) for i in range(30)]
    assert _counts(varied, [{"session_id": "x", "samples": varied}]) == {
        "settled": 10,
        "steady": 14,
        "active": 6,
        "noisy": 0,
    }
