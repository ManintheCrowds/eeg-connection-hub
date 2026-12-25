# PURPOSE: Guardrails for the bundled mindfulness UI: offline assets (no external URLs), pinned
#          vendored uPlot hashes, strict CSP and browser security headers, loopback cookie auth
#          for the browser (no ?token=, no token in served files), and wheel packaging.
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import zipfile
from pathlib import Path

import pytest
import websockets
from test_integration import _free_port, _recv_envelope, running_hub
from websockets.exceptions import ConnectionClosed

from eeg_connection_hub.config import HubConfig
from eeg_connection_hub.ui_assets import CONTENT_SECURITY_POLICY, STATIC_FILES, UI_DIR

TOKEN = "ui-guardrail-test-token-0123456789"  # synthetic test value, not a real secret
REPO = Path(__file__).resolve().parents[1]

EXPECTED_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; font-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "content-security-policy": EXPECTED_CSP,
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
}
UPLOT_SHA256 = {
    "vendor/uPlot.iife.min.js": "19c8d4c6ad88929a79f4ae49d6f7161566dfd0ba3d15cc495e974f787eb78f1f",
    "vendor/uPlot.min.css": "df630c6a8d6f8eeaff264b50f73ce5b114f646ffd9a0bb74f049b0a00135fa04",
}
UI_PATHS = ["/", "/ui/", "/ui/app.js", "/ui/app.css", "/ui/vendor/uPlot.iife.min.js", "/ui/config.json"]


def _ui_files() -> list[Path]:
    root = Path(str(UI_DIR))
    return sorted(p for p in root.rglob("*") if p.is_file())


def _loopback_config(**kw: object) -> HubConfig:
    return HubConfig(host="127.0.0.1", ws_port=_free_port(), http_port=_free_port(), synth_streams=1, **kw)


def _lan_config(**kw: object) -> HubConfig:
    return HubConfig(
        host="0.0.0.0",
        ws_port=_free_port(),
        http_port=_free_port(),
        allow_lan=True,
        access_token=TOKEN,
        synth_streams=1,
        **kw,
    )


async def _raw(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: str | None = None,
    replace_host: bool = False,
) -> tuple[int, dict[str, list[str]], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    req = f"{method} {path} HTTP/1.1\r\n" + ("" if replace_host else "Host: 127.0.0.1\r\n")
    for name, value in (headers or {}).items():
        req += f"{name}: {value}\r\n"
    if body is not None:
        req += f"Content-Length: {len(body.encode())}\r\n"
    req += "\r\n" + (body or "")
    try:
        writer.write(req.encode("latin-1"))
        await writer.drain()
        data = await asyncio.wait_for(reader.read(1 << 22), timeout=5.0)
    finally:
        writer.close()
    head, _, payload = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    out: dict[str, list[str]] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        out.setdefault(name.strip().lower(), []).append(value.strip())
    return status, out, payload


def _assert_security_headers(hdrs: dict[str, list[str]], where: str) -> None:
    for name, value in SECURITY_HEADERS.items():
        assert hdrs.get(name) == [value], (where, name, hdrs.get(name))


async def _unlock(port: int, token: str, **headers: str) -> tuple[int, dict[str, list[str]], bytes]:
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers)
    return await _raw(port, "POST", "/auth", headers=hdrs, body=json.dumps({"token": token}))


def _cookie_pair(hdrs: dict[str, list[str]]) -> str:
    return hdrs["set-cookie"][0].split(";", 1)[0]


# ---------------------------------------------------------------- static assets: offline, pinned


def test_csp_constant_matches_spec() -> None:
    assert CONTENT_SECURITY_POLICY == EXPECTED_CSP


def test_ui_files_present() -> None:
    names = {p.relative_to(Path(str(UI_DIR))).as_posix() for p in _ui_files()}
    assert set(STATIC_FILES) <= names
    assert {"vendor/UPLOT-LICENSE.txt", "vendor/VENDOR.md"} <= names


def test_vendored_uplot_pinned_and_unmodified() -> None:
    root = Path(str(UI_DIR))
    for name, digest in UPLOT_SHA256.items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest, name
    vendor_note = (root / "vendor" / "VENDOR.md").read_text(encoding="utf-8")
    assert "1.6.32" in vendor_note
    for digest in UPLOT_SHA256.values():
        assert digest in vendor_note
    assert "MIT License" in (root / "vendor" / "UPLOT-LICENSE.txt").read_text(encoding="utf-8")


_URL_RE = re.compile(r"(?:https?|wss?|ftp)://[^\s\"'<>)]*", re.IGNORECASE)
_ALLOWED_NON_NETWORK_URLS = {"https://github.com/leeoniya/uPlot", "http://www.w3.org/2000/svg"}


def test_zero_external_urls_in_static_assets() -> None:
    for path in _ui_files():
        if path.suffix == ".md" or path.name.endswith("LICENSE.txt"):
            continue  # documentation, never served
        text = path.read_text(encoding="utf-8")
        for url in _URL_RE.findall(text):
            if url in ("ws://", "wss://"):
                continue  # scheme prefix; the host comes from location.hostname
            assert url in _ALLOWED_NON_NETWORK_URLS, (path.name, url)
        assert not re.search(r"(?:src|href)\s*=\s*[\"']//", text), path.name
        assert "@import" not in text, path.name
    # The one allowed URL is only in uPlot's leading comment.
    uplot = (Path(str(UI_DIR)) / "vendor" / "uPlot.iife.min.js").read_text(encoding="utf-8")
    assert uplot.startswith("/*! https://github.com/leeoniya/uPlot (v1.6.32) */")


def test_ui_never_uses_browser_storage_or_query_token() -> None:
    root = Path(str(UI_DIR))
    for name in ("app.js", "index.html"):
        text = (root / name).read_text(encoding="utf-8")
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("//"))
        for banned in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "token="):
            assert banned not in code, (name, banned)
        assert not re.search(r"\beval\(|new Function\(", code), name


def test_html_has_no_inline_script_or_style_and_labels_are_non_clinical() -> None:
    html = (Path(str(UI_DIR)) / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert "<style" not in html and not re.search(r"\sstyle\s*=", html)
    assert not re.search(r"\son[a-z]+\s*=", html)
    assert "Personal mindfulness cues only" in html
    assert "not a clinical or diagnostic" in html
    lowered = html.lower()
    for word in ("diagnos", "treatment", "disorder", "patient", "therapy"):
        for match in re.finditer(word, lowered):
            context = lowered[max(0, match.start() - 40) : match.end() + 10]
            assert "not a clinical or diagnostic" in context, context


def test_served_assets_contain_no_token() -> None:
    for path in _ui_files():
        assert TOKEN not in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------- serving + headers


@pytest.mark.parametrize("path", UI_PATHS)
async def test_ui_served_with_security_headers_without_token_in_lan_mode(path: str) -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        status, hdrs, body = await _raw(cfg.http_port, "GET", path)
        assert status == 200, path
        _assert_security_headers(hdrs, path)
        assert TOKEN.encode() not in body
        assert b"set-cookie" not in json.dumps(hdrs).encode()


async def test_ui_config_exposes_only_ws_port_and_flags() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        _, _, body = await _raw(cfg.http_port, "GET", "/ui/config.json")
        data = json.loads(body)
        assert data == {
            "ws_port": cfg.ws_port,
            "auth_required": True,
            "session_logging": False,
            "mcp": {"enabled": False, "bind": None, "port": None},
        }


async def test_ui_content_types_and_head() -> None:
    cfg = _loopback_config()
    async with running_hub(cfg):
        _, hdrs, body = await _raw(cfg.http_port, "GET", "/")
        assert hdrs["content-type"] == ["text/html; charset=utf-8"]
        assert b"<title>Mindfulness cues" in body
        _, hdrs, _ = await _raw(cfg.http_port, "GET", "/ui/app.js")
        assert hdrs["content-type"] == ["text/javascript; charset=utf-8"]
        status, hdrs, body = await _raw(cfg.http_port, "HEAD", "/ui/app.css")
        assert status == 200 and body == b""
        assert int(hdrs["content-length"][0]) > 0
        status, hdrs, _ = await _raw(cfg.http_port, "POST", "/ui/app.js")
        assert status == 405
        _assert_security_headers(hdrs, "405")


@pytest.mark.parametrize(
    "path",
    [
        "/ui/../hub_server.py",
        "/ui/%2e%2e/auth.py",
        "/ui/vendor/",
        "/ui/vendor/VENDOR.md",
        "/UI/app.js",
        "/index.html",
    ],
)
async def test_ui_unknown_or_traversal_paths_are_404(path: str) -> None:
    cfg = _loopback_config()
    async with running_hub(cfg):
        status, hdrs, _ = await _raw(cfg.http_port, "GET", path)
        assert status == 404, path
        _assert_security_headers(hdrs, path)


async def test_ui_keeps_host_and_origin_checks() -> None:
    cfg = _loopback_config()
    async with running_hub(cfg):
        reader, writer = await asyncio.open_connection("127.0.0.1", cfg.http_port)
        writer.write(b"GET / HTTP/1.1\r\nHost: evil.example\r\n\r\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(65536), timeout=5)
        writer.close()
        assert data.startswith(b"HTTP/1.1 403"), data[:40]
        assert b"Content-Security-Policy: default-src 'none'" in data
        status, _, _ = await _raw(cfg.http_port, "GET", "/ui/app.js", headers={"Origin": "https://evil.example"})
        assert status == 403


@pytest.mark.parametrize("path", ["/health", "/streams", "/sessions", "/nope"])
async def test_security_headers_on_api_and_error_responses(path: str) -> None:
    cfg = _loopback_config()
    async with running_hub(cfg):
        _, hdrs, _ = await _raw(cfg.http_port, "GET", path)
        _assert_security_headers(hdrs, path)
    lan = _lan_config()
    async with running_hub(lan):
        status, hdrs, _ = await _raw(lan.http_port, "GET", path)
        assert status == 401
        _assert_security_headers(hdrs, "401 " + path)


# ---------------------------------------------------------------- cookie auth


async def test_auth_sets_httponly_strict_cookie_and_never_echoes_token() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        status, hdrs, body = await _unlock(cfg.http_port, TOKEN)
        assert status == 200
        _assert_security_headers(hdrs, "/auth")
        cookie = hdrs["set-cookie"][0]
        value = _cookie_pair(hdrs).split("=", 1)[1]
        assert value and value != TOKEN and TOKEN not in cookie
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", value)  # secrets.token_urlsafe(32)
        attrs = {a.strip().lower() for a in cookie.split(";")[1:]}
        assert {"httponly", "samesite=strict", "path=/"} <= attrs
        assert "secure" not in attrs  # plain http on loopback
        assert TOKEN.encode() not in body


async def test_auth_wrong_token_or_bad_body_sets_no_cookie() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        status, hdrs, _ = await _unlock(cfg.http_port, "wrong-token-wrong-token")
        assert status == 401
        assert "max-age=0" in hdrs["set-cookie"][0].lower()
        status, hdrs, _ = await _raw(
            cfg.http_port, "POST", "/auth", headers={"Content-Type": "text/plain"}, body=TOKEN
        )
        assert status == 415 and "set-cookie" not in hdrs
        status, _, _ = await _raw(
            cfg.http_port,
            "POST",
            "/auth",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"token": TOKEN, "extra": 1}),
        )
        assert status == 400
        status, _, _ = await _raw(cfg.http_port, "GET", "/auth")
        assert status == 405
        status, _, _ = await _unlock(cfg.http_port, TOKEN, Origin="https://evil.example")
        assert status == 403


async def test_cookie_unlocks_http_api_for_loopback_browser() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        status, _, _ = await _raw(cfg.http_port, "GET", "/health")
        assert status == 401
        _, hdrs, _ = await _unlock(cfg.http_port, TOKEN)
        pair = _cookie_pair(hdrs)
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": pair})
        assert status == 200
        status, _, _ = await _raw(cfg.http_port, "GET", "/sessions", headers={"Cookie": pair})
        assert status == 503  # authenticated; logging disabled
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": "eeg_hub_ui=nope"})
        assert status == 401
        status, _, _ = await _raw(
            cfg.http_port, "GET", "/health", headers={"Cookie": pair + "; " + pair}
        )
        assert status == 401  # repeated cookie is ambiguous, refuse
        status, _, _ = await _raw(
            cfg.http_port, "GET", "/health", headers={"Cookie": pair, "Host": "evil.example"},
                replace_host=True,
        )
        assert status == 403  # Host check still wins over a valid cookie


async def test_cookie_unlocks_websocket_and_failures_close_4401() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        _, hdrs, _ = await _unlock(cfg.http_port, TOKEN)
        pair = _cookie_pair(hdrs)
        uri = f"ws://127.0.0.1:{cfg.ws_port}"
        async with websockets.connect(uri, additional_headers={"Cookie": pair}) as ws:
            assert "stream_id" in await _recv_envelope(ws)
        for bad in (None, "eeg_hub_ui=wrong", pair + "; " + pair):
            headers = {"Cookie": bad} if bad else None
            async with websockets.connect(f"ws://127.0.0.1:{cfg.ws_port}", additional_headers=headers) as ws:
                with pytest.raises(ConnectionClosed) as exc:
                    await asyncio.wait_for(ws.recv(), timeout=3.0)
            assert exc.value.rcvd is not None and exc.value.rcvd.code == 4401, bad
        with pytest.raises(websockets.exceptions.InvalidStatus) as rejected:
            async with websockets.connect(
                f"ws://127.0.0.1:{cfg.ws_port}",
                additional_headers={"Cookie": pair, "Origin": "https://evil.example"},
            ):
                pass
        assert rejected.value.response.status_code == 403


async def test_query_token_not_needed_and_delete_auth_clears_cookie() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        status, hdrs, _ = await _raw(cfg.http_port, "DELETE", "/auth")
        assert status == 200
        cleared = hdrs["set-cookie"][0].lower()
        assert cleared.startswith("eeg_hub_ui=;") and "max-age=0" in cleared and "httponly" in cleared


async def test_cookie_is_ignored_when_no_token_is_configured() -> None:
    cfg = _loopback_config()
    async with running_hub(cfg):
        status, hdrs, body = await _unlock(cfg.http_port, "anything")
        assert status == 200 and "set-cookie" not in hdrs
        assert json.loads(body)["auth_required"] is False


async def test_cookie_value_is_percent_encoded() -> None:
    from urllib.parse import quote

    from eeg_connection_hub.hub_server import _COOKIE_SAFE

    weird = "tok;en with spaces/and+plus=0123456789"
    cfg = _lan_config()
    object.__setattr__(cfg, "access_token", weird)
    async with running_hub(cfg) as hub:
        status, hdrs, _ = await _unlock(cfg.http_port, weird)
        assert status == 200
        pair = _cookie_pair(hdrs)
        value = pair.split("=", 1)[1]
        assert ";" not in value and " " not in value and weird not in value
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": pair})
        assert status == 200
        # A stored session id with cookie-unsafe characters is percent-encoded on the way out
        # and decoded on the way back in.
        hub._ui_sessions[weird] = None
        encoded = quote(weird, safe=_COOKIE_SAFE)
        assert "%3B" in encoded and "%20" in encoded
        status, _, _ = await _raw(
            cfg.http_port, "GET", "/health", headers={"Cookie": "eeg_hub_ui=" + encoded}
        )
        assert status == 200


# ---------------------------------------------------------------- packaging


def test_pyproject_ships_ui_package_data() -> None:
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("eeg_connection_hub = ["))
    globs = set(re.findall(r'"([^"]+)"', line))
    assert {"ui/*.html", "ui/*.js", "ui/*.css", "ui/vendor/*"} <= set(globs)


def test_built_wheel_contains_ui_when_dist_present() -> None:
    wheels = sorted((REPO / "dist").glob("*.whl")) if (REPO / "dist").is_dir() else []
    if not wheels:
        pytest.skip("no built wheel in dist/")
    with zipfile.ZipFile(wheels[-1]) as zf:
        names = set(zf.namelist())
    for rel in list(STATIC_FILES) + ["vendor/UPLOT-LICENSE.txt"]:
        assert f"eeg_connection_hub/ui/{rel}" in names, rel
    assert "eeg_connection_hub/ui_assets.py" in names




def test_cookie_auth_requires_loopback_peer_and_single_cookie() -> None:
    from eeg_connection_hub.hub_server import EEGConnectionHub, cookie_value

    hub = EEGConnectionHub(_lan_config())
    hub._ui_sessions[TOKEN] = None  # stand-in for an issued UI session id
    good = [f"eeg_hub_ui={TOKEN}"]
    assert hub._cookie_authenticated(("127.0.0.1", 5000), good, [], [])
    assert hub._cookie_authenticated(("::1", 5000, 0, 0), good, [], [])
    assert hub._cookie_authenticated(("::ffff:127.0.0.1", 5000, 0, 0), good, [], [])
    assert not hub._cookie_authenticated(("10.0.0.5", 5000), good, [], [])
    assert not hub._cookie_authenticated(None, good, [], [])
    assert not hub._cookie_authenticated(
        ("127.0.0.1", 5000), [f"eeg_hub_ui={TOKEN}; eeg_hub_ui={TOKEN}"], [], []
    )
    assert not hub._cookie_authenticated(("127.0.0.1", 5000), ["other=1"], [], [])
    assert cookie_value(["a=1; eeg_hub_ui=x%3By"], "eeg_hub_ui") == "x;y"
    assert cookie_value(["eeg_hub_ui=%FF"], "eeg_hub_ui") is None


# ---------------------------------------------------------------- cookie auth: UI-origin binding


def test_cookie_origin_ok_unit() -> None:
    from eeg_connection_hub.hub_server import cookie_origin_ok

    assert cookie_origin_ok([], [], 8766)
    assert cookie_origin_ok(["http://127.0.0.1:8766"], [], 8766)
    assert cookie_origin_ok(["http://localhost:8766"], ["same-origin"], 8766)
    assert cookie_origin_ok(["http://[::1]:8766"], [], 8766)
    assert cookie_origin_ok(["http://LOCALHOST:8766/"], [], 8766)
    assert not cookie_origin_ok(["http://localhost:3000"], [], 8766)
    assert not cookie_origin_ok(["http://127.0.0.1:8765"], [], 8766)  # the WS port is not the UI origin
    assert not cookie_origin_ok(["http://127.0.0.1"], [], 8766)  # default port 80
    assert cookie_origin_ok(["http://127.0.0.1"], [], 80)
    assert not cookie_origin_ok(["https://127.0.0.1:8766"], [], 8766)
    assert not cookie_origin_ok(["http://localhost:8766", "http://localhost:8766"], [], 8766)
    assert cookie_origin_ok([], ["same-origin"], 8766)
    assert cookie_origin_ok([], ["none"], 8766)
    assert not cookie_origin_ok([], ["same-site"], 8766)
    assert not cookie_origin_ok([], ["cross-site"], 8766)
    assert not cookie_origin_ok([], ["same-origin", "same-origin"], 8766)


async def test_cookie_http_rejects_other_loopback_port_origin() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        _, hdrs, _ = await _unlock(cfg.http_port, TOKEN)
        pair = _cookie_pair(hdrs)
        own = f"http://127.0.0.1:{cfg.http_port}"
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": pair, "Origin": own})
        assert status == 200
        for origin in ("http://localhost:3000", f"http://127.0.0.1:{cfg.ws_port}", "http://localhost"):
            status, hdrs, _ = await _raw(
                cfg.http_port, "GET", "/health", headers={"Cookie": pair, "Origin": origin}
            )
            assert status == 401, origin
            _assert_security_headers(hdrs, "cookie cross-port " + origin)
        status, _, _ = await _raw(
            cfg.http_port,
            "DELETE",
            "/sessions",
            headers={"Cookie": pair, "Origin": "http://localhost:3000"},
        )
        assert status == 401
        status, _, _ = await _raw(
            cfg.http_port, "GET", "/health", headers={"Cookie": pair, "Sec-Fetch-Site": "same-site"}
        )
        assert status == 401
        status, _, _ = await _raw(
            cfg.http_port, "GET", "/health", headers={"Cookie": pair, "Sec-Fetch-Site": "same-origin"}
        )
        assert status == 200
        # Header-token clients keep the existing rule: any loopback Origin passes.
        status, _, _ = await _raw(
            cfg.http_port,
            "GET",
            "/health",
            headers={"Authorization": f"Bearer {TOKEN}", "Origin": "http://localhost:3000"},
        )
        assert status == 200


async def test_cookie_websocket_rejects_other_loopback_port_origin() -> None:
    cfg = _lan_config()
    async with running_hub(cfg):
        _, hdrs, _ = await _unlock(cfg.http_port, TOKEN)
        pair = _cookie_pair(hdrs)
        uri = f"ws://127.0.0.1:{cfg.ws_port}"
        async with websockets.connect(
            uri, additional_headers={"Cookie": pair, "Origin": f"http://localhost:{cfg.http_port}"}
        ) as ws:
            assert "stream_id" in await _recv_envelope(ws)
        for extra in (
            {"Origin": "http://localhost:3000"},
            {"Origin": f"http://127.0.0.1:{cfg.ws_port}"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            async with websockets.connect(uri, additional_headers={"Cookie": pair, **extra}) as ws:
                with pytest.raises(ConnectionClosed) as exc:
                    await asyncio.wait_for(ws.recv(), timeout=3.0)
            assert exc.value.rcvd is not None and exc.value.rcvd.code == 4401, extra
        # Header-token clients keep the existing rule: any loopback Origin passes.
        async with websockets.connect(
            uri,
            additional_headers={"Authorization": f"Bearer {TOKEN}", "Origin": "http://localhost:3000"},
        ) as ws:
            assert "stream_id" in await _recv_envelope(ws)


# ---------------------------------------------------------------- cookie auth: random UI session id


async def test_cookie_is_random_session_id_not_the_access_token() -> None:
    cfg = _lan_config()
    async with running_hub(cfg) as hub:
        _, hdrs1, _ = await _unlock(cfg.http_port, TOKEN)
        _, hdrs2, _ = await _unlock(cfg.http_port, TOKEN)
        p1, p2 = _cookie_pair(hdrs1), _cookie_pair(hdrs2)
        assert p1 != p2  # fresh random id per unlock
        assert TOKEN not in p1 and TOKEN not in p2
        assert set(hub._ui_sessions) == {p1.split("=", 1)[1], p2.split("=", 1)[1]}
        for pair in (p1, p2):
            status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": pair})
            assert status == 200
        # The raw access token placed in the cookie no longer authenticates.
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": "eeg_hub_ui=" + TOKEN})
        assert status == 401
        # An issued session id is not a bearer credential.
        sid = p1.split("=", 1)[1]
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Authorization": "Bearer " + sid})
        assert status == 401
        async with websockets.connect(
            f"ws://127.0.0.1:{cfg.ws_port}?token={sid}"
        ) as ws:
            with pytest.raises(ConnectionClosed) as exc:
                await asyncio.wait_for(ws.recv(), timeout=3.0)
        assert exc.value.rcvd is not None and exc.value.rcvd.code == 4401
        uri = f"ws://127.0.0.1:{cfg.ws_port}"
        async with websockets.connect(uri, additional_headers={"Cookie": p1}) as ws:
            assert "stream_id" in await _recv_envelope(ws)


async def test_delete_auth_revokes_ui_session_server_side() -> None:
    cfg = _lan_config()
    async with running_hub(cfg) as hub:
        _, hdrs, _ = await _unlock(cfg.http_port, TOKEN)
        pair = _cookie_pair(hdrs)
        _, other_hdrs, _ = await _unlock(cfg.http_port, TOKEN)
        other = _cookie_pair(other_hdrs)
        status, _, _ = await _raw(cfg.http_port, "DELETE", "/auth", headers={"Cookie": pair})
        assert status == 200
        # Replaying the logged-out cookie fails even though the browser would have dropped it.
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": pair})
        assert status == 401
        async with websockets.connect(
            f"ws://127.0.0.1:{cfg.ws_port}", additional_headers={"Cookie": pair}
        ) as ws:
            with pytest.raises(ConnectionClosed) as exc:
                await asyncio.wait_for(ws.recv(), timeout=3.0)
        assert exc.value.rcvd is not None and exc.value.rcvd.code == 4401
        # Other UI sessions are unaffected.
        status, _, _ = await _raw(cfg.http_port, "GET", "/health", headers={"Cookie": other})
        assert status == 200
        assert len(hub._ui_sessions) == 1


def test_ui_sessions_are_bounded_and_memory_only() -> None:
    from eeg_connection_hub.hub_server import MAX_UI_SESSIONS, EEGConnectionHub

    hub = EEGConnectionHub(_lan_config())
    issued = [hub._issue_ui_session() for _ in range(MAX_UI_SESSIONS + 5)]
    assert len(hub._ui_sessions) == MAX_UI_SESSIONS
    assert not hub._ui_session_known(issued[0])
    assert hub._ui_session_known(issued[-1])
    assert len(set(issued)) == len(issued)
    assert not EEGConnectionHub(_lan_config())._ui_session_known(issued[-1])  # restart revokes
