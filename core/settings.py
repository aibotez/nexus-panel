"""Application settings for NEXUS system control panel."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"
DOCS_DIR = BASE_DIR / "docs"
CONFIG_FILE = BASE_DIR / "config.json"
# Single admin-managed fleet config shared by the panel and all users running
# distributed_sweep.py. Kept outside the 0700 tree so normal users can read it.
REMOTES_FILE = Path("/etc/nexus/remotes.json")

DEFAULT_CONFIG = {
    "host": "0.0.0.0",
    "port": 8088,
    "refresh_seconds": 2,
    "session_hours": 12,
    "scratch_root": "/data/scratch",
    "default_group": "usergroup",
    "top_processes": 80,
    "user_usage_refresh_seconds": 300,
    "cookie_secure": False,
    "trust_proxy": False,
    "node_label": "服务器1",
    "remote_poll_seconds": 5,
    "docs_dir": str(DOCS_DIR),
}


@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8088
    refresh_seconds: float = 2.0
    session_hours: int = 12
    scratch_root: str = "/data/scratch"
    default_group: str = "usergroup"
    top_processes: int = 80
    user_usage_refresh_seconds: int = 300
    cookie_secure: bool = False
    trust_proxy: bool = False
    node_label: str = "服务器1"
    remote_poll_seconds: int = 5
    docs_dir: str = str(DOCS_DIR)

    @property
    def auth_file(self) -> Path:
        return DATA_DIR / "auth.json"

    @property
    def remotes_file(self) -> Path:
        return REMOTES_FILE

    @property
    def roles_file(self) -> Path:
        return DATA_DIR / "roles.json"

    @property
    def usage_file(self) -> Path:
        return DATA_DIR / "user_usage.json"

    @property
    def audit_file(self) -> Path:
        return DATA_DIR / "audit.log"

    @property
    def base_dir(self) -> Path:
        return BASE_DIR

    @property
    def static_dir(self) -> Path:
        return STATIC_DIR

    @property
    def docs_root(self) -> Path:
        configured = Path(self.docs_dir).expanduser()
        if not configured.is_absolute():
            configured = BASE_DIR / configured
        return configured


def _bool(value: object, fallback: bool) -> bool:
    return value if isinstance(value, bool) else fallback


def _bounded_float(value: object, fallback: float, low: float, high: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, parsed))


def _bounded_int(value: object, fallback: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, parsed))


def load_settings() -> Settings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass

    raw: dict = {}
    if CONFIG_FILE.exists():
        try:
            with CONFIG_FILE.open("r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    else:
        try:
            CONFIG_FILE.write_text(
                json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.chmod(CONFIG_FILE, 0o600)
        except OSError:
            pass

    merged = {**DEFAULT_CONFIG, **raw}
    scratch_root = str(merged.get("scratch_root") or "/data/scratch")
    if not scratch_root.startswith("/"):
        scratch_root = "/data/scratch"
    group = str(merged.get("default_group") or "usergroup").strip()
    node_label = str(merged.get("node_label") or "服务器1").strip()[:40] or "服务器1"
    docs_dir = str(merged.get("docs_dir") or DOCS_DIR).strip() or str(DOCS_DIR)

    return Settings(
        host=str(merged.get("host") or "0.0.0.0"),
        port=_bounded_int(merged.get("port"), 8088, 1, 65535),
        refresh_seconds=_bounded_float(merged.get("refresh_seconds"), 2.0, 1.0, 15.0),
        session_hours=_bounded_int(merged.get("session_hours"), 12, 1, 168),
        scratch_root=os.path.normpath(scratch_root),
        default_group=group or "usergroup",
        top_processes=_bounded_int(merged.get("top_processes"), 80, 20, 400),
        user_usage_refresh_seconds=_bounded_int(
            merged.get("user_usage_refresh_seconds"), 300, 30, 3600
        ),
        cookie_secure=_bool(merged.get("cookie_secure"), False),
        trust_proxy=_bool(merged.get("trust_proxy"), False),
        node_label=node_label,
        remote_poll_seconds=_bounded_int(merged.get("remote_poll_seconds"), 5, 2, 60),
        docs_dir=docs_dir,
    )