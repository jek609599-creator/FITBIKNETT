"""Production WSGI entry point for the original API (served by Gunicorn)."""
import io
import json
import os
import time
from collections import defaultdict, deque
from contextlib import closing
from email.message import Message
from http import HTTPStatus
from threading import Lock
from urllib.parse import urlsplit
import server

if os.environ.get("RENDER") == "true":
    if not server.DATABASE_URL or not server.SECURE:
        raise RuntimeError("Render requires DATABASE_URL and secure session cookies")

server.init()

class Request(server.Handler):
    # Reuse the existing application logic without opening a second HTTP
    # server, or allowing BaseHTTPRequestHandler to handle external sockets.
    def __init__(self, env):
        self.path = env.get("PATH_INFO", "/")
        self.rfile = env["wsgi.input"]
        self.wfile = io.BytesIO()
        self.headers = Message()
        self.response_headers = []
        self.status = 500
        for key, value in env.items():
            if key.startswith("HTTP_"):
                self.headers[key[5:].replace("_", "-")] = value
        for key, name in (("CONTENT_TYPE", "Content-Type"), ("CONTENT_LENGTH", "Content-Length")):
            if env.get(key):
                self.headers[name] = env[key]

    def send_response(self, code, message=None):
        self.status = code
        self.response_headers = []

    def send_header(self, keyword, value):
        self.response_headers.append((keyword, value))

    def end_headers(self):
        pass

_lock = Lock()
_buckets = defaultdict(deque)
_last_cleanup = 0

def allow(key, maximum, now):
    global _last_cleanup
    with _lock:
        if now - _last_cleanup >= 60:
            for k, v in list(_buckets.items()):
                while v and now - v[0] >= 60:
                    v.popleft()
                if not v:
                    del _buckets[k]
            _last_cleanup = now
        if key not in _buckets and len(_buckets) >= 5000:
            return False
        events = _buckets[key]
        while events and now - events[0] >= 60:
            events.popleft()
        if len(events) >= maximum:
            return False
        events.append(now)
        return True

def app(env, start_response):
    req = Request(env)
    path, method = req.path, env.get("REQUEST_METHOD", "")
    try:
        if path == "/healthz" and method in ("GET", "HEAD"):
            try:
                with closing(server.db()) as c:
                    c.execute("SELECT 1 FROM players LIMIT 1").fetchone()
                req.respond({"ok": True})
            except Exception:
                req.respond({"ok": False}, 503)
        elif method not in ("GET", "POST", "HEAD"):
            req.respond({"error": "Метод не поддерживается"}, 405)
        elif method == "POST" and (
            req.headers.get("Sec-Fetch-Site") == "cross-site"
            or (req.headers.get("Origin") and req.headers.get("Origin") !=
                (os.environ.get("RENDER_EXTERNAL_URL") or
                    env.get("wsgi.url_scheme", "http") + "://" + req.headers.get("Host", "")))
        ):
            req.respond({"error": "Запрещённый запрос"}, 403)
        elif path.startswith("/api/"):
            now = time.monotonic()
            # Global limits remain effective even when request-address headers
            # are spoofed; the last forwarded address is only an extra limit.
            ip = req.headers.get("X-Forwarded-For", env.get("REMOTE_ADDR", "")).split(",")[-1].strip()[:64]
            auth = path in ("/api/register", "/api/login") and method == "POST"
            if not allow("all", 1500, now) or not allow(("ip", ip), 180, now) or (
                auth and (not allow("auth", 60, now) or not allow(("auth-ip", ip), 12, now))
            ):
                req.respond({"error": "Слишком много запросов. Попробуй через минуту."}, 429)
            elif method == "POST":
                req.do_POST()
            else:
                req.do_GET()
        elif path == "/" and method in ("GET", "HEAD"):
            req.do_GET()
        else:
            req.respond({"error": "Не найдено"}, 404)
    except Exception as exc:
        print("WSGI error:", type(exc).__name__, flush=True)
        req.wfile = io.BytesIO()
        req.respond({"error": "Внутренняя ошибка сервера"}, 500)
    start_response(
        f"{req.status} {HTTPStatus(req.status).phrase}",
        req.response_headers + [("Referrer-Policy", "same-origin")],
    )
    return [b"" if method == "HEAD" else req.wfile.getvalue()]
