"""Live Linux and NVIDIA telemetry collection using only the standard library."""
from __future__ import annotations

import csv
import io
import logging
import os
import pwd
import re
import socket
import subprocess
import threading
import time
from collections import deque
from typing import Callable, Optional

from .settings import Settings

LOGGER = logging.getLogger("nexus.collector")
CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
CPU_RE = re.compile(r"^cpu(\d+)$")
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


def _read_text(path: str, default: Optional[str] = None) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return default


def _read_int(path: str, default: int = 0) -> int:
    text = _read_text(path)
    if text is None:
        return default
    try:
        return int(text.strip())
    except ValueError:
        return default


def _parse_cpu_list(value: str) -> list[int]:
    result: list[int] = []
    for part in value.strip().split(","):
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            try:
                result.extend(range(int(start), int(end) + 1))
            except ValueError:
                continue
        else:
            try:
                result.append(int(part))
            except ValueError:
                continue
    return result


def _safe_float(value: object, default: Optional[float] = None) -> Optional[float]:
    if value is None:
        return default
    text = str(value).strip()
    if not text or text.upper() in {"N/A", "[N/A]", "NOT SUPPORTED", "[NOT SUPPORTED]"}:
        return default
    try:
        parsed = float(text)
    except ValueError:
        return default
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return parsed


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), digits)


def _parse_ipmi_power(text: str) -> Optional[dict]:
    readings: dict[str, float] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        match = re.search(r"([-+]?\d+(?:\.\d+)?)\s*(?:watts?|w)\b", value, re.I)
        if not match:
            continue
        number = float(match.group(1))
        if key.startswith("instantaneous"):
            readings["watts"] = number
        elif key.startswith("minimum"):
            readings["min"] = number
        elif key.startswith("maximum"):
            readings["max"] = number
        elif key.startswith("average"):
            readings["average"] = number
    if "watts" not in readings:
        return None
    watts = readings["watts"]
    return {
        "available": True,
        "watts": round(watts, 1),
        "min": round(readings.get("min", watts), 1),
        "max": round(readings.get("max", watts), 1),
        "average": round(readings.get("average", watts), 1),
        "source": "ipmi",
    }


def _gpu_spec(
    name: str,
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    for pattern, width, clock, peak in GPU_SPECS:
        if pattern.search(name):
            return width, clock, peak
    return None, None, None


def _smartctl_text_field(text: str, names: tuple[str, ...]) -> str:
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip() in names:
            return value.strip()
    return ""


def _smartctl_temperature(text: str) -> Optional[float]:
    patterns = (
        r"^\s*(?:194|190)\s+.*?\s(\d{1,3})(?:\s+\(Min/Max[^)]*\))?\s*$",
        r"^Current Drive Temperature:\s*(\d{1,3})",
        r"^Drive Temperature:\s*(\d{1,3})",
        r"^Temperature:\s*(\d{1,3})\s*Celsius",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.MULTILINE | re.IGNORECASE)
        if not match:
            continue
        value = int(match.group(1))
        if 0 < value < 150:
            return float(value)
    return None


class MetricsCollector:
    def __init__(
        self,
        settings: Settings,
        remote_snapshot: Optional[Callable[[], dict]] = None,
    ) -> None:
        self.settings = settings
        self.interval = settings.refresh_seconds
        self._remote_snapshot = remote_snapshot
        self._lock = threading.RLock()
        self._snapshot: dict = {"collecting": True, "timestamp": time.time()}
        self._all_processes: list[dict] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._prev_cpu_total: Optional[int] = None
        self._prev_idle_all: int = 0
        self._prev_cpu_cores: dict[int, tuple[int, int]] = {}
        self._prev_process: dict[str, int] = {}
        self._prev_net: Optional[tuple[float, int, int]] = None
        self._history: deque[dict] = deque(maxlen=120)
        self._topology = self._load_topology()
        self._hwmons = self._discover_hwmons()
        self._disks: list[dict] = []
        self._disks_at = 0.0
        self._disk_temps: list[dict] = []
        self._disk_temps_at = 0.0
        self._system = self._load_system_info()
        self._boot_time = time.time() - self._uptime_seconds()
        self._users: dict[int, tuple[str, int]] = {}
        self._known_uids: set[int] = set()
        self._memory_hardware_cache: Optional[dict] = None
        self._power_cache: Optional[dict] = None
        self._power_at = 0.0

    # ------------------------------------------------------------------ setup
    def _read_cpu_topology(self, cpu_id: int, online: bool) -> dict:
        base = f"/sys/devices/system/cpu/cpu{cpu_id}/topology"
        package_text = _read_text(f"{base}/physical_package_id")
        core_text = _read_text(f"{base}/core_id")
        entry = {"socket": None, "core": None, "online": online}
        try:
            if package_text is not None:
                entry["socket"] = int(package_text.strip())
            if core_text is not None:
                entry["core"] = int(core_text.strip())
        except ValueError:
            pass
        return entry

    def _load_topology(self) -> dict[int, dict]:
        possible = _parse_cpu_list(
            _read_text("/sys/devices/system/cpu/possible", "0") or "0"
        )
        present = _parse_cpu_list(
            _read_text("/sys/devices/system/cpu/present", "0") or "0"
        )
        online = set(
            _parse_cpu_list(_read_text("/sys/devices/system/cpu/online", "0") or "0")
        )
        cpu_ids = sorted(set(present) | online)
        topology = {
            cpu_id: self._read_cpu_topology(cpu_id, cpu_id in online)
            for cpu_id in cpu_ids
        }
        max_khz = 0
        for cpu_id in online:
            khz = _read_int(
                f"/sys/devices/system/cpu/cpu{cpu_id}/cpufreq/cpuinfo_max_freq", 0
            )
            max_khz = max(max_khz, khz)
        self._max_cpu_mhz = round(max_khz / 1000.0) if max_khz else 0
        self._possible_cpus = possible or cpu_ids
        self._present_cpus = set(present or cpu_ids)
        self._online_cpus = online
        return topology

    def _smt_active(self) -> bool:
        text = _read_text("/sys/devices/system/cpu/smt/active")
        if text is not None:
            return text.strip() == "1"
        counts: dict[tuple[Optional[int], Optional[int]], int] = {}
        for cpu_id in self._online_cpus:
            entry = self._topology.get(cpu_id) or {}
            key = (entry.get("socket"), entry.get("core"))
            counts[key] = counts.get(key, 0) + 1
        return any(count > 1 for count in counts.values())

    def _refresh_cpu_topology(self, online_ids: set[int]) -> None:
        for cpu_id in online_ids:
            entry = self._topology.get(cpu_id)
            if entry is None or entry.get("socket") is None or entry.get("core") is None:
                refreshed = self._read_cpu_topology(cpu_id, True)
                if refreshed["socket"] is not None and refreshed["core"] is not None:
                    self._topology[cpu_id] = refreshed
        for cpu_id, entry in self._topology.items():
            entry["online"] = cpu_id in online_ids
        self._online_cpus = set(online_ids)
        self._present_cpus |= online_ids

    def _load_system_info(self) -> dict:
        cpu_model = "Unknown CPU"
        for line in (_read_text("/proc/cpuinfo", "") or "").splitlines():
            if line.lower().startswith("model name"):
                cpu_model = line.split(":", 1)[-1].strip()
                break
        pretty = "Ubuntu"
        os_version = ""
        for line in (_read_text("/etc/os-release", "") or "").splitlines():
            if line.startswith("PRETTY_NAME="):
                pretty = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("VERSION_ID="):
                os_version = line.split("=", 1)[1].strip().strip('"')
        sockets = sorted(
            {
                item["socket"]
                for item in self._topology.values()
                if item.get("socket") is not None
            }
        )
        physical_cores = len(
            {
                (item["socket"], item["core"])
                for item in self._topology.values()
                if item.get("socket") is not None and item.get("core") is not None
            }
        )
        logical_cpus = len(self._present_cpus)
        online_cpus = len(self._online_cpus)
        return {
            "hostname": socket.gethostname(),
            "fqdn": socket.getfqdn(),
            "kernel": os.uname().release,
            "os": pretty,
            "osVersion": os_version,
            "architecture": os.uname().machine,
            "cpuModel": cpu_model,
            "sockets": len(sockets),
            "physicalCores": physical_cores,
            "logicalCpus": logical_cpus,
            "onlineCpus": online_cpus,
            "offlineCpus": sorted(self._present_cpus - self._online_cpus),
            "possibleCpus": len(self._possible_cpus),
            "maxCpuMhz": getattr(self, "_max_cpu_mhz", 0),
        }

    def _discover_hwmons(self) -> list[dict]:
        chips: list[dict] = []
        root = "/sys/class/hwmon"
        try:
            names = os.listdir(root)
        except OSError:
            return chips
        for name in sorted(names, key=lambda item: (len(item), item)):
            if not name.startswith("hwmon"):
                continue
            path = os.path.join(root, name)
            chip_name = (_read_text(os.path.join(path, "name"), "") or "").strip()
            sensors: list[dict] = []
            try:
                entries = os.listdir(path)
            except OSError:
                continue
            for entry in entries:
                if not re.fullmatch(r"temp\d+_input", entry):
                    continue
                match = re.match(r"temp(\d+)_input", entry)
                if not match:
                    continue
                index = match.group(1)
                label = (_read_text(os.path.join(path, f"temp{index}_label"), "") or "").strip()
                sensors.append(
                    {
                        "label": label or f"Temp {index}",
                        "input": os.path.join(path, entry),
                    }
                )
            if sensors:
                chips.append({"name": chip_name, "path": path, "sensors": sensors})
        return chips

    # ------------------------------------------------------------------ public
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="metrics", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot

    def _remote_payload(self) -> dict:
        if not callable(self._remote_snapshot):
            return {"enabled": False, "servers": []}
        try:
            payload = self._remote_snapshot()
        except Exception:
            LOGGER.exception("remote snapshot failed")
            return {"enabled": False, "servers": [], "error": "远端状态暂不可用"}
        return payload if isinstance(payload, dict) else {"enabled": False, "servers": []}

    def all_processes(self, query: str = "", limit: int = 300) -> list[dict]:
        with self._lock:
            processes = list(self._all_processes)
        query = (query or "").strip().lower()
        if query:
            processes = [
                item
                for item in processes
                if query in item.get("command", "").lower()
                or query in item.get("user", "").lower()
                or query in item.get("name", "").lower()
                or query == str(item.get("pid", ""))
            ]
        return processes[: max(1, min(int(limit), 1000))]

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._collect()
            except Exception:  # keep the monitor alive even if one probe fails
                LOGGER.exception("metrics collection failed")
                with self._lock:
                    self._snapshot = {
                        **(self._snapshot if isinstance(self._snapshot, dict) else {}),
                        "collecting": False,
                        "timestamp": time.time(),
                        "error": "采集暂时不可用",
                    }
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.25, self.interval - elapsed))

    # ----------------------------------------------------------------- collect
    def _collect(self) -> None:
        now = time.time()
        monotonic_now = time.monotonic()
        cpu, core_usage, total_delta, online_count = self._sample_cpu()
        mem = self._sample_memory()
        gpus, gpu_apps, gpu_error = self._sample_gpus()
        processes, user_stats = self._sample_processes(total_delta, online_count, gpu_apps)
        cpu_temps = self._sample_cpu_temps()
        disk_temps = self._sample_disk_temps(monotonic_now)
        uptime = self._uptime_seconds()
        self._boot_time = now - uptime
        network = self._sample_network(monotonic_now)
        power = self._sample_power(monotonic_now)
        disks = self._sample_disks(monotonic_now)
        load = self._load_avg()
        cpu_temp_max = max(
            (item.get("package") or 0 for item in cpu_temps),
            default=0,
        )
        disk_temp_max = max(
            (item.get("temperature") or 0 for item in disk_temps),
            default=0,
        )
        gpu_util_values = [g["utilization"] for g in gpus if g.get("utilization") is not None]
        gpu_avg = sum(gpu_util_values) / len(gpu_util_values) if gpu_util_values else 0

        process_lookup = {item["pid"]: item for item in processes}
        for gpu, raw_apps in gpu_apps:
            apps: list[dict] = []
            for app in raw_apps:
                pid = app["pid"]
                proc = process_lookup.get(pid) or {}
                apps.append(
                    {
                        "pid": pid,
                        "name": proc.get("name") or app.get("name") or "GPU process",
                        "user": proc.get("user") or app.get("user") or str(app.get("uid", "")),
                        "memory": app.get("memory", 0),
                        "command": proc.get("command") or app.get("name", ""),
                    }
                )
            gpu["processes"] = apps

        user_stats_serializable = {
            str(uid): stats for uid, stats in sorted(user_stats.items())
        }
        history_item = {
            "t": round(now),
            "cpu": cpu["percent"],
            "memory": mem["percent"],
            "gpu": round(gpu_avg, 1),
            "rx": network["rxBytesPerSecond"],
            "tx": network["txBytesPerSecond"],
            "cpuTemp": round(cpu_temp_max, 1),
        }
        self._history.append(history_item)

        snapshot = {
            "collecting": False,
            "timestamp": now,
            "host": self._system,
            "nodeLabel": self.settings.node_label,
            "remotes": self._remote_payload(),
            "uptime": uptime,
            "bootTime": self._boot_time,
            "load": load,
            "cpu": cpu,
            "memory": mem,
            "gpus": gpus,
            "gpuError": gpu_error,
            "temperatures": {
                "cpu": cpu_temps,
                "disk": disk_temps,
                "maxCpu": round(cpu_temp_max, 1),
                "maxDisk": round(disk_temp_max, 1),
            },
            "disks": disks,
            "network": network,
            "power": power,
            "processes": processes[: self.settings.top_processes],
            "processCount": len(processes),
            "userStats": user_stats_serializable,
            "history": list(self._history),
        }
        with self._lock:
            self._snapshot = snapshot
            self._all_processes = processes

    # ------------------------------------------------------------------- cpu
    def _sample_cpu(self) -> tuple[dict, dict[int, float], int, int]:
        text = _read_text("/proc/stat", "") or ""
        cores: list[dict] = []
        core_usage: dict[int, float] = {}
        total_all = 0
        idle_all = 0
        max_delta = 0
        for line in text.splitlines():
            match = CPU_RE.match(line.split(" ", 1)[0])
            if not match:
                continue
            cpu_id = int(match.group(1))
            values = []
            for field in line.split()[1:11]:
                try:
                    values.append(int(field))
                except ValueError:
                    values.append(0)
            values += [0] * (10 - len(values))
            idle = values[3] + values[4]
            total = sum(values[:8])
            total_all += total
            idle_all += idle
            previous = self._prev_cpu_cores.get(cpu_id)
            usage = 0.0
            if previous:
                delta_total = max(0, total - previous[0])
                delta_idle = max(0, idle - previous[1])
                max_delta = max(max_delta, delta_total)
                usage = (delta_total - delta_idle) / delta_total * 100 if delta_total else 0.0
                usage = max(0.0, min(100.0, usage))
            self._prev_cpu_cores[cpu_id] = (total, idle)
            topology = self._topology.get(cpu_id)
            if (
                topology is None
                or topology.get("socket") is None
                or topology.get("core") is None
            ):
                topology = self._read_cpu_topology(cpu_id, True)
                self._topology[cpu_id] = topology
            socket_id = topology["socket"] if topology.get("socket") is not None else 0
            core_id = topology["core"] if topology.get("core") is not None else cpu_id
            freq_khz = _read_int(
                f"/sys/devices/system/cpu/cpu{cpu_id}/cpufreq/scaling_cur_freq", 0
            )
            cores.append(
                {
                    "id": cpu_id,
                    "socket": socket_id,
                    "core": core_id,
                    "usage": round(usage, 1),
                    "freqMhz": round(freq_khz / 1000.0) if freq_khz else 0,
                }
            )
            core_usage[cpu_id] = usage

        online_ids = set(core_usage)
        self._refresh_cpu_topology(online_ids)
        offline_ids = sorted(self._present_cpus - online_ids)
        physical_cores = len(
            {
                (item["socket"], item["core"])
                for item in self._topology.values()
                if item.get("socket") is not None and item.get("core") is not None
            }
        )
        previous_total = self._prev_cpu_total
        total_delta = max(0, total_all - previous_total) if previous_total is not None else 0
        overall = 0.0
        if previous_total is not None and total_delta:
            delta_idle = idle_all - self._prev_idle_all
            overall = max(0.0, min(100.0, (total_delta - delta_idle) / total_delta * 100))
        self._prev_cpu_total = total_all
        self._prev_idle_all = idle_all
        online_count = len(cores)
        freqs = [item["freqMhz"] for item in cores if item["freqMhz"]]
        sockets = sorted({item["socket"] for item in cores})
        socket_stats = []
        for socket_id in sockets:
            items = [item for item in cores if item["socket"] == socket_id]
            sockets_cores = len(
                {
                    item["core"]
                    for item in self._topology.values()
                    if item.get("socket") == socket_id and item.get("core") is not None
                }
            )
            avg = sum(item["usage"] for item in items) / len(items) if items else 0
            socket_stats.append(
                {
                    "id": socket_id,
                    "threads": len(items),
                    "cores": sockets_cores,
                    "usage": round(avg, 1),
                    "avgFreqMhz": round(
                        sum(item["freqMhz"] for item in items if item["freqMhz"])
                        / max(1, len([item for item in items if item["freqMhz"]]))
                    )
                    if any(item["freqMhz"] for item in items)
                    else 0,
                }
            )
        cpu = {
            "percent": round(overall, 1),
            "cores": cores,
            "sockets": socket_stats,
            "smtActive": self._smt_active(),
            "physicalCores": physical_cores,
            "logicalCpus": len(self._present_cpus),
            "onlineCpus": online_count,
            "offlineCpus": offline_ids,
            "avgFreqMhz": round(sum(freqs) / len(freqs)) if freqs else 0,
            "maxFreqMhz": getattr(self, "_max_cpu_mhz", 0),
        }
        return cpu, core_usage, total_delta, online_count

    def _load_avg(self) -> list[float]:
        try:
            return [round(value, 2) for value in os.getloadavg()]
        except OSError:
            return [0.0, 0.0, 0.0]

    # ---------------------------------------------------------------- memory
    @staticmethod
    def _dmi_field(block: str, name: str) -> str:
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith(name + ":"):
                return stripped.split(":", 1)[1].strip()
        return ""

    def _read_memory_hardware(self) -> dict:
        hardware = {
            "type": "",
            "speedMt": 0,
            "moduleCount": 0,
            "channelCount": 0,
            "theoreticalBandwidth": 0,
        }
        try:
            result = subprocess.run(
                ["dmidecode", "-t", "memory"],
                capture_output=True,
                text=True,
                timeout=5.0,
                env={**os.environ, "LANG": "C", "LC_ALL": "C"},
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return hardware
        if result.returncode != 0 or not result.stdout:
            return hardware
        types: dict[str, int] = {}
        speeds: dict[int, int] = {}
        channels: set[str] = set()
        modules = 0
        for block in result.stdout.split("Memory Device")[1:]:
            size_text = self._dmi_field(block, "Size")
            if not size_text or size_text.startswith(("No Module", "Unknown")):
                continue
            modules += 1
            module_type = self._dmi_field(block, "Type")
            if module_type and not module_type.startswith("Unknown"):
                types[module_type] = types.get(module_type, 0) + 1
            speed_text = self._dmi_field(block, "Configured Memory Speed") or self._dmi_field(
                block, "Speed"
            )
            match = re.search(r"(\d+)\s*(?:MT/s|MHz)", speed_text, re.I)
            if match:
                speed = int(match.group(1))
                speeds[speed] = speeds.get(speed, 0) + 1
            locator = self._dmi_field(block, "Bank Locator") or self._dmi_field(block, "Locator")
            if locator and locator not in {"Unknown", "Not Specified"}:
                channels.add(locator)
        hardware["moduleCount"] = modules
        if types:
            hardware["type"] = max(types, key=types.get)
        if speeds:
            hardware["speedMt"] = max(speeds, key=speeds.get)
        hardware["channelCount"] = len(channels) or modules
        if hardware["speedMt"] and hardware["channelCount"]:
            hardware["theoreticalBandwidth"] = (
                hardware["speedMt"] * 1_000_000 * hardware["channelCount"] * 8
            )
        return hardware

    def _memory_hardware(self) -> dict:
        if self._memory_hardware_cache is None:
            self._memory_hardware_cache = self._read_memory_hardware()
        return self._memory_hardware_cache

    def _sample_memory(self) -> dict:
        values: dict[str, int] = {}
        for line in (_read_text("/proc/meminfo", "") or "").splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.split()
            if not parts:
                continue
            try:
                values[key] = int(parts[0]) * 1024
            except ValueError:
                continue
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", values.get("MemFree", 0))
        cached = values.get("Cached", 0) + values.get("SReclaimable", 0)
        buffers = values.get("Buffers", 0)
        used = max(0, total - available)
        swap_total = values.get("SwapTotal", 0)
        swap_free = values.get("SwapFree", 0)
        return {
            "total": total,
            "used": used,
            "available": available,
            "free": values.get("MemFree", 0),
            "cached": cached,
            "buffers": buffers,
            "percent": round(used / total * 100, 1) if total else 0,
            "swapTotal": swap_total,
            "swapUsed": max(0, swap_total - swap_free),
            "swapPercent": round((swap_total - swap_free) / swap_total * 100, 1)
            if swap_total
            else 0,
            "hardware": self._memory_hardware(),
        }

    # ------------------------------------------------------------------- gpu
    def _nvidia(self, args: list[str], timeout: float = 4.0) -> Optional[str]:
        env = {**os.environ, "LANG": "C", "LC_ALL": "C"}
        try:
            result = subprocess.run(
                ["nvidia-smi", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                check=False,
            )
            if result.returncode == 0:
                return result.stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        return None

    def _sample_gpus(self) -> tuple[list[dict], list[tuple[dict, list[dict]]], Optional[str]]:
        query_fields = (
            "index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
            "fan.speed,power.draw,power.limit,clocks.sm,clocks.mem,utilization.memory,"
            "clocks.max.mem"
        )
        output = self._nvidia([f"--query-gpu={query_fields}", "--format=csv,noheader,nounits"])
        if output is None:
            return [], [], "nvidia-smi 不可用或驱动未加载"
        gpus: list[dict] = []
        uuid_to_gpu: dict[str, dict] = {}
        try:
            for row in csv.reader(io.StringIO(output)):
                if len(row) < 14:
                    continue
                index = int(row[0].strip())
                memory_used = _safe_float(row[4], 0) or 0
                memory_total = _safe_float(row[5], 0) or 0
                name = row[2].strip()
                memory_clock = _safe_float(row[11])
                spec_bus_width, spec_clock, spec_peak = _gpu_spec(name)
                memory_clock_max = _safe_float(row[13]) or spec_clock or memory_clock
                if (
                    memory_clock
                    and memory_clock_max is not None
                    and memory_clock_max < memory_clock
                ):
                    memory_clock_max = memory_clock
                memory_utilization = _round(_safe_float(row[12]), 1)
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
                    "index": index,
                    "uuid": row[1].strip(),
                    "name": name,
                    "utilization": _round(_safe_float(row[3], 0), 0),
                    "memoryUsed": int(memory_used * 1024 * 1024),
                    "memoryTotal": int(memory_total * 1024 * 1024),
                    "memoryPercent": round(memory_used / memory_total * 100, 1)
                    if memory_total
                    else 0,
                    "temperature": _round(_safe_float(row[6]), 1),
                    "fan": _round(_safe_float(row[7]), 0),
                    "power": _round(_safe_float(row[8]), 1),
                    "powerLimit": _round(_safe_float(row[9]), 1),
                    "clock": _round(_safe_float(row[10]), 0),
                    "memoryClock": _round(memory_clock, 0),
                    "memoryClockMax": _round(memory_clock_max, 0),
                    "memoryUtilization": memory_utilization,
                    "memoryBusWidth": bus_width,
                    "memoryBandwidth": memory_bandwidth,
                    "memoryBandwidthEstimated": memory_bandwidth_estimated,
                    "processes": [],
                }
                gpus.append(gpu)
                uuid_to_gpu[gpu["uuid"]] = gpu
        except (ValueError, IndexError) as exc:
            LOGGER.warning("could not parse nvidia-smi gpu output: %s", exc)

        apps_output = self._nvidia(
            [
                "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
                "--format=csv,noheader,nounits",
            ]
        )
        raw_by_uuid: dict[str, list[dict]] = {}
        if apps_output:
            for row in csv.reader(io.StringIO(apps_output)):
                if len(row) < 4:
                    continue
                try:
                    pid = int(row[1].strip())
                except ValueError:
                    continue
                memory_mb = _safe_float(row[3], 0) or 0
                uuid = row[0].strip()
                raw_by_uuid.setdefault(uuid, []).append(
                    {
                        "pid": pid,
                        "name": row[2].strip(),
                        "memory": int(memory_mb * 1024 * 1024),
                    }
                )
        gpu_by_pid: dict[int, list[dict]] = {}
        for gpu in gpus:
            apps = raw_by_uuid.get(gpu["uuid"], [])
            for app in apps:
                gpu_by_pid.setdefault(app["pid"], []).append(
                    {"index": gpu["index"], "usedMemory": app["memory"]}
                )

        result = []
        for gpu in gpus:
            apps = []
            for raw in raw_by_uuid.get(gpu["uuid"], []):
                apps.append({**raw, "index": gpu["index"]})
            result.append((gpu, apps))
        return gpus, result, None

    # --------------------------------------------------------------- process
    def _username(self, uid: int) -> str:
        cached = self._users.get(uid)
        if cached:
            return cached[0]
        try:
            user = pwd.getpwuid(uid)
            name, gid = user.pw_name, user.pw_gid
        except KeyError:
            name, gid = str(uid), uid
        self._users[uid] = (name, gid)
        return name

    def _read_process(self, pid: int, boot_time: float) -> Optional[dict]:
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
                stat = handle.read()
        except OSError:
            return None
        lparen = stat.find("(")
        rparen = stat.rfind(")")
        if lparen < 0 or rparen < lparen:
            return None
        comm = stat[lparen + 1 : rparen]
        fields = stat[rparen + 2 :].split()
        if len(fields) < 22:
            return None
        try:
            state = fields[0]
            ppid = int(fields[1])
            utime = int(fields[11])
            stime = int(fields[12])
            threads = int(fields[17])
            start_ticks = int(fields[19])
            rss_pages = int(fields[21])
        except (ValueError, IndexError):
            return None
        uid = 0
        status = _read_text(f"/proc/{pid}/status", "") or ""
        for line in status.splitlines():
            if line.startswith("Uid:"):
                try:
                    uid = int(line.split()[1])
                except (ValueError, IndexError):
                    uid = 0
                break
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                raw = handle.read(8192)
            args = [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]
        except OSError:
            args = []
        command = " ".join(args).strip() or f"[{comm}]"
        if len(command) > 320:
            command = command[:317] + "..."
        return {
            "pid": pid,
            "ppid": ppid,
            "user": self._username(uid),
            "uid": uid,
            "name": comm[:80],
            "command": command,
            "state": state,
            "threads": threads,
            "rssBytes": rss_pages * PAGE_SIZE,
            "ticks": utime + stime,
            "startedAt": boot_time + start_ticks / CLK_TCK,
            "startTicks": start_ticks,
        }

    def _sample_processes(
        self,
        total_delta: int,
        online_count: int,
        gpu_apps: list[tuple[dict, list[dict]]],
    ) -> tuple[list[dict], dict[int, dict]]:
        try:
            pids = [int(item) for item in os.listdir("/proc") if item.isdigit()]
        except OSError:
            return [], {}
        boot_time = time.time() - self._uptime_seconds()
        memory_total = max(1, self._memory_total())
        user_pages: dict[int, int] = {}
        user_ticks: dict[int, int] = {}
        user_procs: dict[int, int] = {}
        previous: dict[str, int] = {}
        processes: list[dict] = []
        now = time.time()
        for pid in pids:
            raw = self._read_process(pid, boot_time)
            if raw is None:
                continue
            key = f"{pid}:{raw['startTicks']}"
            old_ticks = self._prev_process.get(key)
            delta = max(0, raw["ticks"] - old_ticks) if old_ticks is not None else 0
            previous[key] = raw["ticks"]
            cpu_percent = 0.0
            if total_delta > 0 and delta:
                cpu_percent = min(9999.0, delta / total_delta * online_count * 100)
            rss = raw["rssBytes"]
            process = {
                "pid": pid,
                "ppid": raw["ppid"],
                "user": raw["user"],
                "uid": raw["uid"],
                "name": raw["name"],
                "command": raw["command"],
                "state": raw["state"],
                "threads": raw["threads"],
                "cpu": round(cpu_percent, 1),
                "memory": round(rss / memory_total * 100, 2),
                "rssBytes": rss,
                "startedAt": round(raw["startedAt"], 1),
                "elapsed": round(max(0, now - raw["startedAt"])),
                "gpuMemory": 0,
                "gpuIndexes": [],
            }
            processes.append(process)
            user = raw["uid"]
            user_pages[user] = user_pages.get(user, 0) + rss
            user_ticks[user] = user_ticks.get(user, 0) + delta
            user_procs[user] = user_procs.get(user, 0) + 1
        self._prev_process = previous

        for gpu, apps in gpu_apps:
            for app in apps:
                app["uid"] = 0
        uid_by_pid = {item["pid"]: item["uid"] for item in processes}
        for gpu, apps in gpu_apps:
            for app in apps:
                app["uid"] = uid_by_pid.get(app["pid"], 0)
        proc_by_pid = {item["pid"]: item for item in processes}
        for gpu, apps in gpu_apps:
            for app in apps:
                proc = proc_by_pid.get(app["pid"])
                if proc:
                    app["user"] = proc["user"]
                    proc["gpuMemory"] += app["memory"]
                    proc["gpuIndexes"] = sorted(
                        set(proc["gpuIndexes"]) | {gpu["index"]}
                    )

        processes.sort(key=lambda item: item["cpu"], reverse=True)
        by_memory = sorted(processes, key=lambda item: item["rssBytes"], reverse=True)
        selected: dict[int, dict] = {}
        for item in processes[: self.settings.top_processes]:
            selected[item["pid"]] = item
        for item in by_memory[: max(10, self.settings.top_processes // 4)]:
            selected[item["pid"]] = item
        for gpu, apps in gpu_apps:
            for app in apps:
                item = proc_by_pid.get(app["pid"])
                if item:
                    selected[item["pid"]] = item
        final = sorted(selected.values(), key=lambda item: item["cpu"], reverse=True)

        user_stats = {}
        for uid, rss in user_pages.items():
            cpu = 0.0
            if total_delta > 0:
                cpu = min(9999.0, user_ticks.get(uid, 0) / total_delta * online_count * 100)
            user_stats[uid] = {
                "cpu": round(cpu, 1),
                "memoryBytes": rss,
                "processes": user_procs.get(uid, 0),
            }
        return final, user_stats

    def _memory_total(self) -> int:
        total = 0
        for line in (_read_text("/proc/meminfo", "") or "").splitlines():
            if line.startswith("MemTotal:"):
                try:
                    total = int(line.split()[1]) * 1024
                except (ValueError, IndexError):
                    total = 0
                break
        return total

    # ------------------------------------------------------------- temperature
    def _sample_cpu_temps(self) -> list[dict]:
        cpu_chips = [
            chip
            for chip in self._hwmons
            if chip["name"] in {"k10temp", "zenpower", "coretemp", "cpu_thermal"}
        ]
        result: list[dict] = []
        for index, chip in enumerate(cpu_chips):
            package: Optional[float] = None
            ccds: list[dict] = []
            values: list[float] = []
            for sensor in chip["sensors"]:
                raw = _read_int(sensor["input"], -1)
                if raw < 0:
                    continue
                value = raw / 1000.0
                values.append(value)
                label = sensor["label"]
                if label in {"Tctl", "Package id 0", "Package"} and package is None:
                    package = value
                elif label.lower().startswith("tccd") or label.lower().startswith("core"):
                    ccds.append({"label": label, "value": round(value, 1)})
            if package is None and values:
                package = max(values)
            if package is not None:
                result.append(
                    {
                        "chip": chip["name"],
                        "name": f"CPU {index + 1}",
                        "package": round(package, 1),
                        "max": round(max(values), 1) if values else None,
                        "ccds": ccds,
                    }
                )
        if not result:
            # Fallback for systems exposing package temperatures through thermal zones.
            for path in sorted(
                (os.path.join("/sys/class/thermal", item) for item in os.listdir("/sys/class/thermal"))
                if os.path.isdir("/sys/class/thermal")
                else []
            ):
                if not path.startswith("/sys/class/thermal/thermal_zone"):
                    continue
                zone_type = (_read_text(os.path.join(path, "type"), "") or "").strip()
                if "pkg" not in zone_type.lower() and "cpu" not in zone_type.lower():
                    continue
                raw = _read_int(os.path.join(path, "temp"), -1)
                if raw > 0:
                    result.append(
                        {
                            "chip": zone_type,
                            "name": f"CPU {len(result) + 1}",
                            "package": round(raw / 1000.0, 1),
                            "max": round(raw / 1000.0, 1),
                            "ccds": [],
                        }
                    )
        return result

    # --------------------------------------------------------- disk temperature
    def _sample_disk_temps(self, monotonic_now: float) -> list[dict]:
        if self._disk_temps_at and monotonic_now - self._disk_temps_at < 60:
            return self._disk_temps
        temps = self._sysfs_disk_temps()
        if not temps:
            temps = self._smartctl_disk_temps()
        self._disk_temps = temps
        self._disk_temps_at = monotonic_now
        return temps

    def _sysfs_disk_temps(self) -> list[dict]:
        temps: list[dict] = []
        for chip in self._hwmons:
            if chip["name"] not in {"drivetemp", "nvme"}:
                continue
            sensors = chip.get("sensors") or []
            if not sensors:
                continue
            sensor = sensors[0]
            raw = _read_int(sensor["input"], -1)
            if raw <= 0:
                continue
            value = round(raw / 1000.0, 1)
            if not 0 < value < 150:
                continue
            device_path = os.path.realpath(os.path.join(chip["path"], "device"))
            model = (_read_text(os.path.join(device_path, "model"), "") or "").strip()
            if not model:
                model = (_read_text(os.path.join(chip["path"], "device", "model"), "") or "").strip()
            serial = (_read_text(os.path.join(device_path, "serial"), "") or "").strip()
            temps.append(
                {
                    "model": model,
                    "serial": serial,
                    "temperature": value,
                    "source": "sysfs",
                }
            )
        unique: dict[str, dict] = {}
        for item in temps:
            unique[item["serial"] or item["model"] or str(item["temperature"])] = item
        result = list(unique.values())
        for index, item in enumerate(result):
            label = item["model"] or "磁盘"
            item["name"] = f"硬盘 {index + 1} · {label}"
        return result

    def _smartctl_disk_temps(self) -> list[dict]:
        executable = next(
            (
                path
                for path in ("/usr/sbin/smartctl", "/sbin/smartctl", "/usr/bin/smartctl")
                if os.path.exists(path)
            ),
            None,
        )
        if executable is None:
            return []
        env = {
            **os.environ,
            "LANG": "C",
            "LC_ALL": "C",
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        }
        try:
            scan = subprocess.run(
                [executable, "--scan-open"],
                capture_output=True,
                text=True,
                timeout=8,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        targets: list[tuple[str, Optional[str]]] = []
        for line in scan.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if not parts:
                continue
            device = parts[0]
            device_type = None
            if "-d" in parts:
                position = parts.index("-d")
                if position + 1 < len(parts):
                    device_type = parts[position + 1]
            targets.append((device, device_type))
        results: list[dict] = []
        seen: set[str] = set()
        for device, device_type in targets:
            command = [executable, "-i", "-A"]
            if device_type:
                command.extend(["-d", device_type])
            command.append(device)
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=6,
                    env=env,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            text = result.stdout or ""
            temperature = _smartctl_temperature(text)
            if temperature is None:
                continue
            model = _smartctl_text_field(
                text, ("Device Model", "Model Number", "Product", "Vendor")
            )
            serial = _smartctl_text_field(text, ("Serial Number", "Serial number"))
            key = serial or f"{device}|{device_type or ''}"
            if key in seen:
                continue
            seen.add(key)
            results.append(
                {
                    "model": model or os.path.basename(device),
                    "serial": serial,
                    "temperature": temperature,
                    "source": "smartctl",
                }
            )
        results.sort(key=lambda item: (item["model"], item["serial"]))
        for index, item in enumerate(results):
            label = item["model"] or "磁盘"
            item["name"] = f"硬盘 {index + 1} · {label}"
        return results

    # ------------------------------------------------------------------ disks
    def _cpu_list_disk_skip(self, device: str, mount: str, fstype: str) -> bool:
        excluded_types = {
            "proc",
            "sysfs",
            "devtmpfs",
            "devpts",
            "tmpfs",
            "cgroup",
            "cgroup2",
            "overlay",
            "squashfs",
            "ramfs",
            "autofs",
            "debugfs",
            "tracefs",
            "securityfs",
            "pstore",
            "bpf",
            "configfs",
            "fusectl",
            "hugetlbfs",
            "mqueue",
            "efivarfs",
            "binfmt_misc",
            "rpc_pipefs",
            "nsfs",
            "fuse.gvfsd-fuse",
        }
        return fstype in excluded_types or mount.startswith("/snap/")

    def _discover_mounts(self) -> list[tuple[str, str, str]]:
        mounts: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for line in (_read_text("/proc/mounts", "") or "").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            device, mount, fstype = parts[0], parts[1], parts[2]
            mount = re.sub(
                r"\\([0-7]{3})",
                lambda match: chr(int(match.group(1), 8)),
                mount,
            )
            if self._cpu_list_disk_skip(device, mount, fstype):
                continue
            if mount.startswith("/var/lib/docker") or mount.startswith("/var/snap"):
                continue
            if mount in seen:
                continue
            if not os.path.ismount(mount):
                continue
            if mount != "/" and fstype not in {
                "ext4",
                "xfs",
                "btrfs",
                "zfs",
                "f2fs",
                "vfat",
                "fuseblk",
                "ntfs3",
            }:
                continue
            seen.add(mount)
            mounts.append((device, mount, fstype))
        return mounts

    def _sample_disks(self, monotonic_now: float) -> list[dict]:
        if self._disks and monotonic_now - self._disks_at < 20:
            return self._disks
        disks: list[dict] = []
        for device, mount, fstype in self._discover_mounts():
            try:
                stats = os.statvfs(mount)
            except OSError:
                continue
            total = stats.f_blocks * stats.f_frsize
            if total <= 0:
                continue
            free = stats.f_bfree * stats.f_frsize
            available = stats.f_bavail * stats.f_frsize
            used = max(0, total - free)
            percent = used / total * 100 if total else 0
            disks.append(
                {
                    "device": device,
                    "mount": mount,
                    "fstype": fstype,
                    "total": total,
                    "used": used,
                    "free": available,
                    "percent": round(percent, 1),
                }
            )
        disks.sort(key=lambda item: (item["mount"] != "/", -item["total"]))
        if disks:
            self._disks = disks
            self._disks_at = monotonic_now
        return self._disks

    # ----------------------------------------------------------------- power
    def _sample_power(self, monotonic_now: float) -> dict:
        if self._power_cache is not None and monotonic_now - self._power_at < 5.0:
            return self._power_cache
        self._power_at = monotonic_now
        command = ["ipmitool", "dcmi", "power", "reading"]
        if os.geteuid() != 0:
            command = ["sudo", "-n", *command]
        env = {**os.environ, "LANG": "C", "LC_ALL": "C"}
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=4.0,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._power_cache = {"available": False, "error": str(exc)[:160]}
            return self._power_cache
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().replace("\n", " ")[:160]
            self._power_cache = {
                "available": False,
                "error": detail or "ipmitool 执行失败",
            }
            return self._power_cache
        parsed = _parse_ipmi_power(result.stdout or "")
        if parsed is None:
            self._power_cache = {"available": False, "error": "无法解析 IPMI 功耗输出"}
            return self._power_cache
        self._power_cache = parsed
        return parsed

    # ---------------------------------------------------------------- network
    def _sample_network(self, monotonic_now: float) -> dict:
        interfaces: list[dict] = []
        total_rx = 0
        total_tx = 0
        for line in (_read_text("/proc/net/dev", "") or "").splitlines()[2:]:
            if ":" not in line:
                continue
            name, data = line.split(":", 1)
            name = name.strip()
            if name == "lo":
                continue
            fields = data.split()
            try:
                rx, tx = int(fields[0]), int(fields[8])
            except (ValueError, IndexError):
                continue
            if name.startswith(("veth", "docker", "br-", "virbr", "tun", "tap")):
                continue
            total_rx += rx
            total_tx += tx
            interfaces.append({"name": name, "rx": rx, "tx": tx})
        rx_rate = 0.0
        tx_rate = 0.0
        if self._prev_net:
            prev_time, prev_rx, prev_tx = self._prev_net
            elapsed = max(0.001, monotonic_now - prev_time)
            rx_rate = max(0.0, (total_rx - prev_rx) / elapsed)
            tx_rate = max(0.0, (total_tx - prev_tx) / elapsed)
        self._prev_net = (monotonic_now, total_rx, total_tx)
        return {
            "rxBytes": total_rx,
            "txBytes": total_tx,
            "rxBytesPerSecond": round(rx_rate),
            "txBytesPerSecond": round(tx_rate),
            "interfaces": len(interfaces),
        }

    # ------------------------------------------------------------------- misc
    def _uptime_seconds(self) -> float:
        text = _read_text("/proc/uptime", "0") or "0"
        try:
            return max(0.0, float(text.split()[0]))
        except (ValueError, IndexError):
            return 0.0