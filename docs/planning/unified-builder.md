# Unified Dataset Builder 运行手册

## 输入与边界

在部署根目录操作。独立包依赖项目 backend 和 sr-api Python 环境，不需要模型端口、GPU、网络或重启服务。读取一个或多个已完成的工作目录，每个目录需要 tasks.jsonl 和 dataset-v3 下的 manifest.json、index.jsonl、train.jsonl、dev.jsonl。不要将 V5 自动生成的 dataset 直接改名。只接受 scoring=tool_v3 的 V3 导出。原始任务和历史导出只读。输入目录的末级名称须不同。

将完整的旧训练集和旧验证集重新分配，仅用于从未在旧数据上训练过的基座开展新实验。若评估已有适配器，请使用从未参与过其训练的外部盲测。旧版导出已排除的样本不会被恢复。预留固定 30 题和 24 条成对诊断题的标识与精确提示，近似语义仍需人工检查。

## 操作顺序

1. 解压。下面命令在同一终端执行。

    unzip -n unified-builder.zip

    export PYTHONPATH="$PWD/unified-builder:$PWD" && V4=work/agent-bench-weekend-v4 && V5=work/agent-bench-weekend-v5 && OUT=work/sft-unified-01

2. 可选预演。只用两版题单，不依赖 dataset-v3。此处不考虑候选过滤、上下文去重和训练上限。

    /opt/sr-venv/bin/python -m training.unified "$V4" "$V5" --plan

3. 检查输入。数据未齐时先补齐，已生成的版本跳过。

    ls -lh "$V4"/dataset-v3/manifest.json "$V5"/dataset-v3/manifest.json

如某一版只有已完成的 full 而没有 rescored-v3，先设定相应目录，以下以 V5 为例。

    D="$V5"

    /opt/sr-venv/bin/python -u unified-builder/rescore_v3.py "$D"

已有 rescored-v3 但缺 dataset-v3 时，仅需设置 D 并执行下一行。

    /opt/sr-venv/bin/python -u unified-builder/rescore_v3.py "$D" --build

4. 正式构建。父目录需有临时样本文件与输出文件的空间，建议至少留出两个源版本 train、dev 总体积的 2.5 倍。输出已存在时拒绝覆盖。失败后先看错误，不要删除原始数据。

    /opt/sr-venv/bin/python -u -m training.unified "$V4" "$V5" --out "$OUT" --dev-fraction 0.10 --seed 42

5. 复核。写入前也会自动执行一致性检查。

    /opt/sr-venv/bin/python -m training.unified --verify "$OUT"

    column -s ',' -t < "$OUT/families.csv"

    wc -l "$OUT"/*.jsonl

    /opt/sr-venv/bin/python -m json.tool "$OUT/manifest.json"

6. 可选 OOD 实验。将指定任务族与其关联组留给 dev_ood。可重复传 --ood-family。默认该文件为空。不建议在首轮移除关键修复能力。指定的是任务族，其他族仍可能用到同一工具。

    /opt/sr-venv/bin/python -m training.unified "$V4" "$V5" --out work/sft-unified-ood --ood-family v5-viewer --seed 42

7. 可选配额实验。下例对搜索和单图修复各设训练任务数上限，数值是示例。先分区后降采样，保持同一批源数据和种子时 dev 不变。不会复制稀缺数据，不按样本条数或 token 强制配平。

    printf '%s\n' '{"v5-search":400,"v5-single":500}' > work/unified-caps-example.json

    /opt/sr-venv/bin/python -m training.unified "$V4" "$V5" --out work/sft-unified-capped --caps work/unified-caps-example.json --seed 42

8. 在已安装 MS-SWIFT 的训练环境设置实际解释器 SWIFT_PY 与本地模型 MODEL_DIR，执行标签审计。用独立训练机时复制整个 OUT 和独立包，重新设置路径。preflight 默认检查 train/dev，dev_ood 为单独保留的额外集合。

    PYTHONPATH="$PWD/unified-builder:$PWD" "$SWIFT_PY" -m training.label_audit --model "$MODEL_DIR" --dataset "$OUT" --max-length 4096 --report work/unified-label-audit.json

## 如何解读

- train.jsonl、dev.jsonl 和 dev_ood.jsonl 为 MS-SWIFT 消息格式。继续使用 last_round，训练只读 train，验证显式使用 dev，禁用训练框架随机重分。qlora.py 当前仍为两步冒烟。
- families.csv 中 source_tasks 是原始题数，其余分为独立任务数及实际样本数。一题多步可输出多条。manifest.json 的 train/dev 以样本计。missing_from_dev 列出训练侧存在但没有常规验证样本的任务族。absent_families 列出全量输出均没有的任务族。
- 普通验证集有意与训练集共享任务族，按各族可用任务数近似取 10%。单独一组尽量留在训练，关联组不得拆分。shared_numeric_patterns 只提示数字归一化后的指令交叉，在常规验证中允许。旧 split_audit 的 family 报警不能直接用于这个分层策略。
- 绑定 PAN/MSS 场景、精确指令、同任务、相同来源 run、相同上下文，支持 tasks.jsonl 顶层 parent_task_id、lineage_id、source_run_id 及 environment 下 parent_task_id、episode_hash、run_id。新增谱系字段需在生成时写入，不可事后篡改已签入清单的题单。没记录的祖先关系无法推断。不同版本同 ID 不同定义直接报错。
- 规范化消息前缀移除易变的耗时和调用 ID。相同前缀、相同目标保留一条，目标冲突整组排除。工具列表差异不参与前缀区分，因此采用保守去重。只做确定性重复检测，不做语义近重复删除。index.jsonl 保留来源版本、原 split、原行号、run_id、step 和 group。rejected.jsonl 仅含本次新增的排除记录。
- 输出校验检查清单、文件、索引行与样本哈希、跨集合关联标识。校验用于一致性检查，无法替代对原始业务场景或真实模型回答的人工验收。
