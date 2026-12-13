# 压缩块修复第三阶段 · 多块独立智能调参与图文复核

2026-12-13 · Windows 开发机 · 本地生产构建和临时 UInt16 BigTIFF

## 结论与使用范围

多选矩形后打开「压缩块修复」，点击「一键智能调参」。对照每行双图，点击编号或图片进入高清详情。返回时保留列表位置、参数和勾选。确认后仅写入勾选块。重新打开修复面板可整批撤销。

单块仍走原界面。多块入口沿用 Viewer 视野过滤、去重、距离排序，四顶点选区进入新列表，由服务端判断是否为完整矩形。含其他顶点数的混合多边形选择保留旧流程。一次处理最多 16 块，超过时提示移动视野分批处理。编号在本次会话内固定，按距离排序，因此不同于合成数据生成顺序。

## 现有调用链与改动

- 原 FineTuneTool 只对主块调用 auto-tune，apply-blocks 把一组 B/S/C 传给所有块。原 edge-preview 每个 token 只留一个最新候选。已有 transact 支持多个局部 patch 共用一次备份、候选、发布和版本记录。
- [后端 API](../../backend/api/fine_tune.py) 支持使用同一 token 读取不同冻结窗口、指定单块估参和边缘预览。以会话和有序掩码顶点区分候选，校验候选随机标识、B/S/C、中心和几何。版本变化、过期、缓存淘汰或候选错配会拒绝写入。旧版公共参数请求仍可用。
- [写回服务](../../backend/services/fine_tune.py) 对开启补偿的块直接使用预览候选，对关闭补偿的块调用原 adjust。新请求只传 token 和 blocks，每项包含 block_id、center、polygon、brightness、sharpness、contrast、edge_compensation 以及开启时的 candidate。允许仅选一块。重复编号、范围重叠、参数越界、新增 NoData 在发布前拒绝。
- 原共享参数批量路径继续执行 check_batch。独立路径允许人工处理参考不足的块，不使用共享参数的边界改善门槛。使用原 block_tuning.suggest、block_spectrum、rect-v2 边缘补偿和 repair_sr.compensate_dn，未修改寻优算法。压缩块只用 PAN，普通超分结果微调的 repair_auto_tune 和 NOSR 路径保留。
- [面板](../../frontend/src/components/FineTuneTool.vue) 与 [逐行调度及缓存](../../frontend/src/lib/blockReview.ts) 管理独立几何、推荐值、当前值、补偿、确认、候选、手动标记、状态、勾选及缩略图。补选复用 Viewer 矩形绘制，仅估计新增块。再次全局调参跳过手动行。单行重新估参可主动覆盖，恢复推荐同时恢复推荐时的边缘开关。
- [请求封装](../../frontend/src/lib/fineTune.ts)、[Worker](../../frontend/src/lib/fineTune.worker.ts) 和 [DN 渲染](../../frontend/src/lib/fineTuneDn.ts) 复用原灰度映射与调整逻辑。右图使用实际参数或补偿 patch，不使用 CSS 滤镜。实验性框外渐弱仅在详情预览，开启时禁止提交或带入列表。

## 调度、状态与缓存

前端最多两路任务，活动块、可见行优先。后端保留两个估参准入名额和原单评分线程，窗口读取、评分、边缘预览和 Worker 渲染可重叠。已完成行可在其他任务运行中编辑。计算中的本行暂锁，队列取出时再次检查当前行和人工标记。取消通过 AbortController 中止请求和 Worker。详情仍使用原序号防止过期结果回填。

有改善且未提示截断、补偿失败或待确认区域时自动勾选。参考不足、无需调整、建议复核和失败默认不勾选。未产生有效像元变化的行不可提交。重叠时需取消冲突项。局部失败可单独重试。

- 原始图首次加载只渲染灰度与轮廓。两图在同一冻结窗口和黑白场下按像元中心等比降采样，PNG 缩略图上限 600 × 220。列表只显示图片和 SVG 轮廓。详情复用一个 FineTuneComparison、原 B/S/C 控件和边界 DN 差。
- 前端冻结窗口缓存上限 32 MiB。每行仅复用不超过 512 KiB 且高、中置信度点合计不超过 8192 的边缘 patch。关闭后释放行和窗口引用并终止 Worker。后端沿用 64 MiB 窗口、128 MiB 候选总容量与 30 分钟会话，候选条目最多 96。大候选淘汰后需重新预览，超出总容量时需分批。
- 画布复核复用 Viewer 的 paneRasterTransform，将勾选行的局部缩略图裁到掩码范围，点击编号返回对应行。局部拉伸与整景 Viewer 拉伸可能不同，判读接缝应使用同行双图或高清详情。未重新生成整景影像或大 Canvas。

## 性能实测

本机回环 HTTP，8192 × 8192 UInt16 BigTIFF，每块 576 × 96，冻结窗口 768 × 288。接口时间包含网络和排队，使用同一会话，部分窗口可命中缓存。浏览器时间从点击到最后一行预览完成，不含首次打开、正式复制与刷新。以下为单次观测，不代表生产吞吐量。

| 块数 | 估参接口串行 | 估参接口双路 | 浏览器调参及双图 |
|---:|---:|---:|---:|
| 1 | 210 ms | — | 单块算法内部 145.17 ms |
| 2 | — | — | 458 ms |
| 6 | 1373 ms | 1128 ms | 897–1231 ms |
| 16 | — | 2616 ms | 2690–3118 ms |

浏览器与接口数据来自独立运行，缓存、执行顺序及机器负载不同。六块双路接口比该次串行少 245 ms，保留两路，未扩大全局评分线程池。

## 六块独立性

合成样本使用固定随机纹理。下表按生成顺序列出，参数依次为亮度、锐度、对比度。浏览器中列表按视野中心重新排序。

| 样本 | 偏差 DN | 对比度 | 失真 | 列表编号 | 智能填入 B / S / C |
|---|---:|---:|---|---|---|
| 01 | +120 | 0.8 | 模糊 | 06 | −120 / +66 / +23 |
| 02 | −60 | 1.2 | 过锐 | 03 | +60 / −23 / −18 |
| 03 | +240 | 1.0 | 无 | 02 | −240 / 0 / 0 |
| 04 | −120 | 0.8 | 无 | 05 | +120 / 0 / +25 |
| 05 | 0 | 1.0 | 正常 | 04 | 无需调整 |
| 06 | +30 | 1.0 | 模糊 | 01 | −30 / +64 / 0 |

[后端专项测试](../../backend/tests/test_fine_tune.py) 在同一窗口、邻块排除和开关下逐块比较独立 suggest 与会话接口。交替打开、关闭补偿，保留正常块和一个未勾选异常块。验证错用候选、越界、重叠、NoData 和注入 verify_crops 失败均无部分写入。成功写回仅调用两次 copy_full，分别生成一次备份和一次候选。只有一条应用事件。整景逐像元比较通过，撤销后整个原始数组一致。

浏览器逐行打开六块，检查所有前后缩略图采样点与高清 Canvas 灰度一致。第 02 行手动修改后恢复 −240。第 01 行关闭补偿、锐度改为 +13，全局重算后保留，取消并恢复勾选，剩余四个写入块的参数与各自接口结果一致。一次提交 5 块，改变 276480 个像元，Viewer 刷新后整批撤销返回 200。另测补选只新增一次请求、注入单行 503 后重试、16 块滚动、计算中手调和取消。相邻异常排除及参考不足见 test_block_tuning.py。

## 浏览器截图

| 分辨率 | 实际运行画面 |
|---|---|
| 1920 × 1080 | [初始列表](block-review/default.png) · [渐进调参](block-review/progress.png) · [六行双图](block-review/results.png) · [画布复核](block-review/canvas.png) · [16 块滚动](block-review/sixteen.png) |
| 1600 × 900 | [悬浮联动轮廓](block-review/outline.png) |
| 1366 × 768 | [高清人工调整](block-review/manual.png) · [正式应用确认](block-review/confirm.png) |

## 回归与复现

- 前端 typecheck 和生产构建通过。FineTuneTool、fineTuneApi、fineTuneDn、cachedImageOpen 共 43 项通过。Vite 有既有 geotiff.js.map 缺失提示。
- 后端 11 个相关测试文件合计 363 通过，1 跳过，1 失败，另有 20 个子测试通过。失败为 test_multi_user_work.py 中 test_scene_reuses_asset_preview_and_clear_invalidates_both，单独复跑同样在 image_open.py 的文件身份比较返回 409。独立 Windows TIFF 探针复现同一路径 stat 与打开句柄 fstat 的 st_ctime_ns 相差 1 ms。本次未改动该校验。
- [临时影像服务](../../.e2e/serve-fine-tune.py)、[浏览器入口](../../.e2e/test-fine-tune.js)、[批量验收脚本](../../.e2e/review-blocks.js)。从仓库根目录构建后启动临时服务，在另一终端分别运行浏览器命令。单块测试需重启服务并将两端参数均改为 --block。

```powershell
npm.cmd --prefix frontend run build
.venv/Scripts/python.exe .e2e/serve-fine-tune.py --batch
$env:BLOCKS=2; node .e2e/test-fine-tune.js --batch
$env:BLOCKS=6; node .e2e/test-fine-tune.js --batch
$env:BLOCKS=16; node .e2e/test-fine-tune.js --batch
.venv/Scripts/python.exe -m pytest -q backend/tests/test_fine_tune.py backend/tests/test_block_tuning.py backend/tests/test_edge_compensation.py
```

## 现场待验证

生产盘阵数 GB PAN 的两次全文件复制、校验和刷新耗时，最大尺寸长条、多会话竞争下的峰值内存及候选淘汰，真实地物纹理、相邻块、饱和与 NoData 边界的人工满意度均需内网复验。合成结果只验证实现一致性，不代表真实场景恢复质量。
