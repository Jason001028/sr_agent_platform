import json
import sys
from types import SimpleNamespace
import pytest

from training import encoded_dataset as cache, doctor, finetune, swift_compat
from training.experiment import save, read


class Vector(list):
    def tolist(self):
        return list(self)


class Template:
    @staticmethod
    def safe_decode(ids):
        return "tool" + str(ids[-1])

    @staticmethod
    def data_collator(rows):
        return {k: [Vector(r[k]) for r in rows] for k in ("labels", "input_ids")}


def encode(row):
    assert row["tools"] == [{"schema": {}}, {"schema": "text"}]
    token = row["i"] % 3
    ids = [4] * row["i"] + [token]
    return dict(
        input_ids=ids, labels=[-100] * row["i"] + [token], attention_mask=[1] * len(ids)
    )


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    model, src, out = [tmp_path / p for p in ("model", "src", "cache")]
    save(model / "config.json", {})
    save(src / "manifest.json", dict(train=513, dev=6, loss_scale="last_round"))
    for split, n in (("train", 513), ("dev", 6)):
        with (src / (split + ".jsonl")).open("w") as f:
            for i in range(1, n + 1):
                call = dict(function=dict(name=f"tool{i%3}"))
                f.write(
                    json.dumps(
                        dict(
                            i=i,
                            tools=[{"schema": {}}, {"schema": "text"}],
                            messages=[dict(role='user'), dict(role='assistant', tool_calls=[call])],
                        )
                    )
                    + "\n"
                )
    monkeypatch.setattr(cache, "version", lambda _: "test")
    monkeypatch.setattr(cache, "encoder", lambda _: (Template(), encode))
    monkeypatch.setattr(cache, "preflight", lambda _: None)

    class FakeSwift:
        def _prepare_dataset(self):
            raise AssertionError("raw Arrow loader called")

    monkeypatch.setitem(
        sys.modules, "swift.pipelines.train.sft", SimpleNamespace(SwiftSft=FakeSwift)
    )
    return model, src, out


def test_cache_lifecycle(inputs):
    model, src, out = inputs
    cache.build(*inputs, 10240)
    assert read(out / "manifest.json")["stats"]["train"]["supervised"] == 513
    check = cache.verify(out, model, src, 10240, "micro")
    assert check["train"]["longest"] == 514
    assert check["dev"]["rows"] == 4
    job = swift_compat.pipeline()()
    job.cache, job.stage = out, "micro"
    train, dev = job._prepare_dataset()
    assert (len(train), len(dev)) == (8, 4)
    assert len({r["tool"] for r in train.rows}) == 3
    assert len({r["line"] for r in train.rows}) == 8
    assert train[0]["labels"] == [-100] * 513 + [0]
    assert cache.EncodedDataset(out, "train")[512] == train[0]
    with pytest.raises(ValueError, match="requires"):
        cache.EncodedDataset(out, "dev", "smoke")
    with pytest.raises(ValueError, match="new cache"):
        cache.build(*inputs, 10240)
    with pytest.raises(ValueError, match="Stale"):
        cache.verify(out, model, src, 4096, "full")
    (out / "train-0001.jsonl").write_bytes(b"bad")
    with pytest.raises(ValueError, match="Corrupt"):
        cache.verify(out, model, src, 10240, "full")


def test_failed_build_not_published(inputs):
    with pytest.raises(ValueError, match="train:3:.*over_limit"):
        cache.build(*inputs, 3)
    assert not inputs[2].exists()


def test_bad_collator_and_tokenizer(inputs, monkeypatch):
    model, src, out = inputs
    cache.build(*inputs, 10240)
    monkeypatch.setattr(
        Template, "data_collator", lambda self, rows: dict(input_ids=[Vector([])])
    )
    with pytest.raises(ValueError, match="Batch changed"):
        cache.verify(out, model, src, 10240, "micro")
    save(model / "tokenizer.json", {})
    with pytest.raises(ValueError, match="Stale"):
        cache.verify(out, model, src, 10240, "micro")


@pytest.mark.parametrize(
    "stage,steps", [("micro", 2), ("smoke", 10), ("pilot", 30), ("full", -1)]
)
def test_encoded_command(stage, steps):
    args = doctor.arguments().parse_args(
        [
            "--model",
            "m",
            "--dataset",
            "d",
            "--profile",
            "lora_4b_10k",
            "--gpus",
            "1,2,3",
            "--output",
            "o",
            "--encoded",
            "c",
            "--stage",
            stage,
        ]
    )
    args.resume = None
    settings = doctor.settings_for(args)
    cmd = finetune.command(args, settings)
    assert "training.swift_compat" in cmd and "torch.distributed.run" in cmd
    assert cmd[cmd.index("--max_steps") + 1] == str(steps)
    assert cmd[cmd.index("--stage") + 1] == stage
    assert settings["max_length"] == 10240
    if stage != "full":
        assert settings["save_steps"] == steps
        args.encoded = None
        with pytest.raises(ValueError, match="require"):
            doctor.settings_for(args)
