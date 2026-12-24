# PURPOSE: Hub runtime configuration with safe defaults (loopback, no raw EEG).
# DEPENDENCIES: dataclasses, secrets
"""Configuration for eeg-connection-hub."""

from __future__ import annotations

import secrets
from dataclasses import dataclass

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    return host.strip().lower().strip("[]") in LOOPBACK_HOSTS


def _is_null_origin(origin: str) -> bool:
    """True for the opaque origin ``null`` (any case, surrounding slash/space)."""
    return origin.strip().rstrip("/").lower() == "null"


@dataclass(frozen=True)
class HubConfig:
    """Validated hub server configuration."""

    host: str = "127.0.0.1"
    ws_port: int = 8765
    http_port: int = 8766
    feature_hz: float = 10.0
    window_sec: float = 2.0
    allow_lan: bool = False
    access_token: str = ""
    enable_raw_eeg: bool = False
    synth_streams: int = 0
    session_label_prefix: str = "participant"
    allow_origins: tuple[str, ...] = ()
    allow_hosts: tuple[str, ...] = ()
    # Live LSL: how often to re-resolve streams (resolve blocks; keep off the broadcast tick).
    resolve_interval_sec: float = 3.0
    resolve_wait_sec: float = 0.5
    # Opt-in local session log (1 Hz band-power rollups, SQLite). Off by default.
    log_sessions: bool = False
    log_dir: str = ""  # empty = platform state dir (see session_log.default_log_dir)
    session_retention_days: int = 90
    # Opt-in loopback-only read-only passive-BCI MCP HTTP port (0 = disabled).
    mcp_port: int = 0

    def __post_init__(self) -> None:
        for origin in self.allow_origins:
            if _is_null_origin(origin):
                raise ValueError(
                    "--allow-origin null is not allowed; the opaque null origin is sent by "
                    "sandboxed pages and non-HTTP contexts and cannot be allowlisted"
                )
        if self.allow_lan and not self.access_token:
            object.__setattr__(self, "access_token", secrets.token_urlsafe(32))
        if not is_loopback_host(self.host) and not self.allow_lan:
            raise ValueError(
                f"non-loopback bind {self.host!r} requires --allow-lan (and an access token); "
                "use the default 127.0.0.1 for local-only use"
            )
        if self.enable_raw_eeg and not is_loopback_host(self.host):
            raise ValueError("raw EEG export is loopback-only")
        if self.feature_hz <= 0:
            raise ValueError("feature_hz must be positive")
        if self.window_sec <= 0:
            raise ValueError("window_sec must be positive")
        if self.resolve_interval_sec <= 0:
            raise ValueError("resolve_interval_sec must be positive")
        days = self.session_retention_days
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            raise ValueError("session_retention_days must be a positive integer")
        if self.resolve_wait_sec <= 0 or self.resolve_wait_sec > 0.5:
            raise ValueError("resolve_wait_sec must be in (0, 0.5]")
        if (
            isinstance(self.mcp_port, bool)
            or not isinstance(self.mcp_port, int)
            or not (0 <= self.mcp_port <= 65535)
        ):
            raise ValueError("mcp_port must be an integer in 0..65535")

    @property
    def bind_all(self) -> bool:
        return self.host in ("0.0.0.0", "::")

    @classmethod
    def loopback_synth(cls, *, streams: int = 2) -> HubConfig:
        """Factory for local demo with synthetic streams."""
        return cls(synth_streams=max(1, streams))
