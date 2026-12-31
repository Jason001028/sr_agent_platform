# 经典配色报告与训练工具部署

将本次 ZIP 解压到独立的空目录，进入该目录，按所选包执行对应的一组命令。新版脚本会核验归档与 Training 内的文件清单。请保留旧包以便回退。

## 全量包 platform.zip

包含前端、后端、SR 发布脚本及 Training。需要启用或更新单行遥感修复图时使用。预检通过后，暂停提交并确认无活动 SR 作业，再执行第二条。

```bash
bash deploy_v1.3_logo.sh --check
CONFIRM_SR_IDLE=1 bash deploy_v1.3_logo.sh
```

## 独立包 training-only.zip

适用于已部署平台，只更新训练工具及报告，保留现有 SR 修复逻辑。请在训练任务间隙执行，不重启服务，不自动启动训练。

```bash
bash deploy_v1.3_logo.sh --check-training
bash deploy_v1.3_logo.sh --training-only
```

## 1 预检和离线自测

部署后回到 sr-agent-platform 根目录执行。报告环境需能导入 backend 和绘图依赖。默认 API 解释器可用于已配好依赖的机器，否则将 REPORT_PY 改为独立环境的 Python 绝对路径。压缩包不含依赖、字体、模型或业务数据。可选设置 REPORT_FONT 指向中文字体文件。

```bash
export REPORT_PY=/opt/sr-venv/bin/python C3="$PWD/training-runtime:$PWD"
bash training-runtime/report.sh --check
```

如果缺依赖，可将 REPORT_PY 指向有后端依赖的独立环境，再执行下面一行。避免修改在线服务环境。

```bash
"$REPORT_PY" -m pip install --no-index --find-links ./wheelhouse -r training-runtime/requirements-report.txt
```

确认预检指向 training-runtime/training。系统缺少中文字体时在每条出图命令末尾加 --font /实际路径/中文字体.otf。下列自测不调用模型，不能用作微调成绩。

```bash
PYTHONPATH="$C3" "$REPORT_PY" -m training.compare_eval smoke --out work/c3-check
bash training-runtime/report.sh --experiment work/c3-check/scripted --out work/c3-check/report
```

## 2 轨迹与训练数据

按实际目录调整。仅有 tasks.jsonl 就能出预期图。full/results.jsonl 为原始尝试，full/archive 用于还原实际工具序列。rescored-v2 和 rescored-v3 存在时自动加入。每个版本按唯一任务 ID 统计至少一次入选，不能把尝试条数当作独立样本数。缺归档记 unavailable。输入请使用已写完的快照。

```bash
export RUN=work/agent-bench-weekend-v5 DATA=work/unified EXP=work/exp-lora
bash training-runtime/report.sh --campaign "$RUN" --out work/c3-data
```

--dataset 仅接 Unified Builder 的最终导出目录。需包含 manifest.json、families.csv、index.jsonl 等原始文件并通过校验。标签审计要使用实际 MS-SWIFT 环境，按实际模型和 profile 修改示例路径与长度。旧审计缺少区间时用新文件名重跑。审计报错先排查，不能凭图判断标签合格。

```bash
export SWIFT_PY=/opt/swift-venv/bin/python MODEL=/models/Qwen4B
PYTHONPATH="$C3" "$SWIFT_PY" -m training.label_audit --model "$MODEL" --dataset "$DATA" --max-length 4096 --report work/c3-labels.json
bash training-runtime/report.sh --campaign "$RUN" --dataset "$DATA" --labels work/c3-labels.json --out work/c3-audit
```

## 3 训练与资源监控

已有实验可直接跳到第 4 节。新实验沿用原有服务启动方式，先启动基座服务，确认 URL 和模型 ID。完成 baseline 后按既有流程释放训练卡。下列训练命令会真实启动训练，示例用 1,2,3 号卡，保留 0 号卡。profile 按实际模型选择。

```bash
PYTHONPATH="$C3" "$REPORT_PY" -m training.compare_eval baseline --out "$EXP" --base-url http://127.0.0.1:8101/v1 --model base
PYTHONPATH="$C3" "$SWIFT_PY" -u -m training.finetune --model "$MODEL" --dataset "$DATA" --profile lora_4b --gpus 1,2,3 --output "$EXP"
```

新版 finetune 自动采样，约 2 秒检查峰值，约 30 秒写一次 gpu.jsonl，满 1 小时首次打印，此后每小时一次。日志重定向时输出到重定向目标。监控到训练子进程结束为止。nvidia-smi 缺失不打断训练。记录设备整体显存、利用率、温度、功耗，能耗按相邻样本梯形积分，跳过超过 90 秒的空档，无法区分共享卡上的其他进程。

仅在旧训练进程已启动且没有自动采样时，另开终端设置 C3 和 EXP，执行下行。独立模式约 30 秒采样一次，每小时打印，训练完成后 Ctrl+C 结束。不要同时使用两种方式。

```bash
PYTHONPATH="$PWD/phase3c:$PWD" /opt/sr-venv/bin/python -u -m training.gpu_monitor --out "$EXP" --gpus 1,2,3
```

## 4 同题评测和交付

加载微调适配器并启动对应服务后，用服务实际公布的模型名，须与基座不同。已有 finetuned.json 时跳过评测。训练历史来自 training_metrics.json 或最新 checkpoint 的 trainer_state.json。缺少字段就跳过相应曲线。

```bash
PYTHONPATH="$C3" "$REPORT_PY" -m training.compare_eval finetuned --out "$EXP" --base-url http://127.0.0.1:8101/v1 --model sft
bash training-runtime/report.sh --campaign "$RUN" --dataset "$DATA" --labels work/c3-labels.json --experiment "$EXP" --out work/c3-final --transparent
```

多组实验可重复指定 --experiment，目录末级名称需不同。仅同题集摘要且同自测标识的组绘制对照图。消融需自行保持其他变量一致。首次工具混淆矩阵使用与实际序列最长前缀匹配的合法路径，只统计可读归档。未判定计入全量分母，单独列出。各阶段输入可单独提供，跨来源组合请核实属于同轮实验。

可选权重分析需报告环境另有 torch 和 safetensors。只支持单文件、统一秩和缩放的标准线性 LoRA 或 rsLoRA。按实际 checkpoint 路径修改，可将 --adapter 合并进上面的报告命令。

```bash
bash training-runtime/report.sh --experiment "$EXP" --adapter "$EXP/checkpoints/checkpoint-100" --out work/c3-weights --theme light
```

输出目录必须不存在。仅在输出目录的 `figures/` 下生成逐图编号的独立 SVG。图表文字转为路径，可直接插入支持 SVG 的演示文稿。使用 `--transparent` 生成透明背景，省略时采用经典浅灰白底、青绿和蓝色。旧命令的 `--dpi` 仍可传入，矢量图不依赖该参数。无需安装 python-pptx 或 openpyxl。图片可能含题目及工具参数，请留在内网并在外发前脱敏。脚本自测不能用作模型实测成绩。

## 3D 单次推理与单行修复图

修复素材随全量包更新，操作见文首。

### 每次发布自动生成一个横向 SVG

运行 repair_sr.py 的节点检测到 /DiskArray/tmp/wangrz 目录时默认启用。成功发布 PAN 并写入回执和日志后，向 /DiskArray/tmp/wangrz/trajectory/repair-rows/YYYYMMDD 写入一张自包含 SVG。每次成功发布一张，一个批次多个 PAN 会分别保存。未经过该发布入口的 Viewer 预览、手工微调和旧任务不自动出图。计算节点上的作业用户需要目录写权限。可在 SR 进程环境设置 SR_REPAIR_ROW_DIR 改目录，设为空字符串禁用。写入失败查看作业 stderr 中的 Repair row，不回滚修复。

图从有效写入像素最多的合成块中截取一个最大 640×640 的局部窗口，依次展示发布前 PAN、写入区域叠加、实际掩膜、掩膜内未经补偿的 SR、最终发布 PAN、最终相对原图的绝对 DN 差。三个灰度影像使用共享拉伸。标题和图脚包含影像名、窗口原点（从零开始）、边长、掩膜和变化像素数、色阶。没有补偿时两张 SR 图可能相同。差异只表示改动幅度。该图可直接插入支持 SVG 的 PPT。

```bash
find /DiskArray/tmp/wangrz/trajectory/repair-rows -type f -name '*.svg' -printf '%T+ %p\n' | sort -r | head -5
```

### 指定一次已结束的 Agent 推理生成报告

进入内网平台根目录。REPORT_PY 填入已安装 backend 依赖和 requirements-report.txt 的环境。DB 使用实际服务数据库路径。表中只读提取事件时间、工具名、参数字段名和用量，不导出原始指令和参数值。独立生成，避免每次闲聊都在盘阵保存一套 4K 文件。

```bash
export REPORT_PY=/opt/sr-venv/bin/python C3="$PWD/training-runtime:$PWD" DB=/DiskArray/tmp/wangrz/sr_agent_db/sr_agent.db REPORT_ROOT=/DiskArray/tmp/wangrz/trajectory/inference
"$REPORT_PY" -c "import os,sqlite3,pathlib; db=sqlite3.connect(pathlib.Path(os.environ['DB']).resolve().as_uri()+'?mode=ro',uri=True); print(*db.execute('SELECT run_id,model,status,datetime(finished_at,?) FROM agent_runs WHERE finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 10',('unixepoch',)),sep=chr(10))"
export RUN_ID=替换为上一步的run_id
bash training-runtime/report.sh --db "$DB" --run-id "$RUN_ID" --out "$REPORT_ROOT/$RUN_ID" --theme light
```

输出目录必须是新目录，缺少字体请附加 --font 指向本地中文字体。报告按单次 run_id 展示同轮分组和实际调用顺序，不推断跨审批因果关系，也不包含异步 SLURM 作业内部耗时。服务未返回 Token 时跳过对应读数。运行中的记录不可导出。

### 指定 Base / SFT 同题案例

EXP 指向已完成 baseline 和 finetuned 的同一固定集实验。--case-id 可重复指定。该报告含真实题目和调用参数，请在内网保管。脚本自测只用于演示。

```bash
bash training-runtime/report.sh --experiment "$EXP" --case-id eval-001 --out "$REPORT_ROOT/paired-001" --theme light
```
