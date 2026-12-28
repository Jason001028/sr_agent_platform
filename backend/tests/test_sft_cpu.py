"""Optional offline PEFT test. No downloads or GPU needed."""

import pytest

from training.qlora import verify_adapter


def test_tiny_qwen_lora_roundtrip(tmp_path):
    torch = pytest.importorskip("torch")
    pytest.importorskip("peft")
    from peft import LoraConfig, get_peft_model, PeftModel
    from transformers import Qwen3Config, Qwen3ForCausalLM

    cfg = Qwen3Config(
        vocab_size=64,
        hidden_size=32,
        intermediate_size=64,
        num_hidden_layers=1,
        num_attention_heads=2,
        num_key_value_heads=2,
        head_dim=16,
    )
    torch.manual_seed(42)
    base = Qwen3ForCausalLM(cfg).eval()
    base.save_pretrained(tmp_path / "base")
    ids = torch.tensor([[1, 2, 3, 4, 5]])
    before = base(ids).logits.detach()
    model = get_peft_model(
        base,
        LoraConfig(r=4, target_modules=["q_proj", "v_proj"], task_type="CAUSAL_LM"),
    )
    folder = tmp_path / "adapter"
    model.save_pretrained(folder)
    with pytest.raises(ValueError, match="nonzero"):
        verify_adapter(folder)
    model.train()
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.01)
    model(ids, labels=ids).loss.backward()
    optimizer.step()
    model.eval()
    after = model(ids).logits.detach()
    assert not torch.allclose(before, after)
    model.save_pretrained(folder)
    verify_adapter(folder)
    restored = PeftModel.from_pretrained(
        Qwen3ForCausalLM.from_pretrained(tmp_path / "base"), folder
    ).eval()
    torch.testing.assert_close(restored(ids).logits, after)
