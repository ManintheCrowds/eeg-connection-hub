"""Guard the live LSL resolve settings that the master merge into PR #4 dropped.

Merging master (Friday 1 live LSL ingest) into this branch conflicted in
config.py and cli.py. Both conflicts were resolved by keeping only this
branch's side, which dropped HubConfig.resolve_interval_sec /
resolve_wait_sec (while their __post_init__ checks stayed) and the CLI
pass-through of --resolve-interval. These tests fail if either setting is
lost again.
"""

from __future__ import annotations

import pytest

from eeg_connection_hub import cli
from eeg_connection_hub.config import HubConfig


def test_hub_config_keeps_resolve_defaults() -> None:
    config = HubConfig()
    assert config.resolve_interval_sec == 3.0
    assert config.resolve_wait_sec == 0.5


def test_hub_config_accepts_explicit_resolve_values() -> None:
    config = HubConfig(resolve_interval_sec=2.0, resolve_wait_sec=0.25)
    assert config.resolve_interval_sec == 2.0
    assert config.resolve_wait_sec == 0.25


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resolve_interval_sec": 0.0},
        {"resolve_interval_sec": -1.0},
        {"resolve_wait_sec": 0.0},
        {"resolve_wait_sec": 0.6},
    ],
)
def test_hub_config_rejects_invalid_resolve_values(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="resolve_"):
        HubConfig(**kwargs)


def _capture_config(monkeypatch: pytest.MonkeyPatch) -> dict[str, HubConfig]:
    seen: dict[str, HubConfig] = {}

    async def fake_run(self: object) -> None:
        seen["config"] = getattr(self, "config")

    monkeypatch.setattr(cli.EEGConnectionHub, "run", fake_run)
    return seen


def test_cli_passes_resolve_interval_to_config(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_config(monkeypatch)
    assert cli.main(["--synth", "1", "--resolve-interval", "7"]) == 0
    assert seen["config"].resolve_interval_sec == 7.0


def test_cli_default_resolve_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_config(monkeypatch)
    assert cli.main(["--synth", "1"]) == 0
    assert seen["config"].resolve_interval_sec == 3.0
    assert seen["config"].resolve_wait_sec == 0.5


def test_cli_rejects_non_positive_resolve_interval(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--synth", "1", "--resolve-interval", "0"]) == 2
    assert "resolve_interval_sec must be positive" in capsys.readouterr().err
