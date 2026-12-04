"""Entry point: wires services, serves /health (Render keep-alive), starts long polling."""
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from bot.app import main


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ADHITHIYA is awake")

    def log_message(self, *a):  # keep Render logs clean
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    try:
        server = HTTPServer(("0.0.0.0", port), _Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"/health keep-alive server on :{port}")
    except Exception as e:  # never block the bot if the port is taken
        print("health server not started:", e)
    main()
