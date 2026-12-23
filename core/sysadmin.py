"""Privileged account operations, safe process signaling and disk accounting."""
from __future__ import annotations

import grp
import json
import logging
import os
import pwd
import re
import secrets
import shutil
import signal
import string
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from .settings import Settings

LOGGER = logging.getLogger("nexus.sysadmin")
USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
GROUP_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
RESERVED_NAMES = {
    "root",
    "daemon",
    "bin",
    "sys",
    "sync",
    "games",
    "man",
    "lp",
    "mail",
    "news",
    "uucp",
    "proxy",
    "www-data",
    "backup",
    "list",
    "irc",
    "gnats",
    "nobody",
    "systemd-network",
    "systemd-resolve",
    "messagebus",
    "sshd",
    "admin",
}
PROTECTED_GROUPS = {"root", "sudo", "admin", "wheel"}
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#%+-_"
LMOD_BASHRC_SNIPPET = """# NEXUS Lmod environment modules
if [ -f /etc/profile.d/lmod.sh ]; then
    type module >/dev/null 2>&1 || . /etc/profile.d/lmod.sh
    case ":${MODULEPATH:-}:" in
        *":/data/modules:"*) ;;
        *) export MODULEPATH="/data/modules${MODULEPATH:+:$MODULEPATH}" ;;
    esac
fi
"""


class UserError(Exception):
    def __init__(self, message: str, status: int = 400, details: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = details or {}


def _run(
    args: list[str],
    *,
    input_text: Optional[str] = None,
    timeout: float = 45,
    use_sudo: bool = True,
) -> subprocess.CompletedProcess:
    command = list(args)
    if use_sudo and os.geteuid() != 0:
        command = ["sudo", "-n", *command]
    env = {
        **os.environ,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    }
    return subprocess.run(
        command,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _command_error(prefix: str, result: subprocess.CompletedProcess) -> UserError:
    detail = (result.stderr or result.stdout or "").strip().replace("\n", " ")
    detail = detail[:420]
    LOGGER.warning("%s: rc=%s %s", prefix, result.returncode, detail)
    return UserError(f"{prefix}：{detail or '命令执行失败'}", status=500)


def _validate_name(value: object, kind: str) -> str:
    if not isinstance(value, str):
        raise UserError(f"{kind}格式无效")
    value = value.strip()
    pattern = USERNAME_RE if kind == "用户名" else GROUP_RE
    if not pattern.fullmatch(value):
        raise UserError(f"{kind}只能包含小写字母、数字、下划线和中划线，且需以字母或下划线开头")
    return value


def validate_new_password(value: str) -> str:
    if not value:
        raise UserError("新密码不能为空")
    if len(value) > 128:
        raise UserError("密码不能超过 128 个字符")
    if any(char in value for char in "\r\n:\x00"):
        raise UserError("密码不能包含换行、冒号或空字符")
    return value


def validate_samba_password(value: str) -> str:
    if not value:
        raise UserError("Samba 密码不能为空")
    if len(value) > 128:
        raise UserError("Samba 密码不能超过 128 个字符")
    if any(char in value for char in "\r\n\x00"):
        raise UserError("Samba 密码不能包含换行或空字符")
    return value


def _generate_password(length: int = 20) -> str:
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass

    def write(
        self,
        actor: str,
        action: str,
        target: str,
        ip: str,
        result: str,
        details: Optional[dict] = None,
    ) -> None:
        entry = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "actor": actor,
            "action": action,
            "target": target,
            "ip": ip,
            "result": result,
            "details": details or {},
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            try:
                if self.path.exists() and self.path.stat().st_size > 5 * 1024 * 1024:
                    rotated = self.path.with_suffix(".log.1")
                    os.replace(self.path, rotated)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, (line + "\n").encode("utf-8"))
                finally:
                    os.close(fd)
            except OSError:
                LOGGER.exception("could not write audit log")


class UsageScanner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.scratch_root = Path(settings.scratch_root)
        self._lock = threading.RLock()
        self._data: dict = {"calculatedAt": None, "users": {}}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._load_cache()

    def _load_cache(self) -> None:
        try:
            with self.settings.usage_file.open("r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict) and isinstance(loaded.get("users"), dict):
                self._data = loaded
        except (OSError, ValueError):
            pass

    def _save_cache(self) -> None:
        self.settings.usage_file.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".usage-", dir=str(self.settings.usage_file.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False)
            os.replace(temp_path, self.settings.usage_file)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="disk-usage", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def request_refresh(self) -> None:
        self._wake.set()

    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def _run(self) -> None:
        # Give the web service and initial page load priority over an expensive scan.
        if self._stop.wait(4.0):
            return
        while not self._stop.is_set():
            try:
                self.scan()
            except Exception:
                LOGGER.exception("disk usage scan failed")
            self._wake.wait(self.settings.user_usage_refresh_seconds)
            self._wake.clear()

    def scan(self) -> None:
        users: dict[str, dict] = {}
        try:
            passwd_entries = pwd.getpwall()
        except OSError:
            return
        for entry in passwd_entries:
            if not (1000 <= entry.pw_uid < 60000):
                continue
            home = entry.pw_dir
            if not home or home == "/nonexistent" or not os.path.isdir(home):
                continue
            home_usage = self._du(home)
            scratch = self.scratch_root / entry.pw_name
            scratch_usage = self._du(str(scratch)) if scratch.is_dir() else {
                "bytes": 0,
                "exists": False,
                "error": None,
            }
            users[entry.pw_name] = {
                "homeBytes": home_usage["bytes"],
                "scratchBytes": scratch_usage["bytes"],
                "homePath": home,
                "scratchPath": str(scratch),
                "scratchExists": scratch_usage["exists"],
                "errors": [item for item in (home_usage.get("error"), scratch_usage.get("error")) if item],
            }
        with self._lock:
            self._data = {"calculatedAt": time.time(), "users": users}
            self._save_cache()

    def _du(self, path: str) -> dict:
        if not os.path.exists(path):
            return {"bytes": 0, "exists": False, "error": None}
        command = ["nice", "-n", "10", "du", "-sbx", "--", path]
        if not shutil.which("nice"):
            command = command[3:]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=180,
                env={**os.environ, "LANG": "C", "LC_ALL": "C"},
                check=False,
            )
            if result.returncode != 0:
                error = (result.stderr or "").strip()[:160] or "du 执行失败"
            else:
                error = None
            output = result.stdout.strip()
            if output:
                first = output.split("\t", 1)[0].split(" ", 1)[0]
                try:
                    return {"bytes": int(first), "exists": True, "error": error}
                except ValueError:
                    pass
            if result.returncode != 0:
                return {
                    "bytes": 0,
                    "exists": True,
                    "error": error,
                }
            return {"bytes": 0, "exists": True, "error": "du 输出无法解析"}
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return {"bytes": 0, "exists": True, "error": str(exc)[:160]}


class SystemAdmin:
    def __init__(self, settings: Settings, audit: AuditLog, usage: UsageScanner) -> None:
        self.settings = settings
        self.audit = audit
        self.usage = usage
        self.scratch_root = Path(settings.scratch_root)
        self._server_pid = os.getpid()

    # ------------------------------------------------------------- discovery
    def sessions(self) -> list[dict]:
        try:
            result = subprocess.run(
                ["who", "-u"],
                capture_output=True,
                text=True,
                timeout=4,
                env={**os.environ, "LANG": "C", "LC_ALL": "C"},
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        sessions: list[dict] = []
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            remainder = parts[2:]
            host = ""
            if remainder and remainder[-1].endswith(")"):
                for index, token in enumerate(remainder):
                    if token.startswith("("):
                        host = " ".join(remainder[index:]).strip("()")
                        remainder = remainder[:index]
                        break
            pid: Optional[int] = None
            if remainder and remainder[-1].isdigit():
                pid = int(remainder[-1])
                remainder = remainder[:-1]
            idle = ""
            if remainder and re.fullmatch(r"(?:\.|\d{1,4}(?::\d{2})?|old)", remainder[-1]):
                idle = remainder[-1]
                remainder = remainder[:-1]
            sessions.append(
                {
                    "user": parts[0],
                    "tty": parts[1],
                    "started": " ".join(remainder),
                    "idle": idle,
                    "pid": pid,
                    "host": host,
                }
            )
        return sessions

    @staticmethod
    def _private_gids() -> set[int]:
        private_gids: set[int] = set()
        for user in pwd.getpwall():
            try:
                primary = grp.getgrgid(user.pw_gid)
            except KeyError:
                continue
            if primary.gr_name == user.pw_name:
                private_gids.add(primary.gr_gid)
        return private_gids

    def groups(self) -> list[dict]:
        private_gids = self._private_gids()
        groups = []
        for group in grp.getgrall():
            members = list(dict.fromkeys(group.gr_mem))
            # Primary members are not stored in gr_mem, so add those too.
            primary_members = [
                user.pw_name
                for user in pwd.getpwall()
                if user.pw_gid == group.gr_gid
            ]
            all_members = list(dict.fromkeys(primary_members + members))
            groups.append(
                {
                    "name": group.gr_name,
                    "gid": group.gr_gid,
                    "members": all_members,
                    "memberCount": len(all_members),
                    "isSystem": group.gr_gid < 1000 or group.gr_gid >= 60000,
                    "isPrivate": group.gr_gid in private_gids,
                }
            )
        groups.sort(key=lambda item: (item["isSystem"], item["name"].lower()))
        return groups

    def samba_available(self) -> bool:
        return bool(shutil.which("smbpasswd") and shutil.which("pdbedit"))

    def samba_accounts(self) -> dict[str, dict]:
        pdbedit = shutil.which("pdbedit")
        if not pdbedit:
            return {}
        try:
            result = _run([pdbedit, "-L", "-v"], timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        if result.returncode != 0:
            return {}
        accounts: dict[str, dict] = {}
        current: Optional[str] = None
        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if line.startswith("Unix username:"):
                current = line.split(":", 1)[1].strip()
            elif line.startswith("Account Flags:") and current:
                flags = line.split(":", 1)[1].strip().strip("[]").strip().upper()
                accounts[current] = {"enabled": "D" not in flags}
                current = None
        return accounts

    def samba_status(self, username: str) -> dict:
        available = self.samba_available()
        accounts = self.samba_accounts() if available else {}
        account = accounts.get(username)
        return {
            "sambaAvailable": available,
            "sambaExists": account is not None,
            "sambaEnabled": bool(account and account.get("enabled")),
        }

    def resolve_regular_user(self, username: object) -> pwd.struct_passwd:
        username = _validate_name(username, "用户名")
        if username in RESERVED_NAMES:
            raise UserError("该用户受系统保护，不支持此操作", status=403)
        try:
            entry = pwd.getpwnam(username)
        except KeyError as exc:
            raise UserError("用户不存在", status=404) from exc
        if entry.pw_uid < 1000 or entry.pw_uid >= 60000:
            raise UserError("系统账户不支持此操作", status=403)
        return entry

    def set_user_password(
        self,
        username: object,
        password: object,
        actor: str,
        ip: str,
        *,
        action: str = "user.password",
    ) -> dict:
        entry = self.resolve_regular_user(username)
        if not isinstance(password, str):
            raise UserError("新密码格式无效")
        password = validate_new_password(password)
        result = _run(["chpasswd"], input_text=f"{entry.pw_name}:{password}\n", timeout=20)
        if result.returncode != 0:
            self.audit.write(actor, action, entry.pw_name, ip, "error")
            raise _command_error("修改登录密码失败", result)
        self.audit.write(
            actor, action, entry.pw_name, ip, "ok", {"password_changed": True}
        )
        return {
            "ok": True,
            "username": entry.pw_name,
            "passwordChanged": True,
            "message": "登录密码已更新",
        }

    def update_samba_account(
        self,
        username: object,
        *,
        enabled: Optional[bool],
        password: Optional[str],
        actor: str,
        ip: str,
        action: str = "user.samba",
    ) -> dict:
        entry = self.resolve_regular_user(username)
        username = entry.pw_name
        if enabled is not None and not isinstance(enabled, bool):
            raise UserError("sambaEnabled 必须是布尔值")
        if password == "":
            password = None
        if password is not None:
            if not isinstance(password, str):
                raise UserError("Samba 密码格式无效")
            password = validate_samba_password(password)
        if enabled is None and password is None:
            raise UserError("没有需要修改的 Samba 设置")
        if not self.samba_available():
            raise UserError("未安装 Samba，无法管理 SMB 账号", status=500)
        accounts = self.samba_accounts()
        current = accounts.get(username)
        exists_before = current is not None
        enabled_before = bool(current and current.get("enabled"))
        if enabled is not None and not exists_before and password is None:
            raise UserError("该用户尚未创建 Samba 账号，请填写 Samba 密码以创建")
        smbpasswd = shutil.which("smbpasswd")
        assert smbpasswd is not None
        commands: list[dict] = []

        def execute(cmd: list[str], input_text: Optional[str] = None) -> None:
            result = _run(cmd, input_text=input_text, timeout=30)
            commands.append(
                {
                    "command": " ".join(["sudo", *cmd]),
                    "returncode": result.returncode,
                    "ok": result.returncode == 0,
                }
            )
            if result.returncode != 0:
                raise _command_error("Samba 设置失败", result)

        changed_password = False
        changed_enabled = False
        try:
            exists_after = exists_before
            enabled_now = enabled_before
            if password is not None:
                if exists_before:
                    execute([smbpasswd, "-s", username], f"{password}\n{password}\n")
                else:
                    execute([smbpasswd, "-a", "-s", username], f"{password}\n{password}\n")
                    exists_after = True
                    enabled_now = True
                changed_password = True
            if exists_after and enabled is not None:
                if enabled and not enabled_now:
                    execute([smbpasswd, "-e", username])
                    changed_enabled = True
                elif not enabled and enabled_now:
                    execute([smbpasswd, "-d", username])
                    changed_enabled = True
        except UserError:
            self.audit.write(
                actor,
                action,
                username,
                ip,
                "error",
                {
                    "password_changed": changed_password,
                    "enabled_requested": enabled,
                    "commands": commands,
                },
            )
            raise

        final = self.samba_accounts().get(username)
        final_exists = final is not None
        final_enabled = bool(final and final.get("enabled"))
        message_parts: list[str] = []
        if changed_password:
            message_parts.append("Samba 密码已更新")
        if changed_enabled:
            message_parts.append("Samba 账号已启用" if enabled else "Samba 账号已禁用")
        if not message_parts:
            message_parts.append(
                "Samba 账号已启用"
                if final_enabled
                else "Samba 账号已禁用"
                if final_exists
                else "Samba 账号保持关闭"
            )
        message = "，".join(message_parts)
        self.audit.write(
            actor,
            action,
            username,
            ip,
            "ok",
            {
                "password_changed": changed_password,
                "enabled_changed": changed_enabled,
                "exists_before": exists_before,
                "enabled_before": enabled_before,
                "exists_after": final_exists,
                "enabled_after": final_enabled,
                "commands": [item["command"] for item in commands if item["ok"]],
            },
        )
        return {
            "ok": True,
            "username": username,
            "sambaAvailable": True,
            "sambaExists": final_exists,
            "sambaEnabled": final_enabled,
            "passwordChanged": changed_password,
            "enabledChanged": changed_enabled,
            "message": message,
        }

    def list_users(self, metric_snapshot: dict) -> dict:
        usage_snapshot = self.usage.snapshot()
        usage_users = usage_snapshot.get("users", {})
        samba_available = self.samba_available()
        samba_accounts = self.samba_accounts() if samba_available else {}
        sessions = self.sessions()
        sessions_by_user: dict[str, list[dict]] = {}
        for session in sessions:
            sessions_by_user.setdefault(session["user"], []).append(session)
        group_membership: dict[str, list[str]] = {}
        group_names = {group.gr_gid: group.gr_name for group in grp.getgrall()}
        for group in grp.getgrall():
            for member in group.gr_mem:
                group_membership.setdefault(member, []).append(group.gr_name)
        user_stats = metric_snapshot.get("userStats", {})
        users = []
        for entry in pwd.getpwall():
            primary = group_names.get(entry.pw_gid, str(entry.pw_gid))
            extra = sorted(
                set(group_membership.get(entry.pw_name, [])) - {primary},
                key=str.lower,
            )
            is_system = entry.pw_uid < 1000 or entry.pw_uid >= 60000
            stats = user_stats.get(str(entry.pw_uid), {})
            disk = usage_users.get(entry.pw_name, {})
            online_sessions = sessions_by_user.get(entry.pw_name, [])
            samba = samba_accounts.get(entry.pw_name)
            users.append(
                {
                    "username": entry.pw_name,
                    "uid": entry.pw_uid,
                    "gid": entry.pw_gid,
                    "primaryGroup": primary,
                    "groups": [primary, *extra],
                    "extraGroups": extra,
                    "fullName": entry.pw_gecos.split(",", 1)[0],
                    "home": entry.pw_dir,
                    "shell": entry.pw_shell,
                    "isSystem": is_system,
                    "protected": is_system or entry.pw_name in RESERVED_NAMES,
                    "online": bool(online_sessions),
                    "sessions": online_sessions,
                    "cpu": stats.get("cpu", 0),
                    "memoryBytes": stats.get("memoryBytes", 0),
                    "processes": stats.get("processes", 0),
                    "homeBytes": disk.get("homeBytes"),
                    "scratchBytes": disk.get("scratchBytes"),
                    "scratchPath": disk.get("scratchPath", str(self.scratch_root / entry.pw_name)),
                    "usageErrors": disk.get("errors", []),
                    "sambaExists": samba is not None,
                    "sambaEnabled": bool(samba and samba.get("enabled")),
                }
            )
        users.sort(
            key=lambda item: (
                item["isSystem"],
                -bool(item["online"]),
                item["username"].lower(),
            )
        )
        regular = [item for item in users if not item["isSystem"]]
        return {
            "users": users,
            "regularUserCount": len(regular),
            "groups": self.groups(),
            "sessions": sessions,
            "usageCalculatedAt": usage_snapshot.get("calculatedAt"),
            "usagePending": usage_snapshot.get("calculatedAt") is None,
            "defaultGroup": self.settings.default_group,
            "sambaAvailable": samba_available,
            "onlineCount": len(sessions_by_user),
            "diskTotals": {
                "homeBytes": sum(item.get("homeBytes") or 0 for item in regular),
                "scratchBytes": sum(item.get("scratchBytes") or 0 for item in regular),
            },
        }

    # ---------------------------------------------------------------- actions
    def create_user(
        self,
        username: object,
        password: object,
        full_name: object,
        group: object,
        actor: str,
        ip: str,
        create_samba: bool = True,
    ) -> dict:
        if not isinstance(create_samba, bool):
            raise UserError("createSamba 必须是布尔值")
        username = _validate_name(username, "用户名")
        if username in RESERVED_NAMES:
            raise UserError("该用户名为系统保留名称", status=409)
        try:
            pwd.getpwnam(username)
            raise UserError("该用户已存在", status=409)
        except KeyError:
            pass
        group = _validate_name(group, "用户组")
        try:
            group_entry = grp.getgrnam(group)
        except KeyError as exc:
            raise UserError(f"用户组 {group} 不存在", status=400) from exc
        full_name = str(full_name or "").strip()
        if len(full_name) > 80 or any(ord(char) < 32 for char in full_name) or ":" in full_name:
            raise UserError("姓名包含不允许的字符")
        if password is None or password == "":
            password = _generate_password()
            generated = True
        else:
            if not isinstance(password, str):
                raise UserError("密码格式无效")
            password = validate_new_password(password)
            generated = False
        home = f"/home/{username}"
        if os.path.exists(home):
            raise UserError(f"{home} 已存在，为避免覆盖已停止创建", status=409)
        if not os.access(self.scratch_root, os.W_OK):
            raise UserError(f"无法写入共享目录 {self.scratch_root}", status=500)
        self.scratch_root.mkdir(parents=True, exist_ok=True)

        commands: list[dict] = []

        def execute(cmd: list[str], input_text: Optional[str] = None, timeout: float = 60) -> None:
            result = _run(cmd, input_text=input_text, timeout=timeout)
            commands.append(
                {
                    "command": " ".join(["sudo", *cmd]),
                    "returncode": result.returncode,
                    "ok": result.returncode == 0,
                }
            )
            if result.returncode != 0:
                raise _command_error(f"{cmd[0]} 执行失败", result)

        useradd = ["useradd", "-m", "-U", "-s", "/bin/bash", "-G", group]
        if full_name:
            useradd.extend(["-c", full_name])
        useradd.append(username)
        execute(useradd)
        try:
            execute(["chpasswd"], input_text=f"{username}:{password}\n", timeout=20)
        except UserError as exc:
            # The account must not be left with an unusable or unknown password.
            try:
                _run(["userdel", "-r", username], timeout=30)
            except Exception:
                LOGGER.exception("rollback after chpasswd failure failed")
            self.audit.write(
                actor,
                "user.create",
                username,
                ip,
                "error",
                {"reason": "chpasswd_failed", "rolled_back": True},
            )
            raise UserError("设置用户密码失败，已回滚用户创建", status=500) from exc

        scratch = self.scratch_root / username
        errors: list[str] = []
        try:
            execute(["mkdir", "-p", str(scratch)])
            execute(["chown", "-R", f"{username}:{group}", str(scratch)])
            execute(["chmod", "2755", str(scratch)])
            execute(["chmod", "-R", "a+rX", str(scratch)])
            # Some deployments also expose a per-home convenience path. Apply
            # the requested permission command there if that path exists.
            compat_path = f"{home}/data/scratch/{username}"
            if os.path.exists(compat_path):
                execute(["chmod", "-R", "a+rX", compat_path])
            execute(["usermod", "-aG", group, username])
        except UserError as exc:
            errors.append(exc.message)

        bashrc = Path(home) / ".bashrc"
        try:
            existing_bashrc = ""
            if bashrc.exists():
                try:
                    existing_bashrc = bashrc.read_text(encoding="utf-8", errors="ignore")
                except OSError as exc:
                    raise UserError(f"读取 {bashrc} 失败：{exc}") from exc
            if "/etc/profile.d/lmod.sh" not in existing_bashrc:
                prefix = "" if not existing_bashrc or existing_bashrc.endswith("\n") else "\n"
                execute(
                    ["tee", "-a", str(bashrc)],
                    input_text=f"{prefix}{LMOD_BASHRC_SNIPPET}",
                )
                execute(["chown", f"{username}:{group}", str(bashrc)])
        except UserError as exc:
            errors.append(exc.message)

        samba_created = False
        if create_samba:
            smbpasswd = shutil.which("smbpasswd")
            if not smbpasswd:
                errors.append("未安装 Samba，未创建 SMB 账号")
            else:
                try:
                    execute(
                        [smbpasswd, "-a", "-s", username],
                        input_text=f"{password}\n{password}\n",
                        timeout=30,
                    )
                    samba_created = True
                except UserError as exc:
                    errors.append(f"SMB 账号创建失败：{exc.message}")
        self.usage.request_refresh()
        created = {
            "username": username,
            "uid": self._lookup_uid(username),
            "group": group,
            "gid": group_entry.gr_gid,
            "home": home,
            "scratch": str(scratch),
            "sambaCreated": samba_created,
            "generatedPassword": password if generated else None,
        }
        details = {
            "group": group,
            "generated_password": generated,
            "samba_created": samba_created,
            "commands": [item["command"] for item in commands if item["ok"]],
            "warnings": errors,
        }
        self.audit.write(
            actor,
            "user.create",
            username,
            ip,
            "ok" if not errors else "partial",
            details,
        )
        if errors:
            return {
                "ok": True,
                "partial": True,
                "message": "用户已创建，但部分配置未完全成功",
                "user": created,
                "warnings": errors,
                "commands": [item["command"] for item in commands],
            }
        return {
            "ok": True,
            "partial": False,
            "message": "用户创建成功",
            "user": created,
            "warnings": [],
            "commands": [item["command"] for item in commands],
        }

    def update_user_groups(
        self, username: object, groups: object, actor: str, ip: str
    ) -> dict:
        username = _validate_name(username, "用户名")
        if username in RESERVED_NAMES:
            raise UserError("该用户受系统保护，不能修改用户组", status=403)
        try:
            entry = pwd.getpwnam(username)
        except KeyError as exc:
            raise UserError(f"用户 {username} 不存在", status=404) from exc
        if entry.pw_uid < 1000 or entry.pw_uid >= 60000:
            raise UserError("系统账户不能修改用户组", status=403)
        if not isinstance(groups, list):
            raise UserError("用户组列表格式无效")
        if len(groups) > 64:
            raise UserError("用户组数量过多")
        private_gids = self._private_gids()
        shared: dict[str, grp.struct_group] = {}
        for group in grp.getgrall():
            if group.gr_gid < 1000 or group.gr_gid >= 60000 or group.gr_gid in private_gids:
                continue
            shared[group.gr_name] = group
        desired: set[str] = set()
        for item in groups:
            name = _validate_name(item, "用户组")
            if name not in shared:
                raise UserError(f"{name} 不是可调整的共享用户组")
            desired.add(name)
        name_by_gid = {group.gr_gid: group.gr_name for group in grp.getgrall()}
        primary = name_by_gid.get(entry.pw_gid, str(entry.pw_gid))
        if primary in shared and primary not in desired:
            raise UserError(f"{primary} 是 {username} 的主组，不能从共享组中移除")
        current = {
            name_by_gid[gid]
            for gid in os.getgrouplist(entry.pw_name, entry.pw_gid)
            if gid in name_by_gid
        }
        current_shared = {name for name in current if name in shared}
        to_add = sorted(desired - current_shared, key=str.lower)
        to_remove = sorted(current_shared - desired, key=str.lower)
        if not to_add and not to_remove:
            self.audit.write(
                actor, "user.groups", username, ip, "ok", {"added": [], "removed": []}
            )
            return {
                "ok": True,
                "username": username,
                "added": [],
                "removed": [],
                "groups": sorted(desired, key=str.lower),
                "message": "共享用户组未发生变化",
            }
        commands: list[dict] = []

        def execute(cmd: list[str], prefix: str) -> None:
            result = _run(cmd, timeout=60)
            commands.append(
                {
                    "command": " ".join(["sudo", *cmd]),
                    "returncode": result.returncode,
                    "ok": result.returncode == 0,
                }
            )
            if result.returncode != 0:
                raise _command_error(prefix, result)

        try:
            if to_add:
                execute(["usermod", "-aG", ",".join(to_add), username], "添加用户组失败")
            for group_name in to_remove:
                execute(["gpasswd", "-d", username, group_name], f"从用户组 {group_name} 移除失败")
        except UserError:
            self.audit.write(
                actor,
                "user.groups",
                username,
                ip,
                "error",
                {"added": to_add, "removed": to_remove, "commands": commands},
            )
            raise
        self.audit.write(
            actor,
            "user.groups",
            username,
            ip,
            "ok",
            {"added": to_add, "removed": to_remove},
        )
        return {
            "ok": True,
            "username": username,
            "added": to_add,
            "removed": to_remove,
            "groups": sorted(desired, key=str.lower),
            "message": "共享用户组已更新",
        }

    def _lookup_uid(self, username: str) -> Optional[int]:
        try:
            return pwd.getpwnam(username).pw_uid
        except KeyError:
            return None

    def create_group(self, name: object, gid: object, actor: str, ip: str) -> dict:
        name = _validate_name(name, "用户组")
        try:
            existing = grp.getgrnam(name)
            raise UserError(f"用户组已存在（GID {existing.gr_gid}）", status=409)
        except KeyError:
            pass
        numeric_gid: Optional[int] = None
        if gid not in (None, ""):
            try:
                numeric_gid = int(gid)
            except (TypeError, ValueError) as exc:
                raise UserError("GID 必须是数字") from exc
            if not (1000 <= numeric_gid <= 60000):
                raise UserError("GID 必须在 1000 到 60000 之间")
            try:
                grp.getgrgid(numeric_gid)
                raise UserError("该 GID 已被占用", status=409)
            except KeyError:
                pass
        command = ["groupadd"]
        if numeric_gid is not None:
            command.extend(["-g", str(numeric_gid)])
        command.append(name)
        result = _run(command)
        if result.returncode != 0:
            self.audit.write(actor, "group.create", name, ip, "error")
            raise _command_error("创建用户组失败", result)
        try:
            created = grp.getgrnam(name)
            entry = {"name": created.gr_name, "gid": created.gr_gid}
        except KeyError:
            entry = {"name": name, "gid": numeric_gid}
        self.audit.write(actor, "group.create", name, ip, "ok", {"gid": entry["gid"]})
        return {"ok": True, "message": "用户组创建成功", "group": entry}

    def delete_user(self, username: object, actor: str, ip: str, force: bool = False) -> dict:
        username = _validate_name(username, "用户名")
        if username in RESERVED_NAMES:
            raise UserError("该用户受系统保护，不能删除", status=403)
        try:
            entry = pwd.getpwnam(username)
        except KeyError as exc:
            raise UserError("用户不存在", status=404) from exc
        if entry.pw_uid < 1000 or entry.pw_uid >= 60000:
            raise UserError("系统账户不能通过面板删除", status=403)
        if username == actor:
            raise UserError("不能删除当前登录账户", status=403)
        online = [session for session in self.sessions() if session.get("user") == username]
        if online:
            raise UserError("该用户仍有在线会话，请先退出登录后再删除", status=409)
        terminated = 0
        if force:
            terminated = self._terminate_user_processes(username, entry.pw_uid)
        private_group = None
        try:
            primary = grp.getgrgid(entry.pw_gid)
            if primary.gr_name == username and username != self.settings.default_group:
                private_group = primary
        except KeyError:
            pass

        commands: list[dict] = []

        def execute(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
            result = _run(cmd, timeout=timeout)
            commands.append(
                {
                    "command": " ".join(["sudo", *cmd]),
                    "returncode": result.returncode,
                    "ok": result.returncode == 0,
                }
            )
            return result

        def user_exists() -> bool:
            try:
                pwd.getpwnam(username)
                return True
            except KeyError:
                return False

        pdbedit = shutil.which("pdbedit")
        samba_existed = False
        if pdbedit:
            lookup = execute([pdbedit, "-L", "-u", username], timeout=15)
            samba_existed = lookup.returncode == 0

        result = execute(["userdel", "-r", username])
        if result.returncode != 0 and force and user_exists():
            terminated += self._terminate_user_processes(username, entry.pw_uid)
            result = execute(["userdel", "-f", "-r", username])
        if result.returncode != 0 and user_exists():
            self.audit.write(
                actor,
                "user.delete",
                username,
                ip,
                "error",
                {"force": force, "terminated_processes": terminated},
            )
            raise _command_error("删除用户失败", result)

        warnings: list[str] = []
        samba_removed = False
        if samba_existed and pdbedit:
            samba_result = execute([pdbedit, "-x", "-u", username], timeout=20)
            if samba_result.returncode == 0:
                samba_removed = True
            else:
                detail = (samba_result.stderr or samba_result.stdout or "").strip()[:160]
                warnings.append(f"SMB 账号 {username} 未能删除：{detail or '命令执行失败'}")
        group_removed = False
        if private_group is not None:
            try:
                current = grp.getgrnam(username)
            except KeyError:
                current = None
                group_removed = True
            if current is not None:
                still_primary = any(
                    user.pw_gid == current.gr_gid for user in pwd.getpwall()
                )
                if not still_primary and not current.gr_mem:
                    group_result = execute(["groupdel", username], timeout=30)
                    if group_result.returncode == 0:
                        group_removed = True
                    else:
                        warnings.append(
                            f"私有组 {username} 未能删除：{(group_result.stderr or '').strip()[:160]}"
                        )

        home = Path(entry.pw_dir or "")
        home_removed = False
        if home.is_symlink():
            try:
                home.unlink()
                home_removed = True
            except OSError as exc:
                warnings.append(f"Home 目录 {home} 未能删除：{exc}")
        elif not home.is_absolute() or len(home.parts) < 3:
            warnings.append(f"Home 目录 {home} 路径异常，未自动清理")
        elif home.exists():
            find_result = execute(
                ["find", str(home), "-xdev", "-depth", "-delete"],
                timeout=120,
            )
            if not home.exists():
                home_removed = True
            else:
                detail = (find_result.stderr or "").strip()[:160]
                warnings.append(f"Home 目录 {home} 未能完全删除：{detail or '仍存在'}")
        else:
            home_removed = True

        scratch = self.scratch_root / username
        scratch_removed = False
        try:
            if scratch.is_symlink():
                scratch.unlink()
                scratch_removed = True
            elif scratch.exists():
                shutil.rmtree(scratch)
                scratch_removed = True
        except OSError as exc:
            warnings.append(f"共享目录 {scratch} 未能完全删除：{exc}")
            LOGGER.warning("could not remove scratch dir %s: %s", scratch, exc)

        self.usage.request_refresh()
        deleted = {
            "username": username,
            "home": entry.pw_dir,
            "homeRemoved": home_removed,
            "scratch": str(scratch),
            "scratchRemoved": scratch_removed,
            "privateGroupRemoved": group_removed,
            "sambaRemoved": samba_removed,
            "terminatedProcesses": terminated,
        }
        self.audit.write(
            actor,
            "user.delete",
            username,
            ip,
            "ok" if not warnings else "partial",
            {
                "home": entry.pw_dir,
                "home_removed": home_removed,
                "scratch_removed": scratch_removed,
                "private_group_removed": group_removed,
                "samba_removed": samba_removed,
                "force": force,
                "terminated_processes": terminated,
                "warnings": warnings,
            },
        )
        return {
            "ok": True,
            "partial": bool(warnings),
            "message": "用户删除成功" if not warnings else "用户已删除，部分目录清理未完成",
            "deleted": deleted,
            "warnings": warnings,
            "commands": [item["command"] for item in commands],
        }

    def delete_group(self, name: object, actor: str, ip: str) -> dict:
        name = _validate_name(name, "用户组")
        if name == self.settings.default_group:
            raise UserError("默认共享用户组不能删除", status=403)
        if name in PROTECTED_GROUPS:
            raise UserError("该用户组受系统保护，不能删除", status=403)
        try:
            entry = grp.getgrnam(name)
        except KeyError as exc:
            raise UserError("用户组不存在", status=404) from exc
        if entry.gr_gid < 1000 or entry.gr_gid >= 60000:
            raise UserError("系统用户组不能通过面板删除", status=403)
        members = set(entry.gr_mem)
        members.update(
            user.pw_name for user in pwd.getpwall() if user.pw_gid == entry.gr_gid
        )
        if members:
            raise UserError(
                f"用户组仍有 {len(members)} 名成员，请先删除成员用户或调整其主组",
                status=409,
            )
        result = _run(["groupdel", name], timeout=30)
        if result.returncode != 0:
            self.audit.write(actor, "group.delete", name, ip, "error")
            raise _command_error("删除用户组失败", result)
        self.audit.write(actor, "group.delete", name, ip, "ok", {"gid": entry.gr_gid})
        return {
            "ok": True,
            "message": "用户组删除成功",
            "deleted": {"name": name, "gid": entry.gr_gid},
            "commands": ["sudo groupdel " + name],
        }

    def kill_process(self, pid: object, sig_name: object, actor: str, ip: str) -> dict:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError) as exc:
            raise UserError("PID 无效") from exc
        if pid_int <= 1:
            raise UserError("受保护的进程不可终止")
        protected = self._protected_pids()
        if pid_int in protected:
            raise UserError("受保护的进程不可终止", status=403)
        signal_name = str(sig_name or "TERM").upper()
        signals = {"TERM": signal.SIGTERM, "KILL": signal.SIGKILL}
        if signal_name not in signals:
            raise UserError("只支持 TERM 或 KILL 信号")
        proc_info = self._process_info(pid_int)
        if proc_info is None:
            raise UserError("进程不存在或已经结束", status=404)
        if proc_info["state"] == "Z":
            raise UserError("僵尸进程等待父进程回收，无法直接终止")
        if not proc_info["has_cmdline"]:
            raise UserError("内核线程不可通过此面板终止", status=403)
        try:
            pidfd = os.pidfd_open(pid_int)
            try:
                signal.pidfd_send_signal(pidfd, signals[signal_name])
            finally:
                os.close(pidfd)
        except (AttributeError, OSError) as exc:
            try:
                os.kill(pid_int, signals[signal_name])
            except OSError as fallback_exc:
                self.audit.write(
                    actor,
                    "process.signal",
                    str(pid_int),
                    ip,
                    "error",
                    {"signal": signal_name},
                )
                raise UserError(f"终止失败：{fallback_exc.strerror or fallback_exc}") from exc
        self.audit.write(
            actor,
            "process.signal",
            str(pid_int),
            ip,
            "ok",
            {
                "signal": signal_name,
                "name": proc_info["name"],
                "user": proc_info["user"],
            },
        )
        return {
            "ok": True,
            "message": f"已向 PID {pid_int} 发送 SIG{signal_name}",
            "pid": pid_int,
            "signal": signal_name,
        }

    def power_action(
        self,
        action: object,
        delay: object,
        confirm: object,
        actor: str,
        ip: str,
    ) -> dict:
        action = str(action or "").strip().lower()
        if action not in {"shutdown", "reboot", "cancel"}:
            raise UserError("不支持的电源操作")

        if action == "cancel":
            if not Path("/run/systemd/shutdown/scheduled").exists():
                self.audit.write(actor, "power.cancel", "host", ip, "error", {"detail": "none"})
                raise UserError("当前没有计划中的关机或重启", status=409)
            result = _run(["/usr/sbin/shutdown", "-c"], timeout=15)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip().replace("\n", " ")[:300]
                self.audit.write(actor, "power.cancel", "host", ip, "error", {"detail": detail})
                raise UserError(
                    f"取消计划失败：{detail or '当前没有计划中的关机或重启'}",
                    status=409,
                )
            self.audit.write(actor, "power.cancel", "host", ip, "ok")
            return {
                "ok": True,
                "action": "cancel",
                "message": "已取消计划中的关机或重启",
            }

        try:
            delay_minutes = int(delay)
        except (TypeError, ValueError) as exc:
            raise UserError("执行时间无效") from exc
        if delay_minutes not in {0, 5, 15, 30, 60}:
            raise UserError("执行时间只能是立即、5、15、30 或 60 分钟")

        label = "关机" if action == "shutdown" else "重启"
        if str(confirm or "").strip() != label:
            raise UserError(f"请输入“{label}”以确认操作")

        flag = "-h" if action == "shutdown" else "-r"
        when = "now" if delay_minutes == 0 else f"+{delay_minutes}"
        wall = (
            f"四室微波组算力服务器立即{label}"
            if delay_minutes == 0
            else f"四室微波组算力服务器将在 {delay_minutes} 分钟后{label}"
        )
        command = ["/usr/sbin/shutdown", flag, when, wall]

        if delay_minutes == 0:
            self.audit.write(
                actor,
                f"power.{action}",
                "host",
                ip,
                "ok",
                {"delay_minutes": 0, "mode": "immediate"},
            )

            def fire() -> None:
                time.sleep(1.5)
                try:
                    result = _run(command, timeout=20)
                    if result.returncode != 0:
                        LOGGER.error(
                            "immediate %s failed: rc=%s %s",
                            action,
                            result.returncode,
                            (result.stderr or result.stdout or "").strip()[:300],
                        )
                except Exception:
                    LOGGER.exception("immediate %s failed", action)

            threading.Thread(target=fire, name=f"power-{action}", daemon=True).start()
            return {
                "ok": True,
                "action": action,
                "delayMinutes": 0,
                "message": f"服务器将在数秒内{label}，当前连接会立即中断",
            }

        result = _run(command, timeout=20)
        if result.returncode != 0:
            self.audit.write(
                actor,
                f"power.{action}",
                "host",
                ip,
                "error",
                {"delay_minutes": delay_minutes},
            )
            raise _command_error(f"安排{label}失败", result)
        self.audit.write(
            actor,
            f"power.{action}",
            "host",
            ip,
            "ok",
            {"delay_minutes": delay_minutes, "mode": "scheduled"},
        )
        return {
            "ok": True,
            "action": action,
            "delayMinutes": delay_minutes,
            "message": f"服务器将在 {delay_minutes} 分钟后{label}",
        }

    def _process_info(self, pid: int) -> Optional[dict]:
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
                stat = handle.read()
            lparen = stat.find("(")
            rparen = stat.rfind(")")
            comm = stat[lparen + 1 : rparen]
            fields = stat[rparen + 2 :].split()
            state = fields[0]
            uid_line = ""
            with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if line.startswith("Uid:"):
                        uid_line = line
                        break
            uid = int(uid_line.split()[1]) if uid_line else 0
            try:
                name = pwd.getpwuid(uid).pw_name
            except KeyError:
                name = str(uid)
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as handle:
                    has_cmdline = bool(handle.read(1))
            except OSError:
                has_cmdline = False
            return {
                "state": state,
                "name": comm[:80],
                "user": name,
                "uid": uid,
                "has_cmdline": has_cmdline,
            }
        except (OSError, IndexError, ValueError):
            return None

    def _user_process_ids(self, uid: int) -> list[int]:
        protected = self._protected_pids()
        pids: list[int] = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return pids
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid in protected:
                continue
            info = self._process_info(pid)
            if info and info["uid"] == uid and info["state"] != "Z":
                pids.append(pid)
        return pids

    def _terminate_user_processes(self, username: str, uid: int) -> int:
        pids = self._user_process_ids(uid)
        if not pids:
            return 0
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            _run(["loginctl", "terminate-user", username], timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
        remaining = set(pids)
        deadline = time.monotonic() + 3.0
        while remaining and time.monotonic() < deadline:
            for pid in list(remaining):
                if not Path(f"/proc/{pid}").exists():
                    remaining.discard(pid)
            if remaining:
                time.sleep(0.1)
        for pid in remaining:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return len(pids)

    def _protected_pids(self) -> set[int]:
        protected = {1, self._server_pid}
        try:
            current = self._server_pid
            seen: set[int] = set()
            while current > 1 and current not in seen:
                seen.add(current)
                protected.add(current)
                try:
                    with open(f"/proc/{current}/stat", "r", encoding="utf-8") as handle:
                        stat = handle.read()
                    fields = stat[stat.rfind(")") + 2 :].split()
                    current = int(fields[1])
                except (OSError, IndexError, ValueError):
                    break
        except Exception:
            pass
        return protected