"""Offline import and optional GPU LoRA optimizer-step probe."""
import sys
import torch
import torchvision
import pyarrow
from swift.dataset.preprocessor.core import MessagesPreprocessor
from transformers import Qwen3Config, Qwen3ForCausalLM
from peft import LoraConfig, get_peft_model

print(sys.executable, torch.__version__, torch.version.cuda, torchvision.__version__, pyarrow.__version__)
assert torch.version.cuda == "11.8"
MessagesPreprocessor()
gpu = "--gpu" in sys.argv
if gpu:
    assert torch.cuda.device_count() == 1 and torch.cuda.is_bf16_supported()
    print(torch.cuda.get_device_name(0))
model = Qwen3ForCausalLM(Qwen3Config(
    vocab_size=128, hidden_size=64, intermediate_size=128, num_hidden_layers=1,
    num_attention_heads=4, num_key_value_heads=2, head_dim=16,
))
if gpu:
    model = model.to("cuda", dtype=torch.bfloat16)
model = get_peft_model(model, LoraConfig(r=4, target_modules=["q_proj", "v_proj"]))
optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3)
tokens = torch.randint(0, 128, (1, 16), device=model.device)
loss = model(input_ids=tokens, labels=tokens).loss
loss.backward()
assert torch.isfinite(loss) and any(p.grad is not None and p.grad.abs().sum() > 0 for p in model.parameters())
optimizer.step()
print("Tiny Qwen3 LoRA step OK", loss.item())
