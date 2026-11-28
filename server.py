#!/usr/bin/env python3
"""NEXUS system control panel HTTP server."""
from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import signal
import socket
import ssl
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlsplit

from core import __version__
from core.auth import (
    SESSION_COOKIE,
    AuthError,
    AuthStore,
    LoginLimiter,
    Session,
    SessionManager,
)
from core.collector import MetricsCollector
from core.settings import Settings, load_settings
from core.sysadmin import AuditLog, SystemAdmin, UsageScanner, UserError

LOGGER = logging.getLogger("nexus.http")
MAX_BODY = 64 * 1024
CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}


class Application:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stop_event = threading.Event()
        self.auth = AuthStore(settings.auth_file)
        self.auth.initialize()
        self.sessions = SessionManager(settings.session_hours * 3600)
        self.limiter = LoginLimiter()
        self.metrics = MetricsCollector(settings)
        self.audit = AuditLog(settings.audit_file)
        self.usage = UsageScanner(settings)
        self.admin = SystemAdmin(settings, self.audit, self.usage)

    def start_background(self) -> None:
        self.metrics.start()
        self.usage.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.metrics.stop()
        self.usage.stop()


class NexusServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], app: Application) -> None:
        self.app = app
        self.stop_event = app.stop_event
        super().__init__(address, NexusHandler)


class NexusHandler(BaseHTTPRequestHandler):
    server_version = "NEXUS"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60

    @property
    def app(self) -> Application:
        return self.server.app  # type: ignore[attr-defined]

    # --------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args: object) -> None:
        if self.path.startswith("/api/stream"):
            return
        LOGGER.info("%s - %s", self.client_address[0], fmt % args)

    def _client_ip(self) -> str:
        if self.app.settings.trust_proxy:
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:
                candidate = forwarded.split(",", 1)[0].strip()
                if candidate:
                    return candidate
        return self.client_address[0]

    def _base_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")

    def _send_json(
        self,
        status: int,
        payload: dict,
        *,
        extra_headers: Optional[list[tuple[str, str]]] = None,
        cookie: Optional[str] = None,
    ) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self._base_headers()
        if cookie:
            self.send_header("Set-Cookie", cookie)
        for key, value in extra_headers or []:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, message: str, **extra: object) -> None:
        self._send_json(status, {"ok": False, "error": message, **extra})

    def _redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._base_headers()
        self.end_headers()

    def _cookie_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _current_session(self) -> Optional[Session]:
        token = self._cookie_token()
        try:
            version = self.app.auth.version()
        except AuthError:
            return None
        return self.app.sessions.get(token, version)

    def _require_session(self, *, redirect: bool = False) -> Optional[Session]:
        session = self._current_session()
        if session is None:
            if redirect:
                self._redirect("/login")
            else:
                self._error(401, "登录已失效，请重新登录")
            return None
        return session

    def _check_csrf(self, session: Session) -> bool:
        supplied = self.headers.get("X-CSRF-Token", "")
        if not supplied or not session.csrf_token:
            self._error(403, "缺少安全令牌，请刷新页面后重试")
            return False
        import hmac

        if not hmac.compare_digest(supplied, session.csrf_token):
            self._error(403, "安全令牌无效，请刷新页面后重试")
            return False
        origin = self.headers.get("Origin")
        if origin:
            try:
                origin_host = urlsplit(origin).netloc.lower()
            except ValueError:
                origin_host = ""
            host = self.headers.get("Host", "").lower()
            if not origin_host or origin_host != host:
                self._error(403, "请求来源校验失败")
                return False
        return True

    def _read_json(self) -> Optional[dict]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError:
            self._error(400, "Content-Length 无效")
            return None
        if length > MAX_BODY:
            self._error(413, "请求内容过大")
            return None
        if length < 0:
            self._error(400, "Content-Length 无效")
            return None
        if length == 0:
            return {}
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            self._error(415, "仅接受 application/json")
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._error(400, "JSON 请求格式无效")
            return None
        if not isinstance(data, dict):
            self._error(400, "JSON 对象格式无效")
            return None
        return data

    def _serve_static(self, relative: str, cache: bool = True) -> None:
        static_root = self.app.settings.static_dir.resolve()
        try:
            target = (static_root / relative).resolve()
            target.relative_to(static_root)
        except (ValueError, OSError):
            self._error(404, "页面不存在")
            return
        if not target.is_file():
            self._error(404, "页面不存在")
            return
        try:
            stat = target.stat()
            body = target.read_bytes()
        except OSError:
            self._error(404, "页面不存在")
            return
        content_type = STATIC_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(
            target.name
        )[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Cache-Control",
            "public, max-age=300" if cache else "no-store, max-age=0",
        )
        self.send_header("Last-Modified", self.date_time_string(stat.st_mtime))
        self._base_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # -------------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "nexus-panel",
                        "version": __version__,
                        "uptime": round(time.time() - APP_STARTED_AT),
                    },
                )
                return
            if path == "/api/auth/session":
                session = self._current_session()
                if session is None:
                    self._send_json(200, {"authenticated": False})
                    return
                self._send_json(
                    200,
                    {
                        "authenticated": True,
                        "username": session.username,
                        "csrfToken": session.csrf_token,
                        "expiresAt": session.expires_at,
                        "isDefaultPassword": self.app.auth.is_default_password(),
                        "version": __version__,
                    },
                )
                return
            if path == "/api/metrics":
                if self._require_session() is None:
                    return
                self._send_json(200, {"ok": True, "data": self.app.metrics.snapshot()})
                return
            if path == "/api/stream":
                session = self._require_session()
                if session is not None:
                    self._stream(session)
                return
            if path == "/api/users":
                if self._require_session() is None:
                    return
                payload = self.app.admin.list_users(self.app.metrics.snapshot())
                self._send_json(200, {"ok": True, "data": payload})
                return
            if path == "/api/processes":
                if self._require_session() is None:
                    return
                query = parse_qs(parsed.query)
                search = (query.get("q") or [""])[0][:120]
                try:
                    limit = int((query.get("limit") or ["300"])[0])
                except ValueError:
                    limit = 300
                processes = self.app.metrics.all_processes(search, limit)
                self._send_json(200, {"ok": True, "processes": processes})
                return
            if path == "/api/audit":
                if self._require_session() is None:
                    return
                query = parse_qs(parsed.query)
                try:
                    limit = max(1, min(100, int((query.get("limit") or ["30"])[0])))
                except ValueError:
                    limit = 30
                self._send_json(200, {"ok": True, "entries": read_audit(self.app, limit)})
                return
            if path in {"/login", "/login/"}:
                if self._current_session() is not None:
                    self._redirect("/")
                else:
                    self._serve_static("login.html", cache=False)
                return
            if path in {"/", "/index.html"}:
                if self._require_session(redirect=True) is None:
                    return
                self._serve_static("index.html", cache=False)
                return
            if path == "/favicon.svg":
                self._serve_static("favicon.svg")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/") :])
                return
            self._error(404, "页面不存在")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            LOGGER.error("GET %s failed\n%s", self.path, traceback.format_exc())
            try:
                self._error(500, "服务器内部错误")
            except OSError:
                pass

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    # ------------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/api/auth/login":
                self._login()
                return
            if path == "/api/auth/logout":
                session = self._require_session()
                if session is None:
                    return
                if not self._check_csrf(session):
                    return
                self.app.sessions.revoke(session.token)
                self._send_json(
                    200,
                    {"ok": True, "message": "已退出登录"},
                    cookie=self._clear_cookie(),
                )
                return
            if path == "/api/auth/password":
                session = self._require_session()
                if session is None:
                    return
                if not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    self.app.auth.change_password(
                        str(body.get("currentPassword") or ""),
                        str(body.get("newPassword") or ""),
                    )
                except AuthError as exc:
                    self._error(400, str(exc))
                    return
                self.app.sessions.revoke_all(session.username)
                self.app.audit.write(
                    session.username, "auth.password", session.username, self._client_ip(), "ok"
                )
                self._send_json(
                    200,
                    {"ok": True, "message": "密码已更新，请使用新密码重新登录"},
                    cookie=self._clear_cookie(),
                )
                return
            if path == "/api/users":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.create_user(
                        body.get("username"),
                        body.get("password"),
                        body.get("fullName"),
                        body.get("group") or self.app.settings.default_group,
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                self._send_json(200, result)
                return
            if path == "/api/groups":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.create_group(
                        body.get("name"),
                        body.get("gid"),
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._send_json(200, result)
                return
            if path == "/api/users/delete":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.delete_user(
                        body.get("username"),
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._send_json(200, result)
                return
            if path == "/api/groups/delete":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.delete_group(
                        body.get("name"),
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._send_json(200, result)
                return
            if path == "/api/users/refresh-usage":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                self.app.usage.request_refresh()
                self._send_json(
                    200,
                    {"ok": True, "message": "磁盘用量重新计算已排入后台队列"},
                )
                return
            if path == "/api/processes/kill":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.kill_process(
                        body.get("pid"),
                        body.get("signal") or "TERM",
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._send_json(200, result)
                return
            if path == "/api/system/power":
                session = self._require_session()
                if session is None or not self._check_csrf(session):
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.power_action(
                        body.get("action"),
                        body.get("delay", 0),
                        body.get("confirm"),
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._send_json(200, result)
                return
            self._error(404, "接口不存在")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            LOGGER.error("POST %s failed\n%s", self.path, traceback.format_exc())
            try:
                self._error(500, "服务器内部错误")
            except OSError:
                pass

    # ------------------------------------------------------------------- auth
    def _login(self) -> None:
        ip = self._client_ip()
        allowed, retry = self.app.limiter.allowed(ip)
        if not allowed:
            self._error(
                429,
                f"登录尝试过多，请在 {retry} 秒后重试",
                retryAfter=retry,
            )
            return
        body = self._read_json()
        if body is None:
            return
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        if not username or not password or len(username) > 64 or len(password) > 256:
            self.app.limiter.failure(ip)
            self._error(401, "账号或密码错误")
            return
        if not self.app.auth.verify(username, password):
            self.app.limiter.failure(ip)
            self.app.audit.write(username[:64], "auth.login", "web", ip, "denied")
            time.sleep(0.35)
            self._error(401, "账号或密码错误")
            return
        self.app.limiter.success(ip)
        try:
            version = self.app.auth.version()
        except AuthError as exc:
            self._error(500, str(exc))
            return
        session = self.app.sessions.create(username, ip, version)
        cookie = self._session_cookie(session)
        self.app.audit.write(username, "auth.login", "web", ip, "ok")
        self._send_json(
            200,
            {
                "ok": True,
                "username": session.username,
                "csrfToken": session.csrf_token,
                "expiresAt": session.expires_at,
                "isDefaultPassword": self.app.auth.is_default_password(),
            },
            cookie=cookie,
        )

    def _session_cookie(self, session: Session) -> str:
        max_age = max(1, int(session.expires_at - time.time()))
        secure = "; Secure" if self.app.settings.cookie_secure else ""
        return (
            f"{SESSION_COOKIE}={session.token}; Path=/; HttpOnly; SameSite=Strict; "
            f"Max-Age={max_age}{secure}"
        )

    def _clear_cookie(self) -> str:
        secure = "; Secure" if self.app.settings.cookie_secure else ""
        return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure}"

    # ------------------------------------------------------------------ stream
    def _write_chunk(self, payload: bytes) -> None:
        self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
        self.wfile.write(payload)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _stream(self, session: Session) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self._base_headers()
        self.end_headers()
        last_timestamp = 0.0
        last_heartbeat = time.monotonic()
        last_auth_check = time.monotonic()
        self._write_chunk(b"retry: 2500\n\n")
        try:
            while not self.app.stop_event.is_set():
                now = time.monotonic()
                if now - last_auth_check > 2:
                    last_auth_check = now
                    if self.app.sessions.get(session.token, self.app.auth.version()) is None:
                        self._write_chunk(b"event: auth-expired\ndata: {}\n\n")
                        break
                snapshot = self.app.metrics.snapshot()
                timestamp = float(snapshot.get("timestamp", 0))
                if timestamp != last_timestamp:
                    last_timestamp = timestamp
                    data = json.dumps(
                        snapshot,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                    self._write_chunk(b"event: metrics\ndata: " + data + b"\n\n")
                    last_heartbeat = now
                elif now - last_heartbeat > 12:
                    self._write_chunk(b": keepalive\n\n")
                    last_heartbeat = now
                time.sleep(0.35)
            try:
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def read_audit(app: Application, limit: int) -> list[dict]:
    path = app.settings.audit_file
    if not path.exists():
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            read_size = min(size, 256 * 1024)
            handle.seek(size - read_size)
            lines = handle.read().decode("utf-8", "replace").splitlines()[-limit:]
    except OSError:
        return []
    entries = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


APP_STARTED_AT = time.time()


def build_server(app: Application, host: str, port: int) -> NexusServer:
    if ":" in host:
        NexusServer.address_family = socket.AF_INET6  # type: ignore[misc]
    else:
        NexusServer.address_family = socket.AF_INET  # type: ignore[misc]
    return NexusServer((host, port), app)


def main() -> int:
    parser = argparse.ArgumentParser(description="NEXUS GPU server control panel")
    parser.add_argument("--host", help="bind address override")
    parser.add_argument("--port", type=int, help="TCP port override")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    host = args.host or settings.host
    port = args.port or settings.port
    app = Application(settings)
    server = build_server(app, host, port)
    app.start_background()

    def shutdown(signum: int, frame: object) -> None:
        LOGGER.info("received signal %s, shutting down", signum)
        app.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if os.geteuid() != 0:
        LOGGER.warning(
            "service is not running as root; user management relies on passwordless sudo"
        )
    LOGGER.info("NEXUS %s listening on http://%s:%s", __version__, host, port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        app.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())