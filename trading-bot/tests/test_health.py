import urllib.error
import urllib.request

from tradebot.health import start_health_server


def test_health_endpoint_reports_status():
    server = start_health_server(0, status_fn=lambda: "mode=PAPER provider=moomoo")
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            body = resp.read().decode()
            assert resp.status == 200
        assert "trading-bot alive" in body
        assert "mode=PAPER" in body
    finally:
        server.shutdown()
        server.server_close()


def test_health_unknown_path_404():
    server = start_health_server(0, status_fn=lambda: "ok")
    port = server.server_address[1]
    try:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.shutdown()
        server.server_close()
