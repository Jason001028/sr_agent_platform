# Phase 2C · 文本 Agent SFT 数据集

输入为 [Phase 2B](../planning/agent-phase2ab.md) 非脚本 train 批次。只处理文本工具决策。评测集、脚本自检、V1 归档、含图片或独立视觉请求的轨迹均不参与。模拟工具成功只证明动作符合预设规则，无法证明生产修复质量。

## 单行运行

在内网项目根目录用后端环境生成新批次。使用此前约定的 Teacher 环境变量，认证密钥从 SR_TEACHER_API_KEY 读取。实际运行前核对端点及数据权限。旧批次缺少 suites_hash，无法确认题单绑定，需要用新代码重新生成。目录中有真实请求与工具参数，应限制访问。

```bash
/opt/sr-venv/bin/python -m training.rollout --split train --base-url "$SR_TEACHER_BASE_URL" --model "$SR_TEACHER_MODEL" --temperature 0.2 --out work/agent-bench-teacher-v2
```

构建数据集。使用自定义题单时，两个命令必须使用相同的 --eval 与 --train 路径。目标目录须不存在，避免覆盖先前版本。

```bash
/opt/sr-venv/bin/python -m training.dataset --source work/agent-bench-teacher-v2 --out work/agent-bench-sft-v1 --dev-fraction 0.1
```

在独立 MS-SWIFT 训练环境、项目根目录运行预检查。该步骤调用已安装版本的 MessagesPreprocessor.preprocess，核对文件哈希、行数、工具定义、调用顺序、参数与监督标记。针对 4.6.2 的接口编写，接口变更时需要复验。

```bash
python -m training.export_swift work/agent-bench-sft-v1
```

## 文件与检查

| 文件 | 用途 |
|---|---|
| train.jsonl、dev.jsonl | 只有 messages 和 tools。分别传给训练和验证，关闭训练框架二次随机切分。dev 为空时不传空文件 |
| index.jsonl | 分区、行号（从 1 开始）、任务、场景、run_id、请求步骤和目标消息（均从 0 开始）、样本哈希 |
| rejected.jsonl | 未入选任务及损坏、重复、冲突等原因。一条任务可能投影出多条样本，排除数与原始任务数不一定相加相等 |
| manifest.json | 输入批次、构建代码哈希、版本、文件校验值、分区和类型计数、最大行字节数 |

1. 先核对 results 与 candidates，再读回 V2，校验提示、工具定义、动作与观测配对，重跑 Verifier。整轮工具调用共同监督，包含失败动作的轮次不能作为目标。历史调用设 loss=false，最后目标设 loss=true，训练时配合 --loss_scale last_round。恢复样本保留错误及对应观测。仅投影工具动作，拒绝缺失历史、截断观测与敏感字段命中。规则脱敏不能替代人工抽检。
2. 按场景、模板族、来源 run、归档和规范化指令的连通组分区。PAN/MSS 共享场景归属。默认 10% 按组取整，当前 4 个等大模板族全部通过时为 15 条训练、5 条开发。只有一组时全部用于训练。--dev-fraction 0 关闭开发集。正式固定评测题始终单独留出。
3. 仅在去重时忽略调用 ID、运行耗时和参数 JSON 格式。相同上下文的不同目标或跨分区冲突全部排除。同一批次、代码和参数重复构建应得到同一版本。样本不足时先查 rejected.jsonl。训练集为空时命令返回失败并保留诊断文件。
4. Phase 2D 上机前抽查 next_action、recovery 与双工具调用，使用实际基座模板验证非屏蔽 Token 覆盖最后动作，历史失败动作、工具回复及用户输入均被屏蔽。按实际 Token 长度决定上限，禁止根据行字节数静默截断。预处理检查不覆盖模型模板、Token Labels 或显存。
