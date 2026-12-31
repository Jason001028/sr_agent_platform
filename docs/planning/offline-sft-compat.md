# V5 离线 SFT 操作手册

适用于已完成 V2 环境安装的 EL7 节点、MS-SWIFT 4.6.2、Qwen3.5-4B 和 V5 文本工具轨迹。保持原始 JSONL 与工具定义，复用 label_audit 的 last_round 编码。此路径不接收图像张量、变长打包或流式训练。每次只复制一行命令。

## 更新训练运行时

将 training-only.zip 放在平台根目录。使用 root 和 Bash，先确认没有其他训练任务正在更新同一运行时。检查通过才激活。保留旧运行时备份，不重启 API。

```bash
cd /run/media/root/SSD/workspace/wangrz/sr-agent-platform
```

```bash
export PATCH_DIR="$(mktemp -d "$PWD/work/sft-update-XXXXXX")" && unzip training-only.zip -d "$PATCH_DIR" && ARCHIVE_DIR="$PATCH_DIR" bash "$PATCH_DIR/deploy_v1.3_logo.sh" --check-training && ARCHIVE_DIR="$PATCH_DIR" bash "$PATCH_DIR/deploy_v1.3_logo.sh" --training-only
```

## 恢复训练终端环境

每次新开 Bash 都在平台根目录执行下列各行。GPU 0 留给生产，确认物理 GPU 3 空闲后再执行。不要把训练环境写入系统服务。

```bash
nvidia-smi
```

```bash
export ROOT=/run/media/root/SSD/workspace/wangrz/sr-sft RELEASE=/DiskArray/tmp/wangrz/20261222-v2-llm DATA="$PWD/work/unified-v5-001" PYTHONPATH="$PWD/training-runtime:$PWD"
```

```bash
export ENV="$ROOT/envs/20261222-v2/qlora" MODEL="$RELEASE/models/Qwen3.5-4B" CACHE="$ROOT/datasets/v5-qwen35-4b-10240-001"
```

```bash
source /opt/rh/devtoolset-10/enable && export CC=/opt/rh/devtoolset-10/root/usr/bin/gcc CXX=/opt/rh/devtoolset-10/root/usr/bin/g++ TRAIN="$ENV/bin/python" CUDA_DEVICE_ORDER=PCI_BUS_ID PYTHONNOUSERSITE=1 HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 PIP_NO_INDEX=1
```

```bash
export PATH="$ENV/bin:$PATH" LD_LIBRARY_PATH="$(find "$ENV/lib/python3.10/site-packages/nvidia" -type d -name lib | paste -sd: -):$ENV/lib:$LD_LIBRARY_PATH"
```

```bash
"$TRAIN" -c "import training.encoded_dataset as c; print(c.__file__)" && df -h "$ROOT"
```

确认路径包含 training-runtime。若旧工作区中另有 training 包，先排除同名包遮蔽。

## 一次预编码

仅首次或源数据、模型配置、模板、Tokenizer、编码版本、最大长度变化时执行。新缓存使用新目录，避免覆盖。每 512 条一个分片。在同一文件系统临时目录构建完毕后发布。缓存与源数据同等敏感。

```bash
CUDA_VISIBLE_DEVICES=3 "$TRAIN" -u -m training.encoded_dataset --model "$MODEL" --dataset "$DATA" --max-length 10240 --output "$CACHE"
```

核对本次 V5 的已知审计基准。若不符先检查数据版本及模板，勿继续训练。

```bash
"$TRAIN" -c "import json,os; s=json.load(open(os.environ['CACHE']+'/manifest.json'))['stats']; print(s); assert s==dict(train=dict(rows=6449,tokens=61031267,supervised=420214,longest=10062),dev=dict(rows=724,tokens=6865821,supervised=46715,longest=10056))"
```

## GPU 3 两步试训

先设置阶段。Micro 从训练集选 8 条、验证集选 4 条，包含最长样本并优先覆盖不同工具。实际单卡只训练两步，每步一个样本，随机采样不保证训练到最长行。最后一步验证并保存。不要追加 streaming 或 remove_unused_columns。

```bash
export STAGE=micro GPUS=3
```

每次新实验重新执行以下两行。启动器自动运行 doctor，校验缓存指纹、文件摘要、索引及原始数据，抽取每个 split 最多三条重新编码并用模板组批。之后加载模型并进入训练。启动器按物理编号设置可见设备。

```bash
export EXP="$ROOT/experiments/4b-v5-$STAGE-$(date +%Y%m%d-%H%M%S)" && mkdir -p "$EXP"
```

```bash
nohup "$TRAIN" -u -m training.finetune --model "$MODEL" --dataset "$DATA" --encoded "$CACHE" --stage "$STAGE" --profile lora_4b_10k --gpus "$GPUS" --output "$EXP" > "$EXP/launcher.log" 2>&1 < /dev/null & echo $!
```

```bash
tail -n 40 -F "$EXP/launcher.log" "$EXP/training.log"
```

预检期间 training.log 暂时不存在属正常现象。等待 failed: [] 和 Encoded train/dev 8 4。Ctrl+C 仅停止查看。预检失败查 environment.json，训练失败查 training.log，禁止仅凭 PID 或显存判定完成。

```bash
"$TRAIN" -c "import json,os; d=json.load(open(os.environ['EXP']+'/training_metrics.json')); print({k:v for k,v in d.items() if k not in ('history','command')}); assert d['status']=='verified' and d['stage']==os.environ['STAGE'] and (d['stage']!='micro' or d['step']==2)"
```

verified 包含末步、loss、eval_loss、优化器状态、非零 LoRA B 和有限权重检查。存在梯度日志时也检查梯度。另需加载 Adapter 做真实推理，才能评估任务收益。GPU 采样值可能低于瞬时峰值。

## 扩大实验

上一个实验验收通过且资源空闲后，选一行，再重新执行新实验目录及后台命令。每次从基座开始。各阶段只改变样本范围、步数、梯度累积和评估保存间隔。不要用 Micro 的时间直接外推全量耗时。

```bash
export STAGE=smoke GPUS=3
```

Smoke 选 64/16 条，10 步。先确认 GPU 1、2、3 都空闲，再进行三卡 Pilot 或 Full。

```bash
export STAGE=pilot GPUS=1,2,3
```

Pilot 选 256/32 条，30 步。Full 使用完整 train/dev，按配置训练一轮。

```bash
export STAGE=full GPUS=1,2,3
```

若显存不足，先停在 Micro。普通 DDP 仍需每卡容纳模型副本。续训使用相同实验目录、缓存、阶段、卡号和配置，在原训练命令追加 --resume 并指定最后一个完整的未结束 checkpoint。若需要恢复原生入口，去掉 --encoded 和 --stage，使用新实验目录。当前离线 datasets 4.0.0 仍存在原生 Json 导入问题。

