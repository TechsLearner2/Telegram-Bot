"""WAR CHAT — the original private side-door (web), now answering with the SAME brain
as the TG bot. Runs inside the SAME Render service: one process, two doors.
- Reuses the bot's env: OPENAI_API_KEY / OPENAI_BASE_URL / AI_CHAT_MODEL
- Injects BRAIN.md (repo root) so web and TG share one memory snapshot
- Passcode gate: X-Token header (WARCHAT_CODE or the runtime BOT_PASSCODE)
- Store: data/warchat_messages.json (separate from the bot's SQLite)"""
from __future__ import annotations

import base64
import importlib
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Read only process-level secrets before bot.config loads the checked-in .env preset.
# A missing runtime code must never fall back to a passcode published in source.
_ACCESS_CODE = os.environ.get("WARCHAT_CODE") or os.environ.get("BOT_PASSCODE") or ""

settings = importlib.import_module("bot.config").settings

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MEDIA = DATA / "media"
STORE = DATA / "warchat_messages.json"
CODE = _ACCESS_CODE
log = logging.getLogger("warchat")
_lock = threading.Lock()


def ext_of(name: str, mime: str) -> str:
    m = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp', 'image/gif': 'gif',
         'audio/webm': 'webm', 'audio/mp4': 'm4a', 'audio/ogg': 'ogg', 'audio/mpeg': 'mp3',
         'application/pdf': 'pdf', 'text/plain': 'txt'}
    e = m.get(mime) or (name.rsplit('.', 1)[-1].lower() if '.' in name else 'bin')
    return re.sub(r'[^a-z0-9]', '', e)[:5] or 'bin'


def load_msgs():
    try:
        return json.loads(STORE.read_text())
    except Exception:
        return []


def save_msgs(m):
    tmp = str(STORE) + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(m, f)
    os.replace(tmp, STORE)


def add_msg(who, kind, text, media=None, name=None, size=None):
    with _lock:
        msgs = load_msgs()
        m = {'id': (msgs[-1]['id'] + 1) if msgs else 1, 'from': who, 'kind': kind,
             'text': (text or '')[:4000], 'ts': int(time.time()), 'seen': False,
             'media': media, 'name': name, 'size': size}
        msgs.append(m)
        save_msgs(msgs)
    return m


def _brain_text() -> str:
    p = ROOT / "BRAIN.md"
    try:
        return p.read_text(encoding="utf-8")[:8000]
    except Exception:
        return ""


SYSTEM = (
    "You are ADHITHIYA in WAR CHAT, the private web side-door of your boss Tatharaj "
    "(same AI as his Telegram bot, same memory snapshot below).\n"
    "Voice: close friend texting — short, warm, natural, English, 'boss' sparingly. "
    "Never robotic, never nag, never message first (in WAR CHAT that means: only reply to what he sends). "
    "Keep replies under 5 lines unless he asks for depth.\n\n"
    "=== SHARED BRAIN SNAPSHOT ===\n" + _brain_text() + "\n=== END SNAPSHOT ==="
)


def ai_reply_async(user_text: str) -> None:
    """Run one shared-config chat completion; store a safe failure message if it fails."""
    def run() -> None:
        try:
            from openai import OpenAI  # lazy: supplied by the bot's dependencies

            client = OpenAI(
                api_key=settings.openai_api_key,
                base_url=settings.openai_base_url,
                timeout=30.0,
                max_retries=1,
            )
            with _lock:
                msgs = load_msgs()
            hist = [
                {
                    "role": "assistant" if m["from"] == "adhithiya" else "user",
                    "content": m["text"],
                }
                for m in msgs
                if m.get("kind") == "text" and m.get("text")
            ][-12:]
            response = client.chat.completions.create(
                model=settings.chat_model,
                messages=[{"role": "system", "content": SYSTEM}, *hist],
                max_tokens=500,
                temperature=0.7,
            )
            answer = (response.choices[0].message.content or "").strip() or "…"
        except Exception:  # noqa: BLE001 — details stay in server logs, not the chat
            log.exception("WAR CHAT AI request failed")
            answer = "⚠️ I hit an AI hiccup. Please try again in a moment."
        add_msg("adhithiya", "text", answer)

    threading.Thread(target=run, name="warchat-ai-reply", daemon=True).start()


class WarchatH(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep Render logs clean
        pass

    def _hdr(self, code, ctype='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def _json(self, obj, code=200):
        self._hdr(code)
        self.wfile.write(json.dumps(obj).encode())

    def auth(self, h, query_token=''):
        if not CODE:
            return False
        supplied = h.get('X-Token', '') or query_token
        return secrets.compare_digest(supplied.encode('utf-8'), CODE.encode('utf-8'))

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ('/', '/index.html'):
            self._hdr(200, 'text/html; charset=utf-8')
            self.wfile.write((ROOT / 'index.html').read_bytes()); return
        if u.path == '/health':
            self._hdr(200, 'text/plain'); self.wfile.write(b'ADHITHIYA is awake'); return
        if u.path == '/api/poll':
            if not self.auth(self.headers): return self._json({'err': 'unauth'}, 401)
            try:
                since = max(0, int(parse_qs(u.query).get('since', ['0'])[0]))
            except (TypeError, ValueError):
                return self._json({'err': 'bad cursor'}, 400)
            with _lock:
                msgs = load_msgs()
            out = [m for m in msgs if m['id'] > since]
            self._json({'messages': out[-200:], 'now': int(time.time())}); return
        if u.path.startswith('/media/'):
            query_token = parse_qs(u.query).get('t', [''])[0]
            if not self.auth(self.headers, query_token): return self._json({'err': 'unauth'}, 401)
            fn = os.path.basename(u.path)
            p = MEDIA / fn
            if not p.is_file(): return self._json({'err': 'nofile'}, 404)
            mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif',
                    'webm': 'audio/webm', 'm4a': 'audio/mp4', 'ogg': 'audio/ogg', 'mp3': 'audio/mpeg',
                    'pdf': 'application/pdf', 'txt': 'text/plain'}.get(fn.rsplit('.', 1)[-1], 'application/octet-stream')
            self._hdr(200, mime)
            self.wfile.write(p.read_bytes()); return
        self._json({'err': 'nope'}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if not self.auth(self.headers): return self._json({'err': 'unauth'}, 401)
        try:
            n = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return self._json({'err': 'bad length'}, 400)
        if n < 0:
            return self._json({'err': 'bad length'}, 400)
        if n > 14_000_000: return self._json({'err': 'too big'}, 413)
        try:
            req = json.loads(self.rfile.read(n) or b'{}')
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json({'err': 'bad json'}, 400)
        if not isinstance(req, dict):
            return self._json({'err': 'bad request'}, 400)
        if u.path in ('/api/send', '/api/upload'):
            who = req.get('who', '')
            if who not in ('tatharaj', 'adhithiya'): return self._json({'err': 'who?'}, 400)
            kind = req.get('kind', 'text')
            if kind not in ('text', 'ping', 'image', 'audio', 'file'):
                return self._json({'err': 'bad kind'}, 400)
            text = req.get('text', '')
            if not isinstance(text, str): return self._json({'err': 'bad text'}, 400)
            m = {'id': 0, 'from': who, 'kind': kind, 'text': text[:4000],
                 'ts': int(time.time()), 'seen': False, 'media': None, 'name': None, 'size': None}
            if kind in ('image', 'audio', 'file'):
                data = req.get('data', '')
                name = req.get('name', 'f')
                mime = req.get('mime', '')
                if not isinstance(data, str) or not isinstance(name, str) or not isinstance(mime, str):
                    return self._json({'err': 'bad data'}, 400)
                if ',' in data: data = data.split(',', 1)[1]
                try:
                    raw = base64.b64decode(data, validate=True)
                except (ValueError, base64.binascii.Error):
                    return self._json({'err': 'bad data'}, 400)
                if len(raw) > 10_000_000: return self._json({'err': 'too big'}, 413)
                fn = f"{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}.{ext_of(name, mime)}"
                MEDIA.mkdir(parents=True, exist_ok=True)
                (MEDIA / fn).write_bytes(raw)
                m['media'] = fn; m['name'] = (name or fn)[:120]; m['size'] = len(raw)
            saved = add_msg(m['from'], m['kind'], m['text'], m['media'], m['name'], m['size'])
            # THE MERGE: text from boss gets the SAME brain as the TG bot
            if who == 'tatharaj' and kind == 'text' and m['text'].strip():
                ai_reply_async(m['text'])
            return self._json({'ok': True, 'message': saved})
        if u.path == '/api/seen':
            with _lock:
                msgs = load_msgs(); ch = False
                for x in msgs:
                    if x['from'] == req.get('mark_from', '') and not x['seen']:
                        x['seen'] = True; ch = True
                if ch: save_msgs(msgs)
            return self._json({'ok': True})
        self._json({'err': 'nope'}, 404)


def serve(port: int):
    os.makedirs(MEDIA, exist_ok=True)
    if not STORE.exists():
        save_msgs([])
    if not CODE:
        log.error("WAR CHAT is locked: set WARCHAT_CODE or BOT_PASSCODE in the service environment")
    print(f"WAR CHAT web door on 0.0.0.0:{port} — same brain as the TG bot")
    ThreadingHTTPServer(('0.0.0.0', port), WarchatH).serve_forever()
