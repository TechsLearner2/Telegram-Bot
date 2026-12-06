"""Regression tests for the WAR CHAT HTTP sidecar."""
from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import app_web


def _request(server: ThreadingHTTPServer, path: str, *, token: str | None = None,
             method: str = "GET", body: dict | None = None):
    headers = {}
    if token is not None:
        headers["X-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = Request(
        f"http://127.0.0.1:{server.server_port}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=3) as response:
            return response.status, response.headers, response.read()
    except HTTPError as error:
        return error.code, error.headers, error.read()


def _server(tmp_path, monkeypatch):
    monkeypatch.setattr(app_web, "CODE", "test-passcode")
    data = tmp_path / "data"
    media = data / "media"
    media.mkdir(parents=True)
    monkeypatch.setattr(app_web, "DATA", data)
    monkeypatch.setattr(app_web, "MEDIA", media)
    monkeypatch.setattr(app_web, "STORE", data / "warchat_messages.json")
    app_web.save_msgs([])
    server = ThreadingHTTPServer(("127.0.0.1", 0), app_web.WarchatH)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_poll_requires_passcode_and_returns_messages(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        status, _, _ = _request(server, "/api/poll")
        assert status == 401

        app_web.add_msg("adhithiya", "text", "ready")
        status, headers, body = _request(server, "/api/poll?since=0", token=app_web.CODE)
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert json.loads(body)["messages"][0]["text"] == "ready"
    finally:
        server.shutdown()
        server.server_close()


def test_media_supports_ui_query_token_and_rejects_wrong_token(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        (app_web.MEDIA / "sample.png").write_bytes(b"png-data")
        status, headers, body = _request(
            server, f"/media/sample.png?t={app_web.CODE}"
        )
        assert status == 200
        assert headers["Content-Type"] == "image/png"
        assert body == b"png-data"

        status, _, _ = _request(server, "/media/sample.png?t=wrong")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()


def test_bad_poll_cursor_returns_400(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        status, _, _ = _request(server, "/api/poll?since=not-a-number", token=app_web.CODE)
        assert status == 400
    finally:
        server.shutdown()
        server.server_close()


def test_missing_runtime_code_fails_closed(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(app_web, "CODE", "")
        status, _, _ = _request(server, "/api/poll?since=0", token="war2526")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()
