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
from urllib.parse import parse_qs, quote, unquote, urlsplit

from core import __version__
from core.accounts import RoleError, RoleStore, SystemAuthenticator, validate_regular_user
from core.auth import (
    SESSION_COOKIE,
    AuthError,
    AuthStore,
    LoginLimiter,
    Session,
    SessionManager,
)
from core.collector import MetricsCollector
from core.markdown_docs import render_markdown_page
from core.remotes import RemoteError, RemoteMonitor, RemoteStore, probe, summarize_probe
from core.settings import Settings, load_settings
from core.slurm import SlurmError, SlurmMonitor
from core.sysadmin import (
    AuditLog,
    SystemAdmin,
    UsageScanner,
    UserError,
    validate_new_password,
    validate_samba_password,
)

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
DOC_INLINE_TYPES = {
    ".pdf": "application/pdf",
    ".md": "text/html; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}
DOC_HTML_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "img-src 'data:'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'self'"
)


class Application:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stop_event = threading.Event()
        self.auth = AuthStore(settings.auth_file)
        self.auth.initialize()
        self.sessions = SessionManager(settings.session_hours * 3600)
        self.limiter = LoginLimiter()
        self.system_auth = SystemAuthenticator()
        self.roles = RoleStore(settings.roles_file)
        self.remotes = RemoteStore(settings.remotes_file)
        self.remote_monitor = RemoteMonitor(self.remotes, settings.remote_poll_seconds)
        self.slurm = SlurmMonitor()
        self.metrics = MetricsCollector(settings, self.remote_monitor.snapshot)
        self.audit = AuditLog(settings.audit_file)
        self.usage = UsageScanner(settings)
        self.admin = SystemAdmin(settings, self.audit, self.usage)

    def is_admin(self, username: str) -> bool:
        return username == self.auth.username or self.roles.is_admin(username)

    def account_valid(self, username: str) -> bool:
        if username == self.auth.username:
            return True
        return self.system_auth.account_exists(username)

    def start_background(self) -> None:
        self.metrics.start()
        self.usage.start()
        self.remote_monitor.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.remote_monitor.stop()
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
        if getattr(self, "path", "").startswith("/api/stream"):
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
        session = self.app.sessions.get(token, version)
        if session is not None and not self.app.account_valid(session.username):
            self.app.sessions.revoke(session.token)
            return None
        return session

    def _is_admin(self, session: Session) -> bool:
        return self.app.is_admin(session.username)

    def _require_admin(self, session: Session) -> bool:
        if self._is_admin(session):
            return True
        self._error(403, "当前账户为只读权限，无法执行此操作")
        return False

    def _require_write(self) -> Optional[Session]:
        session = self._require_session()
        if session is None:
            return None
        if not self._check_csrf(session):
            return None
        if not self._require_admin(session):
            return None
        return session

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

    def _docs_root(self) -> Path:
        return self.app.settings.docs_root.resolve()

    def _list_docs(self) -> list[dict]:
        root = self._docs_root()
        if not root.is_dir():
            return []
        try:
            items = list(root.iterdir())
        except OSError:
            return []
        entries: list[dict] = []
        for item in items:
            if item.name.startswith("."):
                continue
            try:
                resolved = item.resolve()
                resolved.relative_to(root)
                if not resolved.is_file():
                    continue
                stat = resolved.stat()
            except (OSError, ValueError):
                continue
            extension = resolved.suffix.lower()
            entries.append(
                {
                    "name": item.name,
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                    "extension": extension.lstrip("."),
                    "viewable": extension in DOC_INLINE_TYPES,
                }
            )
        entries.sort(key=lambda entry: (-entry["modified"], entry["name"].lower()))
        return entries

    def _serve_doc_file(self, parsed) -> None:
        query = parse_qs(parsed.query)
        name = (query.get("name") or [""])[0]
        if (
            not name
            or name.startswith(".")
            or "/" in name
            or "\\" in name
            or "\x00" in name
        ):
            self._error(400, "文档名无效")
            return
        root = self._docs_root()
        try:
            target = (root / name).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            self._error(404, "文档不存在")
            return
        if not root.is_dir() or not target.is_file():
            self._error(404, "文档不存在")
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._error(404, "文档不存在")
            return
        download = (query.get("download") or ["0"])[0].lower() in {"1", "true", "yes"}
        inline = (query.get("inline") or ["0"])[0].lower() in {"1", "true", "yes"}
        extension = target.suffix.lower()
        doc_csp: str | None = None
        if inline and not download:
            content_type = DOC_INLINE_TYPES.get(extension)
            if not content_type:
                self._error(400, "该文档不支持在线查看，请下载后打开")
                return
            disposition = "inline"
            if extension == ".md":
                source = body.decode("utf-8-sig", errors="replace")
                download_url = (
                    f"/api/docs/file?name={quote(target.name)}&download=1"
                )
                body = render_markdown_page(
                    target.name, source, download_url=download_url
                ).encode("utf-8")
                doc_csp = DOC_HTML_CSP
        else:
            content_type = (
                mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            )
            disposition = "attachment"
        fallback_name = "".join(
            char if 32 <= ord(char) < 127 and char not in '"\\' else "_"
            for char in target.name
        ) or "document"
        disposition_header = (
            f"{disposition}; filename=\"{fallback_name}\"; "
            f"filename*=UTF-8''{quote(target.name)}"
        )
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", disposition_header)
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if doc_csp:
            self.send_header("Content-Security-Policy", doc_csp)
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
                builtin = session.username == self.app.auth.username
                self._send_json(
                    200,
                    {
                        "authenticated": True,
                        "username": session.username,
                        "csrfToken": session.csrf_token,
                        "expiresAt": session.expires_at,
                        "isDefaultPassword": builtin
                        and self.app.auth.is_default_password(),
                        "isAdmin": self._is_admin(session),
                        "isBuiltinAdmin": builtin,
                        "authSource": "builtin" if builtin else "system",
                        "version": __version__,
                    },
                )
                return
            if path == "/api/account/security":
                session = self._require_session()
                if session is None:
                    return
                builtin = session.username == self.app.auth.username
                payload = {
                    "username": session.username,
                    "authSource": "builtin" if builtin else "system",
                    "isBuiltinAdmin": builtin,
                    "canChangeLoginPassword": True,
                    "sambaAvailable": False,
                    "sambaExists": False,
                    "sambaEnabled": False,
                }
                if not builtin:
                    payload.update(self.app.admin.samba_status(session.username))
                self._send_json(200, {"ok": True, "data": payload})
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
                builtin = self.app.auth.username
                admins = set(self.app.roles.admins())
                for user in payload.get("users", []):
                    username = str(user.get("username") or "")
                    user["isAdmin"] = username == builtin or username in admins
                    user["isBuiltinAdmin"] = username == builtin
                payload["builtinAdmin"] = builtin
                payload["adminCount"] = sum(
                    1 for user in payload.get("users", []) if user.get("isAdmin")
                )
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
            if path == "/api/remotes":
                if self._require_session() is None:
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "data": self.app.remote_monitor.snapshot(),
                        "nodeLabel": self.app.settings.node_label,
                        "pollSeconds": self.app.settings.remote_poll_seconds,
                    },
                )
                return
            if path == "/api/slurm":
                if self._require_session() is None:
                    return
                query = parse_qs(parsed.query)
                force = (query.get("force") or ["0"])[0] in {"1", "true", "yes"}
                self._send_json(
                    200, {"ok": True, "data": self.app.slurm.snapshot(force=force)}
                )
                return
            if path == "/api/docs":
                if self._require_session() is None:
                    return
                self._send_json(200, {"ok": True, "data": {"docs": self._list_docs()}})
                return
            if path == "/api/docs/file":
                if self._require_session() is None:
                    return
                self._serve_doc_file(parsed)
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
                current_password = body.get("currentPassword")
                new_password = body.get("newPassword")
                if session.username == self.app.auth.username:
                    try:
                        self.app.auth.change_password(
                            str(current_password or ""),
                            str(new_password or ""),
                        )
                    except AuthError as exc:
                        self._error(400, str(exc))
                        return
                    self.app.sessions.revoke_all(session.username)
                    self.app.audit.write(
                        session.username,
                        "auth.password",
                        session.username,
                        self._client_ip(),
                        "ok",
                    )
                    self._send_json(
                        200,
                        {"ok": True, "message": "密码已更新，请使用新密码重新登录"},
                        cookie=self._clear_cookie(),
                    )
                    return
                if not isinstance(current_password, str) or not current_password:
                    self._error(400, "请输入当前登录密码")
                    return
                if not isinstance(new_password, str) or not new_password:
                    self._error(400, "新密码不能为空")
                    return
                sync_samba = body.get("syncSamba", False)
                if not isinstance(sync_samba, bool):
                    self._error(400, "syncSamba 必须是布尔值")
                    return
                try:
                    verified = self.app.system_auth.authenticate(
                        session.username, current_password
                    )
                except RuntimeError as exc:
                    self._error(503, str(exc))
                    return
                if not verified:
                    self.app.audit.write(
                        session.username,
                        "auth.password",
                        session.username,
                        self._client_ip(),
                        "denied",
                    )
                    self._error(400, "当前登录密码不正确")
                    return
                if sync_samba:
                    if not self.app.admin.samba_available():
                        self._error(500, "未安装 Samba，无法同步 Samba 密码")
                        return
                    if not self.app.admin.samba_status(session.username).get("sambaExists"):
                        self._error(400, "当前账户尚未创建 Samba 账号，无法同步 Samba 密码")
                        return
                try:
                    self.app.admin.set_user_password(
                        session.username,
                        new_password,
                        session.username,
                        self._client_ip(),
                        action="auth.password",
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                if sync_samba:
                    try:
                        self.app.admin.update_samba_account(
                            session.username,
                            enabled=None,
                            password=new_password,
                            actor=session.username,
                            ip=self._client_ip(),
                            action="account.samba",
                        )
                    except UserError as exc:
                        self.app.sessions.revoke_all(session.username)
                        self._send_json(
                            exc.status,
                            {
                                "ok": False,
                                "error": f"登录密码已更新，但 Samba 密码同步失败：{exc.message}",
                                "requiresLogin": True,
                                "partial": {
                                    "passwordChanged": True,
                                    "sambaPasswordChanged": False,
                                },
                            },
                            cookie=self._clear_cookie(),
                        )
                        return
                self.app.sessions.revoke_all(session.username)
                message = (
                    "登录密码已更新，Samba 密码已同步，请使用新密码重新登录"
                    if sync_samba
                    else "登录密码已更新，请使用新密码重新登录"
                )
                self._send_json(
                    200,
                    {"ok": True, "message": message},
                    cookie=self._clear_cookie(),
                )
                return
            if path == "/api/account/samba":
                session = self._require_session()
                if session is None:
                    return
                if not self._check_csrf(session):
                    return
                if session.username == self.app.auth.username:
                    self._error(403, "内置管理员账户没有 Samba 账号")
                    return
                body = self._read_json()
                if body is None:
                    return
                enabled = body.get("sambaEnabled")
                if enabled is not None and not isinstance(enabled, bool):
                    self._error(400, "sambaEnabled 必须是布尔值")
                    return
                use_login_password = body.get("useLoginPassword", False)
                if not isinstance(use_login_password, bool):
                    self._error(400, "useLoginPassword 必须是布尔值")
                    return
                samba_password = body.get("sambaPassword")
                if samba_password == "":
                    samba_password = None
                if samba_password is not None and not isinstance(samba_password, str):
                    self._error(400, "Samba 密码格式无效")
                    return
                if use_login_password and samba_password is not None:
                    self._error(400, "不能同时填写 Samba 密码并选择与登录密码一致")
                    return
                if enabled is None and samba_password is None and not use_login_password:
                    self._error(400, "请选择是否启用 Samba 或设置 Samba 密码")
                    return
                current_password = body.get("currentPassword")
                if not isinstance(current_password, str) or not current_password:
                    self._error(400, "请输入当前登录密码")
                    return
                try:
                    verified = self.app.system_auth.authenticate(
                        session.username, current_password
                    )
                except RuntimeError as exc:
                    self._error(503, str(exc))
                    return
                if not verified:
                    self.app.audit.write(
                        session.username,
                        "account.samba",
                        session.username,
                        self._client_ip(),
                        "denied",
                    )
                    self._error(400, "当前登录密码不正确")
                    return
                if use_login_password:
                    samba_password = current_password
                try:
                    result = self.app.admin.update_samba_account(
                        session.username,
                        enabled=enabled,
                        password=samba_password,
                        actor=session.username,
                        ip=self._client_ip(),
                        action="account.samba",
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                if use_login_password and result.get("passwordChanged"):
                    result["message"] = result["message"].replace(
                        "Samba 密码已更新", "Samba 密码已同步为当前登录密码", 1
                    )
                self._send_json(200, result)
                return
            if path == "/api/users":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                create_samba = body.get("createSamba", True)
                if not isinstance(create_samba, bool):
                    self._error(400, "createSamba 必须是布尔值")
                    return
                try:
                    result = self.app.admin.create_user(
                        body.get("username"),
                        body.get("password"),
                        body.get("fullName"),
                        body.get("group") or self.app.settings.default_group,
                        session.username,
                        self._client_ip(),
                        create_samba=create_samba,
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                self._send_json(200, result)
                return
            if path == "/api/groups":
                session = self._require_write()
                if session is None:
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
            if path == "/api/users/groups":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.update_user_groups(
                        body.get("username"),
                        body.get("groups"),
                        session.username,
                        self._client_ip(),
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                self._send_json(200, result)
                return
            if path == "/api/users/delete":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    result = self.app.admin.delete_user(
                        body.get("username"),
                        session.username,
                        self._client_ip(),
                        force=body.get("force") is True,
                    )
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                removed = str(body.get("username") or "").strip()
                self.app.sessions.revoke_all(removed)
                try:
                    self.app.roles.set_admin(removed, False)
                except (RoleError, OSError) as exc:
                    LOGGER.warning("failed to clean admin role for %s: %s", removed, exc)
                self._send_json(200, result)
                return
            if path == "/api/groups/delete":
                session = self._require_write()
                if session is None:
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
                session = self._require_write()
                if session is None:
                    return
                self.app.usage.request_refresh()
                self._send_json(
                    200,
                    {"ok": True, "message": "磁盘用量重新计算已排入后台队列"},
                )
                return
            if path == "/api/users/admin":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                username = str(body.get("username") or "").strip()
                enabled = body.get("isAdmin")
                if not isinstance(enabled, bool):
                    self._error(400, "isAdmin 必须是布尔值")
                    return
                if username == self.app.auth.username:
                    self._error(400, "内置管理员权限不可调整")
                    return
                if username == session.username:
                    self._error(400, "不能修改自己的管理员权限")
                    return
                entry = validate_regular_user(username)
                if entry is None:
                    self._error(400, "目标账户必须是可登录的普通系统用户")
                    return
                username = entry.pw_name
                try:
                    state = self.app.roles.set_admin(username, enabled)
                except RoleError as exc:
                    self._error(400, str(exc))
                    return
                self.app.audit.write(
                    session.username,
                    "user.admin",
                    f"{username}:{'admin' if state else 'readonly'}",
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "username": username,
                        "isAdmin": state,
                        "message": f"已授予 {username} 管理员权限"
                        if state
                        else f"已将 {username} 设为只读账户",
                    },
                )
                return
            if path == "/api/users/security":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    entry = self.app.admin.resolve_regular_user(body.get("username"))
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                username = entry.pw_name
                password = body.get("password")
                if password == "" or password is None:
                    password = None
                elif not isinstance(password, str):
                    self._error(400, "登录密码格式无效")
                    return
                samba_enabled = body.get("sambaEnabled")
                if samba_enabled is not None and not isinstance(samba_enabled, bool):
                    self._error(400, "sambaEnabled 必须是布尔值")
                    return
                samba_password = body.get("sambaPassword")
                if samba_password == "" or samba_password is None:
                    samba_password = None
                elif not isinstance(samba_password, str):
                    self._error(400, "Samba 密码格式无效")
                    return
                samba_use_login_password = body.get("sambaUseLoginPassword", False)
                if not isinstance(samba_use_login_password, bool):
                    self._error(400, "sambaUseLoginPassword 必须是布尔值")
                    return
                if samba_use_login_password:
                    if samba_password is not None:
                        self._error(400, "不能同时填写 Samba 密码并勾选与登录密码一致")
                        return
                    if password is None:
                        self._error(400, "Samba 密码与登录密码一致时，需要填写新登录密码")
                        return
                    samba_password = password
                if password is None and samba_enabled is None and samba_password is None:
                    self._error(400, "没有需要修改的账户设置")
                    return
                try:
                    if password is not None:
                        validate_new_password(password)
                    if samba_password is not None:
                        validate_samba_password(samba_password)
                except UserError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message, **exc.details})
                    return
                if samba_enabled is not None or samba_password is not None:
                    if not self.app.admin.samba_available():
                        self._error(500, "未安装 Samba，无法管理 SMB 账号")
                        return
                result: dict = {
                    "ok": True,
                    "username": username,
                    "passwordChanged": False,
                    "sambaPasswordChanged": False,
                    "sambaEnabledChanged": False,
                    "requiresLogin": False,
                }
                message_parts: list[str] = []
                try:
                    if password is not None:
                        self.app.admin.set_user_password(
                            username,
                            password,
                            session.username,
                            self._client_ip(),
                            action="user.password",
                        )
                        self.app.sessions.revoke_all(username)
                        result["passwordChanged"] = True
                        if username == session.username:
                            result["requiresLogin"] = True
                        message_parts.append("登录密码已更新")
                    if samba_enabled is not None or samba_password is not None:
                        samba_result = self.app.admin.update_samba_account(
                            username,
                            enabled=samba_enabled,
                            password=samba_password,
                            actor=session.username,
                            ip=self._client_ip(),
                            action="user.samba",
                        )
                        result.update(
                            {
                                "sambaAvailable": samba_result["sambaAvailable"],
                                "sambaExists": samba_result["sambaExists"],
                                "sambaEnabled": samba_result["sambaEnabled"],
                                "sambaPasswordChanged": samba_result["passwordChanged"],
                                "sambaEnabledChanged": samba_result["enabledChanged"],
                            }
                        )
                        samba_message = samba_result["message"]
                        if samba_use_login_password and samba_result["passwordChanged"]:
                            samba_message = samba_message.replace(
                                "Samba 密码已更新", "Samba 密码已同步为登录密码", 1
                            )
                        message_parts.append(samba_message)
                except UserError as exc:
                    error_payload = {
                        "ok": False,
                        "error": exc.message,
                        **exc.details,
                        "partial": result,
                    }
                    if result.get("requiresLogin"):
                        self._send_json(
                            exc.status,
                            error_payload,
                            cookie=self._clear_cookie(),
                        )
                    else:
                        self._send_json(exc.status, error_payload)
                    return
                result["message"] = "；".join(message_parts) or "账户设置已更新"
                if result["requiresLogin"]:
                    self._send_json(
                        200,
                        result,
                        cookie=self._clear_cookie(),
                    )
                    return
                self._send_json(200, result)
                return
            if path == "/api/processes/kill":
                session = self._require_write()
                if session is None:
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
            if path == "/api/slurm/cancel":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                job_id = body.get("jobId")
                try:
                    result = self.app.slurm.cancel(job_id)
                except SlurmError as exc:
                    self.app.audit.write(
                        session.username,
                        "slurm.cancel",
                        str(job_id)[:80],
                        self._client_ip(),
                        "failed",
                    )
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self.app.audit.write(
                    session.username,
                    "slurm.cancel",
                    result["jobId"],
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "jobId": result["jobId"],
                        "message": result["message"],
                    },
                )
                return
            if path == "/api/system/power":
                session = self._require_write()
                if session is None:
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
            if path == "/api/remotes/add":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    entry = self.app.remotes.add(
                        body.get("label"),
                        body.get("url"),
                        body.get("token"),
                        body.get("slots"),
                    )
                except RemoteError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self.app.remote_monitor.wake()
                self.app.audit.write(
                    session.username,
                    "remote.add",
                    entry["label"],
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": f"已添加远端节点 {entry['label']}",
                        "server": RemoteStore.public(entry),
                    },
                )
                return
            if path == "/api/remotes/update":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    entry = self.app.remotes.update(
                        body.get("id"),
                        label=body.get("label"),
                        url=body.get("url"),
                        token=body.get("token"),
                        slots=body.get("slots"),
                        enabled=body.get("enabled"),
                    )
                except RemoteError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self.app.remote_monitor.wake()
                self.app.audit.write(
                    session.username,
                    "remote.update",
                    entry["label"],
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": f"已更新远端节点 {entry['label']}",
                        "server": RemoteStore.public(entry),
                    },
                )
                return
            if path == "/api/remotes/delete":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                try:
                    entry = self.app.remotes.remove(body.get("id"))
                except RemoteError as exc:
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                self.app.remote_monitor.wake()
                self.app.audit.write(
                    session.username,
                    "remote.delete",
                    entry["label"],
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200, {"ok": True, "message": f"已删除远端节点 {entry['label']}"}
                )
                return
            if path == "/api/remotes/test":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                target_url = str(body.get("url") or "").strip()
                target_token = str(body.get("token") or "").strip()
                server_id = str(body.get("id") or "").strip()
                if server_id:
                    stored = self.app.remotes.get(server_id)
                    if stored is None:
                        self._error(404, "节点不存在")
                        return
                    target_url = target_url or stored["url"]
                    target_token = target_token or stored["token"]
                if not target_url or not target_token:
                    self._error(400, "请填写节点地址与代理令牌")
                    return
                try:
                    payload = probe(target_url, target_token, timeout=4.0)
                except RemoteError as exc:
                    self.app.audit.write(
                        session.username,
                        "remote.test",
                        server_id or target_url[:120],
                        self._client_ip(),
                        "failed",
                    )
                    self._send_json(exc.status, {"ok": False, "error": exc.message})
                    return
                summary = summarize_probe(payload)
                self.app.audit.write(
                    session.username,
                    "remote.test",
                    server_id or target_url[:120],
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "message": "连接成功",
                        "summary": summary,
                    },
                )
                return
            if path == "/api/remotes/compute":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    self._error(400, "enabled 必须是布尔值")
                    return
                state = self.app.remotes.set_compute_enabled(enabled)
                self.app.remote_monitor.wake()
                self.app.audit.write(
                    session.username,
                    "remote.compute",
                    "on" if state else "off",
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "enabled": state,
                        "message": "远端节点已加入计算" if state else "远端节点已暂停参与计算",
                    },
                )
                return
            if path == "/api/remotes/net-delay":
                session = self._require_write()
                if session is None:
                    return
                body = self._read_json()
                if body is None:
                    return
                minutes = body.get("minutes")
                if (
                    not isinstance(minutes, (int, float))
                    or isinstance(minutes, bool)
                    or minutes != minutes
                ):
                    self._error(400, "minutes 必须是数字")
                    return
                if minutes < 0 or minutes > 1440:
                    self._error(400, "离线等待需在 0-1440 分钟之间")
                    return
                value = self.app.remotes.set_net_wait_minutes(minutes)
                self.app.audit.write(
                    session.username,
                    "remote.netdelay",
                    f"{value:g}",
                    self._client_ip(),
                    "ok",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "netWaitMinutes": value,
                        "message": f"离线接管等待已设为 {value:g} 分钟",
                    },
                )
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
        builtin = username == self.app.auth.username
        if builtin:
            valid = self.app.auth.verify(username, password)
            source = "builtin"
        else:
            entry = validate_regular_user(username)
            if entry is None:
                valid = False
            else:
                username = entry.pw_name
                try:
                    valid = self.app.system_auth.authenticate(username, password)
                except Exception as exc:
                    LOGGER.error("system authentication unavailable: %s", exc)
                    self._error(503, "系统账户认证暂不可用，请使用内置管理员登录")
                    return
            source = "system"
        if not valid:
            self.app.limiter.failure(ip)
            self.app.audit.write(username[:64], "auth.login", f"web-{source}", ip, "denied")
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
        self.app.audit.write(username, "auth.login", f"web-{source}", ip, "ok")
        admin = self.app.is_admin(username)
        self._send_json(
            200,
            {
                "ok": True,
                "username": session.username,
                "csrfToken": session.csrf_token,
                "expiresAt": session.expires_at,
                "isDefaultPassword": builtin and self.app.auth.is_default_password(),
                "isAdmin": admin,
                "isBuiltinAdmin": builtin,
                "authSource": source,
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
                    active = self.app.sessions.get(session.token, self.app.auth.version())
                    if active is None or not self.app.account_valid(active.username):
                        self.app.sessions.revoke(session.token)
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