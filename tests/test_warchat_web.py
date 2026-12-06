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


def test_public_poll_returns_messages_without_credentials(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        app_web.add_msg("adhithiya", "text", "ready")
        status, headers, body = _request(server, "/api/poll?since=0")
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert json.loads(body)["messages"][0]["text"] == "ready"
    finally:
        server.shutdown()
        server.server_close()


def test_media_is_public_without_query_token(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        (app_web.MEDIA / "sample.png").write_bytes(b"png-data")
        status, headers, body = _request(server, "/media/sample.png")
        assert status == 200
        assert headers["Content-Type"] == "image/png"
        assert body == b"png-data"
    finally:
        server.shutdown()
        server.server_close()


def test_public_send_accepts_message_without_credentials_and_ai_is_off_by_default(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    monkeypatch.delenv("WARCHAT_AI", raising=False)
    ai_calls = []
    monkeypatch.setattr(app_web, "ai_reply_async", lambda text: ai_calls.append(text))
    try:
        status, _, body = _request(
            server, "/api/send", method="POST",
            body={"who": "tatharaj", "kind": "text", "text": "hello"},
        )
        assert status == 200
        assert json.loads(body)["message"]["text"] == "hello"
        assert ai_calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_web_ai_can_be_explicitly_enabled(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setenv("WARCHAT_AI", "on")
    ai_calls = []
    monkeypatch.setattr(app_web, "ai_reply_async", lambda text: ai_calls.append(text))
    try:
        status, _, _ = _request(
            server, "/api/send", method="POST",
            body={"who": "tatharaj", "kind": "text", "text": "hello"},
        )
        assert status == 200
        assert ai_calls == ["hello"]
    finally:
        server.shutdown()
        server.server_close()


def test_bad_poll_cursor_returns_400(tmp_path, monkeypatch) -> None:
    server = _server(tmp_path, monkeypatch)
    try:
        status, _, _ = _request(server, "/api/poll?since=not-a-number")
        assert status == 400
    finally:
        server.shutdown()
        server.server_close()


def test_public_ui_opens_automatically_and_reports_network_failures() -> None:
    from pathlib import Path

    page = Path(app_web.ROOT / "index.html").read_text(encoding="utf-8")
    assert '<div id="app">' in page
    assert "openLine" in page
    assert "public room" in page
    assert "connection hiccup" not in page
    assert "line hiccup — reconnecting" in page
    assert "X-Token" not in page


def test_web_ai_system_prompt_excludes_repository_brain() -> None:
    assert "BRAIN.md" not in app_web.SYSTEM
    assert "private memory" in app_web.SYSTEM
    assert "only the messages in this WAR CHAT room" in app_web.SYSTEM


def test_web_ai_retries_one_empty_reply_then_saves_answer(monkeypatch) -> None:
    import sys
    from types import SimpleNamespace

    calls = []
    saved = []
    completed = threading.Event()
    responses = ["", "Recovered answer"]

    class FakeOpenAI:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self.create_completion)
            )

        def create_completion(self, **_kwargs):
            calls.append(True)
            content = responses.pop(0)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

    def save_message(*args):
        saved.append(args)
        completed.set()

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    monkeypatch.setattr(app_web, "load_msgs", lambda: [
        {"from": "tatharaj", "kind": "text", "text": "hello"}
    ])
    monkeypatch.setattr(app_web, "add_msg", save_message)

    app_web.ai_reply_async("hello")

    assert completed.wait(timeout=3)
    assert len(calls) == 2
    assert saved[-1][0:3] == ("adhithiya", "text", "Recovered answer")
