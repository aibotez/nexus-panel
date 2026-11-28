"""Password storage, login sessions and brute-force throttling."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SESSION_COOKIE = "nexus_session"


class AuthError(Exception):
    pass


class AuthDataError(AuthError):
    pass


def _validate_new_password(password: object) -> str:
    if not isinstance(password, str):
        raise AuthError("密码格式无效")
    if len(password) < 8:
        raise AuthError("新密码至少需要 8 个字符")
    if len(password) > 256:
        raise AuthError("新密码不能超过 256 个字符")
    if password.strip() != password:
        raise AuthError("密码首尾不能包含空格")
    return password


def _hash_password(password: str, salt: Optional[bytes] = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=64 * 1024 * 1024,
    )
    return {
        "algo": "scrypt",
        "salt": salt.hex(),
        "hash": digest.hex(),
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "dklen": SCRYPT_DKLEN,
    }


def _verify_hash(password: str, record: dict) -> bool:
    try:
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["hash"])
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(record["n"]),
            r=int(record["r"]),
            p=int(record["p"]),
            dklen=int(record["dklen"]),
            maxmem=64 * 1024 * 1024,
        )
        return hmac.compare_digest(digest, expected)
    except (KeyError, TypeError, ValueError):
        return False


class AuthStore:
    """Small file-backed admin credential store.

    The file is re-read when its mtime changes, which makes the CLI password
    reset effective immediately for an already running service.
    """

    def __init__(self, path: Path, username: str = "admin") -> None:
        self.path = path
        self.username = username
        self._lock = threading.RLock()
        self._data: Optional[dict] = None
        self._stamp: Optional[tuple[int, int]] = None

    def initialize(self) -> None:
        with self._lock:
            if self.path.exists():
                self._read_locked(force=True)
                return
            now = time.time()
            data = {
                "version": 1,
                "username": self.username,
                "is_default": True,
                "updated_at": now,
                "password": _hash_password("admin"),
            }
            self._write_locked(data)
            self._data = data
            self._stamp = self._file_stamp()

    def _file_stamp(self) -> tuple[int, int]:
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return 0, 0

    def _read_locked(self, force: bool = False) -> dict:
        stamp = self._file_stamp()
        if not force and self._data is not None and stamp == self._stamp:
            return self._data
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or "password" not in data:
                raise ValueError("bad auth data")
        except (OSError, ValueError) as exc:
            raise AuthDataError("认证数据不可读，请运行 manage.py reset-password") from exc
        self._data = data
        self._stamp = stamp
        return data

    def _write_locked(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".auth-", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    def _current(self) -> dict:
        with self._lock:
            return self._read_locked()

    def version(self) -> str:
        data = self._current()
        return f"{self.path.stat().st_mtime_ns if self.path.exists() else 0}:{data.get('updated_at', 0)}"

    def is_default_password(self) -> bool:
        return bool(self._current().get("is_default", False))

    def verify(self, username: str, password: str) -> bool:
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        data = self._current()
        record = data.get("password", {})
        # Always perform the expensive operation so a wrong username does not
        # reveal the account name through timing.
        valid = _verify_hash(password, record)
        return valid and hmac.compare_digest(username, str(data.get("username", "admin")))

    def change_password(self, current_password: str, new_password: str) -> None:
        new_password = _validate_new_password(new_password)
        with self._lock:
            data = self._read_locked(force=True)
            if not _verify_hash(current_password, data.get("password", {})):
                raise AuthError("当前密码不正确")
            if hmac.compare_digest(current_password, new_password):
                raise AuthError("新密码不能与当前密码相同")
            updated = dict(data)
            updated["password"] = _hash_password(new_password)
            updated["is_default"] = False
            updated["updated_at"] = time.time()
            self._write_locked(updated)
            self._data = updated
            self._stamp = self._file_stamp()

    def reset_password(self, new_password: str) -> None:
        """Used by the local recovery CLI. Invalidates every existing session."""
        new_password = _validate_new_password(new_password)
        with self._lock:
            data: dict
            try:
                data = self._read_locked(force=True)
            except AuthDataError:
                data = {
                    "version": 1,
                    "username": self.username,
                    "is_default": False,
                }
            updated = dict(data)
            updated["password"] = _hash_password(new_password)
            updated["is_default"] = False
            updated["updated_at"] = time.time()
            self._write_locked(updated)
            self._data = updated
            self._stamp = self._file_stamp()


@dataclass
class Session:
    token: str
    username: str
    csrf_token: str
    created_at: float
    expires_at: float
    ip: str
    auth_version: str


class SessionManager:
    def __init__(self, lifetime_seconds: int) -> None:
        self.lifetime_seconds = lifetime_seconds
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, username: str, ip: str, auth_version: str) -> Session:
        now = time.time()
        session = Session(
            token=secrets.token_urlsafe(48),
            username=username,
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + self.lifetime_seconds,
            ip=ip,
            auth_version=auth_version,
        )
        with self._lock:
            self._purge_locked(now)
            self._sessions[session.token] = session
        return session

    def get(self, token: Optional[str], auth_version: str) -> Optional[Session]:
        if not token:
            return None
        with self._lock:
            session = self._sessions.get(token)
            if not session:
                return None
            if session.expires_at <= time.time():
                self._sessions.pop(token, None)
                return None
            if not hmac.compare_digest(session.auth_version, auth_version):
                self._sessions.pop(token, None)
                return None
            return session

    def revoke(self, token: Optional[str]) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def revoke_all(self, username: str) -> None:
        with self._lock:
            for token, session in list(self._sessions.items()):
                if session.username == username:
                    self._sessions.pop(token, None)

    def _purge_locked(self, now: float) -> None:
        for token, session in list(self._sessions.items()):
            if session.expires_at <= now:
                self._sessions.pop(token, None)


class LoginLimiter:
    def __init__(self, max_failures: int = 8, window_seconds: int = 900) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        entries = [item for item in self._failures.get(key, []) if item > cutoff]
        if entries:
            self._failures[key] = entries
        else:
            self._failures.pop(key, None)
        return entries

    def allowed(self, key: str) -> tuple[bool, int]:
        with self._lock:
            now = time.time()
            entries = self._prune(key, now)
            if len(entries) >= self.max_failures:
                retry = max(1, int(self.window_seconds - (now - entries[0])))
                return False, retry
            return True, 0

    def failure(self, key: str) -> None:
        with self._lock:
            now = time.time()
            self._prune(key, now)
            self._failures.setdefault(key, []).append(now)

    def success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)