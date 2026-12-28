from argparse import Namespace
import json
import sys
import pytest

from training import finetune, serve_adapter, adapter_infer, compare_eval
from training.experiment import devices, profile, save, read
from training.experiment_report import report


def options(tmp_path):
    return Namespace(
        model=tmp_path / "base",
        dataset=tmp_path,
        output=tmp_path,
        gpus=[2],
        resume=None,
    )


def test_launch(tmp_path):
    a = options(tmp_path)
    cmd = finetune.command(a, profile("smoke"))
    assert cmd[2] == "swift.cli.sft" and "--quant_bits" not in cmd
    assert cmd[cmd.index("--max_steps") + 1] == "2"
    assert str(tmp_path / "dev.jsonl") in cmd
    a.gpus = devices("1,3")
    a.resume = tmp_path / "checkpoint-10"
    for name in ["lora_4b", "lora_9b", "qlora_27b"]:
        cmd = finetune.command(a, profile(name))
        assert "torch.distributed.run" in cmd and str(a.resume) in cmd
        assert ("nf4" in cmd) == (name == "qlora_27b")
        assert cmd[cmd.index("--max_steps") + 1] == "-1"
    for val in ("0", "2,2", "1,4"):
        with pytest.raises(ValueError):
            devices(val)
    bad = tmp_path / "bad.yaml"
    save(bad, dict(profile("smoke"), learning_rate=-1))
    with pytest.raises(ValueError):
        profile(str(bad))


def test_checkpoint_and_metrics(tmp_path, monkeypatch):
    a = options(tmp_path)
    folder = tmp_path / "checkpoints/checkpoint-2"
    info = dict(
        global_step=2, max_steps=2, log_history=[dict(step=2, loss=1, eval_loss=2)]
    )
    save(folder / "trainer_state.json", info)
    with pytest.raises(ValueError, match="optimizer"):
        finetune.state(folder)
    for filename in ["optimizer.pt", "scheduler.pt", "adapter_model.safetensors"]:
        (folder / filename).touch()
    monkeypatch.setattr(finetune, "verify_adapter", lambda p: None)
    monkeypatch.setattr(
        finetune.subprocess, "check_output", lambda *args, **kwargs: "2, 10240\n"
    )
    cmd = [sys.executable, "-c", "print(1)"]
    finetune.train(a, cmd, 0)
    path = tmp_path / "training_metrics.json"
    assert read(path)["eval_loss"] == 2
    with pytest.raises(ValueError, match="new final"):
        finetune.train(a, cmd, 2)
    assert read(path)["status"] == "failed"
    info["log_history"][0].pop("eval_loss")
    save(folder / "trainer_state.json", info)
    with pytest.raises(ValueError, match="eval_loss"):
        finetune.train(a, cmd, 0)


def test_service_and_contract(tmp_path, monkeypatch):
    a = Namespace(
        model=tmp_path, adapter=None, port=8101, name="base", strategy="qlora"
    )
    cmd = serve_adapter.command(a)
    assert "--adapters" not in cmd and "127.0.0.1" in cmd and "nf4" in cmd
    a.adapter = tmp_path / "checkpoint-2"
    assert serve_adapter.command(a)[-1] == str(a.adapter)
    path = tmp_path / "response.json"
    monkeypatch.setattr(adapter_infer, "urlopen", lambda req, timeout: path.open("rb"))
    for scene in ["SR001", "wrong"]:
        call = dict(
            id="call-1",
            function=dict(
                name="lookup_scene", arguments=json.dumps(dict(scene_id=scene))
            ),
        )
        save(path, dict(choices=[dict(message=dict(tool_calls=[call]))]))
        if scene == "wrong":
            with pytest.raises(ValueError):
                adapter_infer.probe("http://localhost", "base")
        else:
            assert adapter_infer.probe("http://localhost", "base") == call


def test_deployment_pair(tmp_path):
    a = Namespace(
        model=tmp_path,
        adapter=None,
        port=8101,
        name="base",
        strategy="lora",
        out=tmp_path / "out",
    )
    save(tmp_path / "config.json", {})
    serve_adapter.record_service(a)
    a.adapter = tmp_path / "ckpt"
    a.adapter.mkdir()
    (a.adapter / "adapter_model.safetensors").write_bytes(b"first")
    a.name = "after"
    a.strategy = "qlora"
    with pytest.raises(ValueError, match="precision"):
        serve_adapter.record_service(a)
    a.strategy = "lora"
    serve_adapter.record_service(a)
    (a.adapter / "adapter_model.safetensors").write_bytes(b"second")
    with pytest.raises(ValueError, match="changed"):
        serve_adapter.record_service(a)


def test_freeze_and_drift(tmp_path):
    suites, paired, key = compare_eval.freeze(tmp_path)
    assert len(suites["eval"]) == 42 and len(paired) == 24
    assert compare_eval.freeze(tmp_path)[2] == key
    save(tmp_path / "benchmark.json", {})
    with pytest.raises(ValueError, match="changed"):
        compare_eval.freeze(tmp_path)


def test_agent_over_local_http(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from backend.config import Config
    from training.fixtures import scripted
    from training.rollout import run_task
    from training.tasks import registry, load_tasks

    task = next(
        t
        for t in load_tasks()["eval"]
        if t["environment"]["mode"] == "fixture" and t["expected"]["paths"][0]
    )
    answer = scripted(task)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = answer(request["messages"], request["tools"])
            calls = [
                dict(
                    id=c["id"],
                    type="function",
                    function=dict(name=c["name"], arguments=c["arguments"]),
                )
                for c in reply["tool_calls"]
            ]
            message = dict(role="assistant", content=reply["content"], tool_calls=calls)
            body = json.dumps(
                dict(
                    id="test",
                    object="chat.completion",
                    created=1,
                    model="local",
                    choices=[
                        dict(
                            index=0,
                            message=message,
                            finish_reason=reply["finish_reason"],
                        )
                    ],
                )
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            cfg = Config(
                f"http://127.0.0.1:{server.server_port}/v1",
                "local",
                "local",
                4096,
                0,
                10,
                llm_stream=False,
            )
            row = run_task(task, cfg, registry(), tmp_path)
            assert row["status"] == "pass" and row["calls"] > 0, row
        finally:
            server.shutdown()
            worker.join()


def test_attribution(tmp_path):
    from training.evaluate import summary

    for stage, statuses in [
        ("baseline", ["pass", "fail", "error"]),
        ("finetuned", ["fail", "pass", "pass"]),
    ]:
        results = [
            dict(
                id=str(i),
                status=s,
                category="recovery",
                mode="fixture",
                reasons=["bad_argument"] if s == "fail" else [],
            )
            for i, s in enumerate(statuses)
        ]
        data = dict(
            benchmark="x",
            smoke=False,
            model=stage,
            summary=summary(results),
            results=results,
            pairs=dict(overall=dict(both_strict=0, pairs=0)),
        )
        save(tmp_path / (stage + ".json"), data)
    report(tmp_path)
    csv = (tmp_path / "comparison.csv").read_text(encoding="utf-8-sig")
    assert all(x in csv for x in ("bad_argument", "ungraded", "regression", "gain"))
    save(tmp_path / "finetuned.json", dict(data, benchmark="wrong"))
    with pytest.raises(ValueError, match="Incompatible"):
        report(tmp_path)
