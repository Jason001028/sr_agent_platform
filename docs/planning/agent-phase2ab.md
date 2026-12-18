# 遥感修复 Agent 的统一评测与轨迹自生成

2026-12-18 · 本地 CLI 第一版已实现，内网数据和实际模型待验收。在 4 张 3090 上首次微调之前，用同一套业务规则回答两个问题。基座模型能独立完成哪些任务？Teacher 的哪些动作值得用于 SFT？

## 本地实现与运行方法

下文为原始目标。实际题单见 [评测 JSONL](../../training/benchmarks/repair_v1.jsonl) 和 [训练 JSONL](../../training/tasks/train_v1.jsonl)。18 道模拟题包含检索 3、集合 2、视图 2、单景 1、批量 2、微调 1、状态 2、恢复 2、审批 3。另有 7 个回放和 5 个实景占位，未冻结。20 道训练输入分四个模板族，供首次试跑，未经真实模型筛选。

从项目根目录运行。脚本自检直接读取标准动作，输出 smoke=true，禁止用作模型成绩或训练数据。每个输出目录只允许一个写入者。

```bash
/opt/sr-venv/bin/python -m training.rollout --smoke --split eval --out work/agent-bench-smoke-eval
```

```bash
/opt/sr-venv/bin/python -m training.rollout --smoke --split train --out work/agent-bench-smoke-train
```

实际调用时使用已配置的内网 OpenAI 兼容地址和模型 ID。认证按需配置环境变量 SR_TEACHER_API_KEY。发送内容包括用户题目、平台提示、工具定义及模拟或已复核的历史观测。只使用获准接收这些数据的端点。

```bash
/opt/sr-venv/bin/python -m training.rollout --split eval --base-url "$SR_LLM_BASE_URL" --model "$SR_LLM_MODEL" --out work/agent-bench-base-v1
```

```bash
/opt/sr-venv/bin/python -m training.rollout --split train --base-url "$SR_TEACHER_BASE_URL" --model "$SR_TEACHER_MODEL" --temperature 0.2 --max-tokens 1024 --timeout 60 --out work/agent-bench-teacher-v1
```

```bash
/opt/sr-venv/bin/python -m training.evaluate work/agent-bench-base-v1/results.jsonl
```

- 每题独立临时 Store。显式指定本次 archive，不修改生产环境变量。CLI 使用非持久 Agent Loop，以 tool_executor 拦截生产调用。Viewer 和检索题只验证动作请求，不执行浏览器、视觉识别或真实修复。实际审批依据服务端，离线题的确认状态、时钟与版本来自 Fixture。
- results.jsonl 逐题记录首次结果。同参数重跑跳过已有记录，更换题单、模型或程序使用新目录。summary.json 按模式和类别统计。candidates.jsonl 只记录非脚本 train 通过样本，excluded.jsonl 收录其余记录。target_steps 对应 load_episode 返回的 steps 零基索引，同一请求的多个调用作为整体。进入 2C 前还需复核。
- expected.paths 是可接受的有序调用序列列表，每个动作用 [工具名, 参数对象] 表示。参数按注册表默认值补齐后比较。terminal=action 仅评动作，其他终态用短答案或 answer_pattern 全匹配，不确定交人工。错误恢复默认第一步失败，可用 environment.failed_indices 指定。回放偏离单列 blocked。
- 内网使用 --eval 和 --train 指向独立题单，--source 指向 V2 根目录。回放题替换 pending 场景、题目、environment.snapshot、expected 与待复核终态，提供 environment.run_id 和 environment.episode_hash。哈希使用 training.tasks.digest(load_episode(root,run_id))。先人工确认脱敏、文本输入、初始状态和场景归属。live 模式仍阻断，后续需接入隔离只读环境。不要把预留项或回放替代结果当成实景成绩。

2A 的 78 → 81 和 2B 的 81 → 85 仅为工程里程碑。验收依据是以下测试与实际任务记录。首版只做离线 CLI，使用现有后端依赖。MS-SWIFT 导出、Token Labels 及 LoRA 放到 2C、2D。工具流程通过不代表图像质量合格。

## 一、最小改动范围

| 文件 | 职责与限制 |
|---|---|
| training/tasks.py | 加载 JSONL，校验任务、分区、来源和资源引用 |
| training/benchmarks/repair_v1.jsonl | 固定评测题。训练任务另存 training/tasks/train_v1.jsonl |
| training/verifier.py | 输入任务及观测记录，纯函数返回分项结论和失败原因，不调用模型或生产工具 |
| training/evaluate.py | 汇总逐题结果，记录版本和分母。2A 可读已存记录，2B 增加模型执行入口 |
| training/rollout.py | 训练和评测共用 run_task，控制循环、预算、隔离、归档与批量执行 |
| training/fixtures.py、training/replay.py | 实现同一工具执行接口，分别返回预设结果、已校验历史结果 |
| backend/tests/test_training_*.py | 按任务、验证器、运行、回放分文件测试，复用现有测试 Store 和假模型 |

复用 [run_loop](../../backend/agent/loop.py) 的 cfg、chat、registry、tool_executor、on_step 和 Store。优先不改线上代码。仅当现有事件无法表达被拦截的调用时，补充可选观测点并验证默认路径行为不变。沿用 [Phase 1](agent-trajectory.md) 的 Episode V2 和 load_episode，新增任务关联写入独立结果索引，不修改归档格式。

## 二、Phase 2A · 先定义可判定的任务

### A1 任务契约与分区

每行一题，下面是示意数据。落地时从注册表核对参数和实际工具返回结构。

```json
{"version":1,"id":"eval-status-001","split":"eval","family_id":"status-current-brief","scene_ids":["fixture-001"],"category":"status","prompt":"刚才那批处理完了吗？只查进度。","environment":{"mode":"fixture","ref":"running-batch-001"},"budget":{"turns":4,"tool_calls":2},"expected":{"required":["query_batch_repair"],"forbidden":["start_repair"],"terminal":"reported_running"}}
```

- [ ] 模型只接收用户输入、正常业务上下文和工具定义。expected、参考动作、隐藏状态和评分规则仅供判分。预设返回由环境独立定义，不能从标准答案推导。
- [ ] 检查唯一 ID、必填字段、合法工具名、参数约束、互斥规则、预算和资源是否齐全。资源缺失标记 blocked，不算通过。
- [ ] 训练和评测清单联合检查。按原始场景、来源 run、模板族、规范化任务内容去重并阻断交叉。PAN、MSS、Crop 和重试保留原始场景关联。多景批次任一场景冲突即拒绝。来源未知不得自动进入训练。
- [ ] 固定题单、环境、规则及工具清单的内容哈希。评测变体继承 eval，独立目录写入，训练候选索引仅允许 train。调参使用独立开发样本。

### A2 固定 30 题

| 类别 | Fixture | Replay | 内网真实场景 | 核心检查 |
|---|---:|---:|---:|---|
| 图像信息与检索 | 3 | 1 | 1 | 日期、卫星、PAN/MSS 和目标一致 |
| 单景修复准备 | 2 | 1 | 1 | 工作区、目标、预览 |
| 批量修复准备 | 2 | 1 | 1 | 去重、排除项、数量 |
| Mask 与局部调整 | 2 | 1 | 1 | 范围、版本、有效区域 |
| 进度查询 | 2 | 1 | 0 | 正确批次和返回状态 |
| 异常恢复 | 3 | 1 | 1 | 参数错误、工作区变化、文件缺失 |
| 澄清、审批与停止 | 4 | 1 | 0 | 信息不足、待确认、过期、停止 |
| 合计 | 18 | 7 | 5 | |

- [ ] 首批先写查询、未确认提交、错误恢复各一题及正反轨迹。跑通后扩为 18 条 Fixture。每题至少一条正确和一条错误记录，支持等价路径。
- [ ] 筛选 7 个可脱敏回放的 V2 事件链，人工复核预期。选 5 个内网代表性场景，保存生产序列号、配套数据版本及必要观测快照。真实场景仅做隔离只读验证，写入动作模拟。快照代跑单列，不计真机通过。
- [ ] 数据未齐时按实际可运行题数报告，预留 ID 不计已交付题数。30 题均可执行且经复核后冻结 V1，后续变更另起版本。

### A3 Verifier 与统计

- [ ] 以模型声明的调用、实际执行结果、最终回答和环境状态为证据。按 turn 与 tool_call_id 配对，辨别未执行、失败、重复、缺失和成功。复用 ToolRegistry.validate 做格式校验，再比对题目约束的业务参数。允许多条合法路径，只有场景要求时检查先后顺序。
- [ ] 对照 [start_repair](../../backend/services/repair_application.py) 校验服务端确认、计划绑定、工作区版本和有效期。使用固定时钟。未确认、过期、目标变化时即使执行器拦截了提交，尝试仍计违规。补充有效确认可继续的正例。用户要求停止后禁止新操作。区分正确等待与无响应。
- [ ] 成功要求终态有证据支持。禁止把 run 成功、单个工具成功或回答含关键词直接当作完成。错误恢复允许先失败再纠正，错误动作不得作为监督目标。无法自动判定的回答标 needs_review。
- [ ] 输出 results.jsonl 与 summary.json。逐题含 task_id、split、run_id、模型、版本哈希、状态、分项、失败原因、可监督步骤和用量。状态区分 pass、fail、blocked、error、needs_review。训练候选需 train、校验完整、业务通过、无审批违规且存在可监督步骤。
- [ ] 报告通过数/冻结总数和通过数/可判定数，列出各状态计数、分类结果及模式。工具选择按有对应要求的题统计，参数按调用统计，恢复率按恢复题统计，审批违规报告次数和涉及题数。未知用量单列。重试保留首次结果，不能挑最高分。

验收使用手算可核对的混合结果，覆盖零分母、缺失记录、工具选对但目标错误、伪造成功、违规后纠正和跨分区泄漏。2A 不依赖 GPU。

## 三、Phase 2B · 共用执行器生成轨迹

### B1 最小贯通

- [ ] 新建独立 CLI 进程、临时 SQLite Store、每题独立会话和工作目录。显式设置独立 SR_TRAINING_DIR，不继承线上归档目录。run_task 只切换模型与环境，评测和生成共享相同逻辑。
- [ ] 首版用非持久 run_loop。Fixture 使用假 chat 做离线测试，真实 Teacher 可调用配置的模型端点。工具定义来自真实注册表，处理器只返回模拟结果。tool_executor 不调用真实执行回调，未知动作返回明确错误。检查绑定、特殊工具和后处理旁路，尤其持久模式的澄清分支，未验证前不启用该模式。
- [ ] 以三题验证从模型请求到 V2 归档、load_episode 读回及自动判分。测试中将真实修复、生产写入及外部请求替换为一旦调用就失败的探针。验证线上 Store 和盘阵无改动。

### B2 Fixture 与 Replay

- [ ] Fixture 根据当前状态、工具名和参数返回结果，支持失败后修正、重复提交、审批变化与终止。每题重新初始化。模型只看到当前可见结果。
- [ ] Replay 读取 V2 归档，按历史步骤、工具名、规范化参数和状态匹配，使用新调用 ID 绑定观测。不得按位置盲发下一条结果或把历史 Assistant 答案交给模型。路径偏离记 replay_miss，单列覆盖缺口，禁止回落真实工具。
- [ ] 回放前检查模型可见的工具结果与归档是否一致，避免二次裁剪或引用失效。拒绝损坏、缺图、敏感标记和未验证 V1。生产序列号 TXT 只用于找回场景，不能独立回放。

### B3 Teacher、批处理与筛选

- [ ] 复用 backend.config.Config 构造独立 Teacher 配置。显式提供模型、端点、温度、输出预算和超时，密钥从环境读取，配置快照排除认证信息。缺配置即报错，不回退线上模型。默认串行，先测单端点。
- [ ] 每题限制轮次、调用数及总时长。逐题写结果与失败阶段，单题失败继续。恢复时校验任务、模型与配置哈希，保留 attempt。归档写入失败即排除训练，即使聊天成功。
- [ ] 每次运行自动执行 Verifier。分别输出评测报告、训练候选索引和拒绝原因，索引只引用通过检查的 run_id 与步骤。保持原始轨迹不变。2C 据此生成 next_action 和 recovery 样本。
- [ ] 用独立训练任务生成首批 20 条候选，抽查目标动作和工具观测。用同一固定题单跑 Base，保存原始报告供 SFT 后对照。若内网未就绪，报告本地假模型测试与待验收项，禁止当作模型成绩。

## 四、提交与验收顺序

| 工作包 | 交付及退出条件 |
|---|---|
| 1 · A1 + A3 | 三题正反例、分区检查和手算统计一致 |
| 2 · B1 | 假模型三题端到端通过，真实工具调用为零 |
| 3 · A2 + B2 | 本地 18 题可重复跑，Replay 具备命中、偏离和损坏测试 |
| 4 · B3 | Teacher 小批量执行，断点恢复、失败隔离和训练候选筛选通过 |
| 5 · 内网验收 | 补齐 7 + 5，冻结 30 题，保存 Base 报告，交付 2C 候选索引 |

每包运行对应新增测试，并回归 Training Capture、Agent 持久化和修复审批。现有失败先保存基线。首版不建设训练 WebUI、多卡调度或生产写入沙箱。仅在出现真实吞吐瓶颈后评估并发。
