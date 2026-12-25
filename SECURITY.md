# Security

## Threat model (beta)

Local lab / LAN collaboration tool. **Not** hardened for internet exposure.

## Defaults

- Bind `127.0.0.1` — only local processes can connect.
- Features-only frames — no raw EEG unless explicitly enabled on loopback.

## LAN exposure

Requires **both**:

1. `--allow-lan` (binds `0.0.0.0`, or the given `--host`)
2. An access token: `--access-token <secret>` or `$EEG_HUB_ACCESS_TOKEN` (preferred: keeps it out of `ps`). An operator-supplied token must be at least 32 characters; a shorter value is a startup error (exit 2). If omitted, one is auto-generated with `secrets.token_urlsafe(32)` (43 characters) and written to a mode-0600 file at `$XDG_STATE_HOME/eeg-connection-hub/access-token` (default `~/.local/state/eeg-connection-hub/access-token`; directory mode 0700). Startup prints only that path. The token is not written to stderr, so journald, Docker logs, and CI do not capture it. A token you pass yourself is never printed and is not written to that file. If the file cannot be created, startup exits 2 and still does not print the token.

A non-loopback `--host` (e.g. `0.0.0.0`) without `--allow-lan` is a startup error (exit 2).

Clients send `Authorization: Bearer <token>` on the WebSocket handshake and HTTP requests. The old `?token=` query parameter still works but is **deprecated and will be removed in 0.2.0** (URLs end up in logs, shell history, and proxies); the hub logs a one-time warning when it is used.

Unauthorized clients receive HTTP 401 or WebSocket close `4401`.

## Browser protections (Origin / Host)

A web page in the user's browser can try to reach a local hub. Two checks run before auth on both the WebSocket handshake and HTTP (`/health`, `/streams`); failures get HTTP 403:

- **Origin allowlist** — requests with no `Origin` (curl, Python, native apps) and loopback origins (`http(s)://localhost`, `127.0.0.1`, `[::1]`, any port) are allowed. Anything else, including the opaque origin `null`, is rejected. `--allow-origin null` is a startup error: that origin cannot be allowlisted.
- **Host check (DNS rebinding)** — loopback mode accepts only `localhost`, `127.0.0.1`, `[::1]` (any port). LAN mode also accepts the bound address, any IP literal (rebinding requires a DNS name), and names given with `--allow-host` (e.g. `labpc.local`). Requests without a `Host` header are rejected.
- **Duplicate Host or Origin** — more than one `Host` or `Origin` is HTTP 400 on HTTP and on both WebSocket hooks (the asyncio hook and the legacy websockets 12 hook). HTTP does not keep the first value, and the WebSocket hooks do not turn the duplicate into HTTP 500. A disallowed single value is still HTTP 403.

## Log redaction

Access tokens are scrubbed (`token=***`, `Bearer ***`, and the literal token value) from every log record, including websockets' handshake debug lines under `-v`. The same filter cleans `exc_info`, `exc_text`, and `stack_info`, so a malformed header that echoes the token inside a `ValueError` traceback (for example an `Authorization` value with a stray control byte) does not land in the log. The configured token is replaced first — including percent-encoded forms, upper or lower hex, and that encoded value when it appears outside `token=` — and only then do the `token=` / `Bearer` patterns run. Characters such as `!`, `:`, and `,` used to leave a suffix in header dumps and `?token=` lines; the exact value is removed in full. The startup log line never contains the token.

## Session history API (loopback-only)

When `--log-sessions` is set, `/sessions*` serves stored session history on the HTTP port:

- **Loopback peers only** — the TCP client address must be loopback, even if `--allow-lan` is enabled and the caller has a valid token. Other peers get HTTP 403.
- **Same front door as `/health`** — the `Host` check, `Origin` allowlist (including rejection of `null`), duplicate-header rejection, and Bearer token (when auth is active) all apply.
- **Strict ids** — `/sessions/{id}` accepts only canonical UUIDv4 text; `..`, encoded dot segments, and other ids get HTTP 400.
- **No mutations on GET** — only `POST` starts/stops and `DELETE` deletes. `POST` requires `Content-Type: application/json`, bodies are capped at 4 KiB, and browser mutations still need an allowed `Origin`.
- **Response headers** — every `/sessions*` response carries `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `X-Frame-Options: DENY` (and, like every HTTP response now, the Content-Security-Policy above).
- **Storage** — directory `0700`, database and WAL/SHM files `0600`, symlinks and hard links refused; the hub exits 2 if the log directory cannot be opened safely. Logs never include tokens, session ids, or recorded metrics.
- Without `--log-sessions`, `/sessions*` returns HTTP 503.

## Mindfulness UI and browser auth

- **Static shell** — `/`, `/ui/*` and `/ui/config.json` are served from an exact allowlist of
  files bundled in the package. They contain no data and no token, so they load without
  credentials; the `Host` and `Origin` checks still run first. `/ui/config.json` returns only
  the WebSocket port, two booleans, and static agent-outlet facts (`mcp`: enabled, loopback
  bind, port). Live read receipts and the pause state are only on the authenticated
  `GET /mcp/gate`.
- **Browser auth cookie** — browsers cannot set an `Authorization` header on a WebSocket, and
  the UI never puts a token in a URL. `POST /auth` (loopback peers only, JSON body
  `{"token": "..."}`) checks the token and sets `eeg_hub_ui=<session id>; Path=/; HttpOnly;
  SameSite=Strict`. The session id is a fresh random value (`secrets.token_urlsafe(32)`) that
  the hub maps server-side; the cookie never carries the access token, so a disclosed cookie
  cannot be replayed as a Bearer token. Session ids live in hub memory only (at most 32, oldest
  evicted first), so a hub restart revokes every UI cookie, and `DELETE /auth` revokes the
  presented session id on the server as well as clearing the cookie. The cookie is accepted for
  HTTP and WebSocket requests only from loopback
  peers, only when no header or query token was sent, and only if it appears once. A failed
  WebSocket auth still closes with 4401. `DELETE /auth` clears the cookie.
- **Cookie requests are bound to the UI origin** — cookies are not scoped to a port, so a page
  served from another loopback port (for example a local dev server) is same-site and the
  browser would attach this cookie. A request that authenticates with the cookie, on HTTP or on
  the WebSocket, is therefore accepted only when its `Origin` is a loopback `http` origin on the
  hub's own HTTP port (the origin that served the UI). A cookie request from any other loopback
  port gets HTTP 401, or WebSocket close 4401. When `Origin` is absent, a browser
  `Sec-Fetch-Site` header other than `same-origin` or `none` is also refused. Clients that send
  the access token in the `Authorization` header or query string keep the general rule (any
  loopback `Origin`). Because cookies ignore ports, other services on the same loopback host
  name still receive this cookie; run untrusted local web services under a different host name
  if that matters to you.
- **Headers** — every HTTP response carries `Content-Security-Policy: default-src 'none';
  script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self' ws://127.0.0.1:*
  ws://localhost:*; font-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`,
  plus `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy:
  no-referrer` and `X-Frame-Options: DENY`.
- **Offline** — the UI loads no external resources and does not use `localStorage`,
  `sessionStorage` or IndexedDB. `tests/test_ui_guardrails.py` checks these properties, the
  vendored uPlot hashes, auth, headers and wheel packaging.

## Passive-BCI MCP state outlet (read-only, loopback-only)

`eeg_connection_hub.mcp_state_outlet` (CLI `eeg-hub-mcp` or `eeg-hub --mcp-port <port>`)
exposes only derived, non-raw passive-BCI state to local agents:

- **Strictly read-only** — exposes only read-only MCP tools (`list_streams`,
  `get_passive_bci_state`, `get_contact_quality`, `get_cue_flags`) and read-only `eeg://`
  resources. All unknown or mutating MCP methods/tools are rejected fail-closed.
- **No raw EEG (fail-closed)** — `extract_passive_bci_state()` and every MCP response check
  recursively reject `raw_eeg` / `raw_samples` / `raw_waveforms` keys fail-closed. Even when
  `eeg-hub --enable-raw-eeg` is active for the local WebSocket UI, raw samples are stripped before
  updating the MCP derived-state store and are never exposed via MCP.
- **Loopback-only transport** — `--transport stdio` opens zero network sockets. Optional HTTP
  JSON-RPC (`--transport http` or `eeg-hub --mcp-port`) refuses any non-loopback bind host
  fail-closed (always binds `127.0.0.1` on `eeg-hub`, even when `--allow-lan` is set), rejects
  non-loopback peers, enforces single loopback `Host` and `Origin` headers (HTTP 400/403),
  requires `Content-Type: application/json` on `POST /mcp` (HTTP 415), caps request bodies at
  64 KiB (HTTP 413), and sets `Cache-Control: no-store` / `X-Content-Type-Options: nosniff` /
  `X-Frame-Options: DENY`.
- **Bounded HTTP resources** — each accepted HTTP MCP connection gets a per-socket request
  timeout (default 5.0 s, must be `> 0`), so a slow or stalled local client is disconnected
  instead of holding a worker thread and file descriptor open indefinitely; timeouts and
  disconnects close the connection quietly. At most 32 connections are served concurrently by
  default (must be `>= 1`); the cap is checked with a non-blocking semaphore before any worker
  thread starts, and connections beyond the cap immediately receive
  `HTTP 503 Service Unavailable` with `Connection: close` and the security headers above.
  Every served connection releases its slot when it finishes, times out, or disconnects.
- **Async outside the DSP loop** — MCP reads copy an in-memory snapshot protected by a short lock
  and never block or execute inside the `<200 ms` deterministic local DSP path.
- **Outlet pause gate (hub REST, not MCP)** — `GET /mcp/gate` reports outlet status and
  `POST /mcp/gate` with JSON `{"paused": true|false}` pauses or resumes the outlet. It uses the
  same guards as `/calibration/*`: the front-door `Host`/`Origin` checks, the token or UI cookie
  when auth is active, loopback peers only (HTTP 403 otherwise), and
  `Content-Type: application/json` on POST (HTTP 415 otherwise). While paused, every MCP tool
  and resource read returns `gated: true`, `paused: true`, `status: "paused"` and no cue,
  z-score, band, contact or cue-flag values, so agents never act on muted or stale state. The
  MCP surface itself gains no mutating tool. Read receipts (`last_read_at`, `read_count`) count
  agent reads only and stay in memory.
- **Calibration JSON only** — `POST /calibration/start` and `POST /calibration/cancel` require
  `Content-Type: application/json` (HTTP 415 otherwise), matching `/sessions*`.

## Raw EEG opt-in

- `--enable-raw-eeg` refused when bind address is not loopback.
- Raw window is clipped (±250 µV scale) and capped (≤8 samples × 4 channels).
- Never written to application logs.

## Dependencies

- Optional `pylsl` for live LSL; synthetic mode avoids it in CI.
- Keep BlueMuse and OS firewall policies in mind when enabling LAN.

## Reporting

For ManintheCrowds-internal issues, contact the repo operator. No public security advisory process until GitHub publication is approved.
