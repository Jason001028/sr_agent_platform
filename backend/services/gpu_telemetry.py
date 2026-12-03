"""On-demand NVML sampling and process attribution for Compute Pulse."""
from concurrent.futures import ThreadPoolExecutor
import csv
from functools import lru_cache
import getpass
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import psutil

from backend.config import sr_runtime
from backend.services import local_exec, slurm

LOG = logging.getLogger(__name__)
SAMPLE_INTERVAL = 1.5
MAX_REMOTE_AGE = 12
SLURM_JOB = re.compile(r"/job_(\d+)(?:[/.]|$)")
REPAIR_ADAPTER = str(Path(__file__).resolve().parents[2] / "SR_code" / "variants" / "repair_sr.py")


def node_name():
    return os.environ.get("SR_GPU_NODE_NAME") or os.environ.get("SLURMD_NODENAME") or socket.gethostname().split(".")[0]


def cgroup_paths(pid):
    try:
        return tuple(line.split(":", 2)[2] for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines())
    except (OSError, IndexError):
        return ()


def process_owner(pid, local_roots, agent_cgroups):
    try:
        process = psutil.Process(pid)
        parents = process.parents()
        groups = tuple(group for member in [process, *parents] for group in cgroup_paths(member.pid))
        agent = any(group == service or group.startswith(service + "/")
                    for group in groups for service in agent_cgroups)
        job = next((local_roots[member.pid] for member in [process, *parents]
                    if member.pid in local_roots), None)
        if job is not None:
            return (None, None) if agent else ("local", job)
        slurm_jobs = {int(match[1]) for group in groups for match in SLURM_JOB.finditer(group)}
        if len(slurm_jobs) == 1:
            return (None, None) if agent else ("slurm", slurm_jobs.pop())
        # The repair worker detaches from the job process tree and can keep its
        # weights when no job is running. Match the exact adapter and owner.
        if os.name == "posix" and process.uids().real == os.getuid():
            args = process.cmdline()
            if len(args) == 4 and args[1] == REPAIR_ADAPTER and args[2] == "--warm-worker":
                return (None, None) if agent else ("resident", None)
        if agent:
            return "agent", None
        return (None, None) if groups or os.name != "posix" else ("unreadable", None)
    except (psutil.Error, OSError):
        return "unreadable", None


def unavailable(node, state="unavailable", reason=None):
    return {"node": node, "state": state, "sampled_at": None, "gpus": [],
            **({"reason": reason} if reason else {})}


def sample_smi(node):
    executable = os.environ.get("SR_NVIDIA_SMI") or shutil.which("nvidia-smi")
    if not executable:
        return unavailable(node, reason="nvidia_smi_missing")
    try:
        result = subprocess.run(
            [executable, "--query-gpu=index,uuid,name,memory.total,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return unavailable(node, reason="gpu_query_failed")
    if any(line.strip().rstrip(".").lower() == "no devices were found"
           for line in (result.stdout + "\n" + result.stderr).splitlines()):
        return unavailable(node, "no_gpu")
    if result.returncode:
        return unavailable(node, reason="gpu_query_failed")
    devices = []
    rows = list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))
    for row in rows:
        if len(row) != 5:
            continue
        index, uuid, name, total, used = (value.strip() for value in row)
        try:
            index, total, used = int(index), int(total), int(used)
        except ValueError:
            continue
        if index < 0 or not uuid or not name or not 0 <= used <= total or total <= 0:
            continue
        devices.append({"index": index, "uuid": uuid, "name": name,
                        "total_bytes": total * 1024**2, "used_bytes": used * 1024**2,
                        "process_complete": False})
    if not devices:
        return unavailable(node, reason="gpu_query_failed")
    return {"node": node, "state": "ok" if len(devices) == len(rows) else "partial",
            "sampled_at": time.time(), "gpus": devices, "source": "nvidia-smi"}


def nvml_text(value):
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def nvml_processes(nvml, handle):
    processes = {}
    complete = True
    for name in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
        try:
            for process in getattr(nvml, name)(handle):
                memory = process.usedGpuMemory
                if memory is None or memory < 0 or memory >= 2**63:
                    complete = False
                    continue
                # NVML can report the same CUDA/graphics PID in both lists.
                processes[process.pid] = max(processes.get(process.pid, 0), memory)
        except (nvml.NVMLError, AttributeError):
            complete = False
    return processes, complete


class NodeSampler:
    def __init__(self):
        self.name = node_name()
        self.agent_groups = tuple(group.strip().rstrip("/") for group in
                                  os.environ.get("SR_GPU_AGENT_CGROUPS", "").split(",")
                                  if group.strip().startswith("/") and group.strip() != "/")
        self._nvml = None
        self._lock = threading.Lock()
        self._next_sample = 0.0
        self._snapshot = None

    def sample(self, local_roots=None):
        with self._lock:
            if time.monotonic() < self._next_sample:
                return self._snapshot
            self._snapshot = self._read(local_roots or {})
            self._next_sample = time.monotonic() + SAMPLE_INTERVAL
            return self._snapshot

    def _read(self, local_roots):
        try:
            import pynvml as nvml
            nvml_error = nvml.NVMLError
        except (ImportError, AttributeError, OSError):
            return sample_smi(self.name)
        try:
            if self._nvml is None:
                nvml.nvmlInit()
                self._nvml = nvml
            count = nvml.nvmlDeviceGetCount()
        except (nvml_error, AttributeError, OSError):
            if self._nvml is not None:
                try:
                    nvml.nvmlShutdown()
                except (nvml_error, AttributeError, OSError):
                    pass
                self._nvml = None
            return sample_smi(self.name)
        owners = {}
        devices = []
        for index in range(count):
            try:
                handle = nvml.nvmlDeviceGetHandleByIndex(index)
                memory = nvml.nvmlDeviceGetMemoryInfo(handle)
                device = {
                    "index": index, "uuid": nvml_text(nvml.nvmlDeviceGetUUID(handle)),
                    "name": nvml_text(nvml.nvmlDeviceGetName(handle)),
                    "total_bytes": int(memory.total), "used_bytes": int(memory.used),
                }
            except (nvml_error, AttributeError):
                continue
            processes, complete = nvml_processes(nvml, handle)
            claims = {"agent": 0, "local": 0, "resident": 0, "slurm": {}}
            for pid, amount in processes.items():
                if pid not in owners:
                    owners[pid] = process_owner(pid, local_roots, self.agent_groups)
                owner, job = owners[pid]
                if owner == "slurm":
                    claims["slurm"][str(job)] = claims["slurm"].get(str(job), 0) + amount
                elif owner == "unreadable":
                    complete = False
                elif owner is not None:
                    claims[owner] += amount
            devices.append({**device, "claims": claims, "process_complete": complete})
        if not devices:
            return unavailable(self.name, "no_gpu") if count == 0 else sample_smi(self.name)
        return {"node": self.name, "state": "ok" if len(devices) == count else "partial",
                "sampled_at": time.time(), "gpus": devices,
                "agent_configured": bool(self.agent_groups) and os.name == "posix"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def fetch_node(node, url, token):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or not token:
            return unavailable(node)
        request = Request(url, headers={"Authorization": "Bearer " + token})
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=1.4) as response:
            raw = response.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return unavailable(node)
        snapshot = json.loads(raw)
        stamp = snapshot.get("sampled_at")
        if snapshot.get("node") == node and snapshot.get("state") == "no_gpu":
            return unavailable(node, "no_gpu")
        if (snapshot.get("node") == node and snapshot.get("state") in ("ok", "partial")
                and isinstance(snapshot.get("gpus"), list) and isinstance(stamp, (float, int))
                and abs(time.time() - stamp) <= MAX_REMOTE_AGE):
            return snapshot
    except (OSError, ValueError, AttributeError, TimeoutError):
        pass
    return unavailable(node)


@lru_cache(maxsize=128)
def expand_slurm_nodes(expression):
    if "[" not in expression:
        return frozenset(expression.split(","))
    result = slurm._run(["scontrol", "show", "hostnames", expression], timeout=1)
    return frozenset(result.stdout.split()) if result.returncode == 0 else frozenset()


def slurm_job_nodes(job_ids):
    if not job_ids:
        return {}, True
    if slurm._fake_enabled() or not shutil.which("squeue"):
        return {}, False
    try:
        result = slurm._run(["squeue", "--noheader", "--user", getpass.getuser(), "--format=%i|%T|%N"], timeout=1.2)
        if result.returncode != 0:
            return {}, False
        active = {}
        for line in result.stdout.splitlines():
            fields = line.strip().split("|")
            if len(fields) != 3 or not fields[0].isdigit():
                continue
            job, state, nodes = int(fields[0]), fields[1], fields[2]
            if job in job_ids and state in ("RUNNING", "COMPLETING", "SUSPENDED", "CONFIGURING"):
                active[job] = expand_slurm_nodes(nodes)
        return active, all(active.values())
    except (OSError, subprocess.TimeoutExpired):
        return {}, False


def byte_count(value):
    return value if type(value) is int and 0 <= value < 2**63 else 0


def public_node(snapshot, *, local, slurm_nodes, agent_node):
    node = snapshot["node"]
    seen = set()
    devices = []
    for gpu in snapshot["gpus"]:
        if not isinstance(gpu, dict):
            continue
        uuid, name, index = gpu.get("uuid"), gpu.get("name"), gpu.get("index")
        total = byte_count(gpu.get("total_bytes"))
        if (not isinstance(uuid, str) or not isinstance(name, str) or uuid in seen
                or type(index) is not int or index < 0 or not total or type(gpu.get("used_bytes")) is not int
                or not 0 <= gpu["used_bytes"] <= total):
            continue
        seen.add(uuid)
        used = gpu["used_bytes"]
        claims = gpu.get("claims") if isinstance(gpu.get("claims"), dict) else {}
        jobs = claims.get("slurm") if isinstance(claims.get("slurm"), dict) else {}
        sr = sum(byte_count(jobs.get(str(job))) for job, nodes in slurm_nodes.items() if node in nodes)
        if local:
            sr += byte_count(claims.get("resident")) + byte_count(claims.get("local"))
        agent = byte_count(claims.get("agent")) if node == agent_node and snapshot.get("agent_configured") else 0
        # Process and device samples are not atomic. Keep total used authoritative.
        combined = sr + agent
        if combined > used:
            sr, agent = sr * used // combined, agent * used // combined
        devices.append({"uuid": uuid, "name": name, "index": index, "total_bytes": total,
                        "used_bytes": used, "sr_bytes": sr, "agent_bytes": agent,
                        "other_bytes": used - sr - agent, "free_bytes": total - used,
                        "process_complete": gpu.get("process_complete") is True})
    state = snapshot["state"]
    if len(devices) != len(snapshot["gpus"]):
        state = "partial" if devices else "unavailable"
    public = {"node": node, "state": state, "sampled_at": snapshot["sampled_at"],
            "agent_configured": node == agent_node and snapshot.get("agent_configured") is True,
            "gpus": sorted(devices, key=lambda gpu: gpu["index"])}
    if snapshot.get("source") == "nvidia-smi":
        public["source"] = "nvidia-smi"
    if snapshot.get("reason") in ("nvidia_smi_missing", "gpu_query_failed"):
        public["reason"] = snapshot["reason"]
    return public


class GpuTelemetry:
    def __init__(self):
        self.local = NodeSampler()
        try:
            values = json.loads(os.environ.get("SR_GPU_REMOTE_NODES", "{}"))
            self.remote = {node: url for node, url in values.items()
                           if node != self.local.name and isinstance(url, str)}
        except (ValueError, AttributeError):
            LOG.warning("Invalid SR_GPU_REMOTE_NODES")
            self.remote = {}
        self.token = os.environ.get("SR_GPU_NODE_TOKEN", "")
        self._slurm_key = None
        self._slurm_expires = 0.0
        self._slurm_nodes = {}
        self._slurm_known = True

    def sample(self, store, config):
        runtime = sr_runtime()
        jobs = store.active_sr_job_ids()
        roots = local_exec.telemetry_job_roots(jobs) if runtime.executor == "local" and jobs else {}
        slurm_jobs = jobs if runtime.executor == "slurm" else frozenset()
        if slurm_jobs != self._slurm_key or time.monotonic() >= self._slurm_expires:
            self._slurm_nodes, self._slurm_known = slurm_job_nodes(slurm_jobs)
            self._slurm_key = slurm_jobs
            self._slurm_expires = time.monotonic() + 6
        if self.remote:
            with ThreadPoolExecutor(max_workers=min(len(self.remote), 8)) as pool:
                pending = [pool.submit(fetch_node, node, url, self.token) for node, url in self.remote.items()]
                local = self.local.sample(roots)
                remotes = [future.result() for future in pending]
        else:
            local, remotes = self.local.sample(roots), []
        agent_node = self.agent_node(config)
        nodes = [public_node(local, local=True, slurm_nodes=self._slurm_nodes, agent_node=agent_node)]
        nodes.extend(public_node(snap, local=False, slurm_nodes=self._slurm_nodes, agent_node=agent_node)
                     for snap in remotes)
        seen = set()
        for node in nodes:
            unique = [gpu for gpu in node["gpus"] if gpu["uuid"] not in seen]
            if len(unique) != len(node["gpus"]):
                node["gpus"], node["state"] = unique, "partial"
            seen.update(gpu["uuid"] for gpu in unique)
        return {"sampled_at": time.time(), "nodes": nodes, "agent_node": agent_node,
                "sr_attribution_known": self._slurm_known}

    def agent_node(self, config):
        if config.llm_mock:
            return None
        # Reverse proxies and service aliases may need an explicit mapping.
        explicit = os.environ.get("SR_GPU_AGENT_NODE")
        if explicit:
            return explicit
        host = urlsplit(config.llm_base_url).hostname or ""
        if host.lower() in ("localhost", "127.0.0.1", "::1", self.local.name.lower(), socket.getfqdn().lower()):
            return self.local.name
        return next((node for node in self.remote if host.lower() == node.lower()), None)
