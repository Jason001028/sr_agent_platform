# 压缩块修复 · 实时局部一致性评分 LC-1.0

2026-12-14 · 本地合成 PAN、临时 BigTIFF、Vue 生产构建与 FastAPI 实测。**试验评分，未取得生产 PAN，现场阈值待校准。** 分数表示当前候选与局部同源参考在所测维度上的接近程度。100 对应容差内或显示取整后接近满分。分数没有概率意义，也没有业务通过线。

![下缘两像素残留，双图同步定位](block-score/line.png)

这例大多数边段已恢复，显示 99 分，下边缘仍有 2 px 连续暗线。提示的 58 DN 是最明显的 8 列窗口相对紧邻外侧的实测均差。点击定位同时改变双图标记及 P4 剖面，可取消。操作时先看风险，再比较分项和物理偏差。

[六项展开 1366×768](block-score/expanded.png) · [收起 1600×900](block-score/collapsed.png) · [高级展开](block-score/advanced.png) · [剖面定位 1920×1080](block-score/profile.png) · [岸线参考不足](block-score/shore.png) · [6 块列表](block-score/review6.png) · [16 块列表](block-score/review16.png) · [16 块概览](block-score/batch16.png)

## 实现边界与数据流

沿用[第四阶段](compression_block_quality_report.md)和[V5](compression_block_advanced_tuning_report.md)。检查过 backend/api/fine_tune.py 的会话、edge-preview、quality-check 和独立写回，及 backend/services/block_tuning.py 的推荐分段。评分只读。未增加后端接口、寻优目标或写入操作，普通 SR 路径不创建此评价器。

1. fineTune.worker.ts 只在压缩块打开时取得 neighbors 与冻结窗口。在 blockQuality.ts 中复用有效列、边段、亮度外推、对比度和最终整型 DN。liveScore.ts 在每个活动窗口建立参考、原图特征、结构/平坦点集、虚拟带和曲线。打开或切换高清窗口会重新建立该 Worker，调参过程中复用。批量行保留最后一份质量快照。补选邻块沿用原有失效策略，未复算行标为未计算。
2. 未开补偿的普通三参数沿用本地原生计算。智能补偿或高级调整使用后端的精确补丁，包含有效位深取整和保护。评分和 P4 共用质量对象，截断、无效像元及选区外变化分别保留。框外渐弱仅预览，停用评分。报告和写回仍由原有候选校验保护。
3. FineTuneTool.vue 复用会话、块几何、参数、邻块、补偿开关、候选和递增序号。过期响应不回填。更新中不展示上一份总分。LiveScore.vue 用约 170 ms 动画追随最新分数并尊重减少动效设置。FineTuneComparison.vue 的标记使用窗口像元坐标。视口、轮廓、拉伸和剖面操作不参与计算。blockReview.ts 初次加载也评价原图，列表仅显示分数与变化或缺失状态，不按分数勾选。
4. qualityReport.ts 为 TXT 和 Word 生成同一文本。以影像版本、块号、窗口、参数、补偿状态、LC 版本和掩码 DN 指纹标识结果。指纹按扫描顺序混合选中像元索引及 DN，使用 32 位 FNV 式乘法，只用于对照。服务端令牌和候选密钥不写入报告。正式回执另记发布版本和提交 ID。未写入行不参与正式均分，未评价和参考不足不补零。

## 公式与初始依据

四边每 48 px 一段，深度至多 12 px。有效列须满足 P4 连续内外带要求，至少 4 列且覆盖段长 65%。排除原始无效、外部饱和值及邻块包围盒。外带中心用逐行中位数拟合斜率和边界截距。外侧再取一条等深、完整有效的背景带充当虚拟对照，测量正常地物相邻带的自然变化。没有独立于推荐算法的留出保证，同源背景可能同时用于寻优和评分。

|分项|权重|偏差 e|容差下限|半分尺度下限|
|---|---:|---|---:|---:|
|亮度|25%|内带逐行中位数减外带趋势外推，逐段取中位数后取绝对值，再取段中位数，另存有符号中位数|1 DN|5 DN|
|边界|25%|每段最外 3 行中绝对偏差最大值，跨段 0.7×中位数 + 0.3×P85|1.5 DN|6 DN|
|对比度|15%|逐行去中心后 P90−P10 幅度相对外带的绝对百分差|5%|18%|
|中频纹理|15%|两尺度平滑差 RMS 除以本带幅度，再与外带归一化响应比较|6%|20%|
|高频细节|10%|结构区原值减小尺度平滑的 RMS 与中频 RMS 之比，相对外带比较|8%|24%|
|噪声|10%|低梯度区对角 Haar 残差的 1.4826×MAD，与外带比较，过强和过弱均扣分|7%|20%|

后三项和对比度取有效段相对偏差中位数。中频使用 P2 分频思路，在 P4 短带上以可分离 3 点 [1,2,1]/4 和 7 点 [1,2,3,4,3,2,1]/16 的二维核作差，要求完整 7×7 支持。未额外加权 P4 原纹理项。两轴相距 4 px 的三点均值差取较大值作为梯度。结构点须达到 P60、2 DN 和 1.5 倍残差尺度，平坦点取剩余点中不超过 P40 的部分。绝对相邻差和 MAD 在原图冻结，避免候选改变取样位置。两类点各需 12 个，频带需 24 个。外带幅度低于 2 DN、中频 RMS 或噪声尺度低于 0.5 DN 时不强行相除。

- τ = max(表中容差下限，虚拟段偏差 P65)，k = max(表中半分尺度下限，1.5τ)。虚拟亮度和边界使用两条正常带对应行的中心差，反映背景本身起伏。下限为考虑整数 DN 量化和短带波动的初值。P65 用于保留典型变化并降低少数异常带的影响。亮度和边界合占一半是面向块接缝的设计假设。尚无现场数据证明这些权重或常数最优。
- z = max(0,e−τ)/k，子分 = 100/(1+z²)。超过 τ 一个 k 得 50 分。按未舍入子分的加权平均得到总分，最后取整。差值用两个显示整数相减。未使用候选集合归一化。
- 覆盖低于 65%、不足三侧、虚拟段不足两个，或外带截距 P90−P10 超过 max(32 DN，3 倍典型幅度)，不给完整总分。任一项可比段或虚拟段少于两个也不出总分。可验证分项仍显示，明显地物不匹配时停用六项。贴边时按剩余覆盖和实际支持判定。没有部分总分。

## 风险独立复验

每条可靠边段用长 8 px、步进 4 px 的连续窗口，与外侧 4 行和更深的内带比较。至少 6 列同向，残差门限取 6 DN、两倍边界容差、1.25 倍段内参考幅度中的最大值。检查 1～3 px 宽的窄线、反向过冲和原先正常却恶化的段。优先定位强窄线，其次复核原始孤立强峰四邻域反差下降或过冲超过 40%，再用距边界 16 px 以上的稀疏内部点复核整体偏移。内部提示要求至少 64 点，差异超过 8 DN、4 倍亮度容差和典型外带幅度。单次显示最优先的位置。P4 原有分段告警和新增截断等计数继续独立保留。

## 可解释性实验

[原始排序与分项](block-score/ranking.json)。种子 7、23、57、79，各生成 576×96 多尺度斜波、随机颗粒和 200 DN 亮点。注入 +55 DN、波幅衰减及附加随机噪声。前八项通过实际后端 adjust 生成，最后四项直接构造压力测试。线上评分仅收到冻结损坏图和候选。干净图仅用于离线误差和压力对照。表中为四个种子均值。

|候选|分数|MAE DN|边界 MAE DN|亮点绝对误差 DN|
|---|---:|---:|---:|---:|
|损坏原图|34.75|55.00|54.98|54.5|
|仅 B|74.75|3.23|3.21|1.5|
|B/S/C|85.75|2.61|2.61|5.5|
|过锐|57.50|7.02|7.22|277|
|强平滑与降噪|62.00|4.39|4.52|158.5|
|降噪与中频加轻锐化|89.75|2.10|2.23|38|
|欠校正|46.25|12.00|11.98|11.5|
|过校正|42.50|15.00|15.02|15.5|
|局部下缘 2 px 暗 95 DN|91.25|0.27|5.65|0|
|抹掉单个亮点|91.50|0.004|0|200|
|内部偏亮 40 DN|91.50|26.96|0|40|
|干净真值|91.50|0|0|0|

48 个样本合并计算 Spearman，得分与 MAE、边界误差、亮点误差的相关系数分别为 −0.684、−0.849、−0.267。包含刻意构造的难例，不能外推为生产性能。过锐使高频和噪声均扣分，两项仍有相关性。纯增益翻倍的专项测试中，对比度低于 30 分而中频高于 85 分；换成长波时中频下降超过 30 分。原始混合组中频常达 100，说明幅度归一化也会掩盖与整体反差同步下降的纹理损失。

**未解决的误判**：干净样本得分 89、90、98、89，局部趋势外推可能低估正确候选。抹点和内部偏亮的分数与干净图相同。改进后四个种子的窄线、抹点、内部偏移、过锐和强平滑均有独立风险提示，干净组未触发这些提示。不能保证检测细于窗口、孤立暗点、复杂船只或任意非矩形边界。缺少内网水面、岸线和真实传感器的校准数据。无自动通过判定。

## 性能

[计时明细](block-score/timing.json)。本机 vite-node 每个尺寸 24 次，单位 ms，单元格为 P50 / P95。冷指新建评价器并首次评分，热指复用冻结评价器。新增耗时包括评分内部及冷启动参考构造，未单独拆分共享循环内的 DN 指纹开销。质量全程包含 P4 和评分，不含网络与图像绘制。

|尺寸|新增冷|新增热|质量冷|质量热|
|---|---:|---:|---:|---:|
|576×96|19.35 / 24.71|1.72 / 2.32|34.92 / 44.84|7.17 / 9.02|
|1024×384|41.00 / 45.47|3.42 / 4.66|75.71 / 86.79|16.60 / 17.84|
|3072×48|84.15 / 92.90|7.28 / 10.74|155.31 / 166.89|28.77 / 40.89|

[浏览器热调亮度](block-score/browser.json) 576×96，25 次，列依次为 Worker、回环 HTTP、Worker 到下一帧、总计、后端处理、响应体接收，P50/P95 为 8.4/11.4、11.6/12.8、28.2/29.5、99.4/101.5、9.64/10.93、0.3/0.4 ms。区间有重叠。[连续拖动](block-score/drag.json) 每轮 12 次输入，间隔约 8 ms，共 20 轮。末次输入至准确结果下一帧 100.55/105.42 ms，评分自身 2.10/2.51 ms。另有约 170 ms 显示动效。[单项与六参数联动](block-score/latency.json) 四组 P95 为 101～102 ms。现场网络、超长条完整浏览器延迟及多用户并发尚未验证。

## 回归与复现

前端 6 个文件 67 项通过，含 LC 11 项。后端 4 个文件 170 项通过。生产构建和类型检查通过。覆盖 ±300 DN 平移、候选顺序、显示拉伸、原图零分差、缺失参考、邻块、NoData、岸线、平坦区、六段偏亮两段正常、暗线剖面和独立风险。浏览器覆盖缩放、恢复推荐、补偿开关、快速调参、迟到响应、切块和 1/6/16 块提交撤销。临时服务使用合成数据，未写生产文件。

[单块](block-score/commit1.png) · [6 块](block-score/commit6.png) · [16 块](block-score/commit16.png) · [预评估 TXT](block-score/preview.txt) · [预评估 Word](block-score/preview.docx) · [正式 TXT](block-score/formal.txt) · [正式 Word](block-score/formal.docx) · [失败](block-score/failed.txt) · [撤销](block-score/undo.txt)

正式样例为 6 选 5，随后已撤销。脚本对照当前 Worker 的评分、指纹和 TXT，注入一次失败再重新提交。预评估、失败、正式、撤销四组 TXT 和 DOCX 均通过内容与图表数核对。

仓库根目录执行，使用独立 pytest 临时目录。

~~~powershell
.venv/Scripts/python.exe -m scripts.bench_live_score
.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider --basetemp="$env:TEMP/lc-tests-$PID" backend/tests/test_advanced_tuning.py backend/tests/test_fine_tune.py backend/tests/test_block_tuning.py backend/tests/test_edge_compensation.py
npm.cmd --prefix frontend run typecheck
npm.cmd --prefix frontend run build
Push-Location frontend; npm.cmd exec -- vitest run blockQuality FineTuneTool fineTuneApi fineTuneDn liveScore cachedImageOpen; Pop-Location
~~~

先运行专用水面、暗线和岸线服务，在另一终端依次运行三个场景。

~~~powershell
.venv/Scripts/python.exe .e2e/serve-fine-tune.py --batch --score
foreach($n in @(0,1,2)){$env:CASE=$n; node .e2e/test-fine-tune.js --live-score}
~~~

停止该服务，改用标准批量夹具，在另一终端跑其余验收。报告核验最后执行。

~~~powershell
.venv/Scripts/python.exe .e2e/serve-fine-tune.py --batch
$env:BENCH=1; foreach($n in @(1,16,6)){$env:BLOCKS=$n; node .e2e/test-fine-tune.js --quality --advanced --score-report}
$env:BLOCKS=1; node .e2e/test-fine-tune.js --quality --advanced --score-report --drag-score
$env:BLOCKS=1; node .e2e/test-fine-tune.js --quality --advanced --score-report --latency
foreach($n in @(1,6,16)){$env:BLOCKS=$n; node .e2e/test-fine-tune.js --quality --advanced --score-report --commit-all}
.venv/Scripts/python.exe scripts/check_block_quality_report.py --score-report
~~~

