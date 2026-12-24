# EEG Connection Hub (beta)

**LAN-first multi-stream EEG feature broker — LSL in, derived features out, multi-app WebSocket fan-out.**

Discovers multiple Muse EEG LSL streams, computes `enthea.muse.features/v1` frames, and fans them out to many WebSocket subscribers with stable `stream_id` values and pseudonymous sessions.

**Public beta:** [ManintheCrowds/eeg-connection-hub](https://github.com/ManintheCrowds/eeg-connection-hub). Formal GitHub Release still waiting-human (**EEG-HUB-2**). Live Muse hardware validation has not been performed.

## What this is / is not

| Is | Is not |
|----|--------|
| App-facing feature broker (router for sessions) | Muse BLE / Windows streaming app (the radio) |
| LSL **consumer** (Muse publisher-agnostic: BlueMuse, muselsl, or peers) | Official BlueMuse or ENTHEA product |
| Features-first, local-first privacy posture | Raw EEG server by default |

## Quick start

```powershell
cd C:\Users\Dell\Documents\GitHub\eeg-connection-hub
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
eeg-hub --synth 2
```

- WebSocket: `ws://127.0.0.1:8765` (one JSON envelope per stream per tick)
- HTTP health: `http://127.0.0.1:8766/health`
- Stream catalog: `http://127.0.0.1:8766/streams`

Example consumer:

```powershell
python examples/enthea_consumer.py --uri ws://127.0.0.1:8765
```

## Honest comparison to existing bridge

| Capability | `local-proto` `enthea_bridge.py` | `eeg-connection-hub` |
|------------|----------------------------------|----------------------|
| Multiple WS subscribers | Yes (broadcast same frame) | Yes (per-stream envelopes) |
| Multiple Muse LSL inputs | **No** — rejects if >1 stream | **Yes** — discovers all |
| Stream catalog / health HTTP | No | Yes |
| Session / stream routing | No | Yes (`stream_id`, `session_id`) |
| Multi-client integration test | No explicit test | Yes (pytest) |
| Default bind | Loopback | Loopback |
| Raw EEG | Never emitted | Opt-in, loopback-only |

An LSL publisher can expose multiple Muse headsets on one LAN; the existing bridge selects at most one and raises if ambiguous. This hub generalizes that path.

## Ecosystem attribution (not a fork)

Often fed by [BlueMuse](https://github.com/kowalej/BlueMuse) (or muselsl / any Muse LSL publisher); **not a BlueMuse fork.** This hub does not bundle BlueMuse source (GPL-3.0).

- Feature schema aligns with the ENTHEA Muse seam (`enthea.muse.features/v1`) used in [ENTHEA](https://github.com/elder-plinius/ENTHEA) (AGPL-3.0). This hub does **not** copy ENTHEA source; see `examples/enthea_consumer.py` for a minimal consumer.
- **This package** is MIT-licensed (see `LICENSE`).

## Configuration highlights

Local-first by default: loopback bind, no phone-home (see [PRIVACY.md](PRIVACY.md)). LAN bind requires an explicit flag plus access token. Browser-facing hardening: foreign `Origin`s and unexpected `Host` headers (DNS rebinding) get HTTP 403 on both the WebSocket handshake and `/health`/`/streams`. A repeated `Host` or `Origin` is HTTP 400 on those same doors. `--allow-origin null` is refused at startup. Tokens are redacted from `-v` logs. See [SECURITY.md](SECURITY.md).

| Flag | Default | Meaning |
|------|---------|---------|
| `--host` | `127.0.0.1` | Loopback bind; a non-loopback value without `--allow-lan` is a startup error |
| `--allow-lan` | off | Bind `0.0.0.0` (or `--host`); requires an access token (auto-generated into a 0600 state file if omitted; only the path is printed) |
| `--access-token` | `$EEG_HUB_ACCESS_TOKEN` | LAN token, at least 32 characters; clients send `Authorization: Bearer <token>` (`?token=` is deprecated and will be removed in 0.2.0) |
| `--allow-origin ORIGIN` | — | Extra browser Origin allowed (repeatable). `null` is rejected at startup. No-Origin clients and `http(s)://localhost`/`127.0.0.1`/`[::1]` (any port) always pass |
| `--allow-host NAME` | — | Extra `Host` header name accepted, e.g. `labpc.local` (repeatable; DNS-rebinding guard) |
| `--enable-raw-eeg` | off | Attach clipped raw window in envelope; loopback only; never logged |
| `--synth N` | `0` | Use N synthetic Muse streams (no hardware) |
| `--log-sessions` | off | Enable the local session log (1 Hz band-power rollups in SQLite) and the loopback-only `/sessions` HTTP API |
| `--log-dir PATH` | state dir | Session log directory (default `$XDG_STATE_HOME/eeg-connection-hub/sessions`, `~/.local/state/...`; `%LOCALAPPDATA%\eeg-connection-hub\sessions` on Windows). Keep it outside repos and cloud-synced folders |
| `--session-retention-days N` | `90` | Auto-delete logged sessions older than N days (positive integer) |
| `--mcp-port PORT` | `0` (off) | Enable read-only loopback-only (`127.0.0.1`) passive-BCI MCP HTTP outlet on `POST /mcp` |

## Local session log (opt-in)

With `--log-sessions`, the hub can record mindfulness sessions to a private local SQLite database (WAL mode, directory `0700`, files `0600`). Nothing is recorded until a session is started. Each recorded second stores the mean delta/theta/alpha/beta band powers, the alpha/theta and focus (`beta/alpha`) ratios, a signal-quality fraction, and a stale flag — never raw EEG, tokens, labels, or notes.

```bash
eeg-hub --synth 1 --log-sessions
curl -s -X POST -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8766/sessions/start
curl -s http://127.0.0.1:8766/sessions
curl -s -X POST -H 'Content-Type: application/json' http://127.0.0.1:8766/sessions/<session_id>/stop
curl -s -X DELETE http://127.0.0.1:8766/sessions/<session_id>   # one session
curl -s -X DELETE http://127.0.0.1:8766/sessions               # purge all
```

| Route | Purpose |
|-------|---------|
| `GET /sessions` | List sessions |
| `GET /sessions/{id}` | One session with its 1 Hz samples |
| `POST /sessions/start` | Start recording (`{"stream_id": ...}`; optional when only one stream) |
| `POST /sessions/{id}/stop` | Stop recording and flush |
| `DELETE /sessions/{id}` | Delete one session and its samples |
| `DELETE /sessions` | Delete all sessions |

`/sessions*` is loopback-only even when `--allow-lan` is on, uses the same `Host`/`Origin`/token checks as `/health`, and returns `Cache-Control: no-store`. Sessions older than the retention window are pruned at startup and when a new session starts. Ratios are personal mindfulness cues, not clinical or diagnostic measures.

## Mindfulness UI (local)

Open `http://127.0.0.1:8766/` (the HTTP port) in a browser on the same computer. The page is a
zero-build, zero-CDN static bundle shipped inside the package (`eeg_connection_hub/ui/`), so it
works offline. It shows:

- an eyes-closed cue: an SVG breathing orb driven by an EMA-smoothed calm cue (alpha/theta),
  plus an optional soft Web Audio drone or chime. The cue pauses while a blink, jaw clench or
  weak signal is flagged as an artifact;
- live cues: calm cue (alpha/theta), focus cue (beta/alpha and beta/theta), and the four
  relative band powers;
- with `--log-sessions`: start/stop recording, a post-session time-in-state summary, and trends
  across sessions drawn with vendored uPlot 1.6.32 (see `ui/vendor/VENDOR.md`).

Every label is a personal mindfulness cue for your own reflection, never a clinical or
diagnostic measure. When the hub requires an access token (`--allow-lan`), the page asks for it
once and exchanges it at `POST /auth` for an `HttpOnly; SameSite=Strict` cookie (a random
server-side session id, not the token itself) that only works
from this computer. The page never stores tokens or session data in the browser.

## Passive-BCI MCP state outlet (read-only, loopback-only)

Local agents can read derived passive-BCI state (calm/focus baseline z-scores, per-channel
`TP9`/`AF7`/`AF8`/`TP10` contact quality, and high-SNR blink/jaw/IMU cue flags) asynchronously
outside the `<200 ms` local DSP loop without ever touching raw EEG:

```bash
# Zero-port stdio MCP server (synthetic demo):
eeg-hub-mcp --transport stdio --synth 1

# Or attach loopback-only HTTP JSON-RPC MCP to eeg-hub (POST http://127.0.0.1:8767/mcp):
eeg-hub --synth 1 --mcp-port 8767
```

Read-only tools: `list_streams`, `get_passive_bci_state`, `get_contact_quality`, `get_cue_flags`.
Read-only resources: `eeg://streams`, `eeg://state/latest`, `eeg://streams/{stream_id}/state`.
See [SECURITY.md](SECURITY.md) for loopback, `Host`/`Origin`, `Content-Type`, and fail-closed
`raw_eeg` guardrails.

## Validation status

- Unit and integration tests pass against **synthetic** LSL-equivalent sources.
- **Live Muse hardware validation has not been performed** in this beta drop.

## Docs

- [ARCHITECTURE.md](ARCHITECTURE.md)
- [docs/LSL_HARDWARE_CONTRACT.md](docs/LSL_HARDWARE_CONTRACT.md) — DIY ADS1299 / Muse LSL wire contract (`256 Hz` EEG, `52 Hz` IMU, `64 Hz` PPG, `--lsltime` / `>0.25 s` timestamp rules)
- [PRIVACY.md](PRIVACY.md)
- [SECURITY.md](SECURITY.md)
- [CONTRIBUTING.md](CONTRIBUTING.md)
