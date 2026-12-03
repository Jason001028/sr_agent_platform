import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.api.gpu_telemetry import create_node_app
from backend.services import gpu_telemetry as gpu


def raw_node(node="gpu01"):
    return {
        "node": node, "state": "ok", "sampled_at": time.time(), "agent_configured": True,
        "gpus": [{
            "uuid": "GPU-one", "name": "Test GPU", "index": 0, "total_bytes": 100,
            "used_bytes": 72, "process_complete": True,
            "claims": {"agent": 35, "resident": 3, "local": 11, "slurm": {"10": 20, "11": 40}},
        }],
    }


def test_public_attribution_checks_job_node_and_model_node():
    raw = raw_node()
    jobs = {10: {"gpu01"}, 11: {"gpu02"}}
    result = gpu.public_node(raw, local=False, slurm_nodes=jobs, agent_node="gpu02")
    [device] = result["gpus"]
    assert (device["sr_bytes"], device["agent_bytes"], device["other_bytes"], device["free_bytes"]) == (20, 0, 52, 28)
    assert "claims" not in device
    local = gpu.public_node(raw, local=True, slurm_nodes=jobs, agent_node="gpu01")["gpus"][0]
    assert (local["sr_bytes"], local["agent_bytes"], local["other_bytes"]) == (34, 35, 3)


def test_concurrent_nvml_process_and_device_samples_preserve_physical_used():
    raw = raw_node()
    raw["gpus"][0]["used_bytes"] = 40
    [device] = gpu.public_node(raw, local=True, slurm_nodes={10: {"gpu01"}}, agent_node="gpu01")["gpus"]
    assert device["sr_bytes"] + device["agent_bytes"] + device["other_bytes"] == 40
    assert device["free_bytes"] == 60


def test_compute_and_graphics_lists_do_not_double_count_process():
    process = lambda pid, used: SimpleNamespace(pid=pid, usedGpuMemory=used)
    nvml = SimpleNamespace(
        nvmlDeviceGetComputeRunningProcesses=lambda handle: [process(7, 30), process(8, None)],
        nvmlDeviceGetGraphicsRunningProcesses=lambda handle: [process(7, 32), process(9, 10)],
    )
    assert gpu.nvml_processes(nvml, object()) == ({7: 32, 9: 10}, False)


def test_missing_nvml_falls_back_to_device_totals_without_inventing_attribution(monkeypatch):
    monkeypatch.setitem(sys.modules, "pynvml", None)
    monkeypatch.setenv("SR_NVIDIA_SMI", "/opt/nvidia/bin/nvidia-smi")
    result = subprocess.CompletedProcess([], 0, '0, GPU-one, "Test, GPU", 8192, 1024\n', "")
    with patch.object(gpu.subprocess, "run", return_value=result) as run:
        sampler = gpu.NodeSampler()
        snapshot = sampler.sample()
        assert sampler.sample() is snapshot
    assert run.call_count == 1
    assert run.call_args.args[0][0] == "/opt/nvidia/bin/nvidia-smi"
    public = gpu.public_node(snapshot, local=True, slurm_nodes={}, agent_node=sampler.name)
    assert public["source"] == "nvidia-smi"
    [device] = public["gpus"]
    assert device["name"] == "Test, GPU"
    assert device["used_bytes"] == 1024**3 and device["total_bytes"] == 8 * 1024**3
    assert device["process_complete"] is False
    assert public["agent_configured"] is False


def test_nvml_driver_error_reports_cli_failure_or_no_devices(monkeypatch):
    class NvmlError(Exception):
        pass

    def unavailable():
        raise NvmlError

    monkeypatch.setitem(sys.modules, "pynvml", SimpleNamespace(NVMLError=NvmlError, nvmlInit=unavailable))
    monkeypatch.delenv("SR_NVIDIA_SMI", raising=False)
    with patch.object(gpu.shutil, "which", return_value=None):
        assert gpu.NodeSampler().sample()["reason"] == "nvidia_smi_missing"
    monkeypatch.setenv("SR_NVIDIA_SMI", "test-smi")
    with patch.object(gpu.subprocess, "run", side_effect=subprocess.TimeoutExpired("test-smi", 1)):
        assert gpu.NodeSampler().sample()["reason"] == "gpu_query_failed"
    with patch.object(gpu.subprocess, "run",
                      return_value=subprocess.CompletedProcess([], 6, "", "No devices were found")):
        assert gpu.NodeSampler().sample()["state"] == "no_gpu"


def test_process_owner_uses_cgroups_and_real_local_roots():
    worker = SimpleNamespace(pid=41, parents=lambda: [SimpleNamespace(pid=40)])
    with patch.object(gpu.psutil, "Process", return_value=worker):
        with patch.object(gpu, "cgroup_paths", return_value=("/system.slice/agent.service/workers",)):
            assert gpu.process_owner(41, {}, ("/system.slice/agent.service",)) == ("agent", None)
            assert gpu.process_owner(41, {40: 7}, ("/system.slice/agent.service",)) == (None, None)
            assert gpu.process_owner(41, {40: 7}, ()) == ("local", 7)
        with patch.object(gpu, "cgroup_paths", return_value=("/slurm/uid_1000/job_55/step_batch",)):
            assert gpu.process_owner(41, {}, ()) == ("slurm", 55)


def test_local_root_rejects_stale_identity_and_queued_records():
    table = {
        1: {"job_id": 1, "pid": 40, "state": "running", "pid_start": "old"},
        2: {"job_id": 2, "pid": 41, "state": "running", "pid_start": "current"},
        3: {"job_id": 3, "pid": 42, "state": "queued", "pid_start": "current"},
    }
    with patch.object(gpu.local_exec, "_JOBS", table), patch.object(gpu.local_exec, "_ensure_loaded"), \
         patch.object(gpu.local_exec, "_identity_matches", side_effect=lambda row: row["pid_start"] == "current"):
        assert gpu.local_exec.telemetry_job_roots({1, 2, 3}) == {41: 2}


def test_slurm_checks_live_job_ids_and_expands_allocated_nodes():
    jobs = SimpleNamespace(returncode=0, stdout="12|RUNNING|gpu[01-02]\n13|PENDING|(null)\n98|RUNNING|gpu03\n")
    hosts = SimpleNamespace(returncode=0, stdout="gpu01\ngpu02\n")
    gpu.expand_slurm_nodes.cache_clear()
    try:
        with patch.object(gpu.slurm, "_fake_enabled", return_value=False), \
             patch.object(gpu.shutil, "which", return_value="/usr/bin/squeue"), \
             patch.object(gpu.slurm, "_run", side_effect=[jobs, hosts]) as run:
            assert gpu.slurm_job_nodes({12, 13}) == ({12: {"gpu01", "gpu02"}}, True)
        assert run.call_args_list[1].args[0] == ["scontrol", "show", "hostnames", "gpu[01-02]"]
    finally:
        gpu.expand_slurm_nodes.cache_clear()


def test_node_requires_a_token_and_rejects_missing_remote_samples(monkeypatch):
    monkeypatch.setenv("SR_GPU_NODE_TOKEN", "test-secret")
    client = TestClient(create_node_app())
    assert client.get("/api/telemetry/node").status_code == 401
    with patch.object(gpu.NodeSampler, "sample", return_value=raw_node()):
        response = client.get("/api/telemetry/node", headers={"Authorization": "Bearer test-secret"})
    assert response.json()["node"] == "gpu01"
    assert response.headers["Cache-Control"] == "no-store"

    class Remote:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read(self, _limit):
            return json.dumps({**raw_node(), "sampled_at": time.time() - 30}).encode()

    with patch.object(gpu, "build_opener", return_value=SimpleNamespace(open=lambda *_a, **_kw: Remote())):
        assert gpu.fetch_node("gpu01", "http://gpu01/telemetry", "test-secret")["state"] == "unavailable"


def test_platform_endpoint_deduplicates_polls_and_keeps_offline_node(monkeypatch, tmp_path):
    monkeypatch.setenv("SR_AGENT_DB", str(tmp_path / "platform.db"))
    monkeypatch.setenv("SR_GPU_NODE_NAME", "gpu01")
    monkeypatch.setenv("SR_GPU_AGENT_NODE", "gpu01")
    monkeypatch.setenv("SR_LLM_MOCK", "0")
    monkeypatch.setenv("SR_GPU_REMOTE_NODES", '{"gpu02":"http://gpu02/api/telemetry/node"}')
    app = create_app()
    client = TestClient(app)
    try:
        offline = patch.object(gpu, "fetch_node", return_value=gpu.unavailable("gpu02"))
        with patch.object(gpu.NodeSampler, "sample", return_value=raw_node()) as sample, offline:
            first = client.get("/api/telemetry/gpus")
            second = client.get("/api/telemetry/gpus")
        assert first.status_code == 200 and first.json() == second.json()
        assert sample.call_count == 1
        local, remote = first.json()["nodes"]
        assert local["gpus"][0]["used_bytes"] == 72
        assert remote["state"] == "unavailable" and remote["gpus"] == []
    finally:
        app.state.store.close()
