"""Remote compute node registry, probing and telemetry polling."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_NET_WAIT_MINUTES = 5.0
MAX_NET_WAIT_MINUTES = 1440.0


class RemoteError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def normalize_url(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        raise RemoteError("节点地址不能为空")
    if "://" not in text:
        text = "http://" + text
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RemoteError("节点地址必须是有效的 http(s) URL")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.username:
        raise RemoteError("节点地址只能包含协议、主机与端口")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RemoteError("节点端口无效") from exc
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return f"{parsed.scheme}://{netloc}"


def _label(value: object) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 40 or any(ord(char) < 32 for char in text):
        raise RemoteError("节点名称需为 1-40 个可见字符")
    return text


def _token(value: object) -> str:
    text = str(value or "").strip()
    if len(text) < 16 or len(text) > 256:
        raise RemoteError("代理令牌长度需为 16-256 个字符")
    return text


def _slots(value: object) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 2
    return max(1, min(32, parsed))


def probe(url: str, token: str, timeout: float = 4.0) -> dict:
    request = Request(
        normalize_url(url) + "/api/metrics",
        headers={"X-Agent-Token": token, "Accept": "application/json"},
    )
    started = time.monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES)
            status = response.status
    except HTTPError as exc:
        message = "代理令牌无效" if exc.code == 401 else f"代理返回 HTTP {exc.code}"
        raise RemoteError(message, status=502) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RemoteError(f"无法连接远端节点：{getattr(exc, 'reason', exc)}", status=502) from exc
    latency = round((time.monotonic() - started) * 1000.0, 1)
    if status != 200:
        raise RemoteError(f"代理返回 HTTP {status}", status=502)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RemoteError("远端节点返回了无效数据", status=502) from exc
    if not isinstance(payload, dict) or not payload.get("ok") or not isinstance(
        payload.get("cpu"), dict
    ):
        raise RemoteError("远端节点不是有效的 NEXUS 代理", status=502)
    payload["latencyMs"] = latency
    return payload


def summarize_probe(payload: dict) -> dict:
    cpu = payload.get("cpu") or {}
    host = payload.get("host") or {}
    gpus = payload.get("gpus") if isinstance(payload.get("gpus"), list) else []
    memory = payload.get("memory") or {}
    return {
        "hostname": host.get("hostname") or "",
        "agent": payload.get("agent") or "",
        "version": payload.get("version") or "",
        "cpuPercent": round(float(cpu.get("percent") or 0), 1),
        "logicalCpus": int(cpu.get("logicalCpus") or 0),
        "memoryPercent": round(float(memory.get("percent") or 0), 1),
        "gpuCount": len(gpus),
        "latencyMs": payload.get("latencyMs"),
    }


class RemoteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._enabled = False
        self._servers: list[dict] = []
        self._net_wait_minutes = DEFAULT_NET_WAIT_MINUTES
        self._load()

    def _load(self) -> None:
        payload: dict = {}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    payload = loaded
            except (OSError, ValueError):
                payload = {}
        enabled = payload.get("compute_enabled")
        self._enabled = enabled if isinstance(enabled, bool) else False
        try:
            net_wait = float(payload.get("net_wait_minutes", DEFAULT_NET_WAIT_MINUTES))
        except (TypeError, ValueError):
            net_wait = DEFAULT_NET_WAIT_MINUTES
        self._net_wait_minutes = max(0.0, min(MAX_NET_WAIT_MINUTES, net_wait))
        servers = payload.get("servers")
        if not isinstance(servers, list):
            servers = []
        cleaned: list[dict] = []
        for entry in servers:
            if not isinstance(entry, dict):
                continue
            try:
                cleaned.append(
                    {
                        "id": str(entry.get("id") or uuid.uuid4().hex[:10]),
                        "label": _label(entry.get("label")),
                        "url": normalize_url(entry.get("url")),
                        "token": str(entry.get("token") or ""),
                        "slots": _slots(entry.get("slots")),
                        "enabled": bool(entry.get("enabled", True)),
                        "createdAt": float(entry.get("createdAt") or time.time()),
                    }
                )
            except (RemoteError, TypeError, ValueError):
                continue
        self._servers = cleaned

    def _save(self) -> None:
        target = self.path.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = target.stat()
        except OSError:
            existing = None
        payload = {
            "compute_enabled": self._enabled,
            "net_wait_minutes": self._net_wait_minutes,
            "servers": self._servers,
        }
        temporary = target.with_name(target.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        if existing is not None:
            os.chmod(temporary, existing.st_mode & 0o777)
            try:
                os.chown(temporary, existing.st_uid, existing.st_gid)
            except OSError:
                pass
        else:
            os.chmod(temporary, 0o644)
            try:
                parent = target.parent.stat()
                os.chown(temporary, parent.st_uid, parent.st_gid)
            except OSError:
                pass
        os.replace(temporary, target)

    @property
    def compute_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_compute_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._enabled = bool(enabled)
            self._save()
            return self._enabled

    @property
    def net_wait_minutes(self) -> float:
        with self._lock:
            return self._net_wait_minutes

    def set_net_wait_minutes(self, minutes: object) -> float:
        try:
            parsed = float(minutes)
        except (TypeError, ValueError) as exc:
            raise RemoteError("离线接管等待必须是数字") from exc
        with self._lock:
            self._net_wait_minutes = max(0.0, min(MAX_NET_WAIT_MINUTES, parsed))
            self._save()
            return self._net_wait_minutes

    def servers(self) -> list[dict]:
        with self._lock:
            return [dict(entry) for entry in self._servers]

    def get(self, server_id: object) -> Optional[dict]:
        wanted = str(server_id or "")
        with self._lock:
            for entry in self._servers:
                if entry["id"] == wanted:
                    return dict(entry)
        return None

    def add(self, label: object, url: object, token: object, slots: object) -> dict:
        entry = {
            "id": uuid.uuid4().hex[:10],
            "label": _label(label),
            "url": normalize_url(url),
            "token": _token(token),
            "slots": _slots(slots),
            "enabled": True,
            "createdAt": time.time(),
        }
        with self._lock:
            if any(item["url"] == entry["url"] for item in self._servers):
                raise RemoteError("该节点地址已存在", status=409)
            self._servers.append(entry)
            self._save()
            return dict(entry)

    def update(
        self,
        server_id: object,
        *,
        label: object = None,
        url: object = None,
        token: object = None,
        slots: object = None,
        enabled: object = None,
    ) -> dict:
        with self._lock:
            for entry in self._servers:
                if entry["id"] != str(server_id or ""):
                    continue
                if label is not None:
                    entry["label"] = _label(label)
                if url is not None:
                    normalized = normalize_url(url)
                    if any(
                        item["url"] == normalized and item["id"] != entry["id"]
                        for item in self._servers
                    ):
                        raise RemoteError("该节点地址已存在", status=409)
                    entry["url"] = normalized
                if token not in (None, ""):
                    entry["token"] = _token(token)
                if slots is not None:
                    entry["slots"] = _slots(slots)
                if enabled is not None:
                    entry["enabled"] = bool(enabled)
                self._save()
                return dict(entry)
        raise RemoteError("节点不存在", status=404)

    def remove(self, server_id: object) -> dict:
        with self._lock:
            for index, entry in enumerate(self._servers):
                if entry["id"] == str(server_id or ""):
                    self._servers.pop(index)
                    if not self._servers:
                        self._enabled = False
                    self._save()
                    return dict(entry)
        raise RemoteError("节点不存在", status=404)

    @staticmethod
    def public(entry: dict) -> dict:
        return {
            "id": entry["id"],
            "label": entry["label"],
            "url": entry["url"],
            "slots": entry["slots"],
            "enabled": entry["enabled"],
            "hasToken": bool(entry.get("token")),
            "createdAt": entry.get("createdAt"),
        }


class RemoteMonitor:
    def __init__(self, store: RemoteStore, interval: float = 5.0, timeout: float = 4.0) -> None:
        self.store = store
        self.interval = max(2.0, float(interval))
        self.timeout = max(1.0, float(timeout))
        self._lock = threading.RLock()
        self._status: dict[str, dict] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="remote-probe")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="remote-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._executor.shutdown(wait=False)

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            servers = [entry for entry in self.store.servers() if entry.get("enabled")]
            futures = {
                entry["id"]: self._executor.submit(self._poll_one, entry)
                for entry in servers
            }
            results = {}
            for server_id, future in futures.items():
                try:
                    results[server_id] = future.result(timeout=self.timeout + 2)
                except Exception as exc:
                    results[server_id] = {"ok": False, "error": str(exc)}
            with self._lock:
                current_ids = {entry["id"] for entry in servers}
                for server_id in list(self._status):
                    if server_id not in current_ids:
                        self._status.pop(server_id, None)
                for server_id, result in results.items():
                    old = self._status.get(server_id) or {"failures": 0}
                    if result.get("ok"):
                        self._status[server_id] = {
                            "online": True,
                            "failures": 0,
                            "latencyMs": result.get("latencyMs"),
                            "lastSeen": time.time(),
                            "error": None,
                            "metrics": result.get("metrics"),
                            "jobs": result.get("jobs") or [],
                        }
                    else:
                        failures = int(old.get("failures") or 0) + 1
                        online = bool(old.get("online")) and failures < 2
                        self._status[server_id] = {
                            "online": online,
                            "failures": failures,
                            "latencyMs": old.get("latencyMs"),
                            "lastSeen": old.get("lastSeen"),
                            "error": result.get("error") or "节点不可达",
                            "metrics": old.get("metrics") if online else None,
                            "jobs": old.get("jobs") if online else [],
                        }
            self._wake.wait(timeout=self.interval)
            self._wake.clear()

    def _poll_one(self, entry: dict) -> dict:
        try:
            payload = probe(entry["url"], entry["token"], timeout=self.timeout)
        except RemoteError as exc:
            return {"ok": False, "error": exc.message}
        return {
            "ok": True,
            "latencyMs": payload.get("latencyMs"),
            "metrics": payload,
            "jobs": payload.get("jobs") if isinstance(payload.get("jobs"), list) else [],
        }

    def snapshot(self) -> dict:
        servers = self.store.servers()
        with self._lock:
            statuses = {key: dict(value) for key, value in self._status.items()}
        payload = {
            "enabled": self.store.compute_enabled,
            "netWaitMinutes": self.store.net_wait_minutes,
            "servers": [],
        }
        for entry in servers:
            public = RemoteStore.public(entry)
            status = statuses.get(entry["id"]) or {
                "online": False,
                "error": "等待首次探测",
                "failures": 0,
                "metrics": None,
                "jobs": [],
            }
            public.update(
                {
                    "online": bool(status.get("online")),
                    "error": status.get("error"),
                    "latencyMs": status.get("latencyMs"),
                    "lastSeen": status.get("lastSeen"),
                }
            )
            if not public["enabled"]:
                public.update({"online": False, "error": "节点已停用", "latencyMs": None})
            if public["online"]:
                public["metrics"] = status.get("metrics")
                public["jobs"] = status.get("jobs") or []
            payload["servers"].append(public)
        return payload
