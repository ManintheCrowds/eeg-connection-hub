# Privacy

## Data handled

| Data | Default | Notes |
|------|---------|-------|
| Derived band powers | Published | Relative bands + ENTHEA-style controls |
| Quality / artifact flags | Published | No raw samples |
| Raw EEG samples | **Off** | Opt-in via `--enable-raw-eeg`; loopback only |
| Session labels | Pseudonymous | `participant-NNN`; operator-assigned labels optional later |
| Session log (1 Hz band rollups) | **Off** | Opt-in via `--log-sessions`; stored only in a local SQLite file, never raw EEG |
| Access tokens | LAN mode only | Auto-generated token is stored in a mode-0600 file under the XDG state directory; stderr and service logs (journald, Docker, CI) receive only the path. Operator-supplied tokens (at least 32 characters) are never printed. Redacted from all logs, including `-v` and tracebacks. |

## Logging

- Hub logs stream **names**, ids, and errors — **never** raw EEG arrays or token values.
- Enable verbose logging with `-v`; still no raw sample payload.

## Retention

- Without `--log-sessions`: in-memory only during runtime; no persistence.
- With `--log-sessions`: sessions are stored locally in `$XDG_STATE_HOME/eeg-connection-hub/sessions/sessions.sqlite3` (fallback `~/.local/state/...`; `%LOCALAPPDATA%\eeg-connection-hub\sessions\sessions.sqlite3` on Windows), or in `--log-dir`. Keep it outside repositories and cloud-synced folders.
- Stored per session: random UUIDv4 id, `stream_id`, start/end time, sample count. Stored per second: delta, theta, alpha, beta, alpha/theta ratio, focus ratio (`beta/alpha`), signal quality, stale flag. Never raw EEG (even with `--enable-raw-eeg`), access tokens, session labels, or notes.
- The directory is mode `0700` and the database and its `-wal`/`-shm` files are `0600`; symlinked directories or database files are refused, including a symlinked parent directory anywhere in the path. `--log-dir` must be absolute; a relative `$XDG_STATE_HOME` or `%LOCALAPPDATA%` is ignored.
- Sessions older than 90 days are deleted automatically (change with `--session-retention-days N`). Delete one session with `DELETE /sessions/{id}` or everything with `DELETE /sessions`. Deletions are checkpointed with `wal_checkpoint(TRUNCATE)` so rows do not linger in the WAL file. Truncation completes immediately unless another connection (for example a SQLite browser or backup tool) holds a read snapshot; in that case the response reports `"wal_truncated": false`, and the hub retries in the background and truncates the WAL once that reader releases it.
- History is readable only from this machine: `/sessions*` refuses non-loopback clients even when `--allow-lan` is enabled.
- Consumers are responsible for their own storage policies.

## Mindfulness cues

Band ratios and any derived states are personal mindfulness cues for your own reflection. They are not clinical, medical, or diagnostic measures.

## Third parties

- BlueMuse and Muse SDK privacy terms apply upstream of this hub.
- This package does not phone home.
