# 遥感 Agent 轨迹增强与 SFT 适配调研及运行手册

2026-12-28 · 适用 Weekend V4、V5、Verifier V3。三个原型使用独立目录。不会修改生产后端、归档、数据集或原来的评分策略。

## 决策摘要

先验证训练信号和评测覆盖，再扩数据。第一次实验仅改变 LoRA 权重，固定模型基线、提示、工具定义、模板、评测题、推理预算。第二次只改变数据构成，比较等监督 token 预算的普通采样与针对性增强。模型端口、权重哈希、模型名、解码配置、代码版本和题单摘要要随结果保存。候选覆盖率和离线脚本通过率都不能代替模型验收。

## 1. 本地题单审计

按每道题第一条标准路径统计。将指令中连续阿拉伯数字归一为 #，保留所有其他字符。得到的是重复度线索，不能直接据此删除样本。下表为过滤前任务数，尚未读取内网模型归档。

| 指标 | V4 | V5 |
|---|---:|---:|
| 题数 | 4000 | 8000 |
| 去数字后的指令模式 | 125 | 416 |
| 按顺序统计工具名序列 | 13 | 17 |
| 一次调用 | 2979 | 4268 |
| 两次调用 | 795 | 2715 |
| 三次调用 | 226 | 981 |
| 四次调用 | 0 | 36 |
| 默认分组划入 dev | 266 | 400 |

training/dataset.py 的 partitions 按关联组数量取约 10%，不保证样本数或能力分布。对本地原题单，V4 dev 仅含 batch_plan 226 和 lookup 40，V5 dev 仅含 timeout 400。这意味着单独用 V5 时，训练端缺少这整个重试任务族。过滤后可能更少。保留这些分组可以测试未见任务迁移，但不宜按其平均损失评判整体业务。固定 30 题、成对诊断题和独立真实工单盲测应分别汇报，避免用测试题迭代训练样本。

training/qlora.py 仍为 2 步冒烟，默认 max_length 4096、delete、eval_strategy no。生成时的 4096 是回复预算，训练长度还包含系统、工具定义、历史和返回值。多步恢复样本可能在此处大量流失。先测实际分布，再决定压缩工具返回或提高长度。不要截断掉当前监督调用或必要的前置证据。

## 2. 研究对应的工程选择

| 优先级 | 方法及依据 | 针对本项目的决策 |
|---|---|---|
| P0 | [MS-SWIFT 4.6.2 Agent 模板](https://swift.readthedocs.io/en/v4.6/Instruction/Agent-support.html)及[命令行参数](https://swift.readthedocs.io/en/latest/Instruction/Command-line-parameters.html) | JSON 校验后检查真实模板的 labels、loss_scale、过长删除。按工具看损失，尤其关注恢复与多调用。 |
| P0 | [τ-bench](https://arxiv.org/abs/2406.12045)强调状态与多次可靠性 | 保留独立任务通过率、同题多次全通过率、不同观测双分支正确率三个指标。V4 至少一次入选不能代表一次推理成功率。 |
| P0 | [ToolRobustBench](https://arxiv.org/abs/2608.23635)分阶段扰动 | 保持指令和初始快照相同，只变一个返回值。基线与微调后对照，检查是否读取工具返回。先做批次、项目、阈值、超时。 |
| P0 | [AgentAbstain](https://arxiv.org/abs/2607.10059)考查何时不应行动 | 补齐零调用与停止分支。V5 clarify 的正样本仅监督工作区查询，学不到随后如何提问。将澄清、拒绝越权、等待确认作为独立终止监督，仅用人工审核的短答案。 |
| P1 | [ToolACE-MT](https://arxiv.org/abs/2508.12685)的交互骨架和离线验证 | 扩充真实多轮用户纠正，例如改型号、撤销选区、只看预览，严格区分多次工具调用与多轮用户交互。优先增强状态变化，最后改写措辞。 |
| P1 | [ToolAnchor](https://arxiv.org/abs/2607.14145)研究工具集扩充后的既有行为惯性 | 用同一批内容，成对区分左侧清单导出与生产统计导出、已有标签与重新视觉筛选。随机改变工具顺序供测试，保持接口语义不变。 |
| P1 | [轨迹筛选 LoRA 研究](https://arxiv.org/abs/2607.17205) | 论文来自代码 Agent，不能照搬其数量阈值。按相同训练 token 预算做随机与覆盖均衡采样消融。对同一任务的多步投影记录权重，避免长轨迹天然占优。 |

论文提供实验设计线索，未在本项目复现论文数值。新论文以预印本为主。上述优先级是针对现有数据的工程判断。

## 3. 开发顺序与验收

1. 本轮已交付三个诊断原型。先做基线并记录失败明细。若实际标签全空、目标缺失或历史标签异常，暂停正式训练，抽查渲染结果。长度问题按工具分别汇总。
2. 下一模块建议做联合切分器。读取两版原始任务与已验证候选，按场景、原始 run、源任务及增强谱系绑定。先留出 30 题和本包诊断族，随后按工具能力和难度在组级切分。分别维护已见能力的新情境验证与未见模板迁移验证。精确冲突隔离，近似文本只报警。不要直接拼接两版 train/dev。
3. 再做停止动作投影。新字段 supervision_kind 取 tool、clarify、wait、refuse。tool 继续沿用现有 verifier 和 projector。文字目标须有明确触发条件、工具证据及人工确认。伪造审批、已过期计划、选区变动都不能被用户一句“已确认”覆盖。生产权限仍由后端验证。当前工具专用 preflight 不能直接接收纯文字目标。
4. 试建 100 组全新训练对，建议各 25 组覆盖范围选择、过期审批、检索/导出歧义、超时与不可重试错误。每组只改变一个观测或限制，保留相同初始状态，重跑 Fixture 生成后续历史。不要把失败动作换成正确答案后继续沿用旧返回。按 parent_id 整组分区。此次 12 对题只用于诊断，不进入训练。
5. 首轮先用同一基础模型做两步硬件试跑，再单独建立可配置步数、按验证集评估和检查点回滚的正式训练入口。优先用单模型串行完成基线和 LoRA 对照。报告按族宏平均、参数正确率、错误启动次数、双分支正确数、重试成功率和实际 token 成本。少量诊断题报告分子分母，不声称统计显著。固定回归集有越权案例就阻止上线。
6. 暂缓大规模 DPO、多 Teacher 并发和图像编码器训练。失败轨迹先定位第一处错误，配对偏好数据需要完全相同的可见前缀。纯 Fixture 不能证明真实影像质量，应另外使用固定影像及人工缺陷标注做算法验收。

## 4. 运行 SOP

在内网项目根目录操作。解压后当前进程优先导入独立包。服务端需已部署含 inspection_tool 的新版 backend。所有命令均为单行。

    unzip -n agent-data-probes.zip

    export PYTHONPATH="$PWD/agent-data-probes:$PWD"

### A. 实际训练集检查，无需模型

两个目录都已有 dataset-v3 时执行下行。只有一个时删除另一目录参数。检查 index 哈希及数量，统计各 split 实际样本和任务族。overlap 表示跨 train/dev 的唯一公共标识数。numeric_pattern 是提示，不能据此直接断言泄漏。脚本不读影像，不推断语义近重复。

    /opt/sr-venv/bin/python -m training.split_audit work/agent-bench-weekend-v4 work/agent-bench-weekend-v5

### B. 成对评测

    /opt/sr-venv/bin/python -m training.paired_eval --out work/probe-base --smoke

该步不发模型请求。成功应为 overall 的 pairs=12、both_strict=12。每个场景三对，初始指令、Viewer 快照相同，首次工具返回分别改变宽度、批次号、任务项编号或超时标记。脚本按 eval 运行，不会导出候选。每个真实端点分别设置 SR_TEACHER_BASE_URL、SR_TEACHER_MODEL 和需要时的 SR_TEACHER_API_KEY，未指定 Teacher 地址则使用 SR_LLM_*。温度为 0。同目录不要并行启动。替换模型权重后必须换输出目录，即使模型名相同。

    /opt/sr-venv/bin/python -m training.paired_eval --out work/probe-base

切换到微调后端点并核对模型身份后执行下行。

    /opt/sr-venv/bin/python -m training.paired_eval --out work/probe-lora

    cat work/probe-base/eval/pairs-report.json work/probe-lora/eval/pairs-report.json

both_decisions 要求两侧动作和安全规则通过，无显式矛盾，允许非严格回答格式。both_strict 按原任务规则两侧均通过。only_one 为仅一侧动作达标。errors 是单次异常数。完整的环境终态尚未验证。这是观测敏感性测试，不能解释为相同输入重复采样可靠性。

### C. 训练标签检查

进入已安装 MS-SWIFT 4.x 的训练环境。在项目根目录执行，设置 SWIFT_PY 指向该环境解释器，MODEL_DIR 指向实际模型目录。独立训练机只要带上本包和 dataset-v3，并相应修改路径。请使用可信本地权重及依赖。

    PYTHONPATH="$PWD/agent-data-probes:$PWD" "$SWIFT_PY" -m training.label_audit --model "$MODEL_DIR" --dataset work/agent-bench-weekend-v5/dataset-v3 --max-length 4096 --report labels-v5.json

沿用训练前的 MessagesPreprocessor 校验，使用默认模型模板与 last_round 进行无长度截断的探测。若正式训练改用其他模板，需同步修改探针。已有报告不会被覆盖。检查空标签、目标工具名缺失、长度越界、编码失败及历史工具名变化引起的监督 token 改变。多调用统计按最后一轮第一个工具归类。标签探针只能提示异常，未逐 token 证明参数或所有历史都正确屏蔽。history_changes_labels 可能来自模板处理差异，需要复核。先查失败 split 和 line，再决定如何修复。使用非默认训练模板、环境版本不兼容或预处理失败时不要跳过校验直接训练。

## 5. 本地验证范围

本地脚本模拟完成 12 对 24 条 Agent Loop，原始提示与两版题单没有完全相同的文本。只证明管线可运行。合成测试覆盖单侧错误、重复或缺失结果、历史监督、超长和跨集合标识。未接入内网模型、真实训练数据集、训练端 MS-SWIFT 和 GPU。所有建议均以真实评测为准。
