import sys
from unittest.mock import Mock

import pytest

from training import qlora


def test_gpu_guard(monkeypatch):
    query = Mock(return_value="GPU-test, 1025\n")
    monkeypatch.setattr(qlora.subprocess, "check_output", query)
    with pytest.raises(ValueError):
        qlora.gpu_uuid(0)
    query.assert_not_called()
    with pytest.raises(RuntimeError):
        qlora.gpu_uuid(3)
    query.return_value = "GPU-test, 8\n"
    assert qlora.gpu_uuid(3) == "GPU-test"


def test_swift_smoke(tmp_path, monkeypatch):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}")
    output = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["qlora", "--gpu", "2", "--model", str(model),
                                    "--dataset", str(tmp_path), "--output", str(output)])
    monkeypatch.setattr(qlora.os, "environ", qlora.os.environ.copy())
    monkeypatch.setattr(qlora, "gpu_uuid", lambda _: "GPU-test")
    check, run, verify = Mock(), Mock(), Mock()
    monkeypatch.setattr(qlora, "preflight", check)
    monkeypatch.setattr(qlora.subprocess, "run", run)
    monkeypatch.setattr(qlora, "verify_adapter", verify)
    qlora.main()
    check.assert_called_once_with(tmp_path.resolve())
    cmd = run.call_args.args[0]
    assert cmd[:3] == [sys.executable, "-m", "swift.cli.sft"]
    options = dict(zip(cmd[3::2], cmd[4::2]))
    assert options["--dataset"] == str(tmp_path.resolve() / "train.jsonl")
    assert options["--loss_scale"] == "last_round"
    assert options["--bnb_4bit_quant_type"] == "nf4"
    verify.assert_called_once_with(output.resolve() / "checkpoint-2")
    with pytest.raises(SystemExit):
        qlora.main()
    run.assert_called_once()
