"""Slurm job queue monitoring and cancellation."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

LOGGER = logging.getLogger("nexus.slurm")

JOB_ID_RE = re.compile(r"^[0-9]{1,10}(?:_[0-9]{1,10})?$")
MAX_JOBS = 600
COMMAND_TIMEOUT = 5.0
CACHE_SECONDS = 4.0

ONLINE_STATES = {
    "idle",
    "mixed",
    "allocated",
    "completing",
    "reserved",
    "powered",
    "powering_up",
}

STATE_RANK = {
    "RUNNING": 0,
    "CONFIGURING": 1,
    "COMPLETING": 2,
    "PENDING": 3,
    "SUSPENDED": 4,
    "STOPPED": 5,
}


class SlurmError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class SlurmMonitor:
    """Collects queue state on demand with a short cache."""

    def __init__(self, cache_seconds: float = CACHE_SECONDS) -> None:
        self.cache_seconds = cache_seconds
        self._cache: Optional[dict[str, Any]] = None
        self._cached_at = 0.0
        self._cache_lock = threading.Lock()
        self._collect_lock = threading.Lock()
        self._env = os.environ.copy()
        self._env.update({"LC_ALL": "C", "LANG": "C"})

    def snapshot(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._cache_lock:
            if (
                not force
                and self._cache is not None
                and now - self._cached_at < self.cache_seconds
            ):
                return self._cache
        with self._collect_lock:
            with self._cache_lock:
                now = time.monotonic()
                if (
                    not force
                    and self._cache is not None
                    and now - self._cached_at < self.cache_seconds
                ):
                    return self._cache
            data = self._collect()
            with self._cache_lock:
                self._cache = data
                self._cached_at = time.monotonic()
            return data

    def invalidate(self) -> None:
        with self._cache_lock:
            self._cache = None
            self._cached_at = 0.0

    def cancel(self, job_id: object) -> dict[str, str]:
        if not isinstance(job_id, str):
            raise SlurmError(400, "任务 ID 无效")
        jid = job_id.strip()
        if not JOB_ID_RE.fullmatch(jid):
            raise SlurmError(400, "任务 ID 格式无效")
        command = self._find("scancel")
        if command is None:
            raise SlurmError(503, "未检测到 Slurm scancel 命令")
        squeue = self._find("squeue")
        if squeue is not None:
            try:
                check = self._run([squeue, "-h", "-j", jid, "-o", "%T"])
            except subprocess.TimeoutExpired:
                raise SlurmError(504, "Slurm 队列查询超时，请稍后重试") from None
            except OSError:
                raise SlurmError(503, "无法查询 Slurm 队列") from None
            if check.returncode != 0:
                message = self._first_line(check.stderr or check.stdout).lower()
                if any(
                    hint in message
                    for hint in ("invalid job id", "job not found", "unknown job")
                ):
                    raise SlurmError(404, "任务不存在或已经结束")
                raise SlurmError(502, "Slurm 队列查询失败，无法取消任务")
            if not check.stdout.strip():
                raise SlurmError(404, "任务不存在或已经结束")
        try:
            proc = self._run([command, jid], timeout=8.0)
        except subprocess.TimeoutExpired:
            raise SlurmError(504, "取消任务超时，请稍后刷新确认") from None
        except OSError as exc:
            LOGGER.warning("scancel failed to start: %s", exc)
            raise SlurmError(503, "无法执行 scancel 命令") from None
        if proc.returncode != 0:
            message = self._first_line(proc.stderr or proc.stdout) or "未知错误"
            if "invalid job id" in message.lower():
                raise SlurmError(404, "任务不存在或已经结束")
            raise SlurmError(502, f"取消任务失败：{message}")
        self.invalidate()
        return {"jobId": jid, "message": f"已提交取消请求：任务 {jid}"}

    # ---------------------------------------------------------------- collect
    def _collect(self) -> dict[str, Any]:
        squeue = self._find("squeue")
        sinfo = self._find("sinfo")
        if squeue is None or sinfo is None:
            return self._unavailable("未检测到 Slurm 命令（squeue / sinfo）")

        try:
            node_proc = self._run(
                [sinfo, "-N", "-h", "-o", "%N|%C|%t|%P"]
            )
        except subprocess.TimeoutExpired:
            return self._unavailable("Slurm 控制器响应超时")
        except OSError as exc:
            LOGGER.warning("sinfo failed: %s", exc)
            return self._unavailable("无法执行 sinfo 命令")
        if node_proc.returncode != 0:
            LOGGER.debug("sinfo error: %s", self._first_line(node_proc.stderr))
            return self._unavailable("Slurm 控制器无响应")

        try:
            job_proc = self._run(
                [
                    squeue,
                    "-a",
                    "-h",
                    "-o",
                    "%i|%P|%u|%T|%M|%D|%C|%R|%j",
                ]
            )
        except subprocess.TimeoutExpired:
            return self._unavailable("Slurm 队列查询超时")
        except OSError as exc:
            LOGGER.warning("squeue failed: %s", exc)
            return self._unavailable("无法执行 squeue 命令")
        if job_proc.returncode != 0:
            LOGGER.debug("squeue error: %s", self._first_line(job_proc.stderr))
            return self._unavailable("Slurm 队列查询失败")

        nodes = self._parse_nodes(node_proc.stdout)
        jobs, job_count, running, pending = self._parse_jobs(job_proc.stdout)
        return {
            "available": True,
            "reason": "",
            "generatedAt": int(time.time()),
            "summary": {
                "running": running,
                "pending": pending,
                "other": max(0, job_count - running - pending),
                "idleCpus": nodes["idleCpus"],
                "allocatedCpus": nodes["allocatedCpus"],
                "totalCpus": nodes["totalCpus"],
                "nodes": nodes["nodes"],
                "nodesOnline": nodes["nodesOnline"],
            },
            "jobCount": job_count,
            "truncated": job_count > len(jobs),
            "jobs": jobs,
        }

    def _unavailable(self, reason: str) -> dict[str, Any]:
        return {
            "available": False,
            "reason": reason,
            "generatedAt": int(time.time()),
            "summary": {
                "running": 0,
                "pending": 0,
                "other": 0,
                "idleCpus": 0,
                "allocatedCpus": 0,
                "totalCpus": 0,
                "nodes": 0,
                "nodesOnline": 0,
            },
            "jobCount": 0,
            "truncated": False,
            "jobs": [],
        }

    def _parse_nodes(self, output: str) -> dict[str, int]:
        seen: dict[str, tuple[int, int, int, str]] = {}
        for line in output.splitlines():
            parts = line.strip().split("|")
            if len(parts) < 4:
                continue
            name, cores, state, partition = parts[0], parts[1], parts[2], parts[3]
            try:
                allocated, idle, _other, total = (int(value) for value in cores.split("/"))
            except ValueError:
                continue
            key = name.strip()
            if not key:
                continue
            # A node can appear once per partition; keep the largest total.
            previous = seen.get(key)
            if previous is None or total > previous[2]:
                seen[key] = (allocated, idle, total, state.strip())
        allocated_cpus = 0
        idle_cpus = 0
        total_cpus = 0
        online = 0
        for allocated, idle, total, state in seen.values():
            allocated_cpus += allocated
            idle_cpus += idle
            total_cpus += total
            if self._node_online(state):
                online += 1
        return {
            "allocatedCpus": allocated_cpus,
            "idleCpus": idle_cpus,
            "totalCpus": total_cpus,
            "nodes": len(seen),
            "nodesOnline": online,
        }

    @staticmethod
    def _node_online(state: str) -> bool:
        base = re.sub(r"[^a-z_]", "", state.lower())
        if base in ONLINE_STATES:
            return True
        if base in {"", "unknown", "unk"}:
            return False
        return not (
            base.startswith("down")
            or base.startswith("drain")
            or base.startswith("fail")
            or base.startswith("inv")
            or base.startswith("maint")
            or base.startswith("power")
        )

    def _parse_jobs(self, output: str) -> tuple[list[dict[str, Any]], int, int, int]:
        jobs: list[dict[str, Any]] = []
        running = 0
        pending = 0
        total = 0
        for line in output.splitlines():
            parts = line.strip().split("|", 8)
            if len(parts) < 9:
                continue
            job_id, partition, user, state, elapsed, nodes, cpus, where, name = parts
            job_id = job_id.strip()
            if not job_id:
                continue
            state = state.strip().upper()
            total += 1
            if state == "RUNNING":
                running += 1
            elif state == "PENDING":
                pending += 1
            if len(jobs) >= MAX_JOBS:
                continue
            try:
                node_count = int(nodes)
            except ValueError:
                node_count = 0
            try:
                cpu_count = int(cpus)
            except ValueError:
                cpu_count = 0
            jobs.append(
                {
                    "id": job_id,
                    "name": name.strip() or "(未命名)",
                    "user": user.strip(),
                    "partition": partition.strip(),
                    "state": state,
                    "elapsed": elapsed.strip(),
                    "nodes": node_count,
                    "cpus": cpu_count,
                    "where": where.strip(),
                }
            )
        jobs.sort(key=lambda job: (STATE_RANK.get(job["state"], 9), -self._id_value(job["id"])))
        return jobs, total, running, pending

    @staticmethod
    def _id_value(job_id: str) -> int:
        head = job_id.split("_", 1)[0]
        try:
            return int(head)
        except ValueError:
            return 0

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _first_line(value: Optional[str]) -> str:
        if not value:
            return ""
        for line in value.splitlines():
            text = line.strip()
            if text:
                return text[:180]
        return ""

    @staticmethod
    def _find(name: str) -> Optional[str]:
        for base in ("/usr/bin", "/usr/local/bin", "/usr/sbin", "/sbin", "/bin"):
            candidate = Path(base) / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        found = shutil.which(name)
        return found if found else None

    def _run(
        self, argv: list[str], timeout: float = COMMAND_TIMEOUT
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=self._env,
            check=False,
        )
