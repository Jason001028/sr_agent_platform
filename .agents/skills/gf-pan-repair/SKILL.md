---
name: gf-pan-repair
description: 用于影像工作台中 GF 系列同景、无文件名序列后缀的 PAN.tif 与 PAN_ori.tif 修复。当前生产别名已支持 GF07，流程为 SSIM 加非线性归因、自动绘制掩码、局部 SR 和超分结果微调。
---

# GF 系列单景 PAN 修复

体检后按 `execution.next_action` 和当前会话已有的标识继续。仅在体检明确建议 `query_existing_repair` 并返回 `repair_history.goal_id`，或本轮已收到启动回执的 `goal_id` 时，查询批次进度。`query_existing_job` 使用 `repair_history.job_id` 调用 `sr_job_status`。`wait_for_existing_repair` 说明占用并等待。`query_existing_plan` 对应计划卡，`plan_id` 不作批次标识。准备计划返回就绪后，等待卡片按设置完成启动交接。

以本轮 Viewer 快照中的当前景为范围。无文件名序列后缀时，按同一生产场景和影像角色配对。当前目标为本体 `PAN.tif`，原始低分辨率参考为 `PAN_ori.tif`。两个文件名相同的不同目录仍是不同场景。GF07 以外先核实服务端能解析这一对本体和参考。

1. 用 `inspect_gf_repair_context` 体检当前绑定影像，核对正式 PAN、实际 NOSR、掩码网格、任务历史和生产准入。有进行中作业、待审核、现有计划或未决副作用时，先按体检的下一步查看原记录。用 `get_current_image_info` 核对本轮设置。要求「结构差异 SSIM」和「非线性归因权重」开启，即 `detection_method=ssim`、`tone_weight=true`。本轮设置会覆盖计划参数，设置不符时请用户调整后重发。只看差异时使用 Viewer 的「差异定位」，或开启 Agent「仅质检」后重发。在「仅质检」模式调用 `inspect_repair_workspace(scope="current")`，按 `next_cursor` 读完所需检测结果。
2. 用户要求修复且体检给出默认 `auto` 时，调用 `prepare_repair(scope="current", mode="production", strategy="automatic", detection_method="ssim", mask_policy="auto")`，无需询问掩码来源。盘阵有合规掩码时，若用户已要求复用，可用 `existing`。自动方案不可用时报告体检指出的阻塞。计划交给现有计划卡，按本轮「启动前确认」设置自动启动或等待用户点击「确认并启动」。掩码由现有检测和 MaskBuilder 自动生成。非线性归因用于热力图与候选排序，掩码资格仍由 SSIM 检测与现有校验决定。自动绘制的复核依平台设置和检测结果处理。
3. 用 `query_batch_repair`、`get_repair_item` 跟踪同一景，区分候选、掩码、作业提交、作业终态、产物契约和人工验收。零候选时报告未检出，不提交 SR。若有未处理候选、网格失配、参考不明、源修订变化或已有 PAN 备份阻断，停在对应阶段并说明原因。已有正式成果可单独进入微调核验。
4. 正式 PAN 产物通过契约校验后，请用户加载最新版本，并把视野或 ROI 放到原修复区。用 `auto_tune_sr_result` 生成本次建议，用户已指定亮度、锐化或对比度时用 `prepare_sr_fine_tune`。用户从结果卡进入现有预览，点击「应用本次微调」发布。没有稳定改善时如实呈现零调整。参数、ROI 和草稿只绑定本次 PAN 修订。用户要求退回修复前的本体时，先用 `restore_repair` 核对修复回执与备份，再请用户在 Viewer 工具栏点击「恢复现场」并确认；Agent 不执行该写入。

需要检查别名优先级、在 Viewer 核对差异与掩码，或排查微调入口灰置时，读取 [配对与交接](references/pair-and-handoff.md)。汇报当前已完成的阶段、待复核项和下一步。计划、候选、草稿和排队回执分别按其真实状态汇报。
