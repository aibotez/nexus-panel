#!/usr/bin/env python3
"""Distributed parameter-sweep coordinator for NEXUS cluster nodes.

Runs a parameter sweep locally, optionally handing a share to remote NEXUS
agents (deployed with remote_agent.py). It probes each configured node, submits
its share, tracks progress, copies selected output files back, and takes over
unfinished cases when a node disappears. If a node returns during takeover,
finished remote results are adopted and the running local duplicates are
cancelled.

Usage example (adapt --input-file / --outputs / --command to your solver):

    python3 distributed_sweep.py \
        --template /data/case \
        --input-file input.dat \
        --values 6,8,10,12 \
        --outputs "result.dat,post/*.txt" \
        --command "mpirun -np 2 ffw2d" \
        --local-slots 0

The remote/fleet configuration is read by default from the shared,
world-readable NEXUS panel file:
    /etc/nexus/remotes.json
(override with --config). Only nodes with enabled=true participate, and only
when the panel's global "远端计算参与" switch (compute_enabled) is on. If the
switch is off, or no node is reachable, every case runs on this machine.

Local/remote placement
----------------------
--local-slots controls where cases run:
    omitted   local joins the pool (1 concurrent case by default) plus all
              enabled nodes; cases are split evenly by node count
    N > 0     local joins with N concurrent cases plus all enabled nodes;
              cases are split by concurrency weight
    0         no initial local share; every case goes to the remote nodes
    -1        all cases run locally (same as --local-only)

If every remote is unavailable, the local node takes over after the network
wait described below.

Offline takeover wait
---------------------
When the local share finishes (or immediately when --local-slots=0), an
offline node gets a grace period to come back before its unfinished cases are
run locally. The default comes from the panel setting net_wait_minutes in
/etc/nexus/remotes.json. Use --netdelay MINUTES to override it for one run;
0 takes over immediately. A node that returns during the wait is polled and
submitted as usual.

Parameter handling
------------------
By default the script rewrites one line of the solver input file per case:

    turb_m_mode = <value>

Recognised spellings are `key = value`, `key: value` and `key value`. For a
different syntax, edit update_parameter_text() below (the function receives the
whole input file as text and returns the rewritten text).

Outputs
-------
--outputs is a comma-separated list of glob patterns relative to each case
directory. All matching files are downloaded from the remote agent (as one
tar.gz per case) and extracted into the local case directory. When the run
ends, matching files from completed cases are also copied into the directory
where the script was launched; inputs, logs and other files are not copied.
Every case lives in its own directory under the run directory, so results never
overwrite each other:

    <workdir>/cases/case-0000/...
    <workdir>/cases/case-0001/...

Remote upload selection
-----------------------
By default every file in --template is uploaded to each remote node. Use
--send-file PATTERN (repeatable or comma-separated) to upload only matching
files; patterns are relative to --template and may be a file, directory or
glob. The input deck is always added automatically. Filtering only affects
remote uploads; local cases still use the complete template.

Runtime stats
-------------
summary.json and coordinator.log record each case's start/finish timestamps and
duration, aggregate time per server (local plus each remote), and the total wall
time of the whole run.

Long-running interruptions are handled: SIGINT/SIGTERM terminates local
processes and asks remote agents to stop their remaining cases.
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

DEFAULT_CONFIG = Path("/etc/nexus/remotes.json")
DEFAULT_LOCAL_WORKERS = 1
DEFAULT_NET_WAIT_MINUTES = 5.0
MAX_NET_WAIT_MINUTES = 1440.0
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
TERMINAL_JOB_STATES = {"completed", "partial", "canceled", "interrupted"}
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


class CoordinatorError(RuntimeError):
    pass


class AgentError(RuntimeError):
    pass


class AgentOffline(AgentError):
    pass


# --------------------------------------------------------------------------- io
@dataclass
class RemoteSpec:
    id: str
    label: str
    url: str
    token: str
    slots: int


@dataclass
class RemoteRuntime:
    spec: RemoteSpec
    online: bool = False
    online_checked: bool = False
    failures: int = 0
    job_id: Optional[str] = None
    terminal: bool = False
    abandoned: bool = False
    rescue: bool = False
    detail: dict = field(default_factory=dict)
    cases: list["Case"] = field(default_factory=list)
    effective_slots: int = 1
    last_progress_at: float = 0.0
    last_signature: str = ""
    last_error: str = ""
    next_submit_at: float = 0.0
    perm_failed: bool = False
    retry_only: bool = False
    job_suffix: str = ""
    rescue_wait_until: float = 0.0

    @property
    def label(self) -> str:
        return self.spec.label


@dataclass
class Case:
    index: int
    case_id: str
    value: str
    state: str = "pending"
    origin: str = "pending"
    error: Optional[str] = None
    duration: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    process: Optional[subprocess.Popen] = field(default=None, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    adopting: bool = False
    download_failures: int = 0
    force_rescue: bool = False
    remote_retry: bool = False
    path: Optional[Path] = field(default=None, repr=False)

    @property
    def dir(self) -> Path:
        if self.path is None:
            raise RuntimeError("case directory not initialized")
        return self.path


class AgentClient:
    def __init__(self, spec: RemoteSpec, timeout: float = 4.0) -> None:
        self.spec = spec
        self.base = spec.url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        data = None
        headers = {"X-Agent-Token": self.spec.token, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES)
        except HTTPError as exc:
            message = f"代理返回 HTTP {exc.code}"
            try:
                parsed = json.loads(exc.read().decode("utf-8"))
                if isinstance(parsed, dict) and parsed.get("error"):
                    message = str(parsed["error"])
            except (OSError, ValueError, UnicodeDecodeError):
                pass
            if exc.code == 401:
                message = "代理令牌无效（请对比 B 端 --token）"
            raise AgentError(message) from exc
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise AgentOffline(f"无法连接 {self.spec.url}：{reason}") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AgentError("代理返回了无效 JSON") from exc
        if not isinstance(payload, dict):
            raise AgentError("代理返回格式无效")
        if payload.get("ok") is False:
            raise AgentError(str(payload.get("error") or "代理拒绝了请求"))
        return payload

    def metrics(self, timeout: float = 4.0) -> dict:
        return self._request("GET", "/api/metrics", timeout=timeout)

    def submit(self, body: dict, timeout: float = 120.0) -> dict:
        return self._request("POST", "/api/jobs", body, timeout=timeout)

    def job(self, job_id: str, timeout: float = 6.0) -> dict:
        payload = self._request("GET", f"/api/jobs/{quote(job_id)}", timeout=timeout)
        detail = payload.get("job")
        if not isinstance(detail, dict):
            raise AgentError("代理未返回作业详情")
        return detail

    def cancel(self, job_id: str, scope: str = "all") -> dict:
        return self._request(
            "POST", f"/api/jobs/{quote(job_id)}/cancel", {"scope": scope}, timeout=10.0
        )

    def download_case(self, job_id: str, case_id: str, target: Path, limit: int) -> None:
        url = (
            f"{self.base}/api/jobs/{quote(job_id)}/cases/{quote(case_id)}/outputs"
        )
        request = Request(url, headers={"X-Agent-Token": self.spec.token})
        try:
            with urlopen(request, timeout=300.0) as response:
                length = response.headers.get("Content-Length")
                if length and int(length) > limit:
                    raise AgentError(f"输出包超过下载上限（{int(length)} 字节）")
                received = 0
                with target.open("wb") as handle:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > limit:
                            raise AgentError("输出包超过下载上限")
                        handle.write(chunk)
        except HTTPError as exc:
            raise AgentError(f"下载输出失败：HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            if isinstance(exc, AgentError):
                raise
            raise AgentOffline(f"下载输出失败：{exc}") from exc


def load_remotes(path: Path) -> tuple[bool, list[RemoteSpec], float]:
    if not path.exists():
        return False, [], DEFAULT_NET_WAIT_MINUTES
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CoordinatorError(f"无法读取远端配置 {path}：{exc}") from exc
    if not isinstance(payload, dict):
        raise CoordinatorError(f"远端配置格式无效：{path}")
    enabled = payload.get("compute_enabled") is True
    try:
        net_wait_minutes = float(
            payload.get("net_wait_minutes", DEFAULT_NET_WAIT_MINUTES)
        )
    except (TypeError, ValueError):
        net_wait_minutes = DEFAULT_NET_WAIT_MINUTES
    net_wait_minutes = max(0.0, min(MAX_NET_WAIT_MINUTES, net_wait_minutes))
    servers: list[RemoteSpec] = []
    for entry in payload.get("servers") or []:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        url = str(entry.get("url") or "").rstrip("/")
        token = str(entry.get("token") or "")
        if not url or not token:
            continue
        try:
            slots = max(1, min(32, int(entry.get("slots") or 2)))
        except (TypeError, ValueError):
            slots = 2
        servers.append(
            RemoteSpec(
                id=str(entry.get("id") or uuid.uuid4().hex[:10]),
                label=str(entry.get("label") or "远端节点")[:40],
                url=url,
                token=token,
                slots=slots,
            )
        )
    return enabled, servers, net_wait_minutes


# ---------------------------------------------------------------- params/cases
def parse_values(raw_values: str, values_file: Optional[Path]) -> list[str]:
    tokens: list[str] = []
    if raw_values:
        tokens.extend(part for part in re.split(r"[,\s]+", raw_values) if part)
    if values_file:
        if not values_file.is_file():
            raise CoordinatorError(f"参数列表文件不存在：{values_file}")
        for line in values_file.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                tokens.extend(part for part in re.split(r"[,\s]+", line) if part)
    tokens = [token for token in tokens if token]
    if not tokens:
        raise CoordinatorError("没有可运行的参数值，请使用 --values 或 --values-file")
    values: list[str] = []
    for token in tokens:
        expanded = _expand_token(token)
        if not expanded:
            raise CoordinatorError(
                f"参数范围没有取值：{token}（格式为 起点:步长:终点，方向要一致）"
            )
        values.extend(expanded)
    return values


def _expand_token(token: str) -> list[str]:
    if ":" not in token:
        return [token]
    parts = token.split(":")
    if len(parts) not in (2, 3):
        return [token]
    try:
        numbers = [float(part) for part in parts]
        integers = all(part.strip().lstrip("+-").isdigit() for part in parts)
    except ValueError:
        return [token]
    start = numbers[0]
    if len(numbers) == 2:
        stop = numbers[1]
        step = 1 if stop >= start else -1
    else:
        step = numbers[1]
        stop = numbers[2]
    if step == 0:
        raise CoordinatorError(f"参数范围步长不能为 0：{token}")
    if (stop - start) * step < 0:
        return []
    count = int(abs((stop - start) / step)) + 1
    if count > 100000:
        raise CoordinatorError(f"参数范围过大：{token}")
    if integers:
        values = [str(int(start + step * index)) for index in range(count)]
    else:
        values = [format(start + step * index, ".12g") for index in range(count)]
    return values


def update_parameter_text(text: str, key: str, value: str, separator: str = " ") -> str:
    """Rewrite one KEY assignment in the solver input deck.

    Supports `key = value`, `key: value` and `key value`, keeping inline
    comments that start with # or !. Edit this function if the deck uses a
    different syntax.
    """
    patterns = (
        re.compile(rf"^([ \t]*{re.escape(key)}[ \t]*(?:=|:)[ \t]*)([^\r\n]*)$", re.I | re.M),
        re.compile(rf"^([ \t]*{re.escape(key)}[ \t]+)([^\r\n]*)$", re.I | re.M),
    )
    for pattern in patterns:
        match = pattern.search(text)
        if not match:
            continue
        prefix, rest = match.group(1), match.group(2)
        comment = ""
        comment_match = re.search(r"[ \t]*([#!].*)$", rest)
        if comment_match:
            comment = "  " + comment_match.group(1)
        replacement = f"{prefix}{value}{comment}"
        return text[: match.start()] + replacement + text[match.end() :]
    raise CoordinatorError(f"输入文件中未找到参数“{key}”")


def load_template(
    root: Path, excludes: list[str], workdir: Path
) -> tuple[dict[str, bytes], dict[str, int]]:
    if not root.is_dir():
        raise CoordinatorError(f"模板目录不存在：{root}")
    workdir_resolved = workdir.resolve()
    files: dict[str, bytes] = {}
    modes: dict[str, int] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            resolved = path.resolve()
            resolved.relative_to(workdir_resolved)
            continue
        except (ValueError, OSError):
            pass
        relative = path.relative_to(root).as_posix()
        parts = relative.split("/")
        if any(
            part in {".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "distributed-results"}
            for part in parts
        ):
            continue
        if any(fnmatch.fnmatch(relative, pattern) for pattern in excludes):
            continue
        try:
            files[relative] = path.read_bytes()
            modes[relative] = path.stat().st_mode & 0o777
        except OSError as exc:
            raise CoordinatorError(f"无法读取模板文件 {relative}：{exc}") from exc
    if not files:
        raise CoordinatorError("模板目录中没有可上传的文件")
    return files, modes


def output_files(case_dir: Path, patterns: list[str]) -> list[Path]:
    matches: dict[str, Path] = {}
    for pattern in patterns:
        for raw in glob.glob(str(case_dir / pattern), recursive=True):
            path = Path(raw)
            if not path.is_file():
                continue
            try:
                relative = path.relative_to(case_dir).as_posix()
            except ValueError:
                continue
            matches[relative] = path
    return [matches[key] for key in sorted(matches)]


def outputs_present(case_dir: Path, patterns: list[str]) -> bool:
    return bool(output_files(case_dir, patterns))


def safe_patterns(patterns: list[str], label: str = "输出") -> list[str]:
    for pattern in patterns:
        path = Path(pattern)
        if path.is_absolute() or ".." in path.parts:
            raise CoordinatorError(f"{label}模式必须是相对路径：{pattern}")
    return patterns


def format_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 10:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_time(value: float) -> Optional[str]:
    if not value:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


# -------------------------------------------------------------------- logging
class RunLog:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.handle = None
        if path:
            self._open(path)

    def _open(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = path.open("a", encoding="utf-8")
        self.path = path

    def attach(self, path: Path) -> None:
        with self.lock:
            if self.handle:
                self.handle.close()
                self.handle = None
            self._open(path)

    def write(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {message}"
        with self.lock:
            print(line, flush=True)
            if self.handle:
                self.handle.write(line + "\n")
                self.handle.flush()

    def close(self) -> None:
        if self.handle:
            self.handle.close()
            self.handle = None


# ---------------------------------------------------------------- coordinator
class Coordinator:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        raw_local_slots = args.local_slots
        if raw_local_slots is not None and raw_local_slots < -1:
            raise CoordinatorError("--local-slots 只能是 -1、0 或正整数")
        if raw_local_slots in (None, -1):
            local_slots = DEFAULT_LOCAL_WORKERS
        else:
            local_slots = int(raw_local_slots)
        self.local_only = bool(args.local_only) or raw_local_slots == -1
        self.local_workers = local_slots if local_slots > 0 else DEFAULT_LOCAL_WORKERS
        # local_weight=0 keeps the local node out of the initial allocation;
        # it can still take over failed remote cases with local_workers threads.
        self.local_weight = 0 if local_slots == 0 and not self.local_only else self.local_workers
        # Omitted --local-slots means an even split across nodes, not by slots.
        self.equal_split = raw_local_slots is None and not self.local_only
        self.net_wait_seconds = 0.0
        self.workdir = Path(args.workdir).resolve()
        self.log = RunLog()
        self.cases: list[Case] = []
        self.remotes: list[RemoteRuntime] = []
        self.local_pool: Optional[ThreadPoolExecutor] = None
        self.local_futures: dict[str, Future] = {}
        self.stop = threading.Event()
        self.rescue_started = False
        self.local_initial: list[Case] = []
        self.local_failure_event = threading.Event()
        self.retry_serial = 0
        self.local_offload_warned = False
        self.output_root = Path.cwd().resolve()
        self.output_count = 0
        self.output_copy_failed = False
        self.command = shlex.split(args.command)
        self.outputs = safe_patterns([item.strip() for item in args.outputs.split(",") if item.strip()])
        if not self.command:
            raise CoordinatorError("--command 不能为空")
        if not self.outputs:
            raise CoordinatorError("--outputs 不能为空")
        self.env = {}
        for entry in args.env:
            key, sep, value = entry.partition("=")
            if not sep or not key:
                raise CoordinatorError(f"--env 格式应为 KEY=VALUE：{entry}")
            self.env[key] = value
        self.template_root = Path(args.template).resolve()
        self.template_files: dict[str, bytes] = {}
        self.template_modes: dict[str, int] = {}
        self.send_patterns = safe_patterns(
            [
                part.strip()
                for entry in (args.send_file or [])
                for part in str(entry).split(",")
                if part.strip()
            ],
            "发送文件",
        )
        self.send_files: dict[str, bytes] = {}
        self.run_started = 0.0
        self.run_finished = 0.0
        self.base64_cache: dict[str, str] = {}
        self.input_relative = Path(args.input_file).as_posix() if args.input_file else ""
        self.input_encoding = "utf-8"
        self.input_text = ""
        self.run_stamp = time.strftime("%Y%m%d-%H%M%S")
        self.exit_code = 0

    # ------------------------------------------------------------- lifecycle
    def prepare(self) -> None:
        if self.workdir.exists() and any(self.workdir.iterdir()):
            raise CoordinatorError(f"运行目录已存在且不为空：{self.workdir}")
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.log.attach(self.workdir / "coordinator.log")
        self.template_files, self.template_modes = load_template(
            self.template_root, self.args.exclude, self.workdir
        )
        if self.input_relative:
            if self.input_relative not in self.template_files:
                raise CoordinatorError(f"模板中不存在输入文件：{self.input_relative}")
            raw = self.template_files[self.input_relative]
            try:
                self.input_text = raw.decode("utf-8")
            except UnicodeDecodeError:
                self.input_encoding = "latin-1"
                self.input_text = raw.decode("latin-1")
            # Fail fast when the parameter key is absent.
            update_parameter_text(self.input_text, self.args.key, "0")
        self.select_send_files()

        values = parse_values(self.args.values, Path(self.args.values_file) if self.args.values_file else None)
        for index, value in enumerate(values):
            case = Case(
                index=index,
                case_id=f"case-{index:04d}",
                value=value,
                path=self.workdir / "cases" / f"case-{index:04d}",
            )
            self.cases.append(case)
        if self.input_relative:
            self.log.write(f"输入文件：{self.input_relative}，参数 {self.args.key}")
        else:
            self.log.write(
                "不修改模板文件；每个用例通过 "
                "NEXUS_CASE_KEY / NEXUS_CASE_VALUE 传递参数"
            )
        self.log.write(
            f"准备完成：{len(self.cases)} 个用例，模板 {self.template_root}，输出 {self.outputs}"
        )

    def select_send_files(self) -> None:
        if not self.send_patterns:
            self.send_files = dict(self.template_files)
            self.log.write(f"发送到远端：模板全部 {len(self.send_files)} 个文件")
            return
        selected: dict[str, bytes] = {}
        missing: list[str] = []
        for raw_pattern in self.send_patterns:
            pattern = raw_pattern[2:] if raw_pattern.startswith("./") else raw_pattern
            pattern = pattern.rstrip("/")
            matched = False
            for relative, content in self.template_files.items():
                if relative == pattern or relative.startswith(pattern + "/") or fnmatch.fnmatch(relative, pattern):
                    selected[relative] = content
                    matched = True
            if not matched:
                missing.append(raw_pattern)
        if missing:
            raise CoordinatorError("--send-file 未匹配到模板文件：" + ", ".join(missing))
        if self.input_relative and self.input_relative not in selected:
            selected[self.input_relative] = self.template_files[self.input_relative]
            self.log.write(f"--send-file 未包含输入文件，已自动加入：{self.input_relative}")
        total = sum(len(content) for content in selected.values())
        self.send_files = selected
        self.log.write(
            f"发送到远端：筛选出 {len(selected)}/{len(self.template_files)} 个文件"
            f"（{total / 1024 / 1024:.2f} MB）；本机用例仍使用完整模板"
        )

    def load_remote_state(self) -> None:
        enabled, specs, config_wait = load_remotes(Path(self.args.config))
        override = getattr(self.args, "netdelay", None)
        minutes = config_wait if override is None else max(0.0, float(override))
        self.net_wait_seconds = minutes * 60.0
        if override is None:
            self.log.write(
                f"离线接管等待 {minutes:g} 分钟（来自 {self.args.config} 的 net_wait_minutes）"
            )
        else:
            self.log.write(f"离线接管等待 {minutes:g} 分钟（命令行 --netdelay 覆盖配置）")
        if self.local_only or not enabled:
            reason = "--local-only / --local-slots -1" if self.local_only else "远端计算开关已关闭"
            self.log.write(f"{reason}：全部用例在本机执行")
            specs = []
        for spec in specs:
            client = AgentClient(spec, timeout=self.args.probe_timeout)
            runtime = RemoteRuntime(spec=spec, effective_slots=spec.slots)
            try:
                metrics = client.metrics(timeout=self.args.probe_timeout)
                runtime.online = True
                runtime.online_checked = True
                runtime.effective_slots = max(
                    1, min(spec.slots, int(metrics.get("slots") or spec.slots))
                )
                host = (metrics.get("host") or {}).get("hostname") or "?"
                cpu = metrics.get("cpu") or {}
                self.log.write(
                    f"远端在线：{spec.label}（{spec.url}）"
                    f" · {host} · {cpu.get('logicalCpus', '?')} 线程"
                    f" · {len(metrics.get('gpus') or [])} GPU"
                    f" · 并发 {runtime.effective_slots}"
                )
            except AgentError as exc:
                runtime.online = False
                runtime.online_checked = True
                runtime.last_error = str(exc)
                runtime.next_submit_at = time.time() + 15
                self.log.write(f"远端不可达：{spec.label}（{spec.url}） · {exc}")
            self.remotes.append(runtime)

    # -------------------------------------------------------------- planning
    def allocate(self) -> None:
        participants: list[tuple[str, int, Optional[RemoteRuntime]]] = []
        if self.local_weight > 0:
            participants.append(("local", self.local_weight, None))
        # Reserve a share for every enabled node, even one that is offline at
        # launch: if it reconnects while the local share is running, the job is
        # submitted then; otherwise the local node takes the share over.
        for remote in self.remotes:
            participants.append((remote.spec.id, remote.effective_slots, remote))
        self.local_initial = []
        total_cases = len(self.cases)
        if not participants:
            self.log.write("没有可用的计算节点，全部用例在本机执行")
            self.local_initial = list(self.cases)
            for case in self.local_initial:
                case.state = "queued-local"
                case.origin = "local"
            return

        if self.equal_split:
            self.log.write(
                f"未指定 --local-slots：按节点数平均分配（{len(participants)} 个节点）"
            )
            base, extra = divmod(total_cases, len(participants))
            quotas = [
                base + (1 if index < extra else 0)
                for index in range(len(participants))
            ]
        else:
            total_slots = sum(max(1, slots) for _, slots, _ in participants)
            quotas = [0] * len(participants)
            fractions: list[float] = []
            for index, (_, slots, _) in enumerate(participants):
                raw = total_cases * max(1, slots) / total_slots
                quotas[index] = int(raw)
                fractions.append(raw - quotas[index])
            assigned = sum(quotas)
            remaining = total_cases - assigned
            order = sorted(
                range(len(participants)),
                key=lambda item: (fractions[item], participants[item][1]),
                reverse=True,
            )
            for index in order[:remaining]:
                quotas[index] += 1
        if total_cases and total_cases >= len(participants):
            for index in range(len(participants)):
                if quotas[index] == 0:
                    donor = max(range(len(participants)), key=lambda item: quotas[item])
                    if quotas[donor] > 1:
                        quotas[donor] -= 1
                        quotas[index] = 1

        cursor = 0
        for index, (_, __, remote) in enumerate(participants):
            count = quotas[index]
            if count <= 0:
                continue
            chunk = self.cases[cursor : cursor + count]
            cursor += count
            if remote is None:
                self.local_initial.extend(chunk)
                for case in chunk:
                    case.state = "queued-local"
                    case.origin = "local"
                self.log.write(
                    f"本机分配 {len(chunk)} 个用例"
                    f"（{chunk[0].case_id} … {chunk[-1].case_id}），并发 {self.local_workers}"
                )
                continue
            remote.cases = chunk
            for case in remote.cases:
                case.state = "remote"
                case.origin = remote.label
            first, last = remote.cases[0].case_id, remote.cases[-1].case_id
            self.log.write(
                f"{remote.label} 分配 {len(remote.cases)} 个用例（{first} … {last}），"
                f"并发 {remote.effective_slots}"
            )
        remaining_cases = [case for case in self.cases if case.state == "pending"]
        if remaining_cases:
            for case in remaining_cases:
                case.state = "queued-local"
                case.origin = "local"
            self.local_initial.extend(remaining_cases)
            self.log.write(f"追加 {len(remaining_cases)} 个未分配用例到本机")

    def plan_text(self) -> str:
        lines = []
        for remote in self.remotes:
            status = "在线" if remote.online else "离线"
            lines.append(
                f"  - {remote.label}: {status} {remote.spec.url} "
                f"slots={remote.effective_slots} cases={len(remote.cases)}"
            )
        return "\n".join(lines) or "  （无远端节点）"

    # ------------------------------------------------------------ submission
    def submit_remotes(self) -> None:
        for remote in self.remotes:
            if remote.online and remote.cases:
                self.submit_remote(remote)

    def submit_remote(self, remote: RemoteRuntime) -> bool:
        if not remote.cases:
            return False
        remote_tag = re.sub(r"[^A-Za-z0-9._-]", "_", remote.spec.id)[:20]
        suffix = f"-{remote.job_suffix}" if remote.job_suffix else ""
        job_id = f"sweep-{self.run_stamp}-{os.getpid()}-{remote_tag}{suffix}"[:90]
        input_relative = self.input_relative
        shared = {}
        for relative, content in self.send_files.items():
            if relative == input_relative:
                continue
            cached = self.base64_cache.get(relative)
            if cached is None:
                cached = base64.b64encode(content).decode("ascii")
                self.base64_cache[relative] = cached
            shared[relative] = cached
        cases_payload = []
        for case in remote.cases:
            files = dict(shared)
            if input_relative:
                rendered = update_parameter_text(
                    self.input_text, self.args.key, case.value, self.args.value_separator
                )
                files[input_relative] = base64.b64encode(
                    rendered.encode(self.input_encoding)
                ).decode("ascii")
            cases_payload.append(
                {
                    "case_id": case.case_id,
                    "key": self.args.key,
                    "value": case.value,
                    "files": files,
                }
            )
        body = {
            "job_id": job_id,
            "command": self.command,
            "cases": cases_payload,
            "outputs": self.outputs,
            "env": self.env,
        }
        if self.args.case_timeout:
            body["timeout_seconds"] = max(1.0, float(self.args.case_timeout))
        encoded_size = len(json.dumps(body, separators=(",", ":")).encode("utf-8"))
        limit = self.args.upload_limit_mb * 1024 * 1024
        if encoded_size > limit:
            self.log.write(
                f"{remote.label} 上传包约 {encoded_size / 1024 / 1024:.1f} MB，"
                f"超过 --upload-limit-mb={self.args.upload_limit_mb}；该节点不参与计算"
            )
            remote.online = False
            remote.last_error = "上传包过大"
            remote.perm_failed = True
            return False
        client = AgentClient(remote.spec, timeout=max(30.0, self.args.probe_timeout))
        self.log.write(
            f"提交 {remote.label}：{len(remote.cases)} 个用例，上传约 "
            f"{encoded_size / 1024 / 1024:.1f} MB，job={job_id}"
        )
        try:
            payload = client.submit(body)
        except AgentError as exc:
            remote.online = False
            remote.last_error = str(exc)
            remote.next_submit_at = time.time() + 15
            self.log.write(f"{remote.label} 提交失败：{exc}")
            return False
        remote.job_id = job_id
        remote.online = True
        remote.detail = payload.get("job") or {}
        remote.last_progress_at = time.time()
        remote.last_signature = json.dumps(remote.detail, sort_keys=True, default=str)
        self.log.write(f"{remote.label} 已接受作业 {job_id}")
        return True

    # --------------------------------------------------------- local compute
    def start_local(self) -> None:
        self.local_pool = ThreadPoolExecutor(
            max_workers=max(1, self.local_workers), thread_name_prefix="local-case"
        )
        for case in self.local_initial:
            self.queue_local(case)

    def queue_local(self, case: Case) -> None:
        with case.lock:
            if case.state != "queued-local":
                return
        if self.stop.is_set():
            return
        future = self.local_pool.submit(self.run_local, case)
        self.local_futures[case.case_id] = future

    def run_local(self, case: Case) -> None:
        with case.lock:
            if case.state != "queued-local":
                return
            if self.stop.is_set():
                case.state = "failed"
                case.error = "运行已终止"
                self.log.write(f"{case.case_id} 未启动：运行已终止")
                return
            case.state = "local-running"
            started = time.time()
            case.started_at = started
        env = {**os.environ, **self.env}
        env["NEXUS_CASE_ID"] = case.case_id
        env["NEXUS_CASE_KEY"] = self.args.key
        env["NEXUS_CASE_VALUE"] = case.value
        env["NEXUS_CASE_DIR"] = str(case.dir)
        log_path = case.dir / "solver.log"
        timed_out = False
        error: Optional[str] = None
        returncode: Optional[int] = None
        try:
            case.dir.mkdir(parents=True, exist_ok=True)
            self.stage_case(case)
            with case.lock:
                if case.state != "local-running" or self.stop.is_set():
                    if self.stop.is_set() and case.state == "local-running":
                        case.state = "failed"
                        case.error = "运行已终止"
                        case.finished_at = time.time()
                        case.duration = case.finished_at - started
                        self.log.write(f"{case.case_id} 未启动：运行已终止")
                    return
            with log_path.open("wb") as log_handle:
                process = subprocess.Popen(
                    self.command,
                    cwd=str(case.dir),
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=env,
                )
                with case.lock:
                    case.process = process
                    cancel_requested = case.state != "local-running" or self.stop.is_set()
                if cancel_requested:
                    terminate_process(process)
                try:
                    returncode = process.wait(timeout=self.args.case_timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    terminate_process(process)
                    returncode = process.returncode if process.returncode is not None else -9
        except OSError as exc:
            error = f"无法启动计算命令：{exc}"
        finally:
            with case.lock:
                case.process = None

        with case.lock:
            if case.state != "local-running":
                return
            finished = time.time()
            case.duration = finished - started
            case.finished_at = finished
            if returncode == 0 and outputs_present(case.dir, self.outputs):
                case.state = "done"
                case.error = None
                self.log.write(f"{case.case_id} 本机完成（mi={case.value}）")
            else:
                case.state = "failed"
                if self.stop.is_set() and returncode != 0:
                    error = "运行已终止"
                if error is None:
                    error = (
                        "计算超时"
                        if timed_out
                        else f"退出码 {returncode}"
                        if returncode not in (0, None)
                        else "未找到指定输出文件"
                    )
                case.error = error
                self.local_failure_event.set()
                self.log.write(f"{case.case_id} 本机失败（mi={case.value}）：{error}")

    def offload_local_failures(self) -> None:
        if not self.local_failure_event.is_set():
            return
        target = next(
            (
                remote
                for remote in self.remotes
                if not remote.retry_only and remote.online and not remote.perm_failed
            ),
            None,
        )
        if target is None:
            if not self.local_offload_warned:
                self.log.write("本机失败，但当前没有在线远端可以转交")
                self.local_offload_warned = True
            return
        batch: list[Case] = []
        processes: list[subprocess.Popen] = []
        for case in self.cases:
            if case.remote_retry or not case.origin.startswith("local"):
                continue
            with case.lock:
                if case.state not in {"queued-local", "local-running", "failed"}:
                    continue
                if case.state == "local-running" and case.process is not None:
                    processes.append(case.process)
                case.remote_retry = True
                case.state = "remote"
                case.origin = f"{target.label}（重试）"
                case.error = None
                batch.append(case)
        for process in processes:
            terminate_process(process)
        if not batch:
            self.local_failure_event.clear()
            return
        self.retry_serial += 1
        retry = RemoteRuntime(
            spec=target.spec,
            online=True,
            online_checked=True,
            cases=batch,
            effective_slots=target.effective_slots,
            retry_only=True,
            job_suffix=f"r{self.retry_serial}",
        )
        self.log.write(f"本机失败：将 {len(batch)} 个本机用例全部转交 {target.label}")
        if self.submit_remote(retry):
            self.remotes.append(retry)
        else:
            for case in batch:
                with case.lock:
                    case.state = "failed"
                    case.error = f"{target.label} 重试提交失败"
            self.log.write(f"{target.label} 重试提交失败，相关用例标记为失败")
        self.local_failure_event.clear()

    def stage_case(self, case: Case) -> None:
        for relative, content in self.template_files.items():
            target = case.dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if self.input_relative and relative == self.input_relative:
                rendered = update_parameter_text(
                    self.input_text, self.args.key, case.value, self.args.value_separator
                )
                target.write_bytes(rendered.encode(self.input_encoding))
            else:
                target.write_bytes(content)
            mode = self.template_modes.get(relative)
            if mode is not None:
                os.chmod(target, mode)

    # ------------------------------------------------------------ remote poll
    def poll_remotes(self) -> None:
        for remote in self.remotes:
            if remote.abandoned:
                continue
            client = AgentClient(remote.spec, timeout=min(6.0, self.args.probe_timeout))
            if remote.job_id is None:
                if remote.rescue or remote.perm_failed:
                    continue
                if time.time() < remote.next_submit_at:
                    continue
                try:
                    metrics = client.metrics(timeout=self.args.probe_timeout)
                except AgentError:
                    remote.online = False
                    remote.next_submit_at = time.time() + 15
                    continue
                if not remote.online:
                    self.log.write(f"{remote.label} 恢复在线，补交本批次用例")
                remote.online = True
                remote.effective_slots = max(
                    1, min(remote.spec.slots, int(metrics.get("slots") or remote.spec.slots))
                )
                if self.submit_remote(remote) and remote.rescue_wait_until:
                    remote.rescue_wait_until = 0.0
                    self.log.write(f"{remote.label} 已在等待期内恢复，取消本机接续")
                continue
            try:
                detail = client.job(remote.job_id)
            except AgentError as exc:
                remote.failures += 1
                remote.last_error = str(exc)
                if remote.failures >= self.args.offline_retries and remote.online:
                    remote.online = False
                    self.log.write(f"{remote.label} 连接中断：{exc}")
                continue
            remote.failures = 0
            if not remote.online:
                remote.online = True
                self.log.write(f"{remote.label} 已重新上线")
            if remote.rescue_wait_until:
                remote.rescue_wait_until = 0.0
                self.log.write(f"{remote.label} 已在等待期内恢复，取消本机接续")
            remote.detail = detail
            self.record_remote_times(remote, detail)
            signature = json.dumps(
                {
                    "state": detail.get("state"),
                    "progress": detail.get("progress"),
                    "done": detail.get("done"),
                    "running": detail.get("running"),
                    "pending": detail.get("pending"),
                    "failed": detail.get("failed"),
                },
                sort_keys=True,
            )
            if signature != remote.last_signature:
                remote.last_signature = signature
                remote.last_progress_at = time.time()
                self.log.write(
                    f"{remote.label} 进度 {detail.get('done', 0)}/{detail.get('total', 0)}"
                    f"（运行 {detail.get('running', 0)}，待运行 {detail.get('pending', 0)}，"
                    f"失败 {detail.get('failed', 0)}）"
                )
            if detail.get("state") in TERMINAL_JOB_STATES:
                remote.terminal = True
            self.adopt_done_cases(remote, detail)
            if self.rescue_started and remote.rescue and remote.online and not remote.abandoned:
                self.finish_remote_after_return(remote)

    def record_remote_times(self, remote: RemoteRuntime, detail: dict) -> None:
        if not remote.cases:
            return
        by_id = {case.case_id: case for case in remote.cases}
        for entry in detail.get("cases") or []:
            if not isinstance(entry, dict):
                continue
            case = by_id.get(str(entry.get("case_id") or ""))
            if case is None:
                continue
            started = entry.get("startedAt")
            finished = entry.get("finishedAt")
            with case.lock:
                if case.origin.startswith("local"):
                    continue
                if isinstance(started, (int, float)):
                    case.started_at = float(started)
                if isinstance(finished, (int, float)):
                    case.finished_at = float(finished)
                if case.started_at and case.finished_at >= case.started_at:
                    case.duration = case.finished_at - case.started_at

    def adopt_done_cases(self, remote: RemoteRuntime, detail: dict) -> None:
        for entry in detail.get("cases") or []:
            if not isinstance(entry, dict) or entry.get("state") != "done":
                continue
            case_id = str(entry.get("case_id") or "")
            case = next((item for item in remote.cases if item.case_id == case_id), None)
            if case is None:
                continue
            with case.lock:
                if case.state == "done" or case.adopting:
                    continue
                case.adopting = True
            self.adopt_case(remote, case)

    def adopt_case(self, remote: RemoteRuntime, case: Case) -> None:
        cancel_process = None
        with case.lock:
            if case.state == "local-running" and case.process is not None:
                cancel_process = case.process
                case.state = "adopting"
            elif case.state in {"queued-local", "remote", "failed"}:
                case.state = "adopting"
            else:
                case.adopting = False
                return
        if cancel_process is not None:
            self.log.write(f"{case.case_id} 远端已完成，取消本机重复计算")
            terminate_process(cancel_process)
        archive = case.dir / ".remote-output.tar.gz"
        case.dir.mkdir(parents=True, exist_ok=True)
        adopted = False
        error: Optional[str] = None
        client = AgentClient(remote.spec, timeout=max(30.0, self.args.probe_timeout))
        try:
            client.download_case(
                remote.job_id or "", case.case_id, archive, self.args.download_limit_mb * 1024 * 1024
            )
            extract_archive_safe(archive, case.dir)
            adopted = outputs_present(case.dir, self.outputs)
            if not adopted:
                error = "远端输出包中没有指定文件"
        except AgentError as exc:
            error = str(exc)
        finally:
            try:
                archive.unlink()
            except OSError:
                pass
        with case.lock:
            case.adopting = False
            if adopted:
                case.state = "done"
                case.origin = remote.label
                case.error = None
                self.log.write(f"{case.case_id} 已回收远端结果（mi={case.value}）")
            else:
                case.download_failures += 1
                case.error = error
                if case.download_failures >= 3:
                    case.force_rescue = True
                case.state = "remote"
                self.log.write(
                    f"{case.case_id} 回收远端结果失败（{error or '未知错误'}），稍后重试"
                )

    def finish_remote_after_return(self, remote: RemoteRuntime) -> None:
        if remote.job_id and not remote.terminal:
            try:
                AgentClient(remote.spec).cancel(remote.job_id, "all")
                self.log.write(f"{remote.label} 已恢复，收取已完成结果并终止其余远端任务")
            except AgentError as exc:
                self.log.write(f"{remote.label} 终止剩余任务失败：{exc}")
        remote.abandoned = True

    # --------------------------------------------------------------- takeover
    def finalize_retry_remote(self, remote: RemoteRuntime) -> None:
        if remote.abandoned:
            return
        entries = {
            str(entry.get("case_id")): entry
            for entry in (remote.detail.get("cases") or [])
            if isinstance(entry, dict)
        }
        if remote.terminal:
            pending_download = any(
                case.state == "remote"
                and str(entries.get(case.case_id, {}).get("state")) == "done"
                and case.download_failures < 3
                for case in remote.cases
            )
            if pending_download:
                return
            reason = "远端重试任务结束但未完成"
        elif not remote.online and remote.failures >= self.args.offline_retries:
            reason = "远端重试节点离线"
        else:
            return
        for case in remote.cases:
            with case.lock:
                if case.state == "done":
                    continue
                entry = entries.get(case.case_id) or {}
                case.state = "failed"
                case.error = str(entry.get("error") or reason)
            self.log.write(f"{case.case_id} 远端重试失败（mi={case.value}）：{case.error}")
        remote.abandoned = True

    def local_share_done(self) -> bool:
        for case in self.local_initial:
            if case.remote_retry:
                continue
            if case.state not in {"done", "failed"}:
                return False
        return True

    def begin_rescue_wait(self, remote: RemoteRuntime, reason: str) -> bool:
        """Start or advance the offline grace period; True when takeover is due."""
        if remote.rescue:
            return True
        now = time.time()
        if self.net_wait_seconds <= 0:
            remote.rescue = True
            remote.rescue_wait_until = 0.0
            self.log.write(f"{remote.label} {reason}，立即转入本机接续")
            return True
        if remote.rescue_wait_until <= 0:
            remote.rescue_wait_until = now + self.net_wait_seconds
            self.log.write(
                f"{remote.label} {reason}，等待 {self.net_wait_seconds / 60:g} 分钟后"
                "转入本机接续"
            )
            return False
        if now >= remote.rescue_wait_until:
            remote.rescue = True
            remote.rescue_wait_until = 0.0
            self.log.write(
                f"{remote.label} 等待 {self.net_wait_seconds / 60:g} 分钟仍未恢复，"
                "转入本机接续"
            )
            return True
        return False

    def evaluate_rescues(self) -> None:
        for remote in self.remotes:
            if remote.retry_only:
                self.finalize_retry_remote(remote)
        just_transitioned = False
        if not self.rescue_started:
            if not self.local_share_done():
                return
            self.rescue_started = True
            just_transitioned = True
            if self.local_weight > 0:
                self.log.write("本机份额已结束，检查各远端状态")
            else:
                self.log.write("本机未分配初始份额，检查各远端状态")
        for remote in self.remotes:
            if remote.abandoned:
                continue
            unfinished = [
                case
                for case in remote.cases
                if case.state not in {"done"}
            ]
            if not unfinished:
                remote.abandoned = True
                continue
            if remote.job_id is None:
                if remote.perm_failed:
                    remote.rescue = True
                    remote.abandoned = True
                    continue
                if just_transitioned:
                    # One last immediate probe before rescue: a node that came
                    # back during the local share still gets its batch, even if
                    # the retry backoff has not elapsed yet.
                    try:
                        AgentClient(remote.spec, timeout=self.args.probe_timeout).metrics()
                        remote.online = True
                        remote.next_submit_at = 0.0
                    except AgentError:
                        remote.online = False
                if remote.online and time.time() >= remote.next_submit_at:
                    if self.submit_remote(remote):
                        if remote.rescue_wait_until:
                            remote.rescue_wait_until = 0.0
                            self.log.write(
                                f"{remote.label} 已在等待期内恢复，取消本机接续"
                            )
                        continue
                reason = "离线" if not remote.online else "提交失败"
                if self.begin_rescue_wait(remote, reason):
                    remote.abandoned = not remote.online
                continue
            if remote.terminal:
                remote.rescue = True
                remote.abandoned = True
                continue
            if not remote.online:
                # Keep polling during the grace period; a returning node can
                # still finish or submit its share.
                self.begin_rescue_wait(remote, "离线")
                continue
            remote.rescue_wait_until = 0.0
            if self.args.stall_seconds and remote.last_progress_at:
                if time.time() - remote.last_progress_at > self.args.stall_seconds:
                    self.log.write(
                        f"{remote.label} 超过 {self.args.stall_seconds}s 无进度，取消并接续"
                    )
                    self.finish_remote_after_return(remote)
                    remote.rescue = True

    def pump_rescue(self) -> None:
        if not self.rescue_started:
            return
        candidates: list[Case] = []
        for remote in self.remotes:
            if remote.retry_only:
                continue
            take = remote.rescue or (remote.abandoned and remote.job_id is not None)
            if not take:
                for case in remote.cases:
                    if case.force_rescue and case.state == "remote":
                        candidates.append(case)
                continue
            for case in remote.cases:
                if case.state == "remote":
                    candidates.append(case)
        candidates.sort(key=lambda case: case.index, reverse=True)
        for case in candidates:
            with case.lock:
                if case.state != "remote":
                    continue
                case.state = "queued-local"
                case.origin = "local (接续)"
            self.log.write(f"{case.case_id} 转入本机接续（mi={case.value}）")
            self.queue_local(case)

    # ---------------------------------------------------------------- cleanup
    def reap_local(self) -> None:
        for case_id, future in list(self.local_futures.items()):
            if not future.done():
                continue
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001
                self.log.write(f"本机任务异常 {case_id}：{exc}")
            self.local_futures.pop(case_id, None)

    def all_finished(self) -> bool:
        if self.local_futures:
            return False
        for case in self.cases:
            if case.state not in {"done", "failed"}:
                return False
        return True

    def cancel_everything(self) -> None:
        for future in list(self.local_futures.values()):
            future.cancel()
        for case in self.cases:
            with case.lock:
                process = case.process
            if process is not None:
                terminate_process(process)
        for remote in self.remotes:
            if remote.job_id and not remote.abandoned:
                try:
                    AgentClient(remote.spec).cancel(remote.job_id, "all")
                    self.log.write(f"已请求 {remote.label} 终止剩余任务")
                except AgentError:
                    pass
                remote.abandoned = True

    def wait_local(self) -> None:
        pool = self.local_pool
        if pool is None:
            return
        pool.shutdown(wait=True, cancel_futures=True)
        self.local_pool = None
        self.local_futures.clear()

    def mark_remaining_stopped(self) -> None:
        finished = time.time()
        for case in self.cases:
            with case.lock:
                if case.state in {"done", "failed"}:
                    continue
                case.state = "failed"
                case.error = "运行已终止"
                if case.started_at and not case.finished_at:
                    case.finished_at = finished
                    case.duration = finished - case.started_at

    def collect_outputs(self) -> None:
        copied = 0
        destinations: dict[str, str] = {}
        for case in self.cases:
            if case.state != "done":
                continue
            for source in output_files(case.dir, self.outputs):
                relative = source.relative_to(case.dir)
                key = relative.as_posix()
                if key in destinations:
                    self.log.write(
                        f"输出同名覆盖：{key}（{destinations[key]} -> {case.case_id}）"
                    )
                destination = self.output_root / relative
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        destination.unlink()
                    shutil.copy2(source, destination)
                except OSError as exc:
                    self.output_copy_failed = True
                    self.log.write(f"复制输出失败 {key}（{case.case_id}）：{exc}")
                    continue
                destinations[key] = case.case_id
                copied += 1
        self.output_count = copied
        if copied:
            self.log.write(f"输出复制完成：{copied} 个文件 -> {self.output_root}")
        else:
            self.log.write(f"没有可复制的输出文件（目标目录 {self.output_root}）")

    def case_server_label(self, case: Case) -> str:
        if case.origin.startswith("local"):
            return "本机"
        return re.sub(r"（重试）$", "", case.origin) or "未分配"

    def progress_line(self, now: float) -> str:
        totals: dict[str, int] = {}
        dones: dict[str, int] = {}
        for case in self.cases:
            label = self.case_server_label(case)
            totals[label] = totals.get(label, 0) + 1
            if case.state == "done":
                dones[label] = dones.get(label, 0) + 1
        failed = sum(1 for case in self.cases if case.state == "failed")
        local_total = totals.get("本机", 0)
        local_done = dones.get("本机", 0)
        parts = [
            f"总进度 {sum(dones.values())}/{len(self.cases)}",
            f"本机运行 {local_done}/{local_total}",
        ]
        if failed:
            parts.insert(1, f"失败 {failed}")
        remote_parts = []
        for remote in self.remotes:
            remote_total = totals.get(remote.label, 0)
            remote_done = dones.get(remote.label, 0)
            remote_parts.append(f"{remote.label} {remote_done}/{remote_total}")
        if remote_parts:
            parts.append("远端运行 " + "、".join(remote_parts))
        parts.append(f"已用时 {format_duration(max(0.0, now - self.run_started))}")
        return "，".join(parts)

    def server_timings(self) -> list[dict]:
        groups: dict[str, dict] = {}
        for case in self.cases:
            label = self.case_server_label(case)
            stats = groups.setdefault(
                label,
                {
                    "server": label,
                    "cases": 0,
                    "done": 0,
                    "failed": 0,
                    "timed_cases": 0,
                    "case_seconds": 0.0,
                    "first_started": 0.0,
                    "last_finished": 0.0,
                },
            )
            stats["cases"] += 1
            if case.state == "done":
                stats["done"] += 1
            elif case.state == "failed":
                stats["failed"] += 1
            if case.started_at and case.finished_at:
                stats["case_seconds"] += case.duration
                stats["timed_cases"] += 1
            if case.started_at and (not stats["first_started"] or case.started_at < stats["first_started"]):
                stats["first_started"] = case.started_at
            if case.finished_at > stats["last_finished"]:
                stats["last_finished"] = case.finished_at
        timings = []
        for stats in groups.values():
            case_seconds = round(stats["case_seconds"], 2)
            count = stats["timed_cases"]
            first = stats["first_started"]
            last = stats["last_finished"]
            wall_seconds = round(max(0.0, last - first), 2) if first and last else 0.0
            timings.append(
                {
                    "server": stats["server"],
                    "cases": stats["cases"],
                    "done": stats["done"],
                    "failed": stats["failed"],
                    "timed_cases": count,
                    "wall_seconds": wall_seconds,
                    "case_seconds": case_seconds,
                    "avg_case_seconds": round(case_seconds / count, 2) if count else 0.0,
                    "parallelism": round(case_seconds / wall_seconds, 2) if wall_seconds else 0.0,
                    "first_started_at": format_time(first),
                    "last_finished_at": format_time(last),
                }
            )
        timings.sort(key=lambda item: (-item["wall_seconds"], item["server"]))
        return timings

    def write_summary(self) -> None:
        done = sum(1 for case in self.cases if case.state == "done")
        failed = [case for case in self.cases if case.state == "failed"]
        finished = self.run_finished or time.time()
        total_seconds = (
            round(max(0.0, finished - self.run_started), 2) if self.run_started else 0.0
        )
        timings = self.server_timings()
        summary = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_at": format_time(self.run_started),
            "finished_at": format_time(finished),
            "total_seconds": total_seconds,
            "workdir": str(self.workdir),
            "command": self.command,
            "parameter": self.args.key,
            "outputs": self.outputs,
            "output_dir": str(self.output_root),
            "outputs_copied": self.output_count,
            "send_filter": self.send_patterns,
            "send_files": sorted(self.send_files),
            "total": len(self.cases),
            "done": done,
            "failed": len(failed),
            "server_timings": timings,
            "cases": [
                {
                    "case_id": case.case_id,
                    "value": case.value,
                    "state": case.state,
                    "origin": case.origin,
                    "server": self.case_server_label(case),
                    "started_at": format_time(case.started_at),
                    "finished_at": format_time(case.finished_at),
                    "duration_seconds": round(case.duration, 2),
                    "error": case.error,
                    "dir": str(case.dir),
                }
                for case in self.cases
            ],
        }
        path = self.workdir / "summary.json"
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.log.write(f"汇总已写入 {path}")
        self.log.write(f"总耗时：{format_duration(total_seconds)}")
        for item in timings:
            self.log.write(
                f"  {item['server']}：{item['cases']} 用例"
                f"（完成 {item['done']}，失败 {item['failed']}），"
                f"实际耗时 {format_duration(item['wall_seconds'])}，"
                f"单用例平均 {format_duration(item['avg_case_seconds'])}，"
                f"并行度 {item['parallelism']:.1f}×"
            )
        self.log.write(f"完成 {done}/{len(self.cases)}，失败 {len(failed)}")
        for case in failed[:20]:
            self.log.write(f"  失败 {case.case_id} (mi={case.value})：{case.error}")
        if len(failed) > 20:
            self.log.write(f"  …… 另有 {len(failed) - 20} 个失败用例")
        self.exit_code = 1 if failed or self.output_copy_failed else 0

    # -------------------------------------------------------------------- run
    def run(self) -> int:
        self.run_started = time.time()
        self.prepare()
        self.load_remote_state()
        if self.args.dry_run:
            self.log.write("DRY RUN：仅打印计划，不提交任何任务")
            self.allocate()
            self.log.write("远端计划：\n" + self.plan_text())
            return 0
        self.allocate()
        if self.remotes:
            self.log.write("远端计划：\n" + self.plan_text())
            if any(mode & 0o111 for mode in self.template_modes.values()):
                self.log.write(
                    "提示：远端上传不保留可执行位；请让 --command 使用已安装的程序"
                    "（如 mpirun …），或用 bash 脚本调用模板内的文件。"
                )
        self.submit_remotes()
        self.start_local()
        last_status = 0.0
        while not self.stop.is_set():
            self.reap_local()
            self.poll_remotes()
            self.evaluate_rescues()
            self.pump_rescue()
            self.offload_local_failures()
            if self.all_finished():
                break
            now = time.time()
            if now - last_status > 30:
                last_status = now
                self.log.write(self.progress_line(now))
            time.sleep(self.args.poll)
        if self.stop.is_set():
            self.log.write("收到终止信号，正在停止本机与远端任务")
            self.cancel_everything()
            self.wait_local()
            self.mark_remaining_stopped()
            self.collect_outputs()
            self.run_finished = time.time()
            self.write_summary()
            return 130
        # Stop remote jobs that still have pending/running cases; all local
        # cases are complete at this point.
        for remote in self.remotes:
            if remote.job_id and not remote.abandoned and not remote.terminal:
                try:
                    AgentClient(remote.spec).cancel(remote.job_id, "all")
                    self.log.write(f"已请求 {remote.label} 终止剩余任务（本地已完成）")
                except AgentError:
                    pass
                remote.abandoned = True
        self.collect_outputs()
        self.run_finished = time.time()
        self.write_summary()
        return self.exit_code


def terminate_process(process: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.terminate()
        except OSError:
            return
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def extract_archive_safe(archive: Path, target: Path) -> None:
    target_root = target.resolve()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle.getmembers():
            if not member.isfile():
                continue
            destination = (target / member.name).resolve()
            try:
                destination.relative_to(target_root)
            except ValueError:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = bundle.extractfile(member)
            if source is None:
                continue
            if destination.exists():
                destination.unlink()
            with destination.open("wb") as handle:
                shutil.copyfileobj(source, handle)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Distribute a parameter sweep between this server and NEXUS remote agents.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--template",
        default=".",
        help="directory containing solver inputs (default: current directory)",
    )
    parser.add_argument(
        "--input-file",
        default="",
        help=(
            "input deck to rewrite, relative to --template; omit to copy files "
            "unchanged and pass NEXUS_CASE_KEY/VALUE to the command"
        ),
    )
    parser.add_argument(
        "--send-file",
        "--send_file",
        dest="send_file",
        action="append",
        default=None,
        metavar="PATTERN",
        help=(
            "file, directory or glob relative to --template to upload to remotes; "
            "repeat or comma-separate; omit = upload every template file"
        ),
    )
    parser.add_argument("--key", default="turb_m_mode", help="parameter name in the input deck")
    parser.add_argument("--values", default="", help="comma-separated values, e.g. 6,8,10")
    parser.add_argument("--values-file", default="", help="file with comma/newline separated values")
    parser.add_argument(
        "--value-separator", default=" ", help="separator when a parameter holds multiple values"
    )
    parser.add_argument(
        "--outputs",
        required=True,
        help=(
            "comma-separated glob patterns relative to each case dir; matches are "
            "copied to the launch directory when the run ends"
        ),
    )
    parser.add_argument(
        "--command", default="mpirun -np 2 ffw2d-antlength", help="compute command"
    )
    parser.add_argument(
        "--local-slots",
        type=int,
        default=None,
        help=(
            "concurrent local cases (default 1); omit = join with 1 worker and "
            "split evenly by node count, 0 = remote only, -1 = local only"
        ),
    )
    parser.add_argument("--case-timeout", type=float, default=0, help="seconds per case, 0=unlimited")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="shared NEXUS remotes.json path (world-readable default)",
    )
    parser.add_argument(
        "--netdelay",
        type=float,
        default=None,
        help=(
            "minutes to wait for an offline remote before taking its cases locally; "
            "overrides net_wait_minutes from the config; 0 = immediate"
        ),
    )
    parser.add_argument("--workdir", default="", help="run directory (default: auto timestamp)")
    parser.add_argument("--local-only", action="store_true", help="ignore all remote nodes")
    parser.add_argument("--exclude", action="append", default=[], help="extra glob to skip from template")
    parser.add_argument("--env", action="append", default=[], help="extra env KEY=VALUE for the solver")
    parser.add_argument("--poll", type=float, default=3.0, help="remote polling interval seconds")
    parser.add_argument("--probe-timeout", type=float, default=4.0, help="agent request timeout seconds")
    parser.add_argument("--offline-retries", type=int, default=2, help="failures before a node is offline")
    parser.add_argument("--stall-seconds", type=float, default=0, help="cancel a remote job after no progress, 0=off")
    parser.add_argument("--upload-limit-mb", type=int, default=48, help="max job upload size")
    parser.add_argument("--download-limit-mb", type=int, default=4096, help="max output archive size")
    parser.add_argument("--dry-run", action="store_true", help="print the allocation plan and exit")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.case_timeout is not None and args.case_timeout <= 0:
        args.case_timeout = None
    if args.netdelay is not None and args.netdelay < 0:
        parser.error("--netdelay 不能为负数")
    if not args.workdir:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        args.workdir = str(
            Path.cwd() / "distributed-results" / f"run-{stamp}-{os.getpid()}"
        )
    default_excludes = [
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        "*.pyc",
        "*.pyo",
        ".venv",
        "venv",
        "distributed-results",
        "distributed-results/*",
        "*.tar.gz",
    ]
    args.exclude = default_excludes + list(args.exclude or [])
    try:
        coordinator = Coordinator(args)
    except CoordinatorError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    def handle_signal(signum: int, frame: object) -> None:
        coordinator.stop.set()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        return coordinator.run()
    except CoordinatorError as exc:
        coordinator.log.write(f"错误：{exc}")
        coordinator.cancel_everything()
        return 2
    except KeyboardInterrupt:
        coordinator.stop.set()
        coordinator.cancel_everything()
        return 130
    except Exception:
        coordinator.cancel_everything()
        raise
    finally:
        coordinator.wait_local()
        coordinator.log.close()


if __name__ == "__main__":
    sys.exit(main())
