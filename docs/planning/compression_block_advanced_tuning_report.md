# 压缩块修复 V5.0 · 手动高级调整验收

本次使用本机合成 PAN 和临时 BigTIFF。未取得生产 PAN。下文 Oracle 使用干净底图挑选参数，反映手动算子的近似上限。线上推荐仍仅搜索 B、S、C。

## 主要结论

11 类场景各取三个种子的平均 MAE，再对各场景改善率等权平均，V5 较 V0 降低 **42.3%**。其中五类人为注入了非线性，Gamma 在这组数据上的排名受场景比例影响。针对波纹叠加噪声，V4 已取得大部分收益。实际调节可先降低异常颗粒，再补中频，最后检查亮点决定是否加锐化。

|实验场景|原三参数最优 MAE V0|中频扩展 V2|降噪扩展 V3|Gamma 扩展 V1|中频和降噪 V4|六参数最优 V5|改善率|
|---|---:|---:|---:|---:|---:|---:|---:|
|低动态平静水面|0.4496|0.4496|0.4496|0.3159|0.4496|0.3155|29.8%|
|非线性波纹|1.2719|1.2707|1.2707|0.5158|1.2707|0.4860|61.8%|
|宽动态非线性|40.4293|40.3083|40.4265|14.1504|40.3078|14.0465|65.3%|
|岸线非线性|3.0461|2.1850|2.9665|1.0438|2.1846|1.0049|67.0%|
|密集亮点和阴影|3.2619|2.5786|3.1581|1.6823|2.5761|1.0147|68.9%|
|中频衰减|1.7629|1.4298|1.7629|1.7391|1.1613|0.9520|46.0%|
|中频过强|1.1542|1.0884|1.0997|1.0907|1.0606|1.0215|11.5%|
|随机噪声和亮点|2.2052|1.7964|1.3843|1.9632|1.0572|0.9926|55.0%|
|波纹叠加噪声|4.6312|4.2089|4.2881|4.6045|3.5823|3.5461|23.4%|
|模糊和低对比度|1.1739|1.1303|1.1299|1.1216|1.1176|1.0762|8.3%|
|混合失真|6.1550|5.0320|6.1550|5.3898|4.9474|4.4159|28.3%|

|新增参数|独立贡献，等权改善|最适用场景|副作用|576×96 冷计算 P95|是否建议进入 V5.1|
|---|---:|---|---|---:|---|
|中频纹理|11.3%|波纹缺失、局部结构偏弱|高增益可引入边缘光晕|3.26 ms|优先，与 S 分频评分|
|噪声抑制|5.4%|异常颗粒和亮点共存|细波衰减、平滑矩形|5.75 ms|优先，与中频联合|
|Gamma|27.6%|非线性且灰度跨度足够|与 B、C 相关，可能移动极值|2.43 ms|建议按场景启用|

### 数据与误差口径

[逐例参数和指标](block-advanced/oracle.csv) · [专项实验](block-advanced/trials.csv) · [长条四边](block-advanced/strip.csv) · [能力曲线](block-advanced/oracle.png)

种子 6、19、37。每个 128×48 样本改变底亮度、方向波相位与周期，叠加局部隆起、颗粒、亮点、细线或阶跃岸线。非线性采用分位区间上的二次弯曲，波纹振幅分别乘 0.57 和 1.65，随机噪声标准差 7 DN，模糊用 σ=0.72 后乘 0.78。混合组额外含 59 DN 偏移和二次项。未模拟真实压缩编码器。基准图与失真图分别量化。每版用同一整块选区、12 位上限，关闭边缘补偿，调用实际 adjust。每次试探以残差中位数估 B，再按最终整数输出评分。其余轴按 25、10、5、2、1 逐级坐标搜索，Gamma 按百分位计。每版保留所有可行低维最优解，不保证全局最优。此组与第二阶段不同，不能直接比较绝对 MAE。

CSV 中 bias 为有符号均差，contrast 为标准差之差，high、mid 为高通和高斯差分的 RMS 差，noise 为左上 20×10 误差标准差（仅平坦样本可直接解读为噪声），boundary 为最外一圈绝对误差，代表与干净外带接缝的额外误差。gradient 为水平差分 RMS 变化，peak_ratio 为真值峰位置的 DN 比，displacement 为最亮点位移，line_ratio 仅对有细线的场景有意义。clipped 为改至端值的计数，在线质量分析另核验取整前越界。ms 和 bytes 为复算一次的墙钟和 tracemalloc 峰值，未含搜索过程和进程全部原生内存。

![波纹叠加噪声，统一显示范围，最近邻放大](block-advanced/compare.png)

上排为真值、损坏图、V0，下排为 V2、V4、V5。每组固定同一拉伸。亮点组单独扩展显示范围以显示峰值。频谱为去均值后二维 FFT 幅值的 log1p，热图从蓝到红表示绝对误差 0 至 20 DN。

[原生像元局部放大](block-advanced/peak.png) · [频谱](block-advanced/spectrum.png) · [剖面](block-advanced/profile.png) · [绝对误差](block-advanced/errors.png)

## 算子与取舍

### 中频

[频响原始数据](block-advanced/frequency.csv) · [响应曲线](block-advanced/frequency.png)

四邻域用原 sharpen_detail，在 768×48 余弦上投影，去掉左右各 24 列和上下各两行。表中为 +100 新增振幅百分比。

|周期 px|2|4|8|12|16|32|64|
|---|---:|---:|---:|---:|---:|---:|---:|
|原 S|100|50|14.64|6.70|3.81|0.96|0.24|
|中频|1.44|29.12|67.23|58.07|42.62|14.01|3.76|

对弱波、强波、带噪波和混合场景固定增益试验，强波取 −65，其余 +100。σ 对 (0.8,2)、(1,3)、(1.5,4.5)、(2,6)、(1.4,3) 的平均 MAE 为 18.671、17.999、18.019、18.730、18.265 DN。混合组保留亮度偏移，故绝对数值偏大。第二阶段 block_spectrum 以 DCT 分桶近似频带，不能直接充当掩码卷积。选 (1,3) 兼顾 8 px 和 12 px，较长波上 (1.5,4.5) 仍有优势。用两次归一化高斯差并减选区均值，权重至少含中心，常量响应为零。+120 DN 的 576×96 平坦条用 B=−120、M=65 四边误差均为 0。正常斜纹误加 M=65 时相位 0 四边 MAE 约 2.8～3.0 DN，正常亮点组最低残差 −53 DN，不能对所有块一律增强。

### 降噪及组合

对有效 2×2 单元的对角 Haar 残差取 MAD，灰度 σ 为 3×1.4826×MAD。窄条无完整单元时使用相邻差分，零估计保持原值。双边只累加选区内的像元对，按 denoise/100 混合。下表为满强度，前四列来自带强峰和细线的平坦噪声组。

|方法|MAE|噪声标准差|峰值比|线对比度比|带噪波纹 MAE|
|---|---:|---:|---:|---:|---:|
|输入|5.613|7.056|0.999|1.009|6.883|
|高斯 σ1|2.069|1.759|0.830|0.157|见 CSV|
|3×3 中值|2.674|2.944|0.797|0.006|见 CSV|
|3×3 双边 σ1|2.293|2.691|0.999|1.009|5.511|
|5×5 双边 σ1.5|1.529|1.611|0.999|1.007|6.253|
|7×7 双边 σ2|1.202|1.219|0.999|1.003|7.237|

选择 5×5，峰位平均移动 0 px。7×7 在平坦组更干净，但带噪波纹中频 RMS 只剩真值的 44.7%。5×5 满强度也只剩 53.3%。加入 +100 中频后恢复至 86.1%，MAE 3.820。再加 S=8 或 16，MAE 降至 3.804、3.798，峰值比分别升至 1.044、1.061，细线比升至 1.198、1.264。单独 S=8 为 7.229。**只优化 MAE 可能损伤目标**。该组 V5 选出负 S，平均峰损 94.7 DN，现场应比较剖面与亮点，V5.1 应单独约束强峰、线和外带纹理。

### Gamma 和顺序

[局部锚定响应](block-advanced/gamma.png)。以冻结选区 P2、P98 为端点，区间内幂变换，区间外以单位斜率延拓，整体加回变换前后中位数差。区间退化或 Gamma=1 旁路。±300 DN 整体平移、单像元和 NoData 邻接通过。锚定保护中位数，不能保证均值和每个亮点不变。

五类非线性输入固定 γ=1.4，不另调 B、C。G0 使用 0～4095，G1 使用局部范围，G2 再锚定。平均 MAE 分别 413.987、7.332、38.632 DN，输出相对输入的中位数平均移动 −444.21、−37.66、0 DN。G1 的偏移恰好抵消部分人为偏亮。选 G2 是为让 B 独立控制该偏移，G1 与 G2 在 B 可调时主要相差常量。V1 对比 V0 才衡量超出 B、C、S 的收益。平静水面绝对收益仅 0.134 DN。

混合组固定降噪 80、γ=0.85、中频 60、S=10、C=0、B=−59。降噪先行、Gamma 先行、Gamma 放到 S 后三种顺序的 MAE 为 6.894、6.956、7.013，耗时约 1.97、1.94、1.99 ms。顺序差距小，采用第一种。正式链路在浮点降噪、Gamma、中频后重算四邻域细节，再经过固定原始均值对比度、亮度、一次 ties-to-even 取整和有效位深限幅，最后按需执行原智能边缘补偿。B 加一通常使结果加一，恰逢半整数舍偶、保护和截断时例外。

## 源码及一致性

- 第一至四阶段见[亮度](compression_block_tuning_report.md)、[纹理](compression_block_texture_tuning_report.md)、[独立批量](compression_block_batch_tuning_report.md)、[质量](compression_block_quality_report.md)。普通 SR 保留 repair_auto_tune 和 repair_tuning；压缩块仅用 PAN。默认高级参数仍调用旧 sharpen_detail 和 repair_sr.compensate_dn，开发前固化两组含孔洞、饱和和负 S 的 SHA-256。
- backend/services/block_advanced.py 只处理选区包围盒。backend/api/fine_tune.py 在 polygon_only 会话复用 edge-preview，关补偿也返回精确补丁。Gamma 规范到两位，候选绑定令牌、几何、参数和补偿开关。后端保留一个活动块的各级最近结果，超过 1,048,576 像元或共享多块请求不留中间缓存。相同冻结输入复用双边差、分位数、Gamma、DoG 和四邻域细节。发布沿用版本检查、单次事务、整批备份与撤销。
- FineTuneTool、blockReview、fineTune.worker 与 qualityReport 共用六参数和后端补丁。42 ms 合并高级请求，取消旧请求并按序号接收。收起面板不触发请求。重复推荐保留手动高级值，批量全局估参沿用跳过手调行的规则，可逐行重新估参。质量图和缩略图基于同一补丁，新增截断由后端裁剪前结果判定。框外渐弱仍仅预览。复测中曾发现首块快速编辑沿用旧补丁，后端返回 409。已把行缓存清除和重新发送放入同一监听器，全选复测通过。
- 非矩形混选沿用共享参数模式，仅首块有完整质量图，其余块标记未计算。独立高清复核走矩形列表。未更改检测、Viewer 主画布或生产模型。

## 验收与性能

后端六个相关测试文件 **192 通过**，前端五个文件 **56 通过**，vue-tsc、Vite 构建通过。临时目录采用独立 basetemp，避开系统 pytest 目录权限问题。单块、6 块、16 块分别以不同中频值实测全选提交和撤销，批量交替开启边缘补偿。后端逐像元比对 TIFF 和返回的补丁拼图，差异 0 DN，掩码外 0 改动，新增 NoData 0，撤销后整图差异 0 DN。覆盖旧请求、错误候选拒绝、延迟响应、手动恢复、发布失败注入和版本回执。

[单块展开](block-advanced/expanded1.png) · [折叠](block-advanced/collapsed1.png) · [6 块复核](block-advanced/review6.png) · [16 块复核](block-advanced/review16.png) · [16 块提交](block-advanced/commit16.png) · [质量分析](block-advanced/single.png) · [整批概览](block-advanced/batch16.png)

正式样例另选 6 块中的 5 块，用于验证未写入行。四组 TXT 和 DOCX 逐单元和图表数核对通过。示例中的参数用于测试，不是现场建议。

[预评估 TXT](block-advanced/preview.txt) · [预评估 Word](block-advanced/preview.docx) · [正式 TXT](block-advanced/formal.txt) · [正式 Word](block-advanced/formal.docx) · [失败回执](block-advanced/failed.txt) · [撤销回执](block-advanced/undo.txt)

[冷、热算法计时](block-advanced/speed.csv) 每组 20 次。576×96 原路径 P95 0.20 ms，全部启用冷 10.77 ms，仅变亮度热 1.28 ms。2048×32 和 768×512 六参数冷计算分别 14.17、111.79 ms。冷表示清空中间数组缓存，未包含模块加载与文件读取。

[单项与联动交互](block-advanced/latency.json) 各 20 次，576×96 本机浏览器输入至结果后下一帧 P95 分别为 Gamma 100.85、中频 100.20、降噪 100.73、六参数改变降噪 101.40 ms。[六参数热调亮度](block-advanced/browser.json) 25 次，列顺序为 Worker、HTTP、Worker 消息后至下一帧、总时长、后端处理、响应体接收，P95 分别 8.0、12.3、31.6、100.6、10.37、0.4 ms。区间重叠，含合并等待，不可相加。HTTP 为回环，后端处理不含队列，帧等待含调度。[折叠压力测试](block-advanced/heap.json) 每 10 次主动回收，30 次后 JS 堆从 6,988,736 到 7,050,132 字节，增加约 60 KiB。短测不能排除慢增长，需继续长时间观察。

## 复跑

在仓库根目录运行，pytest 使用新临时目录。浏览器使用仓库自带的 Puppeteer 脚本与临时服务。

~~~powershell
.venv/Scripts/python.exe -m scripts.bench_block_advanced
.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider --basetemp="$env:TEMP/block-v5-$PID" backend/tests/test_advanced_tuning.py backend/tests/test_fine_tune.py backend/tests/test_block_tuning.py backend/tests/test_repair_auto_tune.py backend/tests/test_edge_compensation.py backend/tests/test_fine_tune_tools.py
npm.cmd --prefix frontend run typecheck
npm.cmd --prefix frontend run build
Push-Location frontend; npm.cmd exec -- vitest run blockQuality FineTuneTool fineTuneApi fineTuneDn cachedImageOpen; Pop-Location
.venv/Scripts/python.exe .e2e/serve-fine-tune.py --batch
~~~

保持临时服务运行，在另一终端执行。

~~~powershell
$env:BENCH=1; foreach($n in @(1,16,6)){$env:BLOCKS=$n; node .e2e/test-fine-tune.js --quality --advanced}
$env:BLOCKS=1; node .e2e/test-fine-tune.js --quality --advanced --latency
foreach($n in @(1,6,16)){$env:BLOCKS=$n; node .e2e/test-fine-tune.js --quality --advanced --commit-all}
.venv/Scripts/python.exe scripts/check_block_quality_report.py --advanced
~~~

现场待核包括真实压缩块的纹理尺度与异方差噪声、岸线和船只的峰位与光晕、内网并发与大窗口峰值内存、长时间折叠切换及盘阵备份耗时。单组六参数不能重建已经丢失的空间相位、饱和信息、块内变化的偏置场或被完全抹掉的纹理。

