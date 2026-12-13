# 第四阶段 · 压缩块修复质量分析与报告

2026-12-13，Windows 本机合成 PAN 验收。没有访问内网生产影像。以下读数用于复现实验，局部一致性不能证明已恢复真实地物。

## 复核入口与证据

在压缩块修复中打开「质量分析」。初次读入列表的块尚无候选，显示未计算。可在调参页一键估参，也可在概览逐块查看和手调。每个块独立使用自己的 B、S、C 和智能补偿候选。质量告警不会替代人工勾选或改变写入条件。整批导出包括列表所有行，即使勾选了「仅复核项」。单块导出仅当前块。

- 双图支持同步缩放、平移、1:1、并排、分割。直接拖线平移，也可自由绘制、点击两点、拖端点。定位残余将剖面移至最强残差段的中间有效列。悬浮曲线查看零基全图坐标、原始 DN、候选 DN 和有符号差值。显示拉伸只改变渲染。框外渐弱实验开启时不开放分析或写入。
- [单块 1366×768](block-quality/single.png) · [悬浮 1600×900](block-quality/hover.png) · [六块异常 1920×1080](block-quality/batch6.png) · [16 块](block-quality/batch16.png) · [导出菜单](block-quality/menu.png)
- [预评估 TXT](block-quality/preview.txt) · [完整版 DOCX](block-quality/preview.docx) · [部分写入 TXT](block-quality/formal.txt) · [精简 DOCX](block-quality/formal.docx)
- [模拟提交失败 TXT](block-quality/failed.txt) · [失败 DOCX](block-quality/failed.docx) · [实际撤销 TXT](block-quality/undo.txt) · [撤销 DOCX](block-quality/undo.docx)

导出各自独立，样例保存时改成稳定文件名。实际文件名带短名、状态、范围、时间。关闭提交窗口后从工具栏「本次记录」下载。失败后先关闭调参窗口即可查看记录。仅保留当前页面最近一次提交尝试的快照，换影像、刷新、离开页面或下次提交会丢失或替换。撤销更新本页记录状态，已下载文件保持生成时状态。跨浏览器修改不主动推送，外部操作请刷新版本核对。正式样例对应本次验收中后来撤销的写入。

## 复用边界

核对了前三阶段的[亮度](compression_block_tuning_report.md)、[纹理](compression_block_texture_tuning_report.md)、[批量](compression_block_batch_tuning_report.md)与当前工作树。复用 FineTuneTool、FineTuneComparison、blockReview、fineTune.worker 和 fineTuneDn。独立矩形批量上限 16，保留原有确认、重叠拦截及实验限制。普通 SR 路径不创建评价器。未修改 compensate_dn、寻优评分、边缘检测、写回或撤销算法。

- 服务端 frozen_window 提供 96 px 上下文，受影像边界裁切。Worker 在原始窗口上预建参考、统计与前值。无补偿时从现有取整裁剪循环取得 DN，有补偿时读取 edge-preview 的真实 patch。按代次、请求取消信号与 Worker 序号隔离过期响应。拖线仅重采剖面。
- 预评估导出前 POST /api/fine-tune/quality-check 只核对 polygon_only 会话、文件身份、源版本、缓存候选有效性。导出期间面板换候选或卸载则取消下载。TXT 含 BOM、CRLF 和原始剖面采样表。DOCX 由本地打包的 docx 和浏览器 Canvas 生成，可编辑文字与表格，图为 PNG。未输出会话令牌。
- 写入调用前冻结报告条目。仅在原有 transact、verify_crops 或 verify_tiff、正式路径 recover 回读检查成功并返回新版本后标为正式。按提交勾选范围统计，其他行单列。预览图保留该块独立候选与冻结背景。正式版本身份由原事务保证，前端没有另读全景或在提交后反推原图。失败或已回滚状态与成功分开，重新下载不会提交。

## 同源局部一致性 v1

当前估参未提供独立留出段。矩形四边按 48 px 切段，匹配内、外各至多 12 行，最少 4 行。沿法线整列必须有效，内侧均为 SELECTED，外侧仅 VALID，外带剔除端值和已知邻块包围框。每段至少 4 列且覆盖 ≥65%。参考覆盖按可靠列数除以四边总长度，直方图参考按像元去重。

外带每行中位数记为 cᵣ，r 从 0 开始，斜率 b 为相邻行差中位数，截距 a 为 cᵣ−b(r+0.5) 的中位数。外带残差绝对中位数超过 max(6 DN, 外幅度/2)、绝对斜率超过 8 DN/px 或任一行残差绝对值超过 max(12 DN, 外幅度) 时剔除。所有判据固定在修复前。

| 偏差 | 段内定义 |
| --- | --- |
| 亮度 DN | 内行中位数减 a−b(r+0.5)，取有符号中位数，再取绝对值 |
| 边界 DN | 内侧第 1～3 行中绝对残差最大的一行，另保留符号与分段起点 |
| 对比度 % | 去行中位数后取排序索引 floor(0.9N) 与 floor(0.1N) 的差，外幅度 ≥2 DN 时算 100 × abs(内幅度/外幅度−1) |
| 纹理 % | 原始、三点及五点可分离归一化二项式平滑，取相邻两级差的平方和，归一化为两项能量分布。总变差距离乘 100，等价于第一项占比绝对差乘 100。完整 5×5 支持 ≥8 个，均方总能量 >0.25 |

各项只汇总前后共同有值的段，分别取中位数。降幅用未舍入的 100 × (前−后)/前。DN 原值不超过段噪声门限中位数时不报降幅，段门限为 max(1 DN, 两倍外残差绝对中位数)。百分比偏差原值 ≤1% 时也不报。整批取可计算降幅的块中位数并显示有效块数。恶化量在后两项使用百分点。逐项最大增量超过 max(5 DN, 该段门限) 或 10 个百分点提示复核。亮度或跳变反号且新幅值超过门限时提示过冲。低能量不补零。

差值取候选减原始，先提升为 JS number。对称色标在同一 Worker 内只扩不缩。修改、选区外和无效变化直接比较窗口 DN，新增截断检查取整越界且最终变为端值。边缘保护取服务端 restored。批量修改按实际改动像元并集统计。剖面沿主轴逐像元取最近像素，横轴累加相邻采样点欧氏距离，Mask 位标底带，无效处断线。直方图共用最多 128 个整数宽度箱，各组除以自身有效像元数。

## 验收和性能

8192² UInt16 合成 BigTIFF，原生选区 576×96，局部窗口 768×288。浏览器生产构建、回环 FastAPI、开启智能边缘补偿，预热后逐次等待 25 次调参。单位 ms，排序取第 13、24 项。

| 项目 | P50 | P95 |
| --- | ---: | ---: |
| Worker 候选渲染及评价 | 7.4 | 8.4 |
| 补偿请求往返，含服务端 | 13.9 | 15.4 |
| Worker 回包至页面连续两帧观察点 | 26.8 | 30.8 |
| 输入至观察点，含 160 ms 防抖 | 216.5 | 217.8 |

通信取 Resource Timing，渲染为 requestAnimationFrame 近似，非 GPU 分析。端到端含调度和消息传递，各分位数不可直接相加。未计入初次读图、寻优或 Word 生成。1、6、16 块均跑通。六块有五个推荐候选，一块无需调整。正式只写五块，去重修改 276480 px，之后实际撤销。五个候选均有局部告警，不能只看整体降幅。浏览器通过拦截一次提交注入 422，服务端专项另有真实事务故障注入。本轮浏览器未见通用缓存 409。过期版本和候选的预期 409 有独立测试。

前端专项 56 通过，后端 164 通过，vue-tsc 与生产构建通过，Vite 有大分包提示。本机 GDAL 启动有 proj.db 搜索提示，验收仅用像素坐标。覆盖常量 ±120、+240、正常段受损、1～3 px 暗线、贴边、岸线突变、邻块、NoData、截断、低能量、斜纹亮点、混合模糊与对比度。浏览器验证拉伸、缩放、双图拖线、两点绘制、对侧端点调整、定位残余、补偿切换、推荐恢复及旧响应延迟。四组 TXT 与 DOCX 解析比对共用字段。用本机 Word 打开并重新分页，预评估 3 页，其余各 6 页，所有图片与图注同页。未逐字肉眼检查全部字体回退。

## 复跑

仓库根目录 PowerShell，使用已有 GDAL 虚拟环境、前端依赖和 .e2e 浏览器环境。浏览器脚本只应连接临时合成服务，会写入再撤销该临时文件并更新样例。

- 构建和检查 `npm.cmd --prefix frontend run build; npm.cmd --prefix frontend run typecheck`
- 前端 `npm.cmd --prefix frontend exec -- vitest run blockQuality FineTuneTool fineTuneApi fineTuneDn cachedImageOpen`
- 后端 `.venv/Scripts/python.exe -m pytest backend/tests/test_block_tuning.py backend/tests/test_fine_tune.py backend/tests/test_edge_compensation.py -q`
- 临时服务 `.venv/Scripts/python.exe .e2e/serve-fine-tune.py --batch`
- 另一终端 `$env:BENCH='1'; foreach($n in @(1,16,6)){$env:BLOCKS=$n; node .e2e/test-fine-tune.js --quality}`
- 文件比对 `.venv/Scripts/python.exe scripts/check_block_quality_report.py`

## 现场待核

生产水面、岸线、极低纹理及高亮饱和场景仍需标定门限。同源参考可能高估效果。非矩形只评价包围框上满足完整内外支持的段，参考不足保留剖面和差值。旧式共用参数多选仅能取得首块候选，其他块明确未计算。补选导致旧参考集合失效时需逐块重看。极端长宽比、16 个大窗口的内存峰值、内网回程、中文字体替代、外部进程替换影像与真实盘阵回滚仍需现场复核。