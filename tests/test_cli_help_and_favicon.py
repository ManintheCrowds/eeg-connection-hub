# PURPOSE: Regression tests for the CLI --help crash (unescaped %LOCALAPPDATA% in the --log-dir
#          help text) and for the local mindfulness UI favicon (no /favicon.ico 404, offline only).
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
from test_integration import running_hub
from test_ui_guardrails import _assert_security_headers, _lan_config, _loopback_config, _raw

from eeg_connection_hub import cli, mcp_state_outlet
from eeg_connection_hub.ui_assets import STATIC_FILES, STATIC_ROUTES, UI_DIR

UI_ROOT = Path(str(UI_DIR))


def _run_help(module: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", module, "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


# ---------------------------------------------------------------- CLI --help


def test_eeg_hub_help_exits_zero_and_shows_log_dir_default() -> None:
    proc = _run_help("eeg_connection_hub.cli")
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr
    text = " ".join(proc.stdout.split())
    assert "--log-dir PATH" in text
    # argparse may hyphen-wrap "eeg-connection-hub", so check the pieces around the break.
    assert "%LOCALAPPDATA%" + chr(92) + "eeg-" in text
    assert "sessions on Windows" in text
    assert "%%" not in text  # the argparse escape must not leak into the printed help


def test_eeg_hub_parser_help_formats() -> None:
    text = cli.build_parser().format_help()
    assert "--log-dir" in text
    assert "%LOCALAPPDATA%" in text


def test_eeg_hub_mcp_help_exits_zero() -> None:
    proc = _run_help("eeg_connection_hub.mcp_state_outlet")
    assert proc.returncode == 0, proc.stderr
    assert "--transport" in proc.stdout
    assert "--transport" in mcp_state_outlet.build_parser().format_help()


def test_every_argparse_help_string_survives_percent_expansion() -> None:
    # argparse %-expands help strings; any literal % must be written as %%.
    for build in (cli.build_parser, mcp_state_outlet.build_parser):
        parser = build()
        parser.format_help()
        for action in parser._actions:
            if isinstance(action.help, str):
                literal = action.help.replace("%%", "")
                assert not re.search(r"%(?![%(])", literal), (parser.prog, action.dest, action.help)


# ---------------------------------------------------------------- favicon


def test_favicon_is_bundled_local_svg() -> None:
    assert "favicon.svg" in STATIC_FILES
    assert STATIC_ROUTES["/favicon.ico"] == ("favicon.svg", "image/svg+xml")
    svg = (UI_ROOT / "favicon.svg").read_text(encoding="utf-8")
    assert svg.lstrip().startswith("<svg")
    assert "<script" not in svg and "href" not in svg
    html = (UI_ROOT / "index.html").read_text(encoding="utf-8")
    assert '<link rel="icon" href="/favicon.ico" type="image/svg+xml">' in html


@pytest.mark.parametrize("lan", [False, True])
@pytest.mark.parametrize("path", ["/favicon.ico", "/ui/favicon.svg"])
async def test_favicon_served_without_404(lan: bool, path: str) -> None:
    cfg = _lan_config() if lan else _loopback_config()
    expected = (UI_ROOT / "favicon.svg").read_bytes()
    async with running_hub(cfg):
        status, hdrs, body = await _raw(cfg.http_port, "GET", path)
        assert status == 200, (path, status)
        assert hdrs["content-type"] == ["image/svg+xml"]
        assert body == expected
        _assert_security_headers(hdrs, path)
        status, hdrs, body = await _raw(cfg.http_port, "HEAD", path)
        assert status == 200 and body == b""
        assert int(hdrs["content-length"][0]) == len(expected)
        _, _, html = await _raw(cfg.http_port, "GET", "/")
        assert b'<link rel="icon" href="/favicon.ico"' in html
