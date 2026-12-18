#!/usr/bin/env python3
"""NEXUS remote compute agent.

A single-file, standard-library service for a secondary compute server. It
exports live CPU/GPU telemetry and accepts small, token-authenticated compute
jobs. Output files are streamed back to the controller as tar.gz archives.

Deploy this file on the remote host and run it as an unprivileged compute user.
Only Python 3 and, for GPU telemetry, nvidia-smi are required.
"""
from __future__ import annotations

import argparse
import base64
import configparser
import csv
import glob
import hashlib
import hmac
import json
import logging
import os
import platform
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlsplit

AGENT_NAME = "nexus-remote-agent"
AGENT_VERSION = "1.3"

# pattern, bus width (bits), max memory clock (MHz), peak bandwidth (bytes/s)
GPU_SPECS = (
    (re.compile(r"RTX\s*5090\s*D\s*V2", re.I), 384, 14000, 1344_000_000_000),
    (re.compile(r"RTX\s*5090", re.I), 512, 14000, 1792_000_000_000),
    (re.compile(r"RTX\s*5080", re.I), 256, 15000, 960_000_000_000),
    (re.compile(r"RTX\s*5070\s*Ti", re.I), 256, 14000, 896_000_000_000),
    (re.compile(r"RTX\s*5070", re.I), 192, 14000, 672_000_000_000),
    (re.compile(r"RTX\s*5060\s*Ti", re.I), 128, 14000, 448_000_000_000),
    (re.compile(r"RTX\s*5060", re.I), 128, 14000, 448_000_000_000),
    (re.compile(r"RTX\s*4090", re.I), 384, 10500, 1008_000_000_000),
    (re.compile(r"RTX\s*4080", re.I), 256, 11200, 716_800_000_000),
    (re.compile(r"RTX\s*4070", re.I), 192, None, None),
    (re.compile(r"RTX\s*3090", re.I), 384, None, None),
    (re.compile(r"RTX\s*3080\s*Ti", re.I), 384, None, None),
    (re.compile(r"RTX\s*3080", re.I), 320, None, None),
    (re.compile(r"RTX\s*3070", re.I), 256, None, None),
    (re.compile(r"RTX\s*A6000", re.I), 384, None, None),
    (re.compile(r"RTX\s*A5000", re.I), 256, None, None),
    (re.compile(r"RTX\s*A4000", re.I), 192, None, None),
    (re.compile(r"\bA100\b", re.I), 5120, None, None),
    (re.compile(r"\bH100\b", re.I), 5120, None, None),
)


def _gpu_spec(
    name: str,
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    for pattern, width, clock, peak in GPU_SPECS:
        if pattern.search(name):
            return width, clock, peak
    return None, None, None
MAX_BODY = 64 * 1024 * 1024
MAX_CASES = 20000
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
DEFAULT_CONFIG_NAME = "nexus-agent.conf"
LOGGER = logging.getLogger("nexus.agent")


def _read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return default


def _read_int(path: str, default: int = 0) -> int:
    try:
        return int(_read_text(path))
    except (TypeError, ValueError):
        return default


def _read_config(path: Path, required: bool) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    if not path.is_file():
        if required:
            raise SystemExit(f"配置文件不存在: {path}")
        return parser
    try:
        with path.open("r", encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, configparser.Error) as exc:
        raise SystemExit(f"无法读取配置文件 {path}: {exc}")
    return parser


def _config_value(
    config: configparser.ConfigParser,
    key: str,
    default: str = "",
) -> str:
    try:
        return config.get("agent", key, fallback=default).strip()
    except (configparser.NoSectionError, configparser.NoOptionError):
        return default


def _config_int(
    config: configparser.ConfigParser,
    key: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = _config_value(config, key)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"配置项 agent.{key} 必须是整数: {raw!r}")
    if not minimum <= value <= maximum:
        raise SystemExit(
            f"配置项 agent.{key} 必须在 {minimum} 到 {maximum} 之间: {value}"
        )
    return value


def _config_bool(
    config: configparser.ConfigParser,
    key: str,
    default: bool = False,
) -> bool:
    raw = _config_value(config, key).lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise SystemExit(f"配置项 agent.{key} 必须是布尔值: {raw!r}")


def _parse_cpu_list(text: str) -> list[int]:
    result: list[int] = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                start, end = part.split("-", 1)
                result.extend(range(int(start), int(end) + 1))
            except ValueError:
                continue
        else:
            try:
                result.append(int(part))
            except ValueError:
                continue
    return sorted(set(result))


def _safe_relative(value: object) -> str:
    text = str(value or "").strip().replace("\\", "/")
    if not text or text.startswith("/"):
        raise ValueError("文件路径必须为相对路径")
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("文件路径包含非法目录")
    return "/".join(parts)


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _terminate_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            process.terminate()
        except OSError:
            return
    try:
        process.wait(timeout=6)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except OSError:
                pass


class Telemetry:
    """Cheap CPU/memory/GPU telemetry derived from /proc, sysfs and nvidia-smi."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._previous: dict[str, tuple[int, int]] = {}
        self._topology = self._load_topology()
        self._host = self._load_host()

    def _load_topology(self) -> dict[int, dict]:
        present = _parse_cpu_list(_read_text("/sys/devices/system/cpu/present", "0"))
        online = set(_parse_cpu_list(_read_text("/sys/devices/system/cpu/online", "0")))
        cpu_ids = sorted(set(present) | online)
        topology: dict[int, dict] = {}
        for cpu_id in cpu_ids:
            base = f"/sys/devices/system/cpu/cpu{cpu_id}/topology"
            package = _read_int(f"{base}/physical_package_id", -1)
            core = _read_int(f"{base}/core_id", -1)
            topology[cpu_id] = {
                "socket": package if package >= 0 else 0,
                "core": core if core >= 0 else cpu_id,
                "online": cpu_id in online,
            }
        return topology

    def _load_host(self) -> dict:
        cpuinfo = _read_text("/proc/cpuinfo")
        model = ""
        for line in cpuinfo.splitlines():
            if line.lower().startswith("model name"):
                model = line.split(":", 1)[-1].strip()
                break
        sockets = sorted({entry["socket"] for entry in self._topology.values()})
        physical = {
            (entry["socket"], entry["core"])
            for cpu_id, entry in self._topology.items()
            if entry["online"]
        }
        os_name = ""
        for line in _read_text("/etc/os-release").splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip().strip('"')
                break
        return {
            "hostname": socket.gethostname(),
            "os": os_name or platform.system(),
            "kernel": platform.release(),
            "cpuModel": model or platform.processor() or "CPU",
            "sockets": len(sockets),
            "physicalCores": len(physical),
            "logicalCpus": len(self._topology),
            "onlineCpus": sum(1 for entry in self._topology.values() if entry["online"]),
            "offlineCpus": [
                cpu_id for cpu_id, entry in self._topology.items() if not entry["online"]
            ],
        }

    @staticmethod
    def _read_cpu_counters() -> dict[str, tuple[int, int]]:
        counters: dict[str, tuple[int, int]] = {}
        try:
            with open("/proc/stat", "r", encoding="ascii") as handle:
                for line in handle:
                    if not line.startswith("cpu"):
                        continue
                    parts = line.split()
                    name = parts[0]
                    values = [int(value) for value in parts[1:]]
                    if len(values) < 4:
                        continue
                    idle = values[3] + (values[4] if len(values) > 4 else 0)
                    counters[name] = (sum(values), idle)
        except (OSError, ValueError):
            pass
        return counters

    @staticmethod
    def _usage(counters: dict[str, tuple[int, int]], previous: dict[str, tuple[int, int]]) -> dict[str, float]:
        usage: dict[str, float] = {}
        for name, (total, idle) in counters.items():
            old = previous.get(name)
            if old is None:
                usage[name] = 0.0
                continue
            total_delta = total - old[0]
            idle_delta = idle - old[1]
            usage[name] = 0.0 if total_delta <= 0 else max(
                0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta))
            )
        return usage

    @staticmethod
    def _memory() -> dict:
        values: dict[str, int] = {}
        try:
            with open("/proc/meminfo", "r", encoding="ascii") as handle:
                for line in handle:
                    key, _, rest = line.partition(":")
                    parts = rest.split()
                    if parts:
                        values[key] = int(parts[0]) * 1024
        except (OSError, ValueError):
            pass
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", 0)
        used = max(0, total - available)
        cached = values.get("Cached", 0) + values.get("SReclaimable", 0)
        percent = 0 if total <= 0 else round(used * 100.0 / total, 1)
        return {
            "total": total,
            "used": used,
            "available": available,
            "cached": cached,
            "free": values.get("MemFree", 0),
            "buffers": values.get("Buffers", 0),
            "percent": percent,
        }

    @staticmethod
    def _cpu_temps() -> list[dict]:
        chips: list[dict] = []
        root = "/sys/class/hwmon"
        try:
            names = os.listdir(root)
        except OSError:
            return chips
        for name in sorted(names):
            path = os.path.join(root, name)
            if (_read_text(os.path.join(path, "name")) or "").lower() not in {"k10temp", "coretemp"}:
                continue
            package = None
            maximum = None
            for entry in os.listdir(path):
                if not re.fullmatch(r"temp\d+_input", entry):
                    continue
                raw = _read_int(os.path.join(path, entry), 0)
                if raw <= 0:
                    continue
                label = _read_text(os.path.join(path, entry.replace("_input", "_label")))
                value = round(raw / 1000.0, 1)
                if label in {"Tctl", "Package id 0", "Package"}:
                    package = value
                maximum = value if maximum is None else max(maximum, value)
            if package is not None or maximum is not None:
                chips.append(
                    {
                        "chip": os.path.basename(os.path.realpath(path)),
                        "name": f"CPU {len(chips) + 1}",
                        "package": package if package is not None else maximum,
                        "max": maximum if maximum is not None else package,
                        "ccds": [],
                    }
                )
        return chips

    @staticmethod
    def _freq_mhz(cpu_id: int) -> int:
        khz = _read_int(
            f"/sys/devices/system/cpu/cpu{cpu_id}/cpufreq/scaling_cur_freq", 0
        )
        if not khz:
            khz = _read_int(
                f"/sys/devices/system/cpu/cpu{cpu_id}/cpufreq/cpuinfo_cur_freq", 0
            )
        return round(khz / 1000.0) if khz else 0

    @staticmethod
    def _gpus() -> list[dict]:
        executable = shutil.which("nvidia-smi")
        if not executable:
            return []
        query = (
            "index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
            "fan.speed,power.draw,power.limit,clocks.sm,clocks.mem,utilization.memory,"
            "clocks.max.mem"
        )
        try:
            result = subprocess.run(
                [executable, f"--query-gpu={query}", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        gpus: list[dict] = []
        uuid_to_gpu: dict[str, dict] = {}
        for row in csv.reader(result.stdout.splitlines()):
            if len(row) < 14:
                continue
            values = [cell.strip() for cell in row]

            def number(index: int) -> Optional[float]:
                text = values[index]
                if text.upper() in {"N/A", "[N/A]", "NOT SUPPORTED", ""}:
                    return None
                try:
                    return float(text)
                except ValueError:
                    return None

            def rounded(value: Optional[float], digits: int = 0) -> Optional[float]:
                return round(value, digits) if value is not None else None

            memory_used = number(4)
            memory_total = number(5)
            memory_used_bytes = (
                int(memory_used * 1024 * 1024) if memory_used is not None else None
            )
            memory_total_bytes = (
                int(memory_total * 1024 * 1024) if memory_total is not None else None
            )
            memory_clock = number(11)
            spec_bus_width, spec_clock, spec_peak = _gpu_spec(values[2])
            memory_clock_max = number(13) or spec_clock or memory_clock
            if (
                memory_clock
                and memory_clock_max is not None
                and memory_clock_max < memory_clock
            ):
                memory_clock_max = memory_clock
            memory_utilization = rounded(number(12), 1)
            bus_width = spec_bus_width
            memory_bandwidth = spec_peak
            memory_bandwidth_estimated = None
            if memory_bandwidth is None and bus_width and memory_clock_max:
                # GDDR memory transfers twice per clock; bus width is in bits.
                memory_bandwidth = int(memory_clock_max * 1_000_000 * 2 * bus_width / 8)
            if memory_bandwidth and memory_utilization is not None:
                memory_bandwidth_estimated = int(
                    memory_bandwidth * memory_utilization / 100
                )
            gpu = {
                "index": int(number(0) or len(gpus)),
                "name": values[2],
                "uuid": values[1],
                "utilization": rounded(number(3), 0),
                "memoryUsed": memory_used_bytes,
                "memoryTotal": memory_total_bytes,
                "memoryPercent": (
                    round(memory_used * 100.0 / memory_total, 1)
                    if memory_used is not None and memory_total
                    else None
                ),
                "temperature": rounded(number(6), 1),
                "fan": rounded(number(7), 0),
                "power": rounded(number(8), 1),
                "powerLimit": rounded(number(9), 1),
                "clock": rounded(number(10), 0),
                "memoryClock": rounded(memory_clock, 0),
                "memoryClockMax": rounded(memory_clock_max, 0),
                "memoryUtilization": memory_utilization,
                "memoryBusWidth": bus_width,
                "memoryBandwidth": memory_bandwidth,
                "memoryBandwidthEstimated": memory_bandwidth_estimated,
                "processes": [],
            }
            gpus.append(gpu)
            uuid_to_gpu[gpu["uuid"]] = gpu

        try:
            apps = subprocess.run(
                [
                    executable,
                    "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            apps = None
        if apps is not None:
            for row in csv.reader(apps.stdout.splitlines()):
                if len(row) < 4:
                    continue
                gpu = uuid_to_gpu.get(row[0].strip())
                if gpu is None:
                    continue
                try:
                    pid = int(row[1].strip())
                except ValueError:
                    continue
                try:
                    memory_mb = float(row[3].strip())
                except ValueError:
                    memory_mb = 0.0
                name = row[2].strip()
                user = ""
                command = name
                try:
                    proc = Path(f"/proc/{pid}")
                    uid = proc.stat().st_uid
                    try:
                        user = pwd.getpwuid(uid).pw_name
                    except KeyError:
                        user = str(uid)
                    comm = (proc / "comm").read_text(encoding="utf-8").strip()
                    if comm:
                        name = comm
                    cmdline = (proc / "cmdline").read_bytes()
                    command = cmdline.replace(b"\0", b" ").decode("utf-8", "replace").strip() or name
                except OSError:
                    pass
                gpu["processes"].append(
                    {
                        "pid": pid,
                        "name": name,
                        "user": user,
                        "memory": int(memory_mb * 1024 * 1024),
                        "command": command,
                    }
                )
        gpus.sort(key=lambda item: item["index"])
        return gpus

    def snapshot(self) -> dict:
        with self._lock:
            raw = self._read_cpu_counters()
            usage = self._usage(raw, self._previous)
            self._previous = raw
            cores: list[dict] = []
            for cpu_id, entry in sorted(self._topology.items()):
                cores.append(
                    {
                        "id": cpu_id,
                        "socket": entry["socket"],
                        "core": entry["core"],
                        "online": entry["online"],
                        "usage": round(usage.get(f"cpu{cpu_id}", 0.0), 2)
                        if entry["online"]
                        else 0.0,
                        "freqMhz": self._freq_mhz(cpu_id) if entry["online"] else 0,
                    }
                )
            socket_ids = sorted({entry["socket"] for entry in cores})
            sockets = []
            for socket_id in socket_ids:
                members = [core for core in cores if core["socket"] == socket_id]
                active = [core for core in members if core["online"]]
                sockets.append(
                    {
                        "id": socket_id,
                        "usage": round(
                            sum(core["usage"] for core in active) / max(1, len(active)), 1
                        ),
                        "cores": len({(core["socket"], core["core"]) for core in active}),
                        "threads": len(active),
                        "onlineThreads": len(active),
                    }
                )
            online_cores = [core for core in cores if core["online"]]
            avg_freq = (
                round(
                    sum(core["freqMhz"] for core in online_cores) / len(online_cores)
                )
                if online_cores
                else 0
            )
            try:
                load = list(os.getloadavg())
            except OSError:
                load = [0.0, 0.0, 0.0]
            boot = time.time() - float(_read_text("/proc/uptime", "0").split(" ")[0] or 0)
            return {
                "ok": True,
                "agent": AGENT_NAME,
                "version": AGENT_VERSION,
                "timestamp": time.time(),
                "host": dict(self._host),
                "uptime": max(0.0, time.time() - boot),
                "load": [round(value, 2) for value in load],
                "cpu": {
                    "percent": round(usage.get("cpu", 0.0), 1),
                    "cores": cores,
                    "sockets": sockets,
                    "avgFreqMhz": avg_freq,
                    "logicalCpus": len(cores),
                    "onlineCpus": len(online_cores),
                    "offlineCpus": [
                        core["id"] for core in cores if not core["online"]
                    ],
                },
                "memory": self._memory(),
                "gpus": self._gpus(),
                "temperatures": {"cpu": self._cpu_temps()},
            }


class AgentJob:
    def __init__(
        self,
        job_id: str,
        fingerprint: str,
        command: list[str],
        cases: "OrderedDict[str, dict]",
        outputs: list[str],
        env: dict[str, str],
        timeout_seconds: Optional[float],
        root: Path,
    ) -> None:
        self.job_id = job_id
        self.fingerprint = fingerprint
        self.command = command
        self.cases = cases
        self.outputs = outputs
        self.env = env
        self.timeout_seconds = timeout_seconds
        self.root = root
        self.state = "pending"
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.cancel_scope: Optional[str] = None
        self.processes: dict[str, subprocess.Popen] = {}
        self.lock = threading.RLock()
        self.finished = threading.Event()

    @property
    def cases_dir(self) -> Path:
        return self.root / "cases"

    def case_dir(self, case_id: str) -> Path:
        return self.cases_dir / case_id

    def summary(self) -> dict:
        with self.lock:
            counts = {"pending": 0, "running": 0, "done": 0, "failed": 0, "canceled": 0}
            for record in self.cases.values():
                state = record.get("state")
                if state in counts:
                    counts[state] += 1
            total = len(self.cases)
            finished = counts["done"] + counts["failed"] + counts["canceled"]
            return {
                "job_id": self.job_id,
                "state": self.state,
                "total": total,
                "pending": counts["pending"],
                "running": counts["running"],
                "done": counts["done"],
                "failed": counts["failed"],
                "canceled": counts["canceled"],
                "progress": round(finished * 100.0 / total, 1) if total else 0.0,
                "createdAt": self.created_at,
                "updatedAt": self.updated_at,
                "outputs": list(self.outputs),
            }

    def detail(self) -> dict:
        with self.lock:
            payload = self.summary()
            payload["cases"] = [
                {
                    "case_id": case_id,
                    "state": record.get("state"),
                    "exitCode": record.get("exitCode"),
                    "error": record.get("error"),
                    "startedAt": record.get("startedAt"),
                    "finishedAt": record.get("finishedAt"),
                }
                for case_id, record in self.cases.items()
            ]
            return payload

    def persisted(self) -> dict:
        return {
            "job_id": self.job_id,
            "fingerprint": self.fingerprint,
            "command": self.command,
            "outputs": self.outputs,
            "env": self.env,
            "timeout_seconds": self.timeout_seconds,
            "state": self.state,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cases": self.cases,
        }


class JobManager:
    def __init__(self, root: Path, slots: int) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.slots = max(1, min(32, int(slots)))
        self.semaphore = threading.Semaphore(self.slots)
        self.lock = threading.RLock()
        self.jobs: dict[str, AgentJob] = {}
        self._load()

    def _load(self) -> None:
        for directory in self.root.iterdir() if self.root.exists() else []:
            metadata = directory / "job.json"
            if not directory.is_dir() or not metadata.is_file():
                continue
            try:
                payload = json.loads(metadata.read_text(encoding="utf-8"))
                cases = OrderedDict()
                for case in payload.get("cases", []):
                    record = dict(case)
                    if record.get("state") == "running":
                        record["state"] = "failed"
                        record["error"] = "agent restarted while this case was running"
                    cases[record["case_id"]] = record
                job = AgentJob(
                    str(payload["job_id"]),
                    str(payload.get("fingerprint", "")),
                    [str(item) for item in payload.get("command", [])],
                    cases,
                    [str(item) for item in payload.get("outputs", [])],
                    {str(k): str(v) for k, v in (payload.get("env") or {}).items()},
                    payload.get("timeout_seconds"),
                    directory,
                )
                job.state = "interrupted"
                if any(record.get("state") == "pending" for record in cases.values()):
                    job.state = "partial"
                self.jobs[job.job_id] = job
            except (OSError, ValueError, KeyError, TypeError):
                LOGGER.warning("ignoring invalid job metadata in %s", directory)

    def _persist(self, job: AgentJob) -> None:
        _atomic_json(job.root / "job.json", job.persisted())

    def summaries(self) -> list[dict]:
        with self.lock:
            jobs = list(self.jobs.values())
        return [job.summary() for job in sorted(jobs, key=lambda item: item.created_at, reverse=True)[:20]]

    def submit(self, body: dict) -> tuple[int, dict]:
        job_id = str(body.get("job_id") or "").strip()
        if not ID_RE.fullmatch(job_id):
            raise ValueError("job_id 格式无效")
        raw_cases = body.get("cases")
        if not isinstance(raw_cases, list) or not raw_cases or len(raw_cases) > MAX_CASES:
            raise ValueError("cases 必须为非空数组")
        command = body.get("command")
        if not isinstance(command, list) or not command or not all(
            isinstance(part, str) and part for part in command
        ):
            raise ValueError("command 必须为非空字符串数组")
        outputs = body.get("outputs") or ["*"]
        if not isinstance(outputs, list) or not all(isinstance(item, str) and item for item in outputs):
            raise ValueError("outputs 格式无效")
        for pattern in outputs:
            _safe_relative(pattern)
        env = body.get("env") or {}
        if not isinstance(env, dict):
            raise ValueError("env 格式无效")
        timeout_seconds = body.get("timeout_seconds")
        if timeout_seconds is not None:
            try:
                timeout_seconds = float(timeout_seconds)
            except (TypeError, ValueError):
                raise ValueError("timeout_seconds 格式无效") from None
            if not 1 <= timeout_seconds <= 30 * 86400:
                raise ValueError("timeout_seconds 超出范围")

        cases: "OrderedDict[str, dict]" = OrderedDict()
        normalized: list[dict] = []
        for item in raw_cases:
            if not isinstance(item, dict):
                raise ValueError("case 格式无效")
            case_id = str(item.get("case_id") or "").strip()
            if not ID_RE.fullmatch(case_id) or case_id in cases:
                raise ValueError(f"case_id 无效或重复：{case_id}")
            files = item.get("files") or {}
            if not isinstance(files, dict):
                raise ValueError("case files 格式无效")
            clean_files: dict[str, str] = {}
            clean_hashes: dict[str, str] = {}
            for name, content in files.items():
                relative = _safe_relative(name)
                if not isinstance(content, str):
                    raise ValueError("文件内容必须为 base64 字符串")
                try:
                    decoded = base64.b64decode(content.encode("ascii"), validate=True)
                except (ValueError, UnicodeEncodeError):
                    raise ValueError(f"文件内容不是有效 base64：{relative}") from None
                clean_files[relative] = content
                clean_hashes[relative] = hashlib.sha256(decoded).hexdigest()
            case_command = item.get("command") or command
            if not isinstance(case_command, list) or not all(
                isinstance(part, str) and part for part in case_command
            ):
                raise ValueError("case command 格式无效")
            record = {
                "case_id": case_id,
                "state": "pending",
                "files": clean_files,
                "command": case_command,
                "key": str(item.get("key") or ""),
                "value": str(item.get("value") or ""),
            }
            cases[case_id] = record
            normalized.append(
                {
                    "case_id": case_id,
                    "files": clean_hashes,
                    "command": case_command,
                    "key": record["key"],
                    "value": record["value"],
                }
            )

        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "command": command,
                    "cases": normalized,
                    "outputs": outputs,
                    "env": env,
                    "timeout": timeout_seconds,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        with self.lock:
            existing = self.jobs.get(job_id)
            if existing is not None:
                if existing.fingerprint != fingerprint:
                    return HTTPStatus.CONFLICT, {
                        "ok": False,
                        "error": "job_id 已存在且内容不同",
                    }
                return HTTPStatus.OK, {"ok": True, "job": existing.summary(), "reused": True}
            job_root = self.root / job_id
            job_root.mkdir(parents=True, exist_ok=False)
            for case_id, record in cases.items():
                case_dir = job_root / "cases" / case_id
                case_dir.mkdir(parents=True, exist_ok=True)
                for relative, content in record.pop("files").items():
                    target = case_dir / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(base64.b64decode(content.encode("ascii")))
            job = AgentJob(
                job_id,
                fingerprint,
                command,
                cases,
                [str(item) for item in outputs],
                {str(k): str(v) for k, v in env.items()},
                timeout_seconds,
                job_root,
            )
            self.jobs[job_id] = job
            self._persist(job)
        threading.Thread(target=self._run, args=(job,), daemon=True, name=f"job-{job_id}").start()
        return HTTPStatus.ACCEPTED, {"ok": True, "job": job.summary()}

    def get(self, job_id: str) -> Optional[AgentJob]:
        with self.lock:
            return self.jobs.get(job_id)

    def _next_pending(self, job: AgentJob) -> Optional[str]:
        with job.lock:
            for case_id, record in job.cases.items():
                if record.get("state") == "pending":
                    return case_id
        return None

    def _run(self, job: AgentJob) -> None:
        while True:
            with job.lock:
                if job.cancel_scope:
                    for record in job.cases.values():
                        if record.get("state") == "pending":
                            record["state"] = "canceled"
                            record["finishedAt"] = time.time()
                    job.cancel_scope = None
                case_id = next(
                    (
                        key
                        for key, record in job.cases.items()
                        if record.get("state") == "pending"
                    ),
                    None,
                )
            if case_id is None:
                break
            with self.semaphore:
                self._run_case(job, case_id)
        with job.lock:
            states = {record.get("state") for record in job.cases.values()}
            if job.state not in {"canceled", "interrupted"}:
                if states == {"done"}:
                    job.state = "completed"
                elif "pending" in states or "running" in states:
                    job.state = "partial"
                else:
                    job.state = "completed" if states <= {"done", "canceled"} else "partial"
            job.updated_at = time.time()
            self._persist(job)
        job.finished.set()

    def _run_case(self, job: AgentJob, case_id: str) -> None:
        case_dir = job.case_dir(case_id)
        with job.lock:
            record = job.cases[case_id]
            if record.get("state") != "pending":
                return
            record["state"] = "running"
            record["startedAt"] = time.time()
            record.pop("error", None)
            if job.state not in {"canceled", "interrupted"}:
                job.state = "running"
            command = list(record.get("command") or job.command)
            env = {**os.environ, **job.env}
            env["NEXUS_CASE_ID"] = case_id
            env["NEXUS_CASE_KEY"] = str(record.get("key") or "")
            env["NEXUS_CASE_VALUE"] = str(record.get("value") or "")
            env["NEXUS_CASE_DIR"] = str(case_dir)
            job.updated_at = time.time()
            self._persist(job)
        log_path = case_dir / "agent-run.log"
        timed_out = False
        try:
            with log_path.open("wb") as log:
                process = subprocess.Popen(
                    command,
                    cwd=str(case_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=env,
                )
                with job.lock:
                    job.processes[case_id] = process
                try:
                    returncode = process.wait(timeout=job.timeout_seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _terminate_process(process)
                    returncode = process.returncode if process.returncode is not None else -9
        except OSError as exc:
            returncode = -1
            error = f"无法启动计算命令：{exc}"
        else:
            error = "计算超时" if timed_out else (None if returncode == 0 else f"命令退出码 {returncode}")
        finally:
            with job.lock:
                job.processes.pop(case_id, None)
        with job.lock:
            record["finishedAt"] = time.time()
            record["exitCode"] = returncode
            if job.cancel_scope or record.get("state") == "canceled":
                record["state"] = "canceled"
            elif returncode == 0:
                matches = self._output_matches(case_dir, job.outputs)
                if not matches:
                    record["state"] = "failed"
                    record["error"] = "计算成功但未找到指定输出文件"
                else:
                    record["state"] = "done"
            else:
                record["state"] = "failed"
                record["error"] = error or "计算失败"
            job.updated_at = time.time()
            self._persist(job)

    @staticmethod
    def _output_matches(case_dir: Path, patterns: list[str]) -> list[Path]:
        matches: list[Path] = []
        seen: set[str] = set()
        for pattern in patterns:
            for raw in glob.glob(str(case_dir / pattern), recursive=True):
                path = Path(raw)
                if not path.exists():
                    continue
                try:
                    path.resolve().relative_to(case_dir.resolve())
                except (ValueError, OSError):
                    continue
                files = [path] if path.is_file() else [
                    item for item in path.rglob("*") if item.is_file() and not item.is_symlink()
                ]
                for item in files:
                    if item.is_symlink():
                        continue
                    key = str(item)
                    if key not in seen:
                        seen.add(key)
                        matches.append(item)
        return matches

    def cancel(self, job: AgentJob, scope: str) -> dict:
        scope = "all" if scope == "all" else "pending"
        with job.lock:
            for record in job.cases.values():
                if record.get("state") == "pending":
                    record["state"] = "canceled"
                    record["finishedAt"] = time.time()
            if scope == "all":
                job.cancel_scope = "all"
                job.state = "canceled"
                processes = list(job.processes.values())
            else:
                processes = []
                if not any(
                    record.get("state") in {"pending", "running"}
                    for record in job.cases.values()
                ):
                    job.state = "canceled"
            job.updated_at = time.time()
            self._persist(job)
        for process in processes:
            _terminate_process(process)
        return job.summary()

    def delete(self, job: AgentJob, purge: bool) -> None:
        self.cancel(job, "all")
        with self.lock:
            self.jobs.pop(job.job_id, None)
        if purge:
            shutil.rmtree(job.root, ignore_errors=True)

    def output_archive(self, job: AgentJob, case_id: str) -> Path:
        with job.lock:
            record = job.cases.get(case_id)
            if not record or record.get("state") != "done":
                raise ValueError("该 case 尚未成功完成")
        case_dir = job.case_dir(case_id)
        matches = self._output_matches(case_dir, job.outputs)
        if not matches:
            raise ValueError("未找到输出文件")
        handle = tempfile.NamedTemporaryFile(
            prefix=f"{job.job_id}-{case_id}-", suffix=".tar.gz", delete=False
        )
        handle.close()
        archive = Path(handle.name)
        try:
            with tarfile.open(archive, "w:gz") as tar:
                for path in matches:
                    relative = path.relative_to(case_dir)
                    info = tar.gettarinfo(str(path), arcname=str(relative))
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    with path.open("rb") as data:
                        tar.addfile(info, data)
        except Exception:
            archive.unlink(missing_ok=True)
            raise
        return archive

    def shutdown(self) -> None:
        with self.lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            self.cancel(job, "all")


class AgentHandler(BaseHTTPRequestHandler):
    server_version = "NexusAgent"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 120

    @property
    def agent(self) -> "AgentServer":
        return self.server  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: object) -> None:
        LOGGER.info("%s - %s", self.client_address[0], fmt % args)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _authorized(self) -> bool:
        allow = self.agent.allow_ips
        if allow and self.client_address[0] not in allow:
            self._error(HTTPStatus.FORBIDDEN, "来源地址不允许")
            return False
        supplied = self.headers.get("X-Agent-Token", "")
        if not supplied or not hmac.compare_digest(supplied, self.agent.token):
            self._error(HTTPStatus.UNAUTHORIZED, "代理令牌无效")
            return False
        return True

    def _read_json(self) -> Optional[dict]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "Content-Length 无效")
            return None
        if length <= 0:
            return {}
        if length > MAX_BODY:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求内容过大")
            return None
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "仅接受 application/json")
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._error(HTTPStatus.BAD_REQUEST, "JSON 格式无效")
            return None
        if not isinstance(payload, dict):
            self._error(HTTPStatus.BAD_REQUEST, "JSON 对象格式无效")
            return None
        return payload

    def _path_parts(self) -> list[str]:
        return [unquote(part) for part in urlsplit(self.path).path.split("/") if part]

    def do_GET(self) -> None:  # noqa: N802
        try:
            parts = self._path_parts()
            if parts == ["api", "health"]:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "agent": AGENT_NAME,
                        "version": AGENT_VERSION,
                        "hostname": socket.gethostname(),
                    },
                )
                return
            if not self._authorized():
                return
            if parts == ["api", "metrics"]:
                payload = self.agent.telemetry.snapshot()
                payload["jobs"] = self.agent.jobs.summaries()
                payload["slots"] = self.agent.jobs.slots
                self._send_json(HTTPStatus.OK, payload)
                return
            if parts == ["api", "jobs"]:
                self._send_json(HTTPStatus.OK, {"ok": True, "jobs": self.agent.jobs.summaries()})
                return
            if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
                job = self.agent.jobs.get(parts[2])
                if job is None:
                    self._error(HTTPStatus.NOT_FOUND, "作业不存在")
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "job": job.detail()})
                return
            if (
                len(parts) == 6
                and parts[:2] == ["api", "jobs"]
                and parts[3] == "cases"
                and parts[5] == "outputs"
            ):
                job = self.agent.jobs.get(parts[2])
                if job is None:
                    self._error(HTTPStatus.NOT_FOUND, "作业不存在")
                    return
                try:
                    archive = self.agent.jobs.output_archive(job, parts[4])
                except ValueError as exc:
                    self._error(HTTPStatus.CONFLICT, str(exc))
                    return
                try:
                    size = archive.stat().st_size
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Length", str(size))
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="{job.job_id}-{parts[4]}-outputs.tar.gz"',
                    )
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    with archive.open("rb") as handle:
                        shutil.copyfileobj(handle, self.wfile)
                finally:
                    archive.unlink(missing_ok=True)
                return
            self._error(HTTPStatus.NOT_FOUND, "接口不存在")
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            LOGGER.exception("unexpected GET failure")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "代理内部错误")

    def do_POST(self) -> None:  # noqa: N802
        try:
            if not self._authorized():
                return
            parts = self._path_parts()
            if parts == ["api", "jobs"]:
                body = self._read_json()
                if body is None:
                    return
                try:
                    status, payload = self.agent.jobs.submit(body)
                except ValueError as exc:
                    self._error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                self._send_json(status, payload)
                return
            if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel":
                job = self.agent.jobs.get(parts[2])
                if job is None:
                    self._error(HTTPStatus.NOT_FOUND, "作业不存在")
                    return
                body = self._read_json()
                if body is None:
                    return
                summary = self.agent.jobs.cancel(job, str(body.get("scope") or "pending"))
                self._send_json(HTTPStatus.OK, {"ok": True, "job": summary})
                return
            self._error(HTTPStatus.NOT_FOUND, "接口不存在")
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            LOGGER.exception("unexpected POST failure")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "代理内部错误")

    def do_DELETE(self) -> None:  # noqa: N802
        try:
            if not self._authorized():
                return
            parts = self._path_parts()
            if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
                job = self.agent.jobs.get(parts[2])
                if job is None:
                    self._error(HTTPStatus.NOT_FOUND, "作业不存在")
                    return
                query = parse_qs(urlsplit(self.path).query)
                purge = (query.get("purge") or ["0"])[0] in {"1", "true", "yes"}
                self.agent.jobs.delete(job, purge)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._error(HTTPStatus.NOT_FOUND, "接口不存在")
        except Exception:
            LOGGER.exception("unexpected DELETE failure")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "代理内部错误")


class AgentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        token: str,
        allow_ips: set[str],
        root: Path,
        slots: int,
    ) -> None:
        self.token = token
        self.allow_ips = allow_ips
        self.telemetry = Telemetry()
        self.jobs = JobManager(root / "jobs", slots)
        super().__init__(address, AgentHandler)


def _resolve_token(value: Optional[str], root: Path) -> str:
    token = (value or os.environ.get("NEXUS_AGENT_TOKEN") or "").strip()
    if token:
        if len(token) < 16:
            raise SystemExit("代理令牌至少需要 16 个字符")
        return token
    token_file = root / "agent_token"
    if token_file.is_file():
        token = token_file.read_text(encoding="utf-8").strip()
        if len(token) >= 16:
            return token
    token = secrets.token_urlsafe(32)
    root.mkdir(parents=True, exist_ok=True)
    token_file.write_text(token + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    print(f"generated agent token: {token}", flush=True)
    print(f"token stored in: {token_file}", flush=True)
    return token


def main() -> int:
    parser = argparse.ArgumentParser(description="NEXUS remote compute agent")
    parser.add_argument(
        "--config",
        default=None,
        help=(
            "config file path; defaults to "
            f"{DEFAULT_CONFIG_NAME} next to this script when present"
        ),
    )
    parser.add_argument("--host", default=None, help="listen address")
    parser.add_argument("--port", type=int, default=None, help="listen port")
    parser.add_argument("--root", default=None, help="job data directory")
    parser.add_argument("--slots", type=int, default=None, help="concurrent job slots")
    parser.add_argument("--token", default=None, help="shared token; omit to auto-generate")
    parser.add_argument(
        "--allow-ip",
        action="append",
        default=None,
        help="allowed controller IP; repeatable (default: any address)",
    )
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    default_config = Path(__file__).resolve().with_name(DEFAULT_CONFIG_NAME)
    config_path = (
        Path(args.config).expanduser().resolve() if args.config else default_config
    )
    config = _read_config(config_path, required=bool(args.config))
    config_loaded = config_path.is_file()

    host = args.host or _config_value(config, "host") or "0.0.0.0"
    port = (
        args.port
        if args.port is not None
        else _config_int(config, "port", 8791, 1, 65535)
    )
    root_text = args.root or _config_value(config, "root") or "/var/lib/nexus-agent"
    root = Path(root_text).expanduser().resolve()
    slots = (
        args.slots
        if args.slots is not None
        else _config_int(config, "slots", 2, 1, 32)
    )
    token_value = (
        args.token if args.token is not None else (_config_value(config, "token") or None)
    )
    debug = args.debug or _config_bool(config, "debug", False)

    if args.allow_ip is not None:
        allow_items = args.allow_ip
    else:
        allow_items = [_config_value(config, "allow_ip")]

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    root.mkdir(parents=True, exist_ok=True)
    token = _resolve_token(token_value, root)
    allow_ips: set[str] = set()
    for item in allow_items:
        allow_ips.update(
            part.strip() for part in re.split(r"[\s,]+", item or "") if part.strip()
        )
    server = AgentServer((host, port), token, allow_ips, root, slots)
    print(
        f"{AGENT_NAME} {AGENT_VERSION} listening on {host}:{port} "
        f"root={root} slots={server.jobs.slots} "
        f"config={config_path if config_loaded else 'defaults'}",
        flush=True,
    )

    def request_shutdown(*_: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.jobs.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
