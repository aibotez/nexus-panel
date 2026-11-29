"""System account authentication (PAM) and panel admin role storage."""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import logging
import os
import pwd
import tempfile
import threading
from pathlib import Path
from typing import Optional

LOGGER = logging.getLogger("nexus.accounts")

PAM_SUCCESS = 0
PAM_CONV_ERR = 19
PAM_PROMPT_ECHO_OFF = 1
PAM_PROMPT_ECHO_ON = 2
PAM_ERROR_MSG = 3
PAM_TEXT_INFO = 4

MIN_UID = 1000
MAX_UID = 60000


class RoleError(Exception):
    pass


def validate_regular_user(username: object) -> Optional[pwd.struct_passwd]:
    """Return the passwd entry for a regular interactive system account."""
    if not isinstance(username, str):
        return None
    username = username.strip()
    if not username or len(username) > 64 or "\x00" in username:
        return None
    try:
        entry = pwd.getpwnam(username)
    except KeyError:
        return None
    if not (MIN_UID <= entry.pw_uid < MAX_UID):
        return None
    shell = (entry.pw_shell or "").strip()
    if not shell or shell.endswith(("nologin", "false")):
        return None
    return entry


class _PamMessage(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class _PamResponse(ctypes.Structure):
    _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]


_PAM_CONV_FUNC = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.POINTER(_PamMessage)),
    ctypes.POINTER(ctypes.POINTER(_PamResponse)),
    ctypes.c_void_p,
)


class _PamConv(ctypes.Structure):
    _fields_ = [("conv", _PAM_CONV_FUNC), ("appdata_ptr", ctypes.c_void_p)]


class SystemAuthenticator:
    """Authenticate a system username/password through libpam.

    Only regular interactive accounts (UID 1000-59999, usable shell) are
    eligible. Root and service accounts are rejected before PAM is called.
    """

    def __init__(self, service: Optional[str] = None) -> None:
        if not service:
            service = "sshd" if Path("/etc/pam.d/sshd").exists() else "login"
        self.service = service
        self._lock = threading.Lock()
        self._lib = None
        self._libc = None
        self._load()

    def _load(self) -> None:
        name = ctypes.util.find_library("pam") or "libpam.so.0"
        try:
            lib = ctypes.CDLL(name)
            libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        except OSError as exc:
            LOGGER.error("libpam unavailable: %s", exc)
            return
        lib.pam_start.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.POINTER(_PamConv),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.pam_start.restype = ctypes.c_int
        lib.pam_authenticate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.pam_authenticate.restype = ctypes.c_int
        lib.pam_acct_mgmt.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.pam_acct_mgmt.restype = ctypes.c_int
        lib.pam_end.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.pam_end.restype = ctypes.c_int
        lib.pam_strerror.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.pam_strerror.restype = ctypes.c_char_p
        libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
        libc.calloc.restype = ctypes.c_void_p
        libc.free.argtypes = [ctypes.c_void_p]
        libc.free.restype = None
        libc.strdup.argtypes = [ctypes.c_char_p]
        libc.strdup.restype = ctypes.c_void_p
        self._lib = lib
        self._libc = libc

    def available(self) -> bool:
        return self._lib is not None and self._libc is not None

    def account_exists(self, username: object) -> bool:
        return validate_regular_user(username) is not None

    def authenticate(self, username: str, password: str) -> bool:
        if not self.available():
            raise RuntimeError("PAM 不可用")
        entry = validate_regular_user(username)
        if entry is None or not isinstance(password, str) or not password:
            return False
        username = entry.pw_name
        if not self._lock.acquire(timeout=8):
            raise RuntimeError("PAM 认证繁忙")
        try:
            return self._pam_authenticate(username, password)
        finally:
            self._lock.release()

    def _pam_authenticate(self, username: str, password: str) -> bool:
        assert self._lib is not None and self._libc is not None
        user_bytes = username.encode("utf-8")
        password_bytes = password.encode("utf-8")
        libc = self._libc

        def conversation(
            num_msg: int,
            messages: ctypes.POINTER(ctypes.POINTER(_PamMessage)),
            responses_out: ctypes.POINTER(ctypes.POINTER(_PamResponse)),
            appdata: ctypes.c_void_p,
        ) -> int:
            if num_msg <= 0:
                return PAM_CONV_ERR
            raw = libc.calloc(num_msg, ctypes.sizeof(_PamResponse))
            if not raw:
                return PAM_CONV_ERR
            replies = ctypes.cast(raw, ctypes.POINTER(_PamResponse))
            try:
                for index in range(num_msg):
                    item = messages[index]
                    if not item:
                        continue
                    style = item.contents.msg_style
                    value = b""
                    if style == PAM_PROMPT_ECHO_OFF:
                        value = password_bytes
                    elif style == PAM_PROMPT_ECHO_ON:
                        value = user_bytes
                    elif style in (PAM_ERROR_MSG, PAM_TEXT_INFO):
                        continue
                    else:
                        continue
                    replies[index].resp = libc.strdup(value)
                    if not replies[index].resp:
                        raise MemoryError("PAM response allocation failed")
                responses_out[0] = replies
                return PAM_SUCCESS
            except Exception:
                for index in range(num_msg):
                    if replies[index].resp:
                        libc.free(replies[index].resp)
                        replies[index].resp = None
                libc.free(raw)
                return PAM_CONV_ERR

        callback = _PAM_CONV_FUNC(conversation)
        conv = _PamConv(callback, None)
        handle = ctypes.c_void_p()
        status = self._lib.pam_start(
            self.service.encode("utf-8"),
            user_bytes,
            ctypes.byref(conv),
            ctypes.byref(handle),
        )
        if status != PAM_SUCCESS:
            LOGGER.warning(
                "pam_start failed for %s: %s", username, self._status_text(handle, status)
            )
            return False
        auth_status = PAM_CONV_ERR
        try:
            auth_status = self._lib.pam_authenticate(handle, 0)
            if auth_status == PAM_SUCCESS:
                auth_status = self._lib.pam_acct_mgmt(handle, 0)
            if auth_status != PAM_SUCCESS:
                LOGGER.info(
                    "system auth denied for %s: %s",
                    username,
                    self._status_text(handle, auth_status),
                )
                return False
            return True
        finally:
            self._lib.pam_end(handle, auth_status)

    def _status_text(self, handle: ctypes.c_void_p, status: int) -> str:
        if self._lib is None:
            return str(status)
        try:
            message = self._lib.pam_strerror(handle, status)
            return message.decode("utf-8", "replace") if message else str(status)
        except Exception:
            return str(status)


class RoleStore:
    """File-backed panel admin list, separate from auth.json."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._admins: Optional[set[str]] = None
        self._stamp: Optional[tuple[int, int]] = None

    def _file_stamp(self) -> tuple[int, int]:
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return 0, 0

    def _load(self, force: bool = False) -> set[str]:
        stamp = self._file_stamp()
        if not force and self._admins is not None and stamp == self._stamp:
            return self._admins
        if not self.path.exists():
            self._admins = set()
            self._stamp = stamp
            return self._admins
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            raw = data.get("admins") if isinstance(data, dict) else None
            if not isinstance(raw, list):
                raise ValueError("bad roles data")
            clean: set[str] = set()
            for item in raw:
                if isinstance(item, str):
                    name = item.strip()
                    if name and len(name) <= 64 and "\x00" not in name:
                        clean.add(name)
        except (OSError, ValueError):
            LOGGER.error("cannot read admin role file %s; treating as empty", self.path)
            clean = set()
        self._admins = clean
        self._stamp = stamp
        return clean

    def _save(self, admins: set[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "admins": sorted(admins)}
        fd, temp_path = tempfile.mkstemp(prefix=".roles-", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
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

    def admins(self) -> list[str]:
        with self._lock:
            return sorted(self._load())

    def is_admin(self, username: str) -> bool:
        if not isinstance(username, str):
            return False
        with self._lock:
            return username in self._load()

    def set_admin(self, username: str, enabled: bool) -> bool:
        if not isinstance(username, str):
            raise RoleError("用户名格式无效")
        username = username.strip()
        if not username or len(username) > 64 or "\x00" in username:
            raise RoleError("用户名格式无效")
        with self._lock:
            admins = set(self._load(force=True))
            if enabled:
                admins.add(username)
            else:
                admins.discard(username)
            self._save(admins)
            self._admins = admins
            self._stamp = self._file_stamp()
            return enabled
