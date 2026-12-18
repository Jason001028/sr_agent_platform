# Agent trajectory 记录计划

## 当前实现

Agent 的模型恢复上下文仍由 `store.messages` 提供；trajectory 是独立的追加式观测层。

- `agent_runs`：一次 `run_loop` 的模型、机器、prompt 摘要、工具清单哈希、最终状态和答案。
- `trajectory_events`：按 `seq` 追加的运行事件，包含 `run_start`、`turn_start`、
  `llm_request_start/end`、`assistant`、`tool_execution_start/end`、`turn_end`、
  `error`、`run_end`。
- 工具事件通过 `parent_event_id`、`tool_call_id` 和 `turn` 关联。
- payload 在写入前按敏感 key 脱敏，并限制为 32 KiB；超出部分保留预览、字节数和 SHA-256。
- 新回合开始时，上一条仍为 `running` 的 run 会被标记为 `interrupted`，避免崩溃后误判。

查询接口：

```text
GET /api/chat/sessions/{session_id}/trajectory
GET /api/chat/sessions/{session_id}/trajectory?run_id=...&limit=...&offset=...
```

现有聊天 SSE 和 `messages` 恢复协议不变。

## 反馈采集

每次 trajectory run 完成后，聊天页会显示一个可选的“有帮助/需改进”反馈入口。反馈按完整 run 关联，避免把单个工具步骤的局部结果误当成最终质量。

- `trajectory_feedback`：保存 `session_id`、`run_id`、二值评分、可选原因和提交时间。
- 同一个 run 只接受一次反馈，重复提交返回 `409`。
- 写入接口：`POST /api/chat/sessions/{session_id}/trajectory-feedback`。
- 反馈与 trajectory 通过 `run_id` 关联，可用于后续质量筛选、人工复核和 SFT 数据构建。

## 下一步

1. 增加 trajectory → SFT JSONL 的投影器，明确 prompt、assistant、tool call 和 tool result 的训练格式。
2. 增加人工/规则质量标签：工具选择、参数、最终结果、是否需要修复。
3. 增加数据集版本、脱敏策略、去重和 train/dev/test 划分。
4. 增加离线 replay 与固定评测集，再尝试 LoRA/QLoRA。

trajectory 只记录可观察行为，不保存隐藏思维链；训练数据导出必须再次经过筛选和质量标注。

## Phase 1 离线归档（默认关闭）

服务进程设置环境变量 `SR_TRAINING_DIR` 指向独立持久卷的绝对路径，重启生效。目录必须避开盘阵清理范围、静态服务目录和代码仓库。建议仅服务账号与授权训练人员可读写。写入为同步操作，需监控延迟、容量及日志中的 Training capture / Training repair capture 警告。取消变量并重启即可停止新增采集，已有文件不会自动删除。

- `episodes/<run_id 的 SHA256>/` 保存有 Store 的 Agent 成功返回的每轮请求、可观察输出、工具定义和执行结果。episode.json 为结束标志。请求为图片解析后送给模型客户端的消息，未覆盖服务端模板、网络重试及未返回的请求。工具定义按原样保留，不应内嵌凭证。常见敏感字段及部分文本凭证做替换，无法保证自由文本及图片无敏感信息，外发或训练前须复核。
- `assets/<SHA256>` 保存模型输入图像原字节及局部微调 NumPy 数组。读取数组用 `numpy.load(..., allow_pickle=False)`。无需原 TIF 和聊天数据库。
- `repairs/<版本号>.json` 记录正常提交的 PAN 微调与撤销窗口，独立于模型输入。单窗口应用含 flags 和显示参数，多块与撤销保存窗口及操作信息。同步 Agent 工具内可关联 run、turn 和 tool_call_id。独立人工操作及跨进程任务不推测归属。未覆盖所有批处理或崩溃恢复路径。
- 调用 `backend.services.training_capture.load_episode(root, run_id)` 还原 steps。归档不完整、输入已脱敏、响应不完整、图片缺失或校验失败时拒绝读取。读取成功表示可供复核，质量、运行状态与训练监督范围仍需单独筛选。历史轨迹不会自动补齐。

内网离线检查（在项目根目录，替换归档路径和运行 ID）

```bash
/opt/sr-venv/bin/python -c "from backend.services.training_capture import load_episode; e=load_episode('/独立持久卷/训练归档','运行ID'); print(e['status'],len(e['steps']),len(e['tool_results']))"
```

### 归档 V2 与容量管理

- 只有设置了 `SR_TRAINING_DIR` 且确认生产批次时才写入 `batches/<goal_id>.txt`。文件采用 UTF-8，以 `[卫星标识]` 分组，每行一个 PAN 或 MSS 场景名。跳过 SKIPPED，组内去重排序，没有匹配项不写文件。同一目标重复写入时原子替换。旧盘阵目录中的文件不会自动迁移。
- 新 Episode 将每条消息和整套工具定义也存入 `assets/`。相同字节只存一份，每轮保留有序引用。仍同步遍历历史、计算哈希、写引用，长会话仍有累积开销。工具返回值和请求步骤只要任一带有 issues 就拒绝读取。accessToken、refreshToken、x-api-key 和 token 等字段均按敏感值处理。业务标识应使用明确字段名，避免混用 token。
- `episode.json` 列出请求和工具记录的 SHA-256，`episode.sha256` 校验清单本身。这能检测意外损坏，无法防止具有目录写权限的人同时改写数据和校验值。历史 V1 缺少清单校验，仅在明确传入 `allow_legacy=True` 时读取供人工复核。
- 估算容量时累加唯一图片、数组、消息和工具定义字节数，再加各轮 JSON、批次文件与文件系统开销。例如 1024×1024 的两个 uint16 窗口和一份 uint8 标记约占 5 MiB，未计去重。按实测每日增量规划留存期。清理前停写并备份，先核对保留的 Episode、消息内图片及修复记录的全部引用，再清理无引用资产。禁止单按文件年龄删除共享资产。写入异常记录目标路径和异常类型，系统错误附带 errno 对应说明，避免记录包含敏感输入的原始异常文本。
