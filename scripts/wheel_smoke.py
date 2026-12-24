# PURPOSE: Run from OUTSIDE the repo against an installed wheel; proves schemas ship as package data.
"""Validate one synthetic envelope using only the installed package."""

from __future__ import annotations

import eeg_connection_hub
from eeg_connection_hub.features import synth_features
from eeg_connection_hub.mindfulness_dsp import synth_mindfulness_state
from eeg_connection_hub.schemas import SCHEMA_DIR, build_envelope, validate_envelope


def check_ui_bundle() -> None:
    """The offline mindfulness UI must ship inside the wheel."""
    from eeg_connection_hub.ui_assets import STATIC_FILES, read_asset

    for name in STATIC_FILES:
        data = read_asset(name)
        if not data:
            raise SystemExit(f"wheel smoke FAILED: empty UI asset {name}")
    print(f"wheel smoke OK: {len(STATIC_FILES)} UI assets present in installed package")


def main() -> None:
    feats = synth_features(0.0, stream_index=1)
    env = build_envelope(
        stream_id="muse-synth-1",
        session_id="0123456789abcdef",
        session_label="participant-001",
        features=feats,
        mindfulness=synth_mindfulness_state(0.0, stream_index=1, bands=feats["bands"]).to_dict(),
    )
    validate_envelope(env)
    print(f"package: {eeg_connection_hub.__file__}")
    print(f"schemas: {SCHEMA_DIR}")
    print("wheel smoke OK: synthetic envelope validated from installed package data")
    check_ui_bundle()


if __name__ == "__main__":
    main()
