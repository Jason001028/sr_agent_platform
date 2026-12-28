# current_question — 平台现状与交接入口

### 2026-12-26 SSIM 模糊筛选实验

默认关闭。差异定位 → 结构差异 SSIM → 共同范围 → 候选复核 → 原始 DN 模糊筛选。Agent 设置里独立开启，建议先用仅质检。只支持服务端配对、现有分条 TIFF 读取器能解码的整景。手动请求 `classifySsim`，任务冻结 `classify_ssim`。旧配置缺省沿用预览 SSIM。整景分类不做高亮补画，不触发新的写入流程。

- `batch_difference.analyze_workbench` 复用身份、配准、修订检查。分类读取原始 DN，按像元面积重叠权重聚合至不超过 NOSR 的共同网格，常规长边 2048、效率 1024。PAN 梯度在原生行窗计算并携带上一行。分析网格沿用 preview 坐标约定，分类时实际输入为 DN。全景读取耗时与原始像素数相关，内网大图超时和内存仍需验证。
- `ssim_defects.py` 在有界整网格卷积后按 24×24 格归因。仅放行多尺度差异、梯度与纹理衰减且有原生邻域或边宽支持的模糊。百分制为规则分。分类图按格计数，最终掩码按网格像素计，导出多边形另有面积、几何和预算约束。类别显隐只影响对照图，最多 512 格明细。非模糊类别仅提供复核方向，未接入自动专项修复。
- 复测 `python -m pytest -qs backend/tests/test_ssim_defects.py`。固定种子、192² 共同网格、2 倍重复采样 PAN 的单个中心矩形，召回为最终掩码与矩形交集像素数除以矩形面积。128² 高斯模糊 15822/16384，运动模糊 15527/16384，框外分别 45、47 像素。64² 高斯模糊 3792/4096。128² 纯噪声和模糊叠噪均未放行。8² 小缺陷与 176² 缺少可靠邻域的连续模糊均为零召回，保留复核。不能外推生产准确率。
- 未验收真实 GF 样本、云及海陆边界、复杂配准和导出多边形的误覆盖。下一步按传感器和场景采集复核标签，单独测小目标与大范围缺陷。先验证特征分类器能否改善混淆，再评估是否有像素级标注支持轻量分割模型。



**图像证据报告工程预览**：当前能力、检查结果与未覆盖范围见 [repair-evidence-report.md](repair-evidence-report.md)，工作包与剩余实施顺序见 [规划 §0](../planning/repair_evidence_report_plan.md)。默认关闭，完整实施和生产验收未完成；报告意见不能替代人工质量验收。后台准入覆盖已批准待提交 Mask，模型格式修正共享总时限且重新检查准入；报告可按需查看成功、失败与缓存复用的分析记录。

模型派发在共享 SQLite 中按规范化 base URL 取得单槽资源租约，普通聊天/持久 Agent、证据分析与自动标题共同参与；聊天等待具有跨实例优先权。superseded 报告在相同来源恢复时保留 ID/revision 和完成结果，撤销旧运行令牌后继续任务；批次入口优先返回有效报告。整体仍为约 70% 工程预览，完整验收未完成。

修复流程 Skill 化的最终目标、当前能力、缺口任务板与多 Agent 分工见 [repair-skill-autonomy-handoff.md](repair-skill-autonomy-handoff.md)。Skill 正文下一轮撰写；在此之前不要新增只读工具或放开执行权限。

2026-12-12：仅修复水面改为整景水体直接成掩码。Viewer 的 `directWater` 不再要求「未勾选候选」，`autoDraw(regionIds)` 也统一走整景 `pan-runs-v1`：MSS 映射到 PAN 网格的水体栅格直接转 `water_rows`，不再按候选多边形矢量化、逐区审批、再栅格化。候选水域矢量裁剪接口保留，但 Viewer 不再调用；「仅修复地物」仍走陆地裁剪。整景水域选区再按 4 邻域连通分量过滤，小于 2400 px 的水塘与碎斑不进入掩码；过滤在 `water_rows` 层用 run 并查集完成，不生成整幅标签栅格。更新 `diffStore` 用例：传入候选 id 时断言仍取整景选区、不调用 `addMaskPolygonBatch`；后端新增 2400 px 边界用例。

2026-12-12：水域裁剪超时根因确认。真机 `water_clip` 日志显示 `generate` 同秒完成、`alignment=rpc_ready`，随后 `clip` 在 90 秒内没有返回，下一次请求约 101 秒后才出现。根因是整景行选区按 512 行条带读取，30,833×30,950 会拆成约 61 次单线程 `gdal.Warp`。修复：`RpcWaterGrid` 的 Warp 加 `NUM_THREADS=ALL_CPUS`；条带目标从 16M 提到 32M 像素，30k 宽约 30 条带；`pan-water.tif` 全图 Warp 同步多线程。另补 `generate` / `clip` 的 `cancelled` 阶段日志。整景选区内部再按 5 条带记录 `water_whole stripes=... read_ms=... rows_ms=...`，结束时记录 `filter_ms`、`stats_ms`，可区分条带 Warp、行提取与 2400 px 过滤。本机行转换基准约 4.9 秒（含过滤 3.0 秒），不是瓶颈。真机复测耗时待核。

2026-12-12：Viewer 自动绘制只生成可编辑掩码，不再自动触发「保存掩码到盘阵」。写盘仍由用户点「保存掩码到盘阵」发起；保存成功后用 `/api/scenes/{id}/siblings?includeMask=true` 取回掩码文件，左侧插入或更新 `mask.tif` 卡片，后台取缩略图，不切换活动视图。新增 `maskCardRefresh` Store 用例；自动绘制用例改为断言不自动写盘。typecheck、术语检查、build 通过，全量测试仅剩 2 个文件 3 项既有无关失败；真机保存后卡片缩略图待核。

2026-12-12：仅修复水面的整景自动绘制改为 P0 直出。前端 `directWater` 路径把 `radius` 固定为 0，不再发 16 px 岸线内缩；后端 `_whole_water_selection` 改为全宽条带读取，`radius=0` 时跳过 `minimum_filter`，仍按行返回 `pan-runs-v1` 的 `water_rows`。前端 `setWaterSelection`、一次撤销、掩码 JSON 与 `generate_water_mask` 未改；候选水域裁剪与仅修复地物仍沿用原半径。新增半径 0 的精确行 run 用例与 API 参数边界；差分 Store 用例同步为 `[null, 0, false]` 与 `radius: 0`。本机 `test_water_auto_draw.py` 14 项通过（GDAL API 用例跳过），前端 `diffStore.test.ts` 84 项通过；真机 30,833×30,950 耗时与掩码观感待验。

2026-12-11：右侧工具栏「自动修复范围」下方新增「消息中心」，按「常驻卡堆 + 临时回执位」组织。卡堆只收需要回看/继续处理的五类业务拒绝：①缺少水面修复 Profile；②自动绘制五种前置条件（登记时保留原副作用：打开差异面板 / 触发候选选择）；③拖入 JPG 未关联盘阵目录（长文进「查看详情」）；④提交 SR / 写掩码缺少盘阵目录；⑤生成 / 写入掩码缺少掩码区域。默认只露出优先卡，其余消息以纸边提示；悬浮只错开纸边，点击优先卡固定展开全部卡片，展开后逐条显示原因、下一步、入口按钮并支持逐条清除。去重按影像组 + 缺项，重复触发只更新原条；「知道了」用 Motion 以约 480ms 形变飞入卡堆顶部状态图标并轻弹一次，卡堆收起时飞向顶部优先卡，对应记录继续保留。临时回执位在卡堆下方：一次一条，同类 key 刷新，约 4 秒后淡出，悬浮或焦点在内暂停计时；不入堆、不计数、不飞入。已迁移坐标复制、影像导入、盘阵关联、水域选区、自动绘制成功、掩码生成/写入、质检 TXT 导入与写回等完成回执；长命令类（导出掩码 JSON）与恢复现场仍保留原 toast。水面裁剪的 `unavailable` 响应补回 `reason`。新增/更新 lib、store、卡堆、回执、自动绘制入口用例，typecheck、build、术语检查与全量测试通过（仅剩 3 个既有无关失败）；浏览器预览确认收起/悬浮/展开、回执出现与退场时卡堆位置及展开状态稳定、飞入落点正确；真机各类拒绝场景与窄侧栏待核。

2026-11-19：32768 档下接近方形的大图选 1:1，实际仍受 Chromium 16384² 画布面积约束：49475×49454 → 长边 16387（约 1/3.02），与 1/2 档产物同尺寸。这不是 16384 默认值残留，`preview_target_edge` 的面积公式一直生效。状态栏 `previewResolutionNote` 现在把这种情况标为「受画布面积限制」，不再写「真分辨率」；窄长图 32768×8192（面积恰为上限）与降档后有余量的情况仍标真分辨率。要真正 1:1 看这类巨图需要按视野窗口分块读取，当前预览 JPG 链路没有实现。

2026-11-19：拖入已删除的本地影像不再被后端报成「文件大小无效」。根因是资源管理器未刷新，拖出的条目在浏览器里是 0 字节 File（`size=0`，三段采样为空），`/api/scenes/resolve` 先 400，随后 image-open selection 413。现在 `addFiles` 在入口按 `file.size > 0` 拦截并提示「文件不存在或不可读取……请刷新资源管理器后重新选择」；`uploadPreviewFile` 同样早退，并包装指纹读取失败；后端 413 文案带上实际收到的值。真实 4.55 GB 文件在默认 8 GiB 上传上限内，不会被这项校验挡住。前端 imageFiles / imageOpen / localLoading 用例与后端 image_open 的两项边界（0 字节、4.55 GB）已覆盖。

2026-11-19：真分辨率长边默认档从 16384 调到 32768。后端 `DEFAULT_PREVIEW_MAX_EDGE` 与前端 `PREVIEW_TRUE_MAX_EDGE` 同步改值，设置面板的「（默认）」标记随之移动；32768 只放宽长边，整幅面积仍受 Chromium 16384² 画布上限约束，接近方形的大图由面积公式退回更小的长边。已保存过 16384 的库不受影响（设置仍读库里的值），需要时在 `设置 → 真分辨率长边` 手动切到 32768。前端补了一条老戳判据：没有 `;max=` 的预览生成于固定 16384 上限，默认变成 32768 后不再命中，会退回 `/preview` 重生成。后端平台设置、预览生成与缓存判据回归，前端预览档位 / 准入 / 解码用例同步更新。

2026-11-19：查看器「质检 TXT 清单」点「Agent协助」后，Agent 侧舱输入区不再被锁定遮罩罩住。根因是交接的自动发送分支在置位 `batchContext` 之前就 `return`，而清单场景通常没有已加载的活动影像（`enabled` 为 false），底部 `.at-input-lock` 磨砂层始终盖着输入区。现在交接事件一到即解锁输入区（自动发送与手动移交一致）；解锁跟着交接会话走，发送后只收掉「已携带批次上下文」提示行，显式新建/切换/删除会话时才恢复默认锁定。`AgentChatTab.test.ts` 新增 3 项（无图时仍锁定、自动发送后解锁、追问发送后不再遮罩），前端全量 1173 项通过（默认并发在本机 OOM，降为 `--maxWorkers=2` 后跑完），`check:terms` 通过；未跑浏览器回归。

2026-11-19：16384 长边档位的缩放 / 拖拽改为手势期画降采样副本。`stores/viewer.ts` 新增 `screenPreviewFor`（按 thumb 首次生成并缓存长边 ≤4096 的副本，键是 thumb 本身，换像素即作废）与 `gestureSourceFor`；`onWheel` / `onPan` / `setPaneView` / 归位动画调用 `noteViewGesture`，手势中主画布只画副本，停手 160ms 后补一帧全分辨率。鹰眼导航不再每帧从整幅缩略画布重采样，改用同一副本，并只在尺寸变化时重设背板。副本只影响屏幕绘制，DN、掩码坐标与统计仍读 `src` 与元数据。隔离探针（16384×10923 本地 JPG，无头 Chrome）实测：手势帧间隔 p50/p95 16.7ms 无长帧，手势期间绘制源 42 次为 4096×2731、仅 2 次为全尺寸；同一探针里首次把 16384² 画布画上屏约 1.8s，此后按源缓存。真机 GPU / 旧内核浏览器未复测。

2026-11-19：查看器「质检 TXT 清单」点「Agent协助」时先退休当前聚焦行：`qc.select(null)` + `viewer.clearLights()` + `viewer.clearSpotlight()`，左侧卡片点亮与聚焦遮罩一起收，口径与「再点一行取消选中」一致；交接事件处理期间组件若被切走，遮罩也不会残留。清收发生在点击后、等待解析前。`QcListPanel.test.ts` 新增 1 项，前端全量 1164 项通过。

2026-11-19：仅质检分页从每页 4 景改为 5 景，后端上限与默认值、工具描述、前端提示词与 batch-repair Skill 同步。活动时间线的分页步骤不再把整批 `total` 当成已读条数（原先每页都显示「已读取 27 项」），改为按位置显示「5/27 景…」，末页显示「27/27 景」；工具动作标签补「质检工作区」。已发送的 `limit=4` 历史消息仍按原提示词折叠为同一句摘要。前端 `agentActivity` 新增 1 项用例，后端 `test_repair_application` 增加 limit 边界断言；真实模型未复测。

2026-11-19：Agent 仅质检表的「差异图」列不再恒为空。`inspect_repair_workspace` 每行附带差异图局部裁剪：在检测结果的首个候选框（外扩 25%）范围内从加权差异图裁出，无候选时用整幅降采样；Pillow 转灰度 JPEG data URL，单张上限 12000 字节，超限依次降尺寸/质量，仍超限则省略。完整分辨率差异 PNG 仍不进入工具结果，模型视图继续剥离全部图片。界面沿用既有 `images.difference` 字段，无需改动。`test_repair_application.py` 38 项、Formatter/差异/工作区相关 87 项通过。

2026-11-19：修正仅质检分页的模型视图塌缩。`inspect_repair_workspace` 每页 4 条记录都带 `status`/`source`，通用 Formatter 把整个 `items` 数组当成一条业务判定整体保护，记录超过 4000 字节预算后整页变成 `data:null`（`critical_fields_exceed_budget`），模型只能再调 `read_tool_result`，并按 Schema 里的示例字段猜 `/data/results` 而失败。现在工具可声明 `result_record_fields`，记录数组按页内容缩减；质检页使用专属视图，只保留 item_id/name/ordinal/status/candidate_count/失败原因，完整行仍由 SSE 与落库结果提供给界面。截断视图新增 `read_paths`，列出本结果实际存在的顶层字段路径；`read_tool_result` 的路径说明不再给出与结果无关的示例。`test_tool_result_formatter.py` 54 项、契约与修复相关 73 项通过；真实模型未复测。

2026-11-19：新增 `.agents/skills/batch-repair/`：`SKILL.md` 只保留硬约束、模式判断与流程入口；`references/workflow.md` 记录按意图分流的诊断/准备/卡片启动/监控细节，`state-model.md` 记录状态/计数/验证层，`plan-and-tools.md` 记录 prepare 参数、计划状态与工具字段，`failure-playbook.md` 记录症状与处置。每个文件控制在 4000 字节内，避免首次读取被工具结果预算截断。正文只写增量，关键确认门复述一次；不新增工具或权限。尚未用真实模型验证选择与遵循率，部署时需确认 `SR_SKILL_ROOTS` 指向该目录。详见 [repair-skill-autonomy-handoff.md](repair-skill-autonomy-handoff.md)。

2026-11-18：收敛 Agent 只读修复工具，不新增工具。`list_repair_items` 的 `status` 支持英文逗号分隔并返回 `has_more`；`get_repair_item` 新增 `verify`（默认 true，调用 `validate_current` 返回 `review_valid`/`review_invalid_reason`），区域详情按 rejected > pending > approved 取前 20 条且不含几何/审核人；`query_batch_repair` 改为有界脱敏摘要（counts/progress、最多 20 条 active_jobs、10 条 recent_jobs、待审/驳回项），剔除 `session_id` 与绝对路径；legacy 静态工具复用同一投影。本轮执行环境拒绝 `python`，测试未运行。详见 [repair-workspace-awareness.md](repair-workspace-awareness.md) §2026-11-18。

2026-11-17：质检 TXT「Agent协助」在尚未解析时自动调用一键解析，等待整批结束后才发送消息；运行中的解析共用同一 Promise，不重复开跑。等待期间按钮禁用并显示「等待解析…」。失败、停止、清单更换/关闭及异常均取消发送并提示原因；已全部解析成功直接发送，缺 NOSR 沿用事实备注口径。前端相关 41 项回归通过，覆盖等待、重复点击、已解析、失败、停止、换清单/关闭与异常。

2026-11-17：Agent「前往复核」改为 Viewer 可视化候选掩码复核：自动打开 PAN / NOSR 同步分屏，等待侧栏布局稳定后放大首个待审 ROI；底部浮动条逐区通过/驳回并自动推进，支持保持位置与缩放切换交替对比。右下鹰眼新增第三幅独立差异热力图，优先使用本批次冻结的连续差异图（旧批次复用已有 Diff 或只读重算），候选掩码用灰紫轮廓区分，均受现有眼睛总控与图层选择管理。区域决定持久化到 Item/version；全部处理完后只栅格化通过区域到新工件目录，全驳回则跳过，原始候选与决定保留审计。修正跨景同名 PAN.tif 被错误复用的问题。合成双景浏览器验证分屏/ROI/三鹰眼/交替/显隐/自动下一景，后端88项相关回归、前端48项相关回归通过；真实盘阵验收待内网执行。可复跑夹具：`python -m backend.tests.quality_browser_fixture --root <临时目录> --port 8797 --mask-review`（使用已构建前端，禁止真实 SR 提交）。

2026-11-17：自动修复默认检测方式改为 SSIM（前端批量面板、Agent `prepare_repair`、REST prepare 与 repair_application 同步）；差异定位的「亮度归因权重」默认开启，三个放大系数整体收敛 20%（`midGain 1→0.8`、`midBrightGain 0.2→0.16`、`darkBrightGain 0.5→0.4`），实际高权约 2.1×，排序与逐像素热力图共用同一公式；对应前端测试与文档已更新。

2026-11-16：Agent 的 ReasoningBlock 改为轻量思考轨迹。运行中显示「深度思考中…」+三点呼吸；`phase` 离开 `thinking` 即用真实阶段耗时显示「已思考 X 秒」，不可靠时显示「思考已结束」，完成自动收起为低对比度灰绿标题。同一用户回合内连续、已结束且不超过 15 秒的短阶段由 `lib/reasoningTrace.ts` 合并为「已完成 N 段思考 · 累计 X 秒」，仅在最后一段渲染；工具失败、人工确认与业务结果仍独立。原始推理不再仅限开发者模式，用户可手动展开；不改 Agent Loop/SSE。前端全量 1132 项、typecheck 与术语检查通过；真实模型视觉与内网浏览器待核。

2026-11-16：生产批量执行改为显式准入，且不再强制 Slurm。`batch_worker.ensure_execution_allowed('production')` 由 `SR_BATCH_PRODUCTION=1` 解禁：`SR_EXECUTOR=slurm` 时要求 `SR_SLURM_FAKE` 非 1，`SR_EXECUTOR=local` 时要求本机预检通过；两种执行器都要求工作目录存在且可写，否则计划卡保持「暂不可执行」并给出具体原因。Local 路径新增 `SR_WORK_DIR`（兼容旧 `SR_SLURM_WORK_DIR`）、`.local_jobs.json` 持久化排队/进程表（重启恢复 queued、按进程起始时间+cmdline 校验身份后接管 running、同 job_id 不重复启动）、启动窗口写盘失败/中断进入 quarantine 并阻塞后续排队、`cancel_requested` 持久化、`SR_LOCAL_JOB_TIMEOUT_SEC` 超时清理进程树，以及 bash/Python/算法入口/模型/GPU 的缓存预检；`deploy/sr-api.service` 用 `KillMode=process` 支持跨重启接管。已准备未启动的旧计划刷新状态即可重算执行资格。本次仅跑合成 bash 夹具，未提交真实 GPU 作业；真实单景/批量验收步骤见 [sr-local-execution.md](sr-local-execution.md) §4.1，结论待补。

2026-11-16：Agent 自动修复运行卡改为紧凑标题/状态、单行省略当前影像、已处理文字摘要、三条同宽阶段进度和单一查看进度入口。Agent 卡、BatchProgressTracks 与任务中枢阶段摘要在展示层共用 counts.eligible 分母，各自完成数取 detected/submitted/verified；不沿用动态 needs_repair 分母，不改后端业务契约。总数未知显示统计中且空条；验收仍只取后端验证通过数，Job 结束不能推断验收成功。保留完成态产物/人工复核入口。280/320px 合成长名浏览器验证无横向溢出，3/27 填充 11.11%，等待人工验收为 0%。可复跑夹具见 .e2e/repair-progress-preview.html 与对应 vite 配置。

2026-11-16：左侧眼睛作为叠加展示总开关，旁边图层图标展开简约面板：差异定位、修复区域、空间批注、ROI 选区，彩色线性图标与圆形勾选，底部全部隐藏/恢复显示。总开关保留各层选择及分析结果；ROI 仅控制非绘制状态下的选区高亮，正在绘制与审批不受影响。顶部重复差异显隐按钮已移入菜单。65 项相关回归、类型检查及构建通过，生产构建浏览器面板验看通过；真实内网影像待核。


2026-11-16：Agent协助与工具栏自动修复统一production真实修复口径，不再创建/回退Demo；未提交草稿清除旧Demo偏好，旧Demo历史保持真实、待确认旧Demo不可从Agent启动。沿用统一确认/Goal链路。当时生产 Batch 硬门禁仍关闭；同日随后改为 `SR_BATCH_PRODUCTION` 显式准入（见首条），本次操作本身未开放真实 SR 执行；部署与验证见 [repair-dual-entry.md](repair-dual-entry.md) §Agent协助与自动修复统一真实修复口径。

2026-11-16：普通Agent工具改为共享Activity Timeline，连续完成步骤自动折叠，运行/失败/未确认可见，手动展开不被收回。按调用ID匹配与旧会话顺序兼容；计划/候选/回执/批注/人工确认保留业务组件，两处聊天UI共用投影与呈现。不改Loop/SSE/消息持久化。前端1108项、typecheck/build通过，280px浏览器证据见 [repair-dual-entry.md](repair-dual-entry.md) §普通工具 Activity Timeline 视觉减法。

2026-11-16：Agent/Chat修复计划卡重构为约292px的结构化卡片、独立滚动清单抽屉、单一确认启动入口；Demo明确标注、工具结果压缩并折叠技术细节。补齐历史结构化计划恢复和只读完整清单分页，快速点击/版本冲突仍走原确认与Goal幂等链。前端1094项、后端组合110项及分页专项1项通过；浏览器280/320宽度与27景清单验证见 [repair-dual-entry.md](repair-dual-entry.md) §Agent 修复计划卡交互与视觉收口。

2026-11-16：Agent 修复计划结果回读补齐实际路径提示（`/data/targets/items`，无 `targets.ids`）及有界字段导航错误；错误回读不解释为任务启动失败、不重提修复。两处聊天界面记录各次调用参数和非空成功摘要。机制与验证见 [repair-dual-entry.md](repair-dual-entry.md) §Agent 工具结果回读路径纠正。

2026-11-16：本机 `local` 部署的自动修复 Demo 改走独立持久化模拟执行器，不再因未使用 Slurm 而被拦截；不启动真实 SR、不生成成果/预览，旧显式 Fake Slurm 配置保留兼容。执行受阻计划卡显示“暂不可执行”。生产 Batch 门禁仍关闭，部署与边界见 [repair-dual-entry.md](repair-dual-entry.md) §2026-11-16。

2026-11-14：修复 Agent 新旧只读工具重复注册和面板把执行限制当成计划失败的问题；BLOCKED 计划正确持久化。本地/上传/混合工作区可准备资源评估计划，不再先要求盘阵身份；完整输入可来自普通允许目录，实际 SR 仍需输入契约与用户确认。后端178、前端1082项通过，详见 [repair-dual-entry.md](repair-dual-entry.md) §2026-11-14。

2026-11-14（PR 5）：Agent 修复成果与人工验收闭环。任务卡完成态只认 Goal 终态 +
显式 `monitoring_done=true`；「查看成果」只打开 Job `artifacts` 层验证通过的 SR 输出
（Demo 无产物，不退回原始 PAN）；「开始复核」只在存在绑定 `quality_review_id` 的
可审核 Item 时出现，并直接展开既有 Batch Panel 的人工质量区块、选中 Item 与第一个待审
区域。审核计数只统计当前 Item 绑定的审核，重新修复的旧审核不继承；Viewer 审核后经共享
Goal 事件 / 快照同步回任务卡。「待修复清单」操作行新增浅蓝「Agent协助」按钮：一键把
确定性提示词填进 Agent 输入区并发送，由 Agent 调用 `prepare_repair` 准备计划，仍需用户
在计划卡确认。本轮 `python`/`npm` 被环境拒绝，测试未运行。详见
[repair-dual-entry.md §7.7](repair-dual-entry.md)。

2026-11-13（PR 4）：Agent 自动修复任务卡改为单卡三阶段（计划 / 执行 / 结果），
复用共享 `batchGoal` Store 的 SSE/snapshot 与 `GET /api/repairs/{plan_id}`；
计算结束（含 production 等待人工验收）自动生成确定性中文摘要，提供查看任务、
查看成果、开始复核三个真实入口；同一 plan_id 只渲染最后一张卡。详见
[repair-dual-entry.md](repair-dual-entry.md) §7.6。测试执行状态同见该文档。

2026-11-13（PR 3.6）：资源锁改为 `ACTIVE / SETTLED / RELEASED` 三态；
只有创建时间晚于上一次成功结算的新确认计划可接管同一 PAN，并发旧计划仍被拒绝；
计划分别保存可执行目标与完整工作区身份摘要，同数量不同场景集合会失效；截断快照
在准备和启动两侧拒绝。测试执行状态见 [repair-dual-entry.md](repair-dual-entry.md) §7
（本会话执行权限仍不可用，未运行）。

2026-11-13（PR 3.5）：修复双入口可靠性缺陷——旧 `/api/goals` batch 必须有已确认
`plan_id` 且创建阶段执行 production 门禁；REST 会话必须是服务端已存在会话，
`confirmed_by` 由服务端生成；计划版本/确认记录/Goal binding 与响应丢失恢复收紧；
新增 `batch_resource_locks` 跨计划原子独占同一 PAN；人工 Mask 原子发布并拒绝空掩码/
跨景掩码；混合工作区可启动，截断工作区拒绝静默子集。详见
[repair-dual-entry.md](repair-dual-entry.md) §7.5。测试执行状态见该文档。

2026-11-13：自动修复「工具面板 / Agent」双入口统一到
`backend/services/repair_application.py`：计划、服务端用户确认、Goal 幂等创建
只有一份业务契约；单景人工 Mask 表达为单 Item Batch Goal（Item 直接
`MASK_READY`）；Agent 新增 `prepare_repair` / `start_repair` 与三个只读查询工具。
production 门仍关闭，demo 仍需 Fake SR 环境。脚本与未收口项见
[repair-dual-entry.md](repair-dual-entry.md)。

2026-11-13：Agent 新增消息绑定的修复工作区摘要、分页 Item 与单景详情只读工具；当前影像工具仅读消息快照，Batch/Job 动态状态查本会话数据库。空工作区不自动转全库，旧递归搜索增加遍历预算。未新增 SR 提交或审核权限；真实模型评测与内网边界待核，见 [repair-workspace-awareness.md](repair-workspace-awareness.md)。

2026-11-13：差异候选自动绘制后进入逐区审批，每区右上角 √ / ×，待审保留描边与外围黑色遮罩。全部审批后仅将通过区域原子加入现有可编辑掩码，统一手绘样式并隐藏检测叠层；驳回、取消不写入掩码。审批完成前不进入正式掩码，提交前重验源版本；审批保留来源与 reviewed 标记、整批撤销/重做，重新生成不覆盖已审批区域。此审批仅确认掩码，不执行 SR 或替代产物质量验收。

2026-11-13：第三种检测方法统一命名为 LTD（Local Texture Degradation，局部纹理退化检测），前端入口、热力图、三方法对照、Batch、Agent 提示同步更新。原称 Smart Compare；内部 `method=smart`、持久化字段与算法版本标识保持兼容。LTD 是项目自定义简称，仍为需人工复核的实验性传统检测方法。

2026-11-13：Smart Compare 0.3 已修复九项审查问题：对照缓存绑定源版本/参数，原始补扫共同投影评分、DN、有效性及纹理证据，场景掩码只降低可信度与排序权重，ROI 形态学使用 Halo，任意方法失败保留其余结果，汇总全部块的场景状态。三幅真实热力图可同时显示并同步缩放/平移/定位；无候选 Batch 接入输入版本绑定的整景人工确认，不生成 Job 或 Mask；新清单冻结实际算法版本，旧实验版本明确记录升级。ROI 精检继承可信归一化基准。真实内网配准、传感器阈值与生产准确率仍待验；内部恢复脚本的公开分发授权未核实，本轮未复制或推送。详见 [smart-compare.md](smart-compare.md)。

2026-11-12：Smart Compare 第三种独立检测模式已接入共享差异核心、Viewer、带 Halo 的原图 ROI 精检、原始尺度补扫、候选 Mask 事务、Agent 消息快照、Batch 可选检测与开发者三算法对照。本地合成 TIFF 的真实 HTTP/浏览器检测→精检→Mask→撤销已验证；参数与频域规则仍为实验性，真实内网/生产校准待验。详见 [smart-compare.md](smart-compare.md)。

2026-11-11：工具栏拉伸下拉升级为 332px 交互直方图：黑白场拖动/数值/键盘、常用三模式与更多模式、整图/视野采样统计、双图独立/共享 CDF；JPG 明确只做显示灰度二次拉伸。拖动 RAF 合并到 512² 轻量显示，松手分带更新完整显示，源 DN、分析 token、Camera、ROI/Mask 不变；稀疏 Worker 复用 DN 块，后到像素沿用当前显示版本。真实鼠标、分屏/交替、16M 缓存像素流畅性及 Worker 渐进回填合成验收通过，真实内网/16384² 待核。需完整发布前端和 Worker，详见 [histogram-stretch.md](histogram-stretch.md)。

2026-11-11：「在资源管理器打开」固定走 W: 的问题已改为多盘符候选。原因：客户端 mapping.json 只存安装时的一个 windows_root，handler 不做探测，盘阵在 X: 的机器必然打不开。现安装时写入 windows_roots（-WindowsRoot 指定的盘符、W:\、X:\，去重后），handler 按顺序取第一个目标目录真实存在的盘符；-ValidateOnly 与旧版只写 windows_root 的配置仍可用。改的是客户端组件脚本，需重新下载安装包并覆盖安装才生效；handler 专项 23 项通过（未改注册表、未启动 Explorer），真实 W:/X: 双环境待核。详见 [explorer-open.md](explorer-open.md)。

2026-11-11：Agent 聊天区“批次＋随机 ID／查看任务”凭空出现，根源为 AgentChatTab 在消息循环外插入全局 batchGoal 快捷条：BatchTaskDock 挂载会恢复 URL/本机最近批次，而旧条件只比较 snapshot.goal.session_id === chat.sessionId，无会话时 null===null 也成立；界面直接输出 goalId，因此看起来像乱码。已移除这条额外快捷条及专用依赖，保留任务中枢和真实工具消息里的 AgentBatchReceipt，不清除批次/聊天数据。

2026-11-10：预览「档位缩水」统一口径，并把真分辨率长边上限做成**设置项**。默认 16384（4096×4，与 Chromium 画布 16384² 面积上限同口径），设置面板提供 4096 / 8192 / 16384 三档（不提供 16383：与 16384 只差 1 像素、面积几乎相同，反而误导）；值存在服务端 SQLite（`platform_settings`），所有连同一后端的机器共用，不再只是本机偏好。服务端场景预览生成、`image-open` 概览、前端 JPG 解码/显示、`wholeJpegFits` 准入、本地 TIFF 预览与状态栏文案都读同一个值；长边 ≤ 上限的档位按真实采样交付，超过才截断。缓存规则戳加入 `;max=N`，上限调高或调低都会让旧预览失效（避免「调回 16384 后永远停在低清」）。JPG 像素改为逐块读 RGBA，去掉 16384 档位整图 `getImageData` 副本；16384 档位峰值内存仍高，真实内网大图需复核。详见 [preview-scale-control.md](preview-scale-control.md)。

2026-11-10：关联盘阵请求一个字节都没发出的原因已定位：旧内核缺少 `AbortSignal.timeout`（Chromium < 103）与 `AbortSignal.any`（< 116），这两处在 fetch 之前求值，缺失即抛 TypeError，被 catch 吞成“未关联”后直接退回上传。现场判据：卡片 linkNote 写着 `AbortSignal.timeout is not a function`，`performance.getEntriesByType('resource')` 里查 `/api/scenes/resolve` 为空集合。新增 `lib/signals.ts` 兜底并在 main.ts 入口安装，只补缺失项、不覆盖原生实现。受影响的不止拖入关联：服务端 JPG 显示后的后台关联核对、以及两处带超时（30 秒 / 10 秒）的请求同样会整体不发。前端全量 1024 项、类型检查与生产构建通过；需重新发布 dist 后在旧浏览器内网机复核。

2026-11-10：ori/old 仍慢的跟进：差异定位候选统一优先使用新版受限 JPG 缓存，补掉之前“只有超预算图才切换”的遗漏；仅 404 且尺寸安全时兼容旧接口。候选加载展示准备缓存/排队/采样生成/下载/解码与等待秒数，新增只读状态查询和 image_preview 缓存/采样耗时日志。A/B 独立控制、同卡共享及移除取消保留。纠正旧结论：当前 ready-only 返回 JSON，减少前置请求不是消除整张 JPG 重复下载。原图冷读和单执行队列仍可能慢，真实内网 ori/old 吞吐待部署核验。

2026-11-10：NOSR 分图档位联动已实现。以同景实际 W/H 确认 NOSR 两边均不大于 PAN 且至少一边更小：PAN/通用档位 1/4 及更低时 NOSR 用 1/2；PAN 为 1/2、1:1 时 NOSR 用 1:1。未知尺寸、等大、某边更大或其他场景 PAN 不参与自动调整。全局档位保留 PAN 基准，切图/分屏/懒加载按各图实际档位缓存，超预算 NOSR 仍走受限 JPG 概览并标注实际比例，不能把请求 1:1 误报为完整像素。

2026-11-10：加载进度增加不确定进度状态。服务端下采样目前没有逐行百分比回传，界面改为流动进度条与「等待服务端处理」，不再固定显示 0%；上传/本地读取等确有回调时显示真实阶段百分比，换阶段清掉上一阶段百分比，暂停时停止流动。此项为进度呈现修复，不等于服务端新增精确采样进度或已缩短解码耗时。

2026-11-10：待修复清单的「自动修复」操作行改为仅在成功导入并解析出有效 TXT 清单后显示，沿用 qc.loaded 判据；未导入或关闭清单时隐藏，已有有效清单的历史恢复仍可显示。

2026-11-10：针对连续大图卡在关联阶段，已有服务端预览资产改为先显示 JPG、再后台核对业务关联，不占前台加载；版本/尺寸核对通过才授权，关闭卡片会取消请求并拒绝迟到结果。默认普通选择器最初反推服务端源仍需等待，不能据此宣称现场 4.8 GB 第二张耗时已消除。resolve 增加排队/采样/尺寸/行构造分段日志，超过 2 秒按 WARNING 输出，部署后可区分实际瓶颈。详见 [server-jpg-picker.md](server-jpg-picker.md)。

2026-11-10：修正原生组件打开 4.85 GB 文件时 Math.Max/Min 的 Int32 重载溢出；发生于采样指纹阶段，非 JPG 下采样限制。偏移与长度比较改为显式 Int64，真实生产采样函数通过至 8 GiB 的模拟流回归。须重新发布安装包并由用户覆盖安装；真实超大 TIFF 服务端解码仍待内网验收。

2026-11-10 入口调整：左上角「选择影像」恢复直接打开普通文件选择框；组件下载和原生选择移到「设置 → 影像路径组件（可选）」，不再默认弹组件窗口。服务端 JPG 优先、未关联上传缓存与清理机制保留。

2026-11-10：选择影像增加原生路径组件，服务端可读则直接下采样 JPG，未关联或不可读则分块上传后生成 JPG；拖入和普通选择也优先服务端预览。新增独立临时缓存、定时清理、上传暂停/停止和缓存换档。需同步发布 API、前端、nginx，并覆盖安装新版 Windows 组件；真实 X 盘、UNC、4.56 GiB 和原生对话框待核。部署与边界见 [server-jpg-picker.md](server-jpg-picker.md)，此流程优先于下文旧的超限图本地分流说明。

> 用途：交接文档。新会话先读本文件，再读 [gui-experience.md](../experience/gui-experience.md)（踩坑经验），
> 即可无断点接着干。
>
> 本文件只写**现在是什么**。变更经过见 [timeline-archive.md](timeline-archive.md)（历史时间线），
> 真机勾选项见 [real-machine-acceptance.md](real-machine-acceptance.md)（验收单）。
> 日期：2026-09-24 · 状态：已定。

2026-11-10：根据“渐进管线更慢”的反馈，已撤销独立概览预读：稀疏路径改为一次采样、32 个优先目标行复用成概览，中间帧限频且不反压读取，临时画布封顶 2048；非稀疏/压缩路径恢复单轮解码。常规大图恢复服务端 JPG 优先，仅明显超限图分流本地；完整像素仍先于 JPG 导出，后置 IFD/BigTIFF 兼容保留。单次读取集合与 DN 一致性、浏览器合成验证通过，真实 4.56 GiB / X 盘待核；服务端瓦片与视野优先缓存尚未实现。边界与复跑见 [progressive-tiff-preview.md](progressive-tiff-preview.md)。

2026-11-10：确认「选择影像」与拖入共用盘阵核对和服务端下采样 JPG 流程，补齐已关联 TIFF 的 NOSR 预热；NOSR、当前产物（如 ori）、old 复用同景查询入口。真实 Toolbar 选择事件与三类同景打开回归通过，详见 [local-tiff-load-control.md](local-tiff-load-control.md)。

2026-11-09：本地 TIFF 预览已接入 Worker、六阶段暂停/继续和停止，额外生成可下载的本地 JPEG；服务端核对源成功后，即使 JPG 解码失败也保留真实关联并回退本地像素。分次测试与真实浏览器合成验收通过，4.56 GiB 原图待内网复核，详见 [local-tiff-load-control.md](local-tiff-load-control.md)。

2026-11-09：多用户 API 使用有界影像调度（执行 1 / 等待 32）、独立解析及缓存读取通道、同景共享、分档分版本缓存与排队反馈。Batch 容量不足单独退避，排队与执行超时分别计时，排队过期可撤销、运行超时保留原生执行所有权；拖入预览的源目录/临时暖缓存走快速读取，页面离开可取消响应正文下载。Goal/Batch 后台数据库等待及租约锁等待在工作线程执行。部署需更新后端并重启、更新前端构建，内网多用户性能待核。机制、测试和现场验收见 [multi_user_preview_scheduling.md](multi_user_preview_scheduling.md)，API 同步调用说明见 [multi-user-api-blocking.md](multi-user-api-blocking.md)。

2026-11-09：本地稀疏条带预览增加受限合并读取、持续补位并发、类型数组采样与头部布局复用；修复大端 float32。专项 60 项、类型检查与构建通过，真实 X 盘耗时待核。机制、兼容性与部署见 [sparse-preview-performance.md](sparse-preview-performance.md)。

2026-11-06：Batch F 已完成现有用户入口与 Panel 的实际后端 + Fake SR 联合验收，达到 **M3 演示退出条件**。沿用现有「工具栏｜Agent」任务中枢，不新增入口或状态体系；修复历史 / 实时游标边界、密集事件刷新、断网与页面恢复、追平竞态、Overlay 深链接及迟到导航。50 景实际物理提交 **50 次、重复 0**，最终 detected / submitted / verified 均 50，消费游标 / 快照水位 **3010 / 3010**，历史 **150 页到 seq 1**，报告全 50 项 demo_contract / provenance=mock。命令、本轮原始证据与边界见 [batch-pr-f.md §12](batch-pr-f.md)；固定假快照 UI 测试与实际后端联验分开记录。production 门仍关闭，真实 SR/GPU/盘阵/内网代理未验收。

最新增量：Batch 已复用 HTTP 差异检测及 autoMask 几何，接入真实 MaskBuilder 与持久人工区域/整景验收；任务面板复用双图同步、覆盖和闪烁。源码、API、测试与边界见 [batch-human-quality.md](batch-human-quality.md)。production 提交门仍关闭，内网真实 SR 单景联验未执行；50 景 Fake 不代表生产质量通过。

Viewer 四种画布背景、设置持久化、分屏层级和合成影像验收见 [viewer_background.md](viewer_background.md)。默认工程网格；背景切换不重绘影像或重置 Camera。

自动掩码使用邻近小区域合并、四边形包围和整图面积 2% 软目标；Viewer 与自动修复共享几何。逐景展示按加载、定位、真实结果等待、SVG 绘制、下一景推进，支持暂停/继续/跳过与失败恢复，见 [mask-repair-playback.md](mask-repair-playback.md)。单景工具栏仍只写可编辑向量；批量 MaskBuilder 与后台调度独立运行。真实内网大图和 SR 效果待核。

影像焕新 Image Refresh 的统一成果发现、镭射未读卡片、版本缓存、已读持久化与浏览器验收见 [image-refresh.md](image-refresh.md)。单景和批量共用队列链路，不自动切图；内网真实成果验收待核。

Viewer 底部隐藏式「上一视点 / 下一视点」视野历史导航、手势合并、缓存恢复和巡览互斥见 [view_history_navigation.md](view_history_navigation.md)。

配置文件路径速查见 [config_locations.md](config_locations.md)，包含本地仓库、node81-135 已确认的 systemd drop-in、llama.cpp、nginx、Python 环境和 SR 参数位置。

“提交 SR”的 PAN/NOSR 输入、掩码映射、PAN_old_latest 备份（旧名 PAN_old_2 只读兼容）与 PAN 发布契约见
[pan_repair_contract.md](../sr_code/pan_repair_contract.md)。REST 与 Agent 提交均使用修复适配层；真实 GDAL/GPU 验收待核。

---

普通聊天不再以 60 秒截断持续输出：首段有效输出 180 秒、输出停滞 60 秒、单次响应总上限 600 秒；“交给 Agent 整理”去重重复依据并保留全清单，详见 [model-progress-timeout.md](model-progress-timeout.md)。Goal 轮次预算不延长，部署需更新后端并重启 API。

普通聊天 SSE 的执行所有权、断线行为、异常用量与诊断边界见 [sse_execution_ownership.md](sse_execution_ownership.md)。Goal 进程级验收尚有未关闭失败，详见该文档。

Durable Goal Runtime 的执行、恢复和验收说明见 [durable_goal_runtime.md](durable_goal_runtime.md)。Goal 使用有限 Round、Lease Token Fencing 和服务端独立验收；SR 终态回灌后继续模型决策。真实模型与内网 SR/GPU 验收待核。2026-11-02 对 P0 逐项的差距复核见 [p0-gap-review.md](p0-gap-review.md)。旧版批量修复计划的 PR A/B 实施记录见 [batch-pr-ab.md](batch-pr-ab.md)；PR C（Producer / Monitor）后端与测试已实施，见 [batch-pr-c.md](batch-pr-c.md)，演示入口与 Panel 归 PR F。PR D1/D2 已实施并通过第三轮复审：Predictor=2 逐像素还原、复核前后双采集输入身份、NaN NoData 严格 JSON 三项补修均通过；Overlay 只读 API 与查看器叠加层已落地（D3 其余部分仍归后续），详见 [batch-pr-d.md](batch-pr-d.md)。PR E（SR 提交/监控/分层验证）已实施：五层 Verifier、查询失败有界退避与停放、50 景 Fake SR 验收（重复提交 0、未验证成功 0），demo 成功仍只标 `demo_contract`/`provenance=mock`，production 提交门未开放，详见 [batch-pr-e.md](batch-pr-e.md)；PR F（进度 Panel、快照契约、独立控制版本、事件分页追平与自动跟随）已实施，详见 [batch-pr-f.md](batch-pr-f.md)。2026-11-02 复审后已补：提交边界重新核对冻结输入与掩码、未决容量耗尽的批次收口、暂停批次 Monitor 查询窗口；重启完成超时定位为夹具 RC/SC 与修复回执不一致并修正；组合套件中 `test_durable_model_request_timeout_and_sdk_retries_obey_slice` 的偶发失败定位为 httpcore 首调用惰性导入（约 0.2s）落在 0.25s 轮次预算内，已在 `async_transport.py` 的请求计时外预热，未改测试断言。复跑六套件 189 passed。A/B 的混合调度饿死、Manifest 完整性、BOM 非法 UTF-8、旧 Batch 行 `kind` 回填均已修复并补回归；重启验收 `external_job_terminal` 实际 1 的差异已定位为测试只读事件第一页（500 行）导致的截断观察，改为分页读全量、原 `== 2` 断言保留，targeted 164 项通过。

Goal 澄清已接入：`request_clarification → WAITING_USER → 回答入库 → 同一 Goal 重新入队`，请求与回答均有事务及故障恢复。接口、23 项专项测试、浏览器闭环与全量回归剩余失败见 [goal_clarification.md](goal_clarification.md)；真实模型效果待验收。

资源管理器组件的 PowerShell 闪窗已改为 GUI 启动器 + CreateNoWindow：本地编译验证 PE 子系统为 GUI、后台 PowerShell 控制台句柄为 0。旧版客户端需覆盖安装新版；内网实际无闪窗效果待确认，详见 [explorer-open.md](explorer-open.md)。

缩略图卡片 × 左侧提供淡绿色「在资源管理器中打开」入口，使用已关联 sceneDir；未关联置灰，多选隐藏。用户已反馈安装及打开流程跑通，公司客户端统一 Windows / W 盘；默认安装免选盘符。新版安装包同时合并 Chrome 当前用户免提示规则（仅 http://10.10.81.135:80 → sr-explorer），需消除重复弹窗的旧版用户重新安装一次，再通过 chrome://policy 检查生效。组件随前端发布，详见 [explorer-open.md](explorer-open.md)。本地浏览器、客户端及策略合并测试通过，内网 Chrome 免提示待核；测试未改注册表或启动原生 Explorer。

每次模型请求的临时 Runtime Status、计数口径与验证见 [runtime_status.md](runtime_status.md)。状态由后端现有计数及实时 Goal 行构建，不写入聊天历史或 Checkpoint；真实模型效果待核。

Skill 接口说明见 [skill_interface.md](../planning/skill_interface.md)：Agent 按需读取本地 `SKILL.md`，支持 `/skill:name`；外部 skill 通过 HTTP 查询与调用平台工具。默认目录 `.agents/skills/`，可用 `SR_SKILL_ROOTS` 覆盖。部署需 PyYAML，真实模型验收待核。

Agent 中文交互、执行概览、自动中文标题与手动改名见 [agent-interaction-titles.md](agent-interaction-titles.md)。自动命名在首轮结束后独立执行，metadata 条件更新保护手动标题；真实模型和浏览器视觉验收待核。

《待修复清单》选中行驱动的左侧「场景聚焦遮罩」见 [spotlight-focus.md](spotlight-focus.md)：同景卡片保持清晰、其余压暗，三档模式可切换并持久化；真卡片与真机验收待核。

盘阵外授权 TIFF 的通用预览见 [generic-preview-p1.md](generic-preview-p1.md)：`SR_PREVIEW_ROOTS` 只放行看图 / ROI / Agent 读图，提交 SR 与写掩码仍只认 `SR_ALLOWED_ROOTS`；外部源预览落隔离缓存并走只读 `/preview` 换档位。场景行按实际源核对缓存签名，同名 `.tif/.tiff` 各有独立落点（冲突名带源路径哈希），`/preview` 回字节快照并核对档位与源身份；前端需要生成时直接用 `/preview` 的响应体、静态取图也复核签名。真机验收待核。

批量自动修复已由第三个 Tab 改为「工具栏｜Agent」双 Tab 的顶部任务中枢；草案冻结、Viewer 显式集合、自动/人工策略、掩码复核门禁与 Agent 移交见 [batch-task-dock.md](batch-task-dock.md)。该记录替代 batch-pr-f.md 中旧第三 Tab 的布局说明；生产提交门仍关闭。

## 1. 平台是什么，现在能做什么

遥感影像超分（SR）处理平台。浏览器查看盘阵上的大 TIF、绘制掩码、提交 SR 作业、跟踪共享队列。
前端 Vue3 + TypeScript（Vite 构建，Nginx 静态托管，第三方库全部本地内置）；
后端 FastAPI + SQLite；超分算法调用 SR 生产脚本，不重写。

四条链路：

- **`/viewer` 查看器** —— 两种数据源（本地 TIF 文件 / 盘阵场景 JPG）。功能：亮度拉伸、像素定位、
  ROI 统计、掩码绘制（矩形 / 多边形 / 魔棒 / 合并重叠 / 删除）、图像对比（点选 / 分屏 / 交替）、
  《待修复清单》导入与写回、提交 SR —— 行内「打开」按**那一行的影像类型**补出清单上惯例省掉的
  产品段（`…_001_L1` → `…_001_L1_PAN`，没写就 `_PAN`，见
  [api-contract](../planning/api-contract.md) §3.5 的 `product`）。拖入盘阵场景的显示件时会自动预热同景的**未超分那份**
  （NOSR），它出现在列表里时带 `NOSR` 标（与本体标区分、可点开进当前活动格）。
  清单导入后多一颗橘色「**一键解析**」：按行序逐景把本体 jpg 与 NOSR jpg 一次性生成到盘上，
  每景两张卡**共用同一个序号**依次入列（生下来不带像素、点开才取图），失败逐条记账标红、
  可随时停；点清单里任意一行，左侧那两张卡橘色点亮并滚过去，其余卡压上聚焦遮罩
  （再点同一行取消，见 §6.6）。
  左侧列表顶部有一排图标键：多选、收藏选中（置顶且活过批量清理）、移除选中、清理冗余、
  清理全部、撤回（见 §6.5）。
  右侧「上下文侧舱」含 `[ROI/工具]` 与 `[Agent]` 两个页签。
- **`/scenes` 场景库** —— 盘阵场景检索（卫星 / 传感器 / 日期 / 关键词）、行内显示 W/H、
  打开（首次访问懒生成预览）、清除预览缓存（选定 / 全部）。
- **`/queue` 共享队列** —— 提交 SR、状态随 SSE 推进、取消作业、耗时与产物目录。
  ⚠️ 这条 SSE 是 `fetch` + `ReadableStream` 拼的**文档级长连接**，所以
  `stores/queue.ts` 在 `window` 上挂了 `pagehide`/`pageshow`：**整页导航时 Vue 的
  `onUnmounted` 不跑**，不在 `pagehide` 里显式收流的话，每导航一次就漏一条连接，占满
  Chrome 每源 6 条之后页面会卡在「加载中…」而**后端日志全干净**（2026-09-28 的事故，
  机制见 [gui-experience §9.9](../experience/gui-experience.md)）。改这个 store 时别把
  那两个监听摘掉。
- **`/chat` 对话** —— agent 循环 + 工具调用（`search_scenes` / `run_sr` / `sr_job_status` /
  `fix_bad_lines` / 掩码栅格化），SSE 推送 `tool_call` / `tool_result` / `assistant`。
  **流式输出**（2026-10-21）：缺省开启，模型正文逐 token 上屏、Qwen 推理走可折叠的
  「思考过程」块；`llm_phase` / `reasoning` / `token` 为独立事件，推理**不落库**。
  服务端 `SR_LLM_STREAM=0` 是总开关，右上角设置浮层可按浏览器再关（下一回合生效）。
  支持**截图附件**（2026-10-20）：左侧影像卡片右上角的相机键或输入区相机键，把查看器当前
  可见画面（所见即所得）带进对话，每条最多 2 张；图片作为 `image_url` 内容块真正交给多模态
  模型，契约见 [api-contract](../planning/api-contract.md) §3.2.1，取舍与边界见
  [gui-experience §12](../experience/gui-experience.md)。

掩码产物：浏览器直接生成 `掩码.tif`（值域 0/255）+ `掩膜中心点坐标.txt`，
也可导出矢量 JSON 交后端栅格化（[mask.py](../../backend/services/mask.py)）。

## 2. 当前路线

- **SR 提交 = 本机 conda 直跑**（2026-09-14 定，`SR_EXECUTOR=local`）：后端在 node81-135 上用 SR 生产
  conda 解释器直接起 bash 子进程，读锁定目录里已有的 `.tif` 与 `<目录名>_mask.tif`，产物写回同目录。
  配置 XML / 审计段 / 契约校验器 / 退出码文件整套原样复用。整条链与运行期规则见
  [sr-local-execution.md](sr-local-execution.md)，工作单见
  [sr-minimal-prototype-plan.md](../planning/sr-minimal-prototype-plan.md)。
- **作业终态读退出码文件**，不读调度器账务（真机 `AccountingStorageType=none`，`sacct` 永久不可用）。
  退出码 0 不等于成功；契约不满足时校验器以退出码 90 结束。
- **调度器路线冻结**（2026-09-14 中止）：单卡用 `CUDA_VISIBLE_DEVICES` 绑定即可，无需调度。
  `backend/services/slurm.py`、`SR_SLURM_*` 环境变量与 `SR_EXECUTOR=slurm` 分支保留为存量，
  上线路线不读。⚠️ 仓库默认值 `SR_DEFAULT_EXECUTOR` 仍为 `"slurm"`
  （[config.py](../../backend/config.py)），真机靠 env 覆盖为 `local`。
- **LLM 走 OpenAI 兼容接口**（`SR_LLM_BASE_URL` / `_API_KEY` / `_MODEL`），底座未定，内网尚无可用端点。
  未配端点时用 `SR_LLM_MOCK=1` 的固定脚本跑通链路。
- **数据来源两棵树**：
  `SR_SCENES_ROOT`（当前指 datahub，供场景库检索）；
  生产树 `/DiskArray/GSHC2IMPS/PRODUCT/<年>/<月>/<日>/<卫星型号>/<段级目录>/<景级目录>`，
  可不搬数据直接在查看器打开，靠 [pathguard.py](../../backend/pathguard.py) 从文件名反推路径
  （规则见 [production-scene-naming.md](../sr_code/production-scene-naming.md)）。

## 3. 已知未收口

### 3.1 阻塞 A 段收尾

1. **需要一个未超分过的场景**。job 1 已证「提交链路 + conda 环境 + 变体 + 单卡绑定」全通，
   但现场景属于已超分状态，SR 脚本判定 `already SRed before` 后提前返回，未产出新产物，
   校验器据契约判 FAILED。二选一：换一个体积落在 `util.py` 三个区间内的场景目录；
   或把该目录的 `<目录名>_NOSR.tif` 改名还原为 `<目录名>.tif`（**先备份现有超分产物**）。

### 3.2 待真机确认（尚无实证）

1. **未超分那份在真机上实际叫什么名字**（⏱口径本身 2026-09-24 已定，不再是问题）。
   未超分那份 = **输入影像的 stem + `_NOSR`**（SC 即 `<目录名>_NOSR.tif`，RC 即 `PAN_NOSR.tif`）；
   从 `SR_code/util.py::writeTiff` 推导出的 `<产物 stem>_NOSR.tif` 退为**次选**候选，仍在清单里
   （那份也可能真在盘上）。候选有序、只拼名字不 stat，命中哪一个**如实报出名字**，不猜 ——
   `/api/scenes/{id}/siblings` 的 `nosrCandidates` 就是这份清单，拿到真机 `ls -l` 可据此校准
   **顺序**（不影响能否命中）。详见 [preview-bake-pipeline.md](../knowledge/preview-bake-pipeline.md) §4.11；
   验收动作见 [real-machine-acceptance.md](real-machine-acceptance.md) §C 末条。
2. 产物 tif 尺寸为输入影像的 **2 倍**（`code_0817_prod.py` 的 `scale: 2`），无真机实证。
   若成立，分屏对比两侧是「同一地面区域、不同像素网格」，对齐只能按百分比，±1 像素级比对做不到。
3. 生产树目录日期取「成像日 / 次日」中命中者，现按较年轻者推定，需一批真实目录名验证。
4. 服务账号 `User=nginx` 对盘阵场景目录有无 `unlink` 权限未验证 —— 场景库「清除缓存」依赖它，
   无权时该功能只逐条报失败，不删任何文件。
5. **2026-09-11 生产文件覆盖事故待善后**：`$BUNDLE/code_0817_prod.py` 被 28703 字节版本覆盖，
   旧版（33477 字节）无备份、不可恢复。待答：谁读这份文件？

### 3.3 已记录，暂不处理

1. `/preview` 在源文件不存在时回 422（而非 404）：这一路点下去拿到的是「预览生成失败：场景文件
   不存在」，前端只认**盘阵静态链**上的 404，所以不会亮灰块（也不会标 `purged`）。改造只需后端
   一行（`app.py::preview` 在 `abs_path.is_file()` 为假时回 404），但需重新部署，见 §4.1。
2. 09-15 记录：退出码文件已判 FAILED，而 `GET /api/queue` 仍报 RUNNING。此后 `_task_state`
   经 09-18、09-20 两轮改动，**未复核该现象是否仍存在** —— 下次真机提交时顺带确认。
3. [.e2e/qa-theme.js](../../.e2e/qa-theme.js) 有 6 条陈旧失败断言（期望值是 2026-09-09 改版前的
   白色 chrome 与渐变主按钮）。已确认非当轮引入，未改动；改脚本期望值还是改主题需人定。
4. `test-platform.js` 的 `[D]`「耗时列」存在**间歇性**失败（09-22 两轮复跑，一次红一次绿，
    与当轮改动无关），未定位。09-27 复跑 4 次**全红**（含 `git stash` 掉当轮前端改动、重建
    dist 的对照组同样红）—— 至少在本机它更像稳定红：`waitFor` 等的是 `.qp-tbl tbody td.elapsed`，
    即队列表里得有一行。诊断时先看 `/queue` 那次 `page.goto` 之后 `queue.tasks` 是不是空的。
5. 预览内存不释放：每个文件的预览 `Float32Array` 常驻，各边 ÷4 约 145MB/张、÷2 约 600MB/张；
    分屏按设计同时保留两张，点选清单鼓励多开。当前只记录，无 LRU 释放。
6. 同一场景的 `<目录名>.jpg` 与 `<目录名>.tif` 两行在「栅格更清晰」档位下显示同一份栅格预览
    （设计如此）；同一份源换档位仍原地覆盖同一落点，客户端会互相触发重生成（响应已改为
    字节快照，档位与源身份都对上才发出去，不会串图）。同名 `.tif/.tiff` 已按落点分开
    （`<stem>_<ext>_<源路径哈希>_preview.jpg`）；前端在「需要生成」时直接用 `/preview`
    的响应体，静态取图也复核签名、对不上退回端点。带档位落点留待对比相关的一轮一并定。
7. `SR_SCENES_ROOT` 是**单根**，没有多根写法；符号链接只有建在根本身才能通过路径校验。
8. 场景检索采用白名单：所在目录须含 `<目录名>_meta.xml`，且文件名为 `<目录名>.<ext>` 或 `PAN.<ext>`。
    **代价**：没有该 xml 的目录整个不显示（已接受）。
9. `deploy/nginx.conf` 里 `location /disk-array/` 内那条 `location ~* \.preview\.jpg$`
   （给预览 JPG 加 `max-age=3600`）**在 09-22 预览名收口成 `_preview.jpg` 之后就不再匹配**，
   该缓存策略事实上失效（现在预览 JPG 不带 `Cache-Control`，靠浏览器启发式缓存兜着）。
   要么把正则改回匹配 `_preview.jpg`，要么删掉这条子 location，需人定。

## 4. 下一步

### 4.1 开发机可做（无已知红项）

- **P1 待办四项**（[agent-orchestration-research.md](../knowledge/agent-orchestration-research.md) §5 承诺范围内）：
  1. 配置体验：支持 `.env` 加载（不依赖第三方库）+ `.env.example`；把 `system_prompt` / `max_turns`
     从 `loop.py` 挪进配置。
  2. 瞬时错误重试：模型返回 429 / 超时时现在直接终止循环，需补退避重试（当前只做了迭代上限）。
  3. 测试缺口：loop 处理畸形响应 / 空 choices 的用例；`fix_bad_lines` 的 uint8 / float 数据类型用例。
  4. CLI 的 `--resume <session_id>`（接口已就绪）。
- 后端一行改造：`/preview` 在源文件不存在时回 404（见 §3.3「`/preview` 回 422」条）。

### 4.2 必须在内网机做

逐项判据与勾选见 [real-machine-acceptance.md](real-machine-acceptance.md)。

- 上传本轮的 `frontend/dist` 与 `backend` 两个包（**必须同包更新**）到 node81-135。
- A 段收尾：造一个未超分过的场景，跑出真实产物（见 §3.1）。
- 未超分那份（NOSR）的拖入预热 + 真机名字校准（09-24 新增，判据见 §3.2 第 1 条与验收单 §C 末条）。
- 阶段 4 场景验收、阶段 5 掩码 → SR 真链、SSE 长连。
- 配置 LLM 端点后跑通真实 `/chat` 闭环。

## 5. 环境与硬约束

- **开发机是外网机，真实遥感图全部在内网机盘阵上**，无法导出、复制或读取文件头来探测结构。
  文件结构只能靠用户回传的 ENVI 头信息（Edit Headers 的 Compression / Interleave 字段）或按已知信息
  推断尺寸。**不能要求用户提供文件路径。**
- **内网 CDN 不可达**，第三方库必须本地内置。
- **浏览器单次内存分配约 2GB，Canvas 面积上限 16384²。** 大图必须走稀疏采样或分块，不可整图解码。
- **后端禁止扫盘**：代码中不得出现 `ls` / `glob` / `rglob` / `iterdir`，只允许 `stat` 用户明确给出的
  那一个路径。测试有用例把 `os.listdir` / `scandir` / `walk` 打成 `AssertionError` 来固定这条。
- **真机页面是 http，不是 SecureContext**：`showOpenFilePicker`、剪贴板等 API 一律不存在。
  需要写盘阵的功能必须走后端（服务账号 `nginx`）。
- **nginx：`/api/` 下再套 location 时，子块里必须重写一遍 `proxy_pass`**。nginx 只选一个 location，
  嵌套块**不继承** `proxy_pass`（final-location-handling 指令），漏了就是 nginx 自己回 404 HTML
  —— 2026-09-23 线上「老景打不开」正是这条（见 timeline-archive 09-24 条）。落盘后按
  [deploy/README.md](../../deploy/README.md) §四 的 `/preview` 一条自查（`ct` 必须是 `application/json`）。
- **浏览器 e2e 可用**：`.e2e/launchBrowser.js`（puppeteer-core + 无头浏览器，每次使用独立的临时配置目录）。
  候选顺序 **Chrome 优先** —— 本机 Edge 与正在运行的 Edge 实例握手会 `Code: 0` 闪退；
  换浏览器设 `SR_E2E_BROWSER`。批量检测叠加层回归：先 `cd frontend && npm run build`，
  再 `cd .e2e && node test-batch-overlay.js`（`npm run test:batch-overlay` 同义）。

## 6. 现值速查

### 6.1 真机配置与仓库默认值的偏差（2026-09-16 经 `systemctl show` / `nginx -T` 核对）

迁移代码后须照此表在真机重建 drop-in，否则会退回仓库默认值。

| 项 | 仓库默认 | 真机值 | 载体 |
|---|---|---|---|
| `SR_BUNDLE_DIR` | `/DiskArray/ProductionSchedule/exe_CentOS7/SR_bundle/mmsr_bundle/codes` | `/DiskArray/tmp/wangrz/mmsr_bundle_240617/codes` | `/etc/systemd/system/sr-api.service.d/srscript.conf` |
| `SR_SR_SCRIPT` | `code_0817_prod.py` | `code_0817_prod_slurm.py` | 同上 |
| `SR_SCENES_ROOT` | 无（不设则 `source:fake`） | `/DiskArray/tmp/wangrz/datahub` | `/etc/systemd/system/sr-api.service.d/scenes.conf` |
| nginx `alias` | `deploy/nginx.conf` 中为 `/data/scenes/` | `/DiskArray/tmp/wangrz/datahub`（与上一行同值） | `/etc/nginx/conf.d/sr-agent-platform.conf` |

> 生产盘阵根确认为 `/DiskArray/GSHC2IMPS/`（层级 年/月/日/生产编号）；它与 `datahub` 的关系
> （拷贝还是软链）本阶段不追。

### 6.2 关键常量与口径

- **预览生成**：规则签名 `srprev:v4:div<N>+equal:q<Q>`，可带 `;src=<路径哈希>-<字节数>-<mtime_ns>`；
  前端档位 各边 ÷2 · ÷4 · ÷8 · ÷16 · ÷32，默认 ÷4（`SR_PRODUCT_PREVIEW_DIV` 默认 4，`0` = 关闭）
  ——**前端档位与该 env 是两个独立的 4，互不联动**。
  预览落点默认 `<源 stem>_preview.jpg`；同 stem `.tif/.tiff` 并存时用
  `<stem>_<ext>_<源路径哈希>_preview.jpg`，避免共用一份可覆盖缓存（只拼 `_tif` 会
  与 `same_tif.tif` 的原名撞车）。`/preview` 与 `/preview-drop` 回字节快照，档位
  或 `;src=` 与本次请求的源不一致就重生成；前端需要生成时直接用响应体，静态取图
  复核签名后才写本地缓存。
- **掩码**：值域 0/255（0 = 不处理，255 = 处理）；`run_sr` 用 `cv2.threshold(>0)` 读取。
  矢量格式 `{"width":W,"height":H,"polygons":[{"label":"roi","points":[[x,y],...]}]}`，
  x 为列、y 为行，均为原图像素坐标。
- **SR 产物命名**：`<源 stem>_<suffix>.tif`；未超分那份为 **`<输入 stem>_NOSR.tif`**
  （SC 即 `<目录名>_NOSR.tif`），`<产物 stem>_NOSR.tif` 为次选。两义都标 `NOSR`，见 §3.2 与
  [preview-bake-pipeline.md](../knowledge/preview-bake-pipeline.md)。
- **场景判据**：目录须含 `<目录名>_meta.xml`；场景文件为 `<目录名>.<ext>`（SC 步输入）或
  `PAN.<ext>`（RC 步输入）。派生件按 `p.stem == p.parent.name` 排除。
- **路径映射**：`SR_DRIVE_MAP` 默认 `W:=/DiskArray`；`SR_ALLOWED_ROOTS` 默认 `/DiskArray`。
- **「已清除」灰块的判据只有一条（2026-09-24 起）**：打开这一行时在**盘阵静态链**
  （`/disk-array/…`）上撞了 404（`lib/api.ts::isSceneGone` = 404 且 URL 落在 `/disk-array/`）。
  打后端的 `/api/` 请求回 404 **不算**（那说明请求没走到后端，见 `isProxyMiss`）；按年龄的推定
  已于 09-24 整条删除。该标记只活在前端单次会话，重新检索即消失。
- **队列耗时口径**：纯算力时长（`started_at` → `finished_at`），不含排队；重启后基准回落库中状态。
- **任务表唯一键**：`sr_tasks.task_fingerprint`（参数内容 sha256），同参数重交复用同一行。

### 6.4 一键解析（《待修复清单》批量预览生成，2026-09-27）

- **不新增后端端点**：每景就是既有三条链按序走一遍 —— `POST /api/scenes/resolve`
  （吃那一行的影像类型补产品段）→ `GET /api/scenes/{id}/preview` → `GET /api/scenes/{id}/siblings`
  （取未超分那份的名字与尺寸）→ 再 `/preview` 一次。**刻意不做 batch 端点**：`preview` 是
  sync def、进了 anyio 线程池，掐响应停不下服务端已经在生成的那一份；而「试过哪些候选、
  各自为什么不行」的唯一真源在 `scene_search` / `resolve_scene`，批量端点重写一遍就是
  多一个「静默换路径」的入口。驱动的循环在 [stores/qclist.ts](../../frontend/src/stores/qclist.ts)
  （`bakeAll`）+ [lib/qcbatch.ts](../../frontend/src/lib/qcbatch.ts)（`runSceneBake`，**并发恒为 1**）。
- **每景两张卡、共用同一个序号**：本体卡的 `sceneDir = resolved.dir`，NOSR 卡的
  `sceneDir = siblings.lqPath`（两者都是同一个场景目录的 `as_posix()`），序号由
  `viewer.sceneOrdinalOf` 按 `sceneDir` 分组发号 —— 先清空再按行序入列，序号天然是 1,1,2,2,…
- **NOSR 卡的 `lqPath` 取场景目录、不是 `null`**：与「场景芯片」那条入口（`openSceneSibling`）
  逐字对齐，否则同一种图两条入口进来会长得不一样。「不能修复」由 `stageKind` 那道门管
  （`isIntermediateStage` 三处），不看 `lqPath`。
- **卡片「生下来不带像素」**：批量只把 jpg 生成到盘上，入列的卡 `thumb/src = null`，第一次点开
  才 `fetchSceneJpg` + `applySceneJpgToRec`（此时命中服务端缓存，秒出）。算式：各边 ÷4 的
  4 万² 景生成出 10000²，`applySceneJpgToRec` 同时留下 `thumb`（canvas RGBA ≈400MB）与
  `src`（Float32Array），**≈800MB/卡** —— 一批十几景 ×2 张装不下（浏览器单次分配 ~2GB）。
- **先排满占位卡、再原地补齐**（2026-10-21）：点击的同步前缀里按清单行一次插入「排队中」
  的占位卡（每行一张本体，名字取行名，`pending` 标记），解析成功后 `fillPendingCard` 原地
  补齐身份并改用权威名，NOSR 卡 `insertSceneCard(..., afterId)` 插在本体后面；解析失败
  原地标红、原因进 `pendingError`，停止时没轮到的写「未开始」（`finishPendingCards`）。
  占位卡在 `activate` / `startRecDrag` / `removeRec` 三个入口挡掉，卡片不渲染删除与截图键。
  入场延迟由 `lib/motion.ts::cascadeDelay(i, n)` 计算：前 6 张按 300ms 逐条固定累计
  （5 × 300ms + 120ms 淡入 ≤ 1800ms 窗口）；第 7 张起返回 `undefined` —— 不做入场动画、
  直接显示，**不压缩前面的步长**。
- **取消 = AbortController，且如实告知**：`resolve` 能掐（`apiResolveScene` 收 signal），
  生成图那两条 HTTP **掐不掉** —— 所以在飞的那一景让它生成完（落盘正是要的缓存），文案写
  「正在停止（等这一景生成完…）」。被掐掉的 resolve 是**取消**、不是这一景失败，不记进失败账。
- **失败与「缺失」分两张表**：`bakeFails`（标红 + 记「第几步 + 后端原话」）与 `bakeNotes`
  （「盘上没有未超分那份」这类盘上的事实）。**两张都不写 `statuses`** —— 那份会被
  `buildQcDoc` 写回盘阵上的 .txt、还驱动 `counts.done`，生成图失败不是质检结论。
- **进度不弹遮罩、不动 `busy`**：遮罩是模态的，会把用户正在看的图挡住、工具栏锁几十景。
  进度只走面板上那一行字 + 按钮三态（待命 / 停止 / 停止中）。
- **切图预填坐标**（2026-09-28）：切到某张卡时，把清单里对应那一行的「行列号」**预填**进工具栏
  定位框（`Toolbar.vue` 一个 watch，键 = `activeRec.sceneDir ?? lqPath`，与面板那条自动选中同源）
  —— 只填**不跳**；这一行没有行列号就清空。本体与产物卡同一个 `sceneDir`，所以同景各卡预填同一个
  坐标。顺序照旧是「列,行」（同 `QcListPanel.onRow`）。没导入清单时不动框。
- **真机单景均耗时 = ___ 秒**（待填；含一次 resolve + 两次预览生成读盘，÷4 的 4 万² 景按
  §3.2 / preview-bake-pipeline 的量级预估是几十秒）。几十景一批就是十几分钟起 ——
  按钮的提示语里已经写明，不等同于「卡住了」。

### 6.5 左侧列表工具条（2026-10-21）

- **一颗内容宽的白色胶囊**（`FileListTools.vue`），里面六颗 26px 正圆图标键：多选 · 收藏选中 ·
  移除选中 · 清理冗余 · 清理全部 · 撤回。可见文字为零，功能说明全在 `title` / `aria-label`；
  跑批期间整排禁用，列表为空时全灰（多选键也不例外）。胶囊吸顶，外层铺 chrome 底色挡滚动卡片。
- **图标 16px**：黑色 lucide 素材，源文件在 `frontend/icon/`，复制到 `frontend/public/icon/`
  才能被 `AppIcon` 取到；`<img>` 里的 `currentColor` 取不到按钮的 `color`，状态只靠圆底与描边。
- **界面叫「清理冗余」不叫「清理失败」**（用户 2026-10-21 定）；它清 `statusCls === 'err'`
  的卡，含一键解析失败后留下的红占位卡。收藏的失败卡保留。
- **收藏置顶且活过三处清理**：`clearRecs` / `removeRedundant` / `removeAll` 都跳过收藏；
  收藏只在渲染时排序（`recsOrdered`），取消收藏回原位。序号 Map 仍按 `sceneDir` 粘着发号。
- **多选点卡 = 勾选不激活**（避免为收藏触发 ≈800MB 的取图）；批量清理走 `dropRecs`，
  不逐张 `removeRec`（那会反复激活取图），也不自动打开幸存卡。
- **撤回只撤列表结构**（成员/顺序/收藏/活动侧/视图/序号），深度 10，一键解析开跑时清空；
  快照共享 rec 对象，不重新解码。键盘：Esc 退出多选、Delete 移除选中、Ctrl/⌘+Z 撤回。
- 设计取舍与踩坑见 [gui-experience.md §13](../experience/gui-experience.md)。

### 6.6 场景聚焦遮罩（2026-10-30）

- **入口只有《待修复清单》的选中行**：`qc.selName` 变 → 一个 watch 调
  `setSpotlight(sceneCardIds(sceneNameCandidates(...)))`，命中的是同一 `sceneDir` 的**全部**卡
  （本体 + NOSR）。点行 / 再点取消 / 自动选中当前图 / 关清单 / 换清单自动同步。
- **再点同一行 = 取消选中**：点亮与聚焦一起收，不再滚视口。这是有意改的既有语义（此前再点会
  再点亮一次），现有脚本只在不同行之间连点，未覆盖同行连点两次。
- **只压左侧列表的滚动视口**：零高度 sticky 锚点（z-index 10）钉在 `.sidebar` 滚动口，
  `isolation: isolate` 局部层叠；工具条 30 在其上；遮罩 `pointer-events: none` 全穿透。
  坐标每次现场量滚动口 / 锚点 / 只量聚焦卡，换算成遮罩层局部坐标，滚动 rAF 合帧同帧贴住。
- **镂空用矩形分块而不是 clip-path**：毛玻璃要 `backdrop-filter`，镂空必须完全不画；
  「整块 − 窗口」拆成互不重叠的块，窗口外扩 4px 供 1.5px 深松绿描边，块+描边节点数恒为个位数。
- **三档（设置浮层）**：柔焦毛玻璃（40% 雾白 + `blur(3px)`，默认）/ 柔和暗化
  （`rgba(17,35,32,0.32)`）/ 无遮罩（只留描边），localStorage `sr.viewer.spotlightMode` 持久化。
- **动画**：窗口 250ms `cubic-bezier(.22,1,.36,1)`（rAF 插值，可打断，滚动只改目标不重启）；
  整体 240ms 淡入淡出；减少动态下都直接到位。
- **纯视觉**：不改像素/缓存/选中态/Agent 状态；`dropRecs` / `removeRec` / `clearRecs` 后
  `pruneSpotlight()` 剪枝，删光自动收起。
- 细节、坐标系论证与未覆盖项见 [spotlight-focus.md](spotlight-focus.md)；浏览器回归
  `node .e2e/test-spotlight-focus.js`。

### 6.7 交替对比（2026-11-03）

- **入口**：顶部「图像对比」四选一（关闭 / 点选 / 分屏 / 交替）；进入后操作在画布顶部悬浮胶囊
  `交替对比 | PAN/NOSR | 1.0秒 | 播放/暂停`，不占常驻工具栏。五档节拍 0.6–1.5 秒，
  默认 1.0 秒，localStorage `sr.viewer.flickerInterval`。
- **配准判据**：同一非空 `sceneDir` + 宽高比相对偏差 ≤ 1% + 尺寸已知；否则禁止自动交替并在
  胶囊下说明原因。从分屏进入沿用分屏那对，从单屏进入在同景里按「配准 → 环节互补 → id」
  挑另一张（`lib/flicker.ts::pickFlickerPartner`）。
- **渲染**：同一块画布只换可见 rec 与显示视图，第二张视图由 `remapViewForImage` 从参考图换算；
  复用预览 JPG / 图层 / 缓存，不重解码、不重请求、不重建 Canvas。翻面是硬切，不做淡变。
- **暂停**：用户点播才开跑；平移 / 缩放 / 切图 / 切侧 / 改分隔 / 进 ROI 掩码编辑 / 双击复位 /
  像素定位都会自动暂停并停在当前帧；页面隐藏、组件卸载、配对失效即停；减少动态效果下拒绝启动。
- **恢复**：交替期间不写 `viewA/viewB`，单屏进入且未切图时退出视口原样不变；从分屏进入则退出时
  重新适配整幅；期间切过图则把交替中看到的视口交给单屏并显示那张。
- 细节与验证见 [flicker-compare.md](flicker-compare.md)；浏览器回归
  `cd .e2e && node test-flicker.js`（`npm run test:flicker` 同义）。

### 6.3 测试基线

**2026-11-03（交替对比，最新）**：

- 前端：**677 passed / 47 files**（`npm test`，自动跑 `check:terms`，通过；新增 `flicker.test.ts`
  18 条与 `compare.test.ts` 的第四模式用例）；`npm run typecheck` 零错误；
  `npm run build` 10.96s（仅既有 chunk >500 kB 警告）。
- 浏览器回归：`node .e2e/test-flicker.js` **25 项全绿**；`node .e2e/test-vue-viewer.js`
  **191 项全绿**（含第四种对比模式、预览档位生效后的解码路由/缩略图尺寸/E 段画布视口修正）。
  两套都跑 `frontend/dist` + 无头 Chrome。
- 本轮只改前端查看器与 e2e，后端未动；后端沿用下方 PR F 批次基线。

**2026-11-03（PR F 批次进度 Panel）**：

- 后端目标套件：`test_batch_snapshot.py` **25 passed**（9.47s）；`test_batch_snapshot.py` +
  `test_batch_worker.py` + `test_goal_runtime.py` **102 passed**（88.44s）；50 景 Fake SR
  `test_batch_worker.py -k fifty` **1 passed / 45 deselected**。
- 后端全量：**1318 passed / 7 skipped / 195 subtests passed**（546.57s），另有 **5 个既有失败**，
  仍全部在 `backend/tests/test_agent_loop.py` 的 `thinking_status` 事件顺序断言；`main` @ `1bc2bea`
  上同样复现，`backend/agent` 与该测试文件本轮无改动。基线 1293 + 新增 25 = 1318。
- 前端：**658 passed / 46 files**（`npm test`，自动跑 `check:terms`，通过，12.69s）；
  `npm run typecheck` 零错误；`npm run build` 8.94s（仅既有 chunk >500 kB 警告）。
- 只读复核后的竞态修订：批次切换按加载代次与 Goal ID 校验，旧快照/旧控制响应不覆盖新批次；
  跟随取图在解析后、JPG 取回后各查一次 `stillWanted`，并在查看器 JPG 解码后、`activate` 前
  再查一次，用户已操作时不再改动查看器。新增 3 条 store 用例（A/B 乱序、同批次刷新乱序、
  跟随迟到打开）；解码窗口分支依赖真实解码，未加单测。「加载更早」累计 500 条后的游标问题
  记为已知限制并延期。
- 浏览器验收：`node test-batch-panel.js` 通过 —— 50 景快照三维进度/当前项/队列、默认折叠事件时间线
  （原始 payload 可展开）、控制先 409 后成功、受控报告弹窗、用户操作退出跟随。使用 `frontend/dist`
  与本地假服务，是 Panel 渲染与交互验收，不是真实 50 景运行链路。
- 覆盖八项修订：独立 `control_revision`、会话隔离的批次关联、跟随默认关闭、R=0 进度措辞、
  已消费游标追平、首屏信息优先级、并行检测计数、先修 Fake SR 基线。真实 SR/GPU、真实 50 景规模、
  nginx SSE 未验收，production 提交门仍关闭。详见 [batch-pr-f.md](batch-pr-f.md)。

**2026-11-02（PR D 复审通过 + PR E 实施）**：

- 后端目标套件：`test_batch_artifacts.py` + `test_batch_worker.py` + `test_batch_manifest.py`
  **117 passed**（57 + 46 + 14），28.74s。
- 后端全量：**1293 passed / 7 skipped / 195 subtests passed**，另有 **5 个既有失败**，全部在
  `backend/tests/test_agent_loop.py` 的 `thinking_status` 事件顺序断言；`main` @ `1f6d49d` 上同样复现，
  `backend/agent` 与该测试文件无本轮改动，属既有问题。
- PR D 第三轮补修专项：Deflate+Predictor=2 的 8×4 uint16 与 Pillow 独立解码逐像素一致且不再误报平列；
  PAN/NOSR/Mask/备份在 `verify_mask` 期间变化均 `BLOCKED`、零提交零预约；float32 `nan` NoData
  从检测、Mask、`overlay.json` 到 Overlay HTTP 200 全程 `allow_nan=False` 可序列化。复审已通过。
- PR E 专项：五层 Verifier（提交/终止/执行契约/产物/质量）区分 `demo_contract` 与
  `production_contract`，demo 的契约/产物/质量层为 `not_applicable`、production 质量层为
  `unverified` 且提交门仍关闭；非零退出码不算成功；查询失败首次 + 3 次重试（1/2/4s）后停放，
  成功一次清零；3 景中 1 景失败时其余 2 景仍成功；取消后迟到的检测结果不覆盖 `SKIPPED`。
- PR E 50 景 Fake SR 验收：真实 `submit_run_sr` + 内存 Fake 调度器（无 mock 提交/查询），
  观察到并发等待与独立完成；50 景全部接受后仅凭账本重启并收敛；物理提交 = 指纹 = 不同
  Job ID = 50，完成后继续 tick 不再新增；所有成功均为 `provenance=mock`/`demo_contract` 且
  `failed_layers=[]`，`model_calls_used=0`、`rounds_used=0`。
- P1 1 内存证据：子进程固定 32 行窗口，8192 宽单条带 8192×4096 与 8192×8192 峰值均约 34.5 MiB；
  第三轮复审另测 30000×30000 峰值 39.90 MiB（修复前 901.34 MiB）。
- 前端：本轮未改前端逻辑，沿用 **628 passed / 43 files**（`npm test`，自动跑 `check:terms`，通过）；
  `npm run typecheck` 零错误；`npm run build` 通过。
- 浏览器回归：本轮未改查看器逻辑，`test-batch-overlay.js` 沿用上一轮通过结果。
- PR D 已通过复审并关闭；PR E 只证明 demo/Fake SR 链路，不证明真实 SR/GPU 修复质量，
  production 批量执行仍被拒绝。详见 [batch-pr-d.md](batch-pr-d.md)、[batch-pr-e.md](batch-pr-e.md)。

**2026-10-20 全套重跑（全部绿）**：

- 后端：**797 passed / 5 skipped**（`python -m pytest backend/`，115.2s；同日上午加聊天截图
  前为 767 / 5 —— 差额（+30）是 `test_chat_images.py` 20 条与 `test_api_platform.py` 的
  10 条图片用例）。
- 前端：**465 passed**（Vitest，24 个文件）+ `vue-tsc --noEmit` 零错误 + `npm run build` 通过；
  截图功能新增 `chatShot.test.ts` 8 条、`chatImages.test.ts` 9 条、`chatImageUrl.test.ts` 4 条。
- 浏览器回归（`.e2e/`，先 `cd frontend && npm run build`）：
  `test-scenes.js` **132** · `test-vue-viewer.js` **190** · `test-manual-scene.js` **296**
  （09-24 为 214 —— 新增 M 段「一键解析」整段：按序入列 / 两卡同序号 / 懒卡不带像素 /
  点亮联动 / 失败账 / 中途停止）· `test-platform.js` **34**（2026-10-20 新增 E 段「聊天截图」
  8 条：相机键 → 托盘上限/删除 → 页内导航保留 → 发送 → 刷新后走会话图片端点）。
- ⚠️ **有一族脚本当前跑不起来，不是回归**：`.e2e/` 下 **14 个**脚本把仓库路径写死成搬家前的
  `D:/BaiduNetdiskDownload/sr_agent_platform/…`（判据：`grep -l "BaiduNetdiskDownload/sr_agent_platform" .e2e/*.js`
  命中 14 个，含 `test-regress.js`、`test-locator.js`、`test-norm.js`、`test-u16.js`、
  `test-stretch*.js` 与 `debug-*`/`probe-fd*` 那批探针）。**活着的四套就是上面列的这四个**
  （都按 `__dirname` 定位，搬家不影响）。历史经验里若引用了那一族当金丝雀，按这条订正。
- 更旧的值（58 / 65 / 22 / 197 / 720 / 393 / 214 等）已过期，不要据此判断回归。

**2026-10-21（动效令牌 + 一键解析占位卡）**：前端 **470 passed**（25 个文件；新增
`motion.test.ts` 3 条、`qcbatch.test.ts` 的 `onFail` 2 条）+ `vue-tsc --noEmit` 零错误 +
`npm run build` 通过 + `check:terms` 通过（101 个文件）。`test-manual-scene.js` 的 M 段已按
占位卡口径改写，整轮 **299 项断言全绿** —— 但这是把 §A 末尾两条 1366 工具栏宽度断言
**临时跳过**之后跑到的：当前工作区与 HEAD 都稳定报 `scrollW=1399 / clientW=1366`、
溢出控件是 `set-btn`（暂未处理，与本轮改动无关）。

**2026-10-21（一键解析入场：前 6 张 300ms，之后省动画）**：`CARD_CASCADE_MS` 600 → 1800，
新增 `CARD_STEP_MS = 300`，`cascadeDelay` 由 `t²` 改为线性 —— 前 6 张每张比上一张固定晚
300ms（5 × 300ms + 120ms 淡入 = 1620ms ≤ 1800ms）；第 7 张起返回 `undefined`，不做入场
动画、直接显示。**不按份数摊薄步长**（一度试过 `1680ms/(n-1)` 的等距压缩，判定不对：
批次大时前几张的节奏会被拖模糊，不如省掉尾巴）。`motion.test.ts` 原「先快后慢」用例换成
前缀 + 尾部断言，该文件共 7 项 → 前端 **482 passed**（含流式新增用例）+
`vue-tsc --noEmit` 零错误 + `npm run build` 通过。

**2026-10-21（Agent 附文默认不上屏）**：`AgentChatTab.vue` 的自动附文改为**仅开发者模式**
渲染 —— 气泡下一块浅米色（`--warn-bg` / `--warn-line`）`<details>` 折叠面板，默认收起，
普通模式完全不渲染；`ChatPage.vue` 保持只显示原话。发送给 Agent 的 payload 形状不变，但
`buildContextNote` **不再带 `scene_id`**（长串盘阵路径对 Agent 无用，认场景靠工具）——
图像名 / 原图尺寸 / 显示尺寸 / 拉伸 / ROI 统计照旧。`agentContext.test.ts` 把原「含
scene=s-123」改成断言不含 `scene`。前端仍 **472 passed** + `vue-tsc --noEmit` 零错误 +
`npm run build` 通过。

**2026-10-21（工具条胶囊 + 一键解析入场曲线）**：列表工具条收进内容宽的白色胶囊（三层阴影，
按钮 26px 正圆）；一键解析改为从右侧 16px 滑入，逐卡延迟由均分改为按 `t²` 分配（整批先快后慢，
窗口 600ms）；`motion.test.ts` 新增 2 条（相邻间隔随时间拉开、`CARD_ENTER_MS` 等于
style.css 的 `--motion-fade`）→ 前端 **472 passed** + `vue-tsc --noEmit` 零错误 +
`npm run build` 通过 + `check:terms` 通过。

**2026-10-21（左侧列表工具条）**：前端仍 **470 passed** + `vue-tsc --noEmit` 零错误 +
`npm run build` 通过。`test-manual-scene.js` 新增 M9（工具条 6 键 / 多选不激活 / 收藏置顶 /
Ctrl+Z 撤回收藏 / 清理全部只留收藏 / clearRecs 保留收藏 / 取消收藏后才清得掉），整轮
**322 项断言全绿** —— 同样是在临时跳过 §A 那两条 1366 宽度断言之后跑到的（同一条
`set-btn` 溢出，与本轮无关；E4 偶发一次时序失败，重跑即绿）。

**2026-10-21（聊天流式输出）**：后端 **806 passed / 5 skipped**；前端 **482 passed**（26 个文件，
新增 `streaming.test.ts` 3 条与 `chat.test.ts` 5 条流式归并用例）+ `vue-tsc --noEmit` 零错误 +
`npm run build` 通过。浏览器回归：`test-platform.js` **36 项全绿**（新增 2 条流式断言 ——
推理折叠块 ×2、刷新后思考内容不恢复；其余三套本轮未重跑）。接口与事件表见
[api-contract §3.2 / §4.2](../planning/api-contract.md)，取舍见
[gui-experience §14](../experience/gui-experience.md)。**真机（内网 Qwen 端点）的
流式观感与 `SR_LLM_STREAM=0` 退路仍待验收。**

**2026-10-23（右侧 Agent 面板补会话操作）**：`AgentChatTab.vue` 头部去掉「会话 xxxxxxxx」
（对操作没有帮助，当前会话在历史列表里高亮即可辨认），换成**三个 16px 图标键**
（`circle-plus` / `clock` / `circle-x`，素材在 `frontend/icon/`，已复制到 `public/icon/` 随
构建发布）：

- **新建**（circle-plus）—— 直接 `chat.newSession()`，原会话保留在历史里；
- **历史**（clock）—— 下拉菜单列出全部会话（置顶标、更新时间；当前会话高亮），点一行即
  `chat.selectSession()` 切换；
- **删除当前**（circle-x）—— `window.confirm` 二次确认，文案与 /chat 行内删除同一口径
  （消息/用量/轨迹一并删除）；删完按 store 规则切到列表第一条，空了就新建。

发送中三个键全禁用（与 /chat 一致）。与 /chat 共用同一个 chat store，两边的当前会话、
列表、删除结果实时一致。仍然**不 init**：进查看器不自动挑会话、首问才 `apiCreateSession`；
历史列表只在**打开菜单时** `refreshSessions()`（查看器不为一块常驻面板每次进页多打一趟
`/api/chat/sessions`）。没有当前会话时历史照常可切，删除键置灰。三个键只在 Agent 可用
（当前图有 `sceneId`）时出现 —— 本地 / 离线图上面建会话没有落点。`ChatPage` 未改动。

验证：`vue-tsc --noEmit` 零错误、前端 **482 passed**、`npm run build` 通过、`check:terms` 通过；
另用假后端（本地 http + `window.__SR_CFG__` 注入）跑了一轮临时探针：头部不再出现会话 id、
历史菜单两行（置顶在前、当前高亮）、切会话后消息区换成该会话历史、新建后消息区清空并在
菜单里高亮、删除当前会话发出 DELETE 并自动切到列表第一条。

**2026-10-23（查看器底部状态栏极简化）**：`StatusBar.vue` 由原来那条罗列文件名 /
W×H / probe（bits/spp/sf/ph/comp）/ 路由 / 预览尺寸 / layout 的元信息条，改成 **26px 单行三段**：
左＝操作状态，中＝缩放比例，右＝光标像素坐标。被删的字段在左侧卡片与右侧侧舱各有出处，
这条只回答「图现在怎么样、我看到的是哪一像素」。口径：

- **缩放 100% = 原图 1 像素对屏幕 1 像素**。`view.scale` 是「屏幕 / 预览图像素」，
  状态栏乘 `预览宽 ÷ 原图宽` 换算回原图基准；不足 10% 保留一位小数（fit 到全景时不会显示 0%）。
- **像素坐标是原图全分辨率**，与工具栏定位、掩码文件同一套；指针不在这张图上（画布留白 /
  分屏的另一侧 / 移出窗口）显示「—」。坐标由 `TifCanvas` 的 window mousemove 写进 store 新的
  `cursor`/`setCursor`（同像素不重复赋值），切图 / 切活动侧 / 进出分屏、鼠标离开画布、卸载时清空。
- 左段优先级：遮罩标题（取图 / 解码 / 合并 / 写掩码，带进度）＞ 绘制态（工具名，多边形附已点数）＞
  rec 自身状态（`statusCls === 'ok'` 收敛成「已就绪」，完整耗时留在 `title` 里）。
- 有空卡（排队 / 待打开，无像素）时照常显示，缩放与像素为「—」；**只有列表里一张活动图都没有时才整条不渲染**。
- 分屏时状态段前加 `[左]/[右]`；缩放与像素**只报活动侧**，指针挪到另一格不改口径
  （先点那半切活动侧）。

e2e 同步：`check-frontend-build.js` 原来等 `.rec-bar` 出现 `256×128`，改为等「已就绪」；
顺带修了它早已失效的「四个导航项」断言（现为五个，改成按**字号**断言，个数只要求 ≥4）。
`.e2e/vue-lib.js` 的 `launchBrowser` 改为委托 `launchBrowser.js`（Chrome 优先 + 独立 profile）：
原先写死 Edge 路径，本机复现 `Code: 0` 起不来，`qa-theme` / `shot-theme` 整条空转。
本轮前端 **482 passed** + `vue-tsc --noEmit` 零错误 + `npm run build` 通过 + `check:terms` 通过；
浏览器回归 `test-vue-viewer` **190 项全绿**、`check-frontend-build` **全绿**。
`qa-theme` 已能启动，但整套主题断言还停在旧配色（藏青导航、白色工具栏等），**20/29 通过**；
其中「状态栏白底」现在拿到 `null`，是因为它不传图、按新口径整条不渲染 —— 属于预期，不是回归。

**2026-10-23（查看器移除「盘阵场景」栏）**：`ViewerPage` 去掉横贯整页的 `ScenePathBar`，
打开盘阵场景统一走「场景库」页，或把本地 tif/jpg 拖进画布按文件名反推关联。只服务于这条栏的
`viewer.openScenePath` 与 `window.__viewer.openScenePath` 钩子一并删除；`Toolbar` 与 viewer
store 里「用上面的『盘阵场景』栏打开」「请在『盘阵场景』栏粘贴…」等文案改指「场景库」。
顺带补了路径栏的一处忙态缺口：`scenes.resolvePath` 现在一进门就占 `openingId` 哨兵
（`'__pathbar__'`），resolve 往返期间按钮即禁用 —— 原来要等 `open(row)` 才置位，连点会发
两趟请求，`test-scenes` 的路径栏收尾判据也会把「刚点下去」误读成「已收尾」。
前端 **482 passed** + `vue-tsc --noEmit` 零错误 + `npm run build` 通过 + `check:terms` 通过
（107 个文件）；浏览器回归 `test-vue-viewer` **190**、`test-scenes` **132** 全绿。
`test-manual-scene` 仍卡在既有的 1366 工具栏溢出（`scrollW=1399`，溢出控件 `set-btn`）；
临时跳过那两条后跑到 M 段，止于橙描边颜色的既有 0.992 时序抖动（重跑会换到另一条时序失败，
与本轮改动无关）。

**2026-10-30（场景聚焦遮罩）**：前端 **565 passed**（37 个文件；新增 `spotlight.test.ts` 25 条、
`spotlightStore.test.ts` 5 条）+ `vue-tsc --noEmit` 零错误 + `npm run build` 通过 +
`check:terms` 通过。浏览器回归新增 `node .e2e/test-spotlight-focus.js`（真实无头 Chrome，
宿主 `frontend/tests/spotlight.html`）整轮全绿：选中成窗 / 分区完备 / 点击穿透 / 工具条在上 /
滚动与缩放跟随 / 滚出视口 / 三档与持久化 / 折叠收场 / 100 张卡节点数 ≤ 8 / 减少动态。
`test-manual-scene.js` 与其他三套 e2e 本轮**未重跑**（需要后端/内网环境）。

## 7. 去哪查什么

| 查什么 | 去哪 |
|---|---|
| 某个决定 / 某次事故的经过 | [timeline-archive.md](timeline-archive.md) |
| 真机验收怎么勾 | [real-machine-acceptance.md](real-machine-acceptance.md) |
| 真机怎么部署、起不来怎么办 | [real-machine-bringup.md](real-machine-bringup.md) · [ADHD 动作版](real-machine-bringup-adhd.md) · [deploy/README.md](../../deploy/README.md) |
| 踩坑与硬约束 | [gui-experience.md](../experience/gui-experience.md) |
| 场景聚焦遮罩（选中行 → 左侧同景聚焦） | [spotlight-focus.md](spotlight-focus.md) |
| 平台 API 契约 | [api-contract.md](../planning/api-contract.md) |
| 预览预览生成端到端链路 | [preview-bake-pipeline.md](../knowledge/preview-bake-pipeline.md) |
| SR 算法 / 调用契约 / 移植环境 | [docs/sr_code/](../sr_code/) |
| 生产场景命名与路径反推 | [production-scene-naming.md](../sr_code/production-scene-naming.md) |
| 系统理解前后端设计取舍 | [platform-tutorial.md](../knowledge/platform-tutorial.md) |
| 文档分类规则 | [docs/README.md](../README.md) |
| 环境与真机事实（跨会话记忆） | `~/.claude/projects/…/memory/MEMORY.md` |

### Workspace 场景候选集与场景库职责（2026-10-23）

当前左侧查看列表是 Agent 的临时工作区（workspace），场景库是盘阵通用数据集。Agent 的场景检索和 SR 提交应优先绑定当前 workspace；刷新或清空左侧列表只使 workspace 快照失效，不删除场景库中的盘阵数据。

实现约束：

- workspace 必须带版本号/快照标识；左侧刷新后旧快照不得继续用于检索或提交。
- `search_scenes` 默认检索当前 workspace，只有用户明确扩大范围时才检索场景库。
- `run_sr` 只能接受当前 workspace 已确认的场景，工具提交成功只代表获得 `job_id`，不能代表作业完成。
- 场景库继续承担完整数据集的排序、筛选、批量浏览和对比；它不是左侧临时列表的删除回收站。
- 场景库的刷新缓存必须在一键解析确认新场景后失效，避免沿用旧的 `searched=true` 快照。

当前已完成前端缓存失效：一键解析完成后调用 `scenes.invalidateSearch()`。

2026-10-28 已把 workspace 范围接到后端工具执行上下文（此前只在文档里）：

- 前端每条用户消息的 `viewer_snapshot` 多一个 `workspace`（`version` + 去重后的场景 id/名字，最多 200 条，本地拖入的图只计数不发送）。它**不投影给模型**（`project_messages` 剥掉），只是工具的执行范围。
- `backend/services/viewer_context.py` 校验并冻结它，`bind_registry` 把冻结快照绑进 `search_scenes`；工具对每个 id 重新走 `paths.scene_id_to_abs`（白名单 + 存在性）与场景目录判据，快照本身不授予路径权限。
- `search_scenes` 新增 `scope=workspace|library`（默认 workspace）。没有快照时（CLI / REST / 旧消息）回退到 library，`scope_reason=no_workspace_snapshot`；工作区为空（左侧没有带场景身份的影像）时同样回退，`scope_reason=empty_workspace`；本次调用自己传了 `scope=library` 时给中性的 `explicit_library_scope`（模型传参不等于用户授权，不写成用户意图）。
- 工作区快照随消息冻结，隐藏集合不冻结：每次检索现读服务端当前隐藏集合，对话进行中隐藏/恢复立刻生效；读不到隐藏集合时工具报错，不按「没有隐藏」放行。
- 库行的工作区 id 是相对场景根的 rel，工具入口把 `SR_SCENES_ROOT` 统一转成 `Path` 再解析（此前直接传环境变量字符串，`root / rel` 抛 `TypeError`，从场景库打开影像后的默认检索主链会整条失败）。
- 仍未做：`run_sr` 侧的场景确认校验（提交前核对 lq_path 是否属于当前 workspace）留待下一轮，见上一条约束。

### 服务端隐藏集合（2026-10-28）

场景库「清除选定 / 全部清除」与卡片垃圾篓不再只写本机 `localStorage`：后端 SQLite 新增 `scene_hidden` 表，按**场景目录的规范键**（POSIX 分隔符、无尾斜杠，`scene_search.dir_key`）记隐藏项，同一景的 `<目录名>.tif` / `PAN.tif` / 产物一起隐藏。

- `GET /api/scenes`、`GET /api/scene-library` 与 Agent 的 `search_scenes` 共用这份集合，都按 `exclude_dirs` 排除；隐藏发生在过滤与 `limit` 之前，`count` 是真实可见总数。
- 新增端点：`POST /api/scenes/hide`（只隐藏，不删盘上任何文件）、`GET /api/scenes/hidden`、`POST /api/scenes/restore-hidden`（省略 `keys` = 全部恢复）。`clear-preview` 的汇总里新增 `hidden` / `hidden_total`。`/api/scenes/hide` 另回 `hidden_ids`：前端只摘真正写进集合的行，`skipped` 的行留在原处并提示原因。
- 清除预览缓存的判据不变（只删 `srprev:` 规则签名的预览 JPG，永不删场景源）；隐藏只影响检索与展示，盘阵数据不动。
- 桌面端视角：刷新页面、换浏览器、Agent 重新检索都不会把隐藏的景找回来；「恢复已隐藏 (N)」的 N 来自服务端的隐藏总数。

### 场景库场景级卡片（2026-10-23）

场景库视觉入口改为场景级卡片：默认每个场景一张卡，使用一张可复用的预览缩略图；输入本体、NOSR、SR 产物作为卡片展开层的阶段文件，不再默认各占一行。缺少缩略图时显示占位图标，不阻塞元数据和打开操作。旧表格 DOM 暂时保留给既有验收脚本读取，用户视觉入口使用卡片网格。

### 场景库卡片操作（2026-10-24）

场景库卡片底部提供三个轻量操作入口：设置图标用于编辑当前卡片的显示名称（本地保存，不改动盘阵源文件），垃圾篓图标用于把整组卡片从场景库隐藏（写服务端隐藏集合，见上一节；刷新与重新检索后保持隐藏，不删除盘阵文件），列表图标用于展开完整元数据与关联阶段文件。每张卡片继续独立使用查看器左侧胶囊的三层阴影。

Viewer 消息快照、当前影像只读工具及评测边界见 [viewer-context-evaluation.md](viewer-context-evaluation.md)。

请求级 Deadline 与 Thinking 配置实现及内网待验收边界见 [reasoning-budget-deadline.md](reasoning-budget-deadline.md)。

思考强度 UI（2026-11-02）已收进输入框同行的胶囊，点击向上淡入浮动抽屉；聊天页与查看器 Agent 共用，四档支持点选、拖动和键盘，关闭淡出不拦截输入。交互及验证见上述文档「前端思考强度抽屉」，浏览器回归：`node .e2e/test-thinking-slider.js`。

P1 spatial annotations: [implementation and pending acceptance](spatial-annotations.md).

### 修复链路支持 SC 场景（2026-11-02）

真机 job 24 暴露：`repair_sr.py` 把修复对象硬编码成 `PAN.tif`，而该景是 SC 场景（meta 的 `<SolarAzimuth>` 有值），本体应为 `<目录名>.tif`。同目录的 `PAN.tif` 是另一份无关影像（18688×15800），掩码按本体 30831×30948 绘制，预检报「Mask dimensions match neither PAN nor NOSR」。平台侧“掩码与 PAN 同尺寸”的猜测不成立：掩码本来就可以是本体的网格。

改动：

- `SR_code/variants/repair_sr.py` 新增 `repair_body(scene)`：按 `_meta.xml` 的 `<SolarAzimuth>` 判定（空 → RC/`PAN.tif`，有文本 → SC/`<目录名>.tif`）；备份名、输入签名、候选文件、日志名、回执 `output` 全部跟随本体。查找必须用 `root.iter()`——真实 meta 把该标签嵌在 `<ProductInfo>` 下，`ElementTree.findall` 只查直接子节点，job 25 因此报「meta.xml has no SolarAzimuth」。
- 模型输出与本体网格不完全一致时（实测 SC 本体/NOSR ≈ 1.96，而 `SRScale=2` 给 2.0），`compose` 在偏差 ≤10% 时把模型输出重采样到本体网格；超过 10% 判为倍率错误并拒绝，不再一律要求逐像素同尺寸。
- `SR_code/variants/verify_sr_run.py` 的修复分支同样解析本体名，允许的备份由固定 `PAN_old_latest.tif` 改为 `<本体 stem>_old_latest.tif`（`_old_2` 只读兼容）。
- `backend/services/scene_search.py` 新增 `previous_step` / `body_path`（判据与 `util.check_sr_previous_step` 一致）；`/siblings` 的 old 候选、修复后产物、提交提示与作业审计日志都按本体命名，不再一律写 PAN。
- 测试：`test_pan_repair.py` 新增 SC 用例；`test_scene_siblings.py` 覆盖 `previous_step` / `body_path` 与 SC 备份卡片；`test_api_platform.py` 覆盖 SC 提交提示。

部署：`repair_sr.py`、`verify_sr_run.py` 随 backend 包进 `<APP>/SR_code/variants/`；`verify_sr_run.py` 另外同步到 `$BUNDLE`（`deploy/apply_bundle_verifier.sh` 的期望 hash 已更新）。新 hash：repair `f301d234…`、verify `e3eb2fc5…`。
