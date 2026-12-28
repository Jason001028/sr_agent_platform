# Phase 3A / 3B · 内网首次 SFT 验收

从仓库根目录执行。以下用 4B 两步实验演示，所有路径按实际挂载替换。训练、推理使用独立离线环境，评测使用已有 Agent 环境。无需升级 sr-venv。基础包与离线环境变量见 [交付清单](qwen-offline-delivery.md)。每个终端先设置同一组变量。

```bash
ROOT=/run/media/root/SSD/workspace/wangrz/sr-sft; TRAIN=/opt/swift-train/bin/python; INFER=/opt/swift-infer/bin/python; AGENT=/opt/sr-venv/bin/python; MODEL="$ROOT/models/Qwen3.5-4B"; DATA="$ROOT/datasets/pilot"; EXP="$ROOT/experiments/4b-smoke-001"; export PYTHONNOUSERSITE=1
```

若暂未拆分推理环境，可将 INFER 指向 TRAIN。仅使用空闲的物理 GPU 1、2、3，已有占用超过 1024 MiB 时退出。每次只开一个服务，停服并等显存释放后再训练或切换。训练集目录需有 Builder 生成的 manifest.json、train.jsonl 和非空 dev.jsonl。联合导出先执行 `"$AGENT" -m training.unified --verify "$DATA"`。请保留原始模型和数据版本，实验目录可能含完整对话，放在仓库外的受控磁盘。

## 1. 诊断并冻结任务

```bash
"$TRAIN" -m training.doctor --model "$MODEL" --dataset "$DATA" --profile smoke --gpus 3 --output "$EXP"
```

检查 environment.json。包含 Python、glibc、依赖版本、GPU、BF16 计算、模型分片可读性、离线配置、Tokenizer、Processor、工具模板、SWIFT 预处理和 CLI 导入。qlora 档还会实际执行 NF4 算子。诊断失败返回非零。分片检查只读头部，模型交付仍应核对 SHA256SUMS。通过诊断不保证长上下文可用。

```bash
"$AGENT" -m training.compare_eval freeze --out "$EXP"
```

冻结 18 条 fixture 和 12 对反事实，共 42 条。benchmark.json 单列未纳入的 7 条 replay 和 5 条 live。评测任务、工具清单或相关评分代码变化会拒绝继续。脚本自测可运行 `"$AGENT" -m training.compare_eval smoke --out "$EXP"`，只在 scripted 子目录写入两轮模拟结果。

## 2. 基座评测

服务终端执行下行，默认只监听 127.0.0.1:8101。

```bash
"$INFER" -m training.serve_adapter --model "$MODEL" --gpu 3 --name sr-base --out "$EXP"
```

评测终端执行下行。确认服务已启动，若端口被占用，请换空闲端口并同步设置 --port 和评测的 --base-url。

```bash
"$AGENT" -m training.compare_eval baseline --out "$EXP" --model sr-base
```

检查 baseline.json 中 error 和未判定数量，再用 Ctrl+C 停止基座服务。该阶段可以在轨迹生产结束前独立完成。

## 3. 训练

```bash
"$TRAIN" -m training.finetune --model "$MODEL" --dataset "$DATA" --profile smoke --gpus 3 --output "$EXP"
```

会重跑诊断。追加 --dry-run 仅打印参数。观察 training.log 和 checkpoints/logging.jsonl，确认样本保留量、有效监督、可训练层及显存。超过 max_length 的样本按 delete 丢弃。training_metrics.json 的 verified 要求到达新的最终步、训练和验证 Loss 有限、标准 LoRA B 非零、Adapter 全部有限且存在优化器和调度器状态。gpu_peak_mib 为约两秒一次的整卡采样峰值，可能漏掉瞬时峰值。

若第 1 步完成后中断，可按下行恢复。仅接受本实验最新完整断点，已完成实验不再续训。损坏或部分写出的最新断点需先人工检查并单独归档。训练失败且无断点时使用新实验目录。

```bash
"$TRAIN" -m training.finetune --model "$MODEL" --dataset "$DATA" --profile smoke --gpus 3 --output "$EXP" --resume "$EXP/checkpoints/checkpoint-1"
```

## 4. 独立加载与验收

服务终端启动未合并的 Adapter。正式实验使用 training_metrics.json 记录的实际 checkpoint 路径。

```bash
"$INFER" -m training.serve_adapter --model "$MODEL" --adapter "$EXP/checkpoints/checkpoint-2" --gpu 3 --name sr-step2 --out "$EXP"
```

在评测终端检查工具名、调用 ID 和 JSON 参数。探针使用虚构工具，不执行生产操作。失败时检查模板、输出截断和模型能力，可继续评测并记录实际失败。

```bash
"$AGENT" -m training.adapter_infer --model sr-step2
```

```bash
"$AGENT" -m training.compare_eval finetuned --out "$EXP" --model sr-step2
```

结果见 finetuned.json、comparison.csv、report.md，按 ID 对照首次尝试。明细可通过 run_id 定位两侧 archive。只有两侧均为 pass/fail 才计入改善或退化，error、blocked 和 needs_review 单列。工具与参数准确率沿用 training.evaluate 的可观测分母，不能脱离覆盖率解读。含服务错误时命令返回非零，仍保留报告。中途退出可原命令接续，已生成阶段 JSON 则拒绝覆盖。仅重建报告用 `"$AGENT" -m training.experiment_report --out "$EXP"`。

## 5. 正式实验

每组使用新 EXP。lora_4b、lora_9b、qlora_27b 默认一轮、每 50 步保存和验证、保留 3 个断点。smoke 每步保存共两步。可复制 training/profiles 下的 YAML 文件并以 --profile 路径传入，max_steps 为正时优先于 epochs。QLoRA 基座和 Adapter 服务均追加 --strategy qlora 以对齐 NF4。多卡训练如 --gpus 1,2 使用单机 DDP，每卡完整副本，无法解决单卡放不下模型的问题。27B 的长度与显存须按真机采样调整。

基座和 Adapter 使用不同服务名，--out 记录本地部署路径、配置指纹、量化策略和 Adapter 哈希。外部兼容服务也可只传 --base-url 和 --model，此时只能核对服务公布的模型 ID，无法验证其权重。评测前后保持固定模型版本、推理精度与评测环境。脚本满分仅证明流程可运行，业务效果以真机两份 JSON 为准。
