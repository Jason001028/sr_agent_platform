import sys
from types import SimpleNamespace

import pytest

from deploy.sft import holiday_queue as q


def test_job_scope(tmp_path):
    args = ["python", "-m", "training.finetune", "--output", str(tmp_path)]
    assert q.matches(args, "training.finetune", "--output", tmp_path)
    assert not q.matches(args, "training.finetune", "--output", tmp_path.parent)


def test_probe_mapping(monkeypatch):
    class Probe:
        returncode = 0

        def communicate(self, timeout):
            return b"3, C, 20000\n1, A, 0\n2, B, 0", None

    monkeypatch.setattr(q.subprocess, "Popen", lambda *a, **kw: Probe())
    assert q.healthy("ABC")
    assert not q.healthy("ACB")
    assert not q.healthy("ABC", idle=True)


def test_attach_hang_recover_once(tmp_path, monkeypatch):
    exp = tmp_path / "exp"
    queue = tmp_path / "queue"
    queue.mkdir()
    q.save(exp / "config.json", {})
    ck = exp / "checkpoints/checkpoint-50"
    ck.mkdir(parents=True)
    for i in range(3):
        (ck / f"rng_state_{i}.pth").write_bytes(b"test")
    monkeypatch.setattr(q, "state", lambda _: dict(global_step=50, max_steps=269))
    active = [(42, "torchrun")]
    monkeypatch.setattr(q, "processes", lambda _: active.copy())
    monkeypatch.setattr(q.os, "kill", lambda pid, sig: active.clear())
    monkeypatch.setattr(q.time, "sleep", lambda _: None)
    probes = iter([False]*3 + [True]*3)
    monkeypatch.setattr(q, "healthy", lambda *a, **kw: next(probes))
    launched = []

    def launch(cmd, **kw):
        launched.append(cmd)
        return SimpleNamespace(poll=lambda: 1)

    monkeypatch.setattr(q.subprocess, "Popen", launch)
    with pytest.raises(RuntimeError, match="Stage failed"):
        q.train(queue, exp, "m", "d", "c", "p", "full", [], True)
    assert len(launched) == 1 and launched[0][-2:] == ["--resume", str(ck)]
    with pytest.raises(RuntimeError, match="retry unavailable"):
        q.train(queue, exp, "m", "d", "c", "p", "full", [], True)
    (ck / "rng_state_1.pth").unlink()
    with pytest.raises(FileNotFoundError):
        q.latest(exp)


def test_stage_order(tmp_path, monkeypatch):
    exp = tmp_path / "exp"
    model = tmp_path / "Qwen3.5-4B"
    q.save(tmp_path / "Qwen3.5-9B/config.json", {})
    q.save(tmp_path / "manifest.json", {})
    q.save(exp / "config.json", dict(stage="full", gpus=q.GPUS, profile=q.profile("lora_4b_10k"),
                                     model=str(model), dataset=str(tmp_path), encoded=str(tmp_path)))
    q.save(exp / "environment.json", dict(checks=dict(gpu_uuid=dict(value=list("abc")))))
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(flock=lambda *args: None, LOCK_EX=1, LOCK_NB=2))
    monkeypatch.setattr(sys, "argv", ["queue", "--exp", str(exp)])
    monkeypatch.setattr(q, "offline", lambda: None)
    monkeypatch.setattr(q, "processes", lambda *_: [])
    monkeypatch.setattr(q, "healthy", lambda *a, **kw: True)
    steps = []
    monkeypatch.setattr(q, "train", lambda *args: steps.append(args[1].name))
    monkeypatch.setattr(q.subprocess, "run", lambda *a, **kw: steps.append("encode"))
    q.main()
    assert steps == ["exp", "encode", "9b-micro", "9b-pilot", "9b-full"]


def test_hash_must_match(tmp_path):
    ck = tmp_path / "checkpoints/checkpoint-269"
    q.save(ck / "trainer_state.json", dict(global_step=269, max_steps=269))
    weights = ck / "adapter_model.safetensors"
    weights.write_bytes(b"ok")
    q.save(tmp_path / "training_metrics.json", dict(status="verified", checkpoint=str(ck),
           stage="full", step=269, adapter_sha256=q.fingerprint(weights)))
    assert q.verified(tmp_path, "full")
    weights.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="hash"):
        q.verified(tmp_path, "full")
