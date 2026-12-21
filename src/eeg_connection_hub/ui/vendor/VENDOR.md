# Vendored front-end dependencies

## uPlot 1.6.32 (MIT)

- Project: uPlot (see the license file next to this note)
- Version: 1.6.32 (pinned)
- Source: npm package `uplot@1.6.32`
- npm tarball SHA-1: `c800a63b432bad692d6d746f44f0882aa73a49ae`
- npm tarball integrity: `sha512-KIMVnG68zvu5XXUbC4LQEPnhwOxBuLyW1AHtpm6IKTXImkbLgkMy+jabjLgSLMasNuGGzQm/ep3tOkyTxpiQIw==`

| File | SHA-256 |
| --- | --- |
| `uPlot.iife.min.js` | `19c8d4c6ad88929a79f4ae49d6f7161566dfd0ba3d15cc495e974f787eb78f1f` |
| `uPlot.min.css` | `df630c6a8d6f8eeaff264b50f73ce5b114f646ffd9a0bb74f049b0a00135fa04` |

Both files are copied unmodified from `package/dist/`. The only URL they contain
is the project link in a leading comment; nothing is loaded from the network.
`tests/test_ui_guardrails.py` re-checks these hashes.
