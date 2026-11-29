# Tile Viewer 长时间运行性能审计

2026-11-29 · 基线 `d43a1d9442c9e1fd1997f01045ed95f71c8152b7`，起始工作树干净。本轮只增加测试、夹具诊断和本报告。

## 1. 结论与环境

本地已复现**快速换视口后，已取消的请求继续占后端槽位**。持续操作时，完成请求的尾部延迟主要落在后端排队和 Strip 窗口读取。另有两个可独立触发的前端状态问题：取消要等待不可取消的解码落定，以及同一资产 ID 的两个显示键可造成一侧反复丢弃并重发。同一资产超出 TTL 会拒绝新 Tile，即便 PNG 已缓存。**生产长时间挂机的触发器仍未确认**。本地短压测未复现停止操作后还持续恶化的状态。

| 项目 | 本轮条件 |
| --- | --- |
| 浏览器 | 本机 Headless Chrome 158.0.8127.38，1440×880，DPR 1。生产构建配置编译 Viewer 夹具 |
| 操作系统和服务 | Windows 11 专业版 10.0.26200，Python 3.12.14、GDAL 3.11.4，独立 FastAPI/Uvicorn image-open 夹具，浏览器与 API 走 loopback |
| 输入 | 已有合成 49475×49454 UInt16 BigTIFF，Strip 为无压缩、49475×8 block、无 Overview。默认等化拉伸，512px Tile |
| 缓存与并发 | 单个 Canvas Viewer 共用一个调度器和 128 MiB RGBA 估算预算，最多 6 个读任务。服务端 2 个 Tile worker，最多 32 个不同任务含运行中，PNG LRU 为 32 MiB 且最多 512 项。每 Tile 线程保留最多两个源条目，每条目至多再持有一个隔离句柄。GDAL Block Cache 上限 128 MiB |
| 路径和时间 | 初始打开、后台标签页空闲 60 秒后恢复、150 次跨区平移和缩放、压力停止、同进程刷新页面。另跑短双格、隔离服务重启和 JPG 后台竞争 |
| 生产 | `blocked`。实际 OS、浏览器/GDAL 版本、代理协议与 worker 数、资产年龄、盘阵布局/挂载/物理缓存、SR/MSS 重叠、RSS、FD、Swap、I/O Wait、线上闲置与连续运行时长均未取得。部署模板为 nginx → Uvicorn，现场配置待核 |

## 2. 真实调用链

| 层 | 当前实现与检查结果 |
| --- | --- |
| 入口和帧 | [viewer.ts:1207](../../frontend/src/stores/viewer.ts#L1207) 的 `setPaneView`，以及 [wheel/native/pan](../../frontend/src/stores/viewer.ts#L4218)，触发 [TifCanvas.vue:57](../../frontend/src/components/TifCanvas.vue#L57) 合并 RAF。[`render`](../../frontend/src/components/TifCanvas.vue#L247) 取当前 pane、显示版本及所有仍打开的影像源，传给 [TileRenderer.update](../../frontend/src/lib/tileRenderer.ts#L34)。用物理像素倍率和 LOD 迟滞选层，视口外加一圈预取。 |
| 队列 | [tileScheduler.ts:31](../../frontend/src/lib/tileScheduler.ts#L31) 生成 LOD/坐标和优先级。[`update`](../../frontend/src/lib/tileScheduler.ts#L88) 保留同键最高优先级并取消过时工作，[`pump`](../../frontend/src/lib/tileScheduler.ts#L143) 每次排序后补槽。可见 <1，预取 ≥2。六槽由 `pending` Map 限制，待派发任务由 `demand` 推导。旧结果以 abort、当前 demand、当前源键三道校验丢弃，无显式 generation。 |
| Fetch 和解码 | [tileSource.ts:39](../../frontend/src/lib/tileSource.ts#L39) 绑定源身份、栅格版本、band、拉伸规则，显示模式/采样变体由 [withTileDisplay](../../frontend/src/lib/tileSource.ts#L33) 纳入键。[`loadTile`](../../frontend/src/lib/tileSource.ts#L58) 调 [fetchAssetTile](../../frontend/src/lib/imageOpen.ts#L74)，取 Blob 后校验版本/网格，再 `createImageBitmap`。没有 Tile 级超时。AbortSignal 传给 fetch，浏览器 Bitmap 解码只在前后检查。失败在 `finally` 释放，503 按 Retry-After 有界回退。 |
| 显示和销毁 | [TifCanvas.vue:279](../../frontend/src/components/TifCanvas.vue#L279) 保留 JPEG 底图，静止首次接管可等覆盖，移动后允许局部画上。[`TileRenderer.draw`](../../frontend/src/lib/tileRenderer.ts#L143) 绘制其他 LOD fallback 和当前 LOD，再按淡入与完整覆盖更新状态。约 120–200 ms 淡入或 JPEG 接管条件可延长完全清晰的时间。淘汰、失效、迟到的 Bitmap 均有 `close()` 路径。Canvas 两块背板按尺寸变化调整，卸载取消 RAF、cursor RAF、计时器、监听及 ResizeObserver，关闭调度器；Pinia 仍可有意保留影像预览及手势副本。未用此代码审计证明浏览器 GPU/Canvas 内存释放时机。 |
| API 调度 | [image_open.py:148](../../backend/services/image_open.py#L148) 独立构造 Tile 池。[`add_tile_routes`](../../backend/services/image_tiles.py#L392) → [`serve`](../../backend/services/image_tiles.py#L82) → [`_dispatch`](../../backend/services/image_tiles.py#L121) → [`_run`](../../backend/services/image_tiles.py#L163) → worker。可见 L0 为 0，可见更粗为 1，预取为 2。后台并行限制保留执行位给 L0，优先级只影响未开始任务。相同请求键含 HTTP validators，条件和无条件请求可能创建不同 Job；PNG LRU 键不含 validators。无消费者的排队任务被撤销，已开始任务继续。 |
| Open、读取、编码 | [`_asset_raster`](../../backend/services/image_tiles.py#L257) 先查资产与源修订、文件和边车 stat、Dataset/Info，退出时重验修订。[`_render_tiles`](../../backend/services/image_tiles.py#L319) 先判 ETag，再查 PNG LRU，并可合并已排队的相邻 Strip L0。[`_tile`](../../backend/services/image_tiles.py#L220) 取源统计、窗口读取、拉伸、Pillow 压缩等级 1 写 PNG。应用锁只保护短临界区。ImageOpen 的 protecting 是引用计数租约，锁不覆盖 I/O。冷统计共享 Future，等待者会占 Tile worker，但等待时不持锁。 |
| GDAL 和 I/O | [raster_window.py:215](../../backend/services/raster_window.py#L215) 线程本地 LRU，源版本稳定时复用。上传源每请求退出释放，故新请求可能重开。普通内网映射源在源轮换超过容量、修订变化或重新创建进程时重开。合格无压缩单波段 Strip 直接走 [SparseStrips.read](../../backend/services/raster_window.py#L139)，每输出行 seek/read，并可合并相邻瓦片。其余走 [GDAL ReadAsArray](../../backend/services/raster_window.py#L393)。BigTIFF 文件尺寸无法判断 Strip 或 Tiled。 |
| 其他工作和缓存 | [HeavyWork](../../backend/services/heavy_work.py#L31) 单重任务槽用于 JPEG 和 MSS 等，[MSS](../../backend/api/app.py#L2241) 与 [JPEG](../../backend/services/image_open.py#L625) 在独立队列，可争用同一 CPU、盘阵和进程的栅格资源。Tile API async 路由本身未直接调用 GDAL/PNG。ETag 和 PNG 键包含 raster revision、Band、规则、显示/采样与网格。版本 stat 不含 atime，包含源和相关边车 dev/inode/size/mtime/ctime。HTTP `private, no-cache` 触发重验证，304 仍要排队并检查资产和版本。 |

## 3. 测量口径

- [浏览器脚本](../../.e2e/audit-tile-longrun.js) 在隔离夹具包裹现有类和原生 API，采集需求首次入队到派发、Fetch 到 Blob、Bitmap 解码、Tile 层 draw 调用以及解码完成到首次 draw 调用。CPU 调用时间无法代表合成后实际呈现。调度等待统计只包含派发的请求，始终未派发即被换视口的需求只反映在待调度指标里。命中率为每次调度更新时可见键的查找命中率，随帧重复访问。各阶段切换时仍未完成的请求属于右截尾样本。
- [API 探针](../../.e2e/tile_audit_probe.py) 只由夹具环境变量启用。响应 `X-Tile-Audit-Job` 关联相应 Job，合并的 Strip 批次有多个 Job ID。队列耗时以各 Job 首次进入 serve 至实际 worker 开始计，Open/窗口 I/O/拉伸/编码是**批次**累计，分别统计不同批次数。统计采样耗时可与内部读重叠。缺少阶段记录代表该路径未调用或缺少可关联样本，具体以表中说明为准。存在异常断开时浏览器可能没有响应头，单次关联不可用。
- `fetch_total_ms` 包含 API 和网络及浏览器回调调度的时间，服务端时间不可再累加。浏览器 Resource Timing 的 `requestStart - fetchStart` 是发出前合计；DevTools 精确 Queued/Stalled 拆分为 `unmeasured`。TTFB 为 `responseStart - requestStart`，Download 为 `responseEnd - responseStart`。只有 URL/开始时刻唯一匹配的记录纳入该统计。

### 浏览器与 API 同链路

下表单位 ms，单元格为 **P50 / P95 / Max**，使用最邻近秩。浏览器只选发出时为可见的 L0，Canvas draw 统计全部旁路及目标层调用。服务端队列按关联 Job，其他 worker 阶段按关联批次。有缓存命中的阶段缺席，统计只纳入实际调用。压力阶段约 8.0 秒，跨区域 150 次，每三次额外停 120 ms。空闲恢复是不同但相邻的 L0，控制了短时间闲置，未控制物理页缓存。

| 指标 | 初始 | 后台 60s 后 | 持续压力 | 压力后回看 | 刷新同进程 | 双格压力 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| L0 发出 / 完整 body | 4 / 4 | 4 / 4 | 516 / 182 | 4 / 4 | 4 / 4 | 26 / 11 |
| `tile_scheduler_wait_ms` | 1.20 / 1.60 / 1.60 | 0.30 / 0.70 / 0.70 | 0.40 / 0.90 / 1.20 | 0.30 / 0.60 / 0.60 | 0.50 / 0.90 / 0.90 | 0.90 / 13.80 / 148.50 |
| `fetch_total_ms` | 238.40 / 239.00 / 239.00 | 48.00 / 72.90 / 72.90 | 37.20 / 61.40 / 71.20 | 12.40 / 16.90 / 16.90 | 101.70 / 101.90 / 101.90 | 22.80 / 50.70 / 50.70 |
| Network 发出前合计 | 2.20 / 2.40 / 2.40 | 2.00 / 3.20 / 3.20 | 1.20 / 2.60 / 2.80 | 0.70 / 1.10 / 1.10 | 0.70 / 1.10 / 1.10 | 2.40 / 3.00 / 3.00 |
| Network TTFB | 21.50 / 37.70 / 37.70 | 42.80 / 67.60 / 67.60 | 34.10 / 58.40 / 64.70 | 10.30 / 15.10 / 15.10 | 10.30 / 15.20 / 15.20 | 18.60 / 42.40 / 42.40 |
| Network Download | 0.70 / 1.90 / 1.90 | 0.70 / 1.90 / 1.90 | 0.60 / 3.20 / 4.40 | 0.70 / 0.80 / 0.80 | 0.70 / 1.60 / 1.60 | 0.50 / 3.50 / 3.50 |
| `bitmap_decode_ms` | 3.60 / 3.70 / 3.70 | 0.90 / 1.80 / 1.80 | 1.10 / 1.50 / 2.30 | 1.10 / 1.10 / 1.10 | 1.70 / 2.40 / 2.40 | 1.00 / 2.90 / 2.90 |
| 解码完成到首次 draw | 7.30 / 8.10 / 8.10 | 2.50 / 97.60 / 97.60 | 0.90 / 5.70 / 8.90 | 1.70 / 6.00 / 6.00 | 5.40 / 6.50 / 6.50 | 2.60 / 59.50 / 59.50 |
| `render_ms` | 0 / 0.20 / 0.40 | 0 / 0.20 / 0.20 | 0 / 0.10 / 0.20 | 0 / 0 / 0 | 0 / 0.10 / 1.30 | 0 / 0.10 / 0.10 |
| `server_queue_ms` | 1.47 / 18.08 / 18.08 | 1.32 / 37.42 / 37.42 | 16.24 / 39.54 / 44.97 | 4.05 / 8.66 / 8.66 | 1.64 / 7.81 / 7.81 | 11.58 / 22.22 / 22.22 |
| 总 worker，含元数据与版本重验 | 16.33 / 18.44 / 18.44 | 26.73 / 39.50 / 39.50 | 14.40 / 17.97 / 20.74 | 4.16 / 4.92 / 4.92 | 4.96 / 7.25 / 7.25 | 6.47 / 18.02 / 18.02 |
| `dataset_open_ms` | 0.35 / 0.35 / 0.35，n=1 | 未调用 | 未调用 | 未调用 | 未调用 | 关联 L0 未调用 |
| Sparse Strip 窗口 | 7.89 / 8.52 / 8.52 | 11.43 / 23.26 / 23.26 | 6.64 / 8.16 / 12.28 | 304，未读 | 304，未读 | 6.90 / 7.44 / 7.44 |
| `rasterio_ms` | Strip 路径未调用 | 同左 | 同左 | 同左 | 同左 | 关联 L0 未调用 |
| `stretch_ms` | 0.92 / 1.01 / 1.01 | 0.98 / 1.15 / 1.15 | 1.50 / 2.06 / 2.40 | 304，未调用 | 304，未调用 | 0.82 / 1.70 / 1.70 |
| `png_encode_ms` | 1.75 / 1.79 / 1.79 | 1.87 / 2.15 / 2.15 | 2.71 / 3.39 / 3.71 | 304，未调用 | 304，未调用 | 1.68 / 3.27 / 3.27 |

| 状态峰值或阶段值 | 初始 | 后台恢复 | 持续压力 | 压力后 | 刷新 | 双格 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `visible_pending` / `prefetch_pending` | 0 / 11 | 0 / 6 | 7 / 16 | 0 / 12 | 0 / 11 | 5 / 16 |
| `active_requests` / `aborted_requests`（所有 LOD） | 6 / 0 | 6 / 0 | 6 / 477 | 4 / 0 | 6 / 0 | 6 / 50 |
| `oldest_pending_ms`，可见和预取合计 | 302.7 | 97.8 | 139.9 | 50.0 | 134.5 | 312.2 |
| `cache_hit_rate`，可见键 | 96.3% | 81.8% | 61.0% | 64.3% | 96.3% | 76.3% |
| `bitmap_cache_bytes` | 17,376,292 | 29,959,204 | 133,768,228 | 133,768,228 | 17,376,292 | 53,359,652 |
| `active_tile_requests` 峰值，已派发 Job 含合并成员 | 2 | 2 | 4 | 4 | 2 | 4 |
| `dataset_cache_size`，关联批次的处理线程 | 1 | 1 | 1 | 1 | 1 | 2 |

**异常样本。** Job 142（L0 6/13）调度 0.60 ms、Network TTFB 64.60 ms、下载 4.40 ms，后端队列 43.63 ms、整个双块批次 worker 17.08 ms，其中 Strip 读 6.60 ms，编码 3.64 ms。该样本的瓶颈明确在 worker 前。初始 Job 3（L0 47/48）浏览器 Fetch 到 Blob 为 239.00 ms，Resource Timing 总时间 23.10 ms，worker 18.44 ms。刷新时 Job 800 的对应值为 101.90 / 11.50 / 7.25 ms。差距在浏览器观察到的 Fetch Promise 完成之前，不能归给读盘，也不能仅凭这两张表归因到具体主线程活动。空闲恢复阶段观察到解码后至首次 draw 最长 97.60 ms，实际合成呈现与该帧等待原因 `unmeasured`。

浏览器压力停止回到缓存过的 ROI 时四个请求均获 304。服务端仍验证源版本，跳过窗口读取和 PNG 生成。清空夹具 Viewer 中打开的影像记录后，调度器字节和探针追踪的 Tile Bitmap 字节均回到 0。后端进程初始 RSS 约 73.5 MiB，首轮后 79.2 MiB，压力后 106.3 MiB，刷新后 106.4 MiB，Viewer 清理后 102.4 MiB。进程线程从 21 升至 25–26，Windows 总 handles 从 340 升至 366–370（包含非文件对象），PNG 达到 512 项上限，约 16 MiB，停止操作后 Job 回到 0。这个短窗口覆盖缓存填充与一次释放，实际 FD、长时 RSS 趋势、Swap、物理磁盘和 GPU 内存均为 `unmeasured`。

### 服务器同 URL 与真实窗口读对照

均为 P50 / P95 / Max，单位 ms。每个 HTTP 条件 12 次顺序请求。首次指 PNG LRU 未命中，含可能的冷统计；重复请求走 PNG LRU；条件请求带同一 ETag。物理冷读 `unmeasured`，全程未清操作系统缓存。

| 条件 | HTTP 总耗时 | TTFB | 队列 | 窗口读 |
| --- | ---: | ---: | ---: | ---: |
| Strip 首次，进程已运行 | 8.57 / 9.23 / 9.23 | 8.44 / 8.91 / 8.91 | 0.17 / 0.24 / 0.24 | Sparse 3.68 / 4.14 / 4.14 |
| Strip 重复，12/12 PNG hit | 2.82 / 3.80 / 3.80 | 2.71 / 3.69 / 3.69 | 0.18 / 0.23 / 0.23 | 未调用 |
| Strip 条件，12/12 304 | 2.78 / 3.11 / 3.11 | 2.77 / 3.10 / 3.10 | 0.18 / 0.26 / 0.26 | 未调用 |
| 同 URL 重启前，12/12 PNG hit | 3.63 / 4.88 / 4.88 | 3.47 / 4.30 / 4.30 | 0.22 / 0.27 / 0.27 | 未调用 |
| 同 URL 重启后首轮，0/12 PNG hit | 8.89 / 37.63 / 37.63 | 8.69 / 37.16 / 37.16 | 0.18 / 0.39 / 0.39 | Sparse 3.82 / 10.93 / 10.93 |
| 重启后立即重复，12/12 PNG hit | 3.11 / 4.06 / 4.06 | 2.91 / 3.86 / 3.86 | 0.19 / 0.67 / 0.67 | 未调用 |
| Tiled 首次，无压缩 512×512 block | 4.85 / 66.97 / 66.97 | 4.69 / 66.37 / 66.37 | 0.18 / 0.41 / 0.41 | GDAL 0.08 / 32.23 / 32.23，含统计采样 |
| Tiled 重复，12/12 PNG hit | 3.15 / 3.82 / 3.82 | 2.88 / 3.45 / 3.45 | 0.27 / 0.71 / 0.71 | 未调用 |
| Strip 无 JPG 竞争 | 8.66 / 10.21 / 10.21 | 8.44 / 10.05 / 10.05 | 0.18 / 0.22 / 0.22 | Sparse 3.68 / 4.26 / 4.26 |
| Strip 与 JPG 竞争 | 18.94 / 62.24 / 62.24 | 18.68 / 62.00 / 62.00 | 0.29 / 0.54 / 0.54 | Sparse 7.92 / 50.05 / 50.05 |

Strip 重启后唯一 Dataset Open 样本 0.37 ms，源统计最大 19.80 ms。Tiled 首轮唯一 Open 样本 0.47 ms，首批源统计 52.66 ms，内部的 RasterIO 已包含在表中的读时间内。另将固定中心 L0 直接交给现有 `read_window`，每轮先开新句柄并读 Info，计时阶段跳过 PNG 和源统计。Tiled 第一次、同句柄第二次分别为 **0.372 / 1.512 / 1.512** 和 **0.217 / 0.319 / 0.319**，Strip 为 **3.746 / 4.410 / 4.410** 和 **3.745 / 4.001 / 4.001**（各 n=12）。Tiled HTTP 后 GDAL 报告占用约 38.0 MiB，Strip 报告 0。该对照给出了新句柄下尚未读该块与同句柄热读的差异，无法量化 NTFS 页缓存或生产盘阵的物理读取。

### 实验覆盖

| 实验 | 本地结果 | 现场状态 |
| --- | --- | --- |
| E1 冷热 | 同 URL PNG 未命中、重复、ETag，另跑新句柄和同句柄窗口读 | 生产物理冷读 blocked |
| E2 空闲恢复 | 标签页实际为 hidden，60 秒后移动至相邻区域。4 个可见 L0 均完成，包含一次约 98 ms 的 decode 后等待。另用 1 秒 hidden→visible 检查 256px 小幅平移，可见键 100% Bitmap 命中，只派发 4 个预取。更长闲置和节流分型未测 | 小时级、盘阵唤醒 blocked |
| E3 持续操作 | 150 次跨区视口更新、约 8 秒，另做双格切换。另跑六段各 30 秒的局部拖动，总计 180 秒，观察长一点的固定工作集 | 小时级、同版本人工轨迹及内存斜率 blocked |
| E4 页面刷新 | 保留 PID 和 HTTP cache。热请求 304，后端仍运行，刷新不会重置后端缓存或 RSS。首次画面仍有浏览器侧回调差距 | 与生产长时退化的对照 blocked |
| E5 服务重启 | 只重启独立夹具，保留磁盘缓存目录与窗口集合。PNG 再填充，自身 RSS 与句柄回归初值附近，但首次查询更慢；无持续退化可供恢复 | 生产服务重启 blocked |
| E6 并发竞争 | 同源 div=4 JPEG 生成约 3.42 秒，11/12 请求采样时 HeavyWork 活跃。相邻行、相同宽度的首次 L0 中，主要增量落在 worker 内窗口读，队列低于 1 ms。CPU、NTFS 页缓存与实际 I/O 瓶颈分离为 unmeasured | MSS、真实 SR、盘阵及 NGINX blocked |
| E7 取消压力 | 浏览器真实 abort 与受控未结束解码、两个后端已启动断连测试，槽上限及恢复已验证 | 长时线上分布 blocked |
| E8 缓存压力 | 压测期有 277 个不同坐标或 LOD 成功解码，超出 128 张满幅预算对应的覆盖量，Bitmap 缓存峰值 127.6 MiB，清理后记录为零。合成小预算用例证明可见保护可超限 | 生产 GPU 和跨小时反复装卸 blocked |

生产归因时，先看交互后何时发出请求。未发出时查 `visible_pending`、槽位和取消中的解码。已发出但首字节慢时把服务器本地同 URL 的 TTFB 与公网或内网代理路径对照，再分队列、版本 stat、源统计与窗口读。响应结束后画面仍慢时，核对网络响应结束至 JS 回调、decode、首次 draw、渐显覆盖及实际合成时刻。

**180 秒补充观测。** 复用 [拖动审计](../../.e2e/audit-tile-drag.js)，单格与同步双格分别用 200、800、1600 px/s 拖动。六段画布更新间隔 P95 依次为 28.4、27.5、28.3、28.7、27.7、26.3 ms，位移断言均通过。每段 Tile 请求 0–19，主要覆盖浏览器热工作集，不能据此评价持续冷 Tile 吞吐。随后两轮各切换 18 个原生区域再清理，追踪到 Tile Bitmap 均归零，预览输入和预览 Canvas 归零，常驻视口 Canvas 约 3.22 MiB。两轮清理后 Renderer RSS 约 337.5/348.6 MiB，JS Heap 约 5.67/5.81 MiB，API RSS 约 90.35/90.35 MiB。GPU 进程 RSS 在最初清理后约 183.3 MiB，两轮后约 263.3/274.9 MiB。它是进程工作集，实际 GPU 显存和各分配所有者为 `unmeasured`。两轮不足以区分浏览器复用、延迟回收和持续增长，列入现场同负载多轮观测。

## 4. 根因排序

严重度按对可见瓦片的潜在影响排序；“已确认”仅指表中复现的机制。

| 顺序 | 证据与触发条件 | 影响与最小修复 | 回归风险 |
| --- | --- | --- | --- |
| **1 · P0 · 已确认，压力下已测** | 两个已经分配 worker 的旧可见 L0 同时断开时，新的可见 L0 仍在后端队列。受控测试锁住两个旧 render、观察两个 499，再放行验证队列回空。真实合成 Strip 压测尾部也落在 worker 前排队与 Strip 读；各自贡献可从 Job ID 查询。 | 影响快速平移、缩放、离开影像后的当前 L0。下一轮先给批次传递可跨线程读取的消费者状态，在已验证输入和真正读窗口之间、合并读之后及每个成员编码前跳过无消费者工作；先保持已进入的底层读原样完成。 | 共享 Job 可在取消后被新消费者加入，需要原子确认或重新入队。避免丢失同键活请求、破坏 Strip 合并、省略版本校验或使 Future 悬挂。 |
| **2 · P0 · 调度问题已确认，生产频率未测** | 注入延迟 Bitmap 时取消后 30 秒仍占调度槽，Promise 结束才补发，迟到 Bitmap 正确 close。Fetch 没有独立 deadline，停在同一视口也不会自动 abort。卸载会发 abort，pending/Controller 和回调仍等结算，无永久记录的证据。合成跑的短 decode 无法触发长期饥饿。 | 满六槽时可见 Tile 甚至尚未 fetch。先在测试开关下引入基于现场尾部校准的 fetch/body deadline，并给取消后的解码定义明确的软退休与硬上限，独立追踪此阶段和 close。 | 过早回收逻辑槽会放大真实在途数和解码内存，放宽重试会放大后端争用。按 stage 限额并把 timeout、abort、error 分开。 |
| **3 · P0 · 资产过期已确认，生产触发待核** | 资产 TTL 默认 86400 秒，可配置且最低 300 秒。元数据过期返回 410，清理后可变 404；时钟注入验证有效 ETag 和已缓存 PNG 仍返回 410。缓存中的 Bitmap 可继续画，只有新访问失败。409 另对应源或显示规则变更。 | 被误感知为挂机后逐渐加载失败，尤其在小幅移动时新旧 Tile 混合。比对错误码与资产创建时刻后，复用现有资产解析，针对确认仍可访问的源做 single-flight 重解析并整体更换 TileSource。 | 保持源身份、权限、上传资产回退行为，限制重解析次数，避免定时续期污染生命周期。 |
| **4 · P1 · 源键冲突已确认，实际双格入口待核** | [调度器](../../frontend/src/lib/tileScheduler.ts#L93) 用 `asset.id` 存当前源，却用带 display 的 `source.key` 判定结果。最小测试用相同 asset.id、两个显示键，前一键结果 close 后立即重发。一般双格要两个不同记录，现场同 ID 变体是否能同时进入仍需验证。 | 共享缓存的两侧变体，或打开记录间复用同一资产 ID 时，可造成一侧空洞、重复网络及编码前重验证。按完整活动源键校验存活，保留稳定源版本和按完整 Tile Key 去重。 | 源失效后必须清理旧变体。对同显示模式的双格仍只读一次，不能把旧身份混进新源。 |
| **5 · P1 · 优先级缺口已确认** | 单元测试先启动 L1 预取并提升为可见。同键请求继续带 prefetch 优先级，只有 L0 提升时会中止重派。磁盘/编码占用时，可见的粗层或 JPEG 接管可能延后；新派发的可见项仍优先于预取。 | 先采集非 L0 提升等待分布。若进入用户尾部，给已排队共享 Job 提升优先级，或精确取消并重派未启动预取，不改 LOD 规则。 | 客户端重派可能重复已经进入 RasterIO 的工作，影响旁路预览与 P2 首屏。 |
| **6 · P1 · 冷读或共享 I/O 疑似** | 真实源的布局、物理盘、后台重叠未测。短后台恢复未复现持续变慢，Strip L0 有每行读，冷统计共享 Future 可占另一个 worker；跨源、边车变化或上传源可导致重开。HTTP 304 热态也要读元数据。 | 分开查 metadata/stat 时间、stats wait、Sparse/GDAL 读、NGINX 与客户端。等生产时序能归因再评估缓存失效或读路径的最小改动。 | TTL 化 stat 会返回旧源，改读策略可能改变 DN/边缘或扩大 I/O；须用相同版本与像素校验。 |
| **7 · P2 · Bitmap 严格上限例外已确认，持续泄漏未证实** | RGBA 按各 Bitmap 尺寸 ×4 估算，未包含浏览器内部对齐、GPU 副本、当次解码或 Canvas 背板。LRU 保护可见及 fallback，缩小预算的实验可超配，需求收缩后淘汰并 close。默认预算下的本地压力另见实测。 | 下一轮用分开的逻辑字节与实际进程指标验证。只有现场发现超配才考虑给过渡 fallback 或 admission 加预算；保留首屏与双格连续性。 | 淘汰仍绘制的 Bitmap 会白屏或破坏渐显；擅自扩大预算可能增加 GC 或 GPU 压力。 |

已排除的**实现解释**包括 Tile 直接与 JPG/MSS 共用 HeavyWork 单槽、API async handler 直接执行正常 GDAL/PNG 以及应用全局锁覆盖整个 I/O/编码。服务端有界缓存和每线程句柄上限、正常完成的调度槽释放及迟到 Bitmap close 均有实现与测试支持。生产重试风暴、操作系统或浏览器进程级泄漏、GDAL 内部争用、代理排队和盘阵唤醒仍需对应现场观测。

## 5. 下一轮实施顺序

1. 先用同景、同 ROI、同版客户端拿到生产慢样本及正常对照。把浏览器 waterfall、请求状态码、资产年龄、前端队列、后台重叠与真实块布局对齐。隔离夹具已有 Job/批次计时，现场端点若需加计时，沿用这些阶段，默认关闭，输出每批次的关联 ID 和明确的取样规则。生产已运行服务以只读观测为主。
2. 若现场慢样本主要为废弃任务占 slot，先实现启动后分阶段协作取消，使用后端受控双旧 Job 测试验收。保留完整版本校验、队列公平、活消费者、Tile 输出及重验证。源键冲突若能通过现有 Viewer 路径进入，修正活动源集合即可，测试同时覆盖同资产同显示去重和不同显示两侧出图。
3. 没有发出请求的异常样本优先做前端 deadline 与解码退休，基于现场 healthy P95/极端尾部选阈值并在受控故障中验证。出现 410/清理后的 404 时单独修复重新解析入口；出现非 L0 优先级饥饿时修复提升。对应 characterization test 改为恢复后断言。
4. 仅当真实样本显示仍由窗口 I/O、元数据或后台竞争主导，才触碰这些路径。每次只改一个因素并重跑同轨迹。以 [Tile DN 和采样测试](../../backend/tests/test_image_tiles.py) 与 [Viewer 首屏用例](../../frontend/src/stores/__tests__/tileFirstPaint.test.ts) 检查 DN、边缘网格、LOD、Stretch、JPEG 接管及双格。

## 6. 验收基准

本地阈值用于同机同夹具对照。生产延迟承诺待现场健康样本和业务目标确定。上线比较应固定同一影像版本、ROI、两侧尺寸/DPR、显示模式、访问轨迹、前后台状态与负载，并按 PNG miss、PNG hit、304 和错误分别统计。初始、刷新、60 秒恢复只有四个前景完成样本，P95 实际为最大值，重复配对轨迹后再作为门槛。

| 验收面 | 判据 |
| --- | --- |
| 两类退化区分 | 在投诉实际闲置时长下运行 E2，比较恢复第一轮和随后同条件轮次。E3 连续运行至少覆盖现场出现问题的时长，按等长且等负载窗口比较早晚 P95。两者均记录首个有效 L0 和最后一个可见 L0 完成，分开记录 GPU 实际呈现或标记 unmeasured。刷新与安全重启轮使用同样的 ROI 和缓存状态标签 |
| 压力延迟收益 | 同机重复 150 步轨迹，对照当前 `server_queue_ms` P95 39.54 ms / Max 44.97 ms、Network TTFB P95 58.40 ms 和 Fetch P95 61.40 ms。只有同条件重复结果能证明改动收益，报告被取消和未派发的样本数、可见完整覆盖时间以及尾部，防止只通过丢掉慢请求来降低 P95 |
| 静止热路径 | 同机同 URL 的 PNG hit 和 304 P95 分别对照 3.80 / 3.11 ms，缓存命中时仍不得读取像素或编码。压力停止后回看的 Fetch P95 以 16.90 ms 作为本地恢复对照。报告健康基线重复跑的波动，再判断延迟是否回到其范围 |
| 取消、失败与过期 | 正常逻辑在途 ≤6，后端最多并行两个执行批次。异常测试中两个旧请求取消后，第三个请求在底层允许的最早检查点进入执行，独立记录已进入不可中断读的剩余时长。超时和错误后无永久 backlog。旧 Bitmap 释放且不会更新当前画面；源切换、410 恢复与 409 版本变化均有界 |
| 缓存和资源 | 以现有 128 MiB Bitmap 预算（观测峰值约 127.6 MiB）、32 MiB/512 项 PNG、每线程两个 Dataset 源条目和配置池大小核对。若仍允许 pin 例外，记录超出额及回落时刻。清理后 Tile Bitmap 计数/字节归零。固定工作集充分预热后比较多个等长窗口，RSS、线程、FD/handles、GPU 资源需在测量波动范围内趋稳。所有操作结束后队列排空，监测 Swap 和 I/O Wait 的时间相关性 |
| 业务一致性 | 同一版本请求无异常重复，双格两个显示均能完整绘制，按现有规则优先可见项。L0/边缘 DN 与请求坐标、LOD、Stretch、PNG 像素、ETag、JPEG 渐显和双格交互通过现有测试及本地浏览器复跑 |

## 7. 复跑与现场采集

本地使用已有合成夹具。若测试输入不存在，可按 [BigTIFF 审计的生成方法](bigtiff-performance-audit.md) 准备。脚本只需要其 Windows 或 Linux 实际可读路径。本轮留存 JSON 位于 gitignore 的 `.e2e/fixtures/`，其中 `tile-longrun-verified.json` 对应主实验，`tile-longrun-before-restart.json`、`tile-longrun-after-restart.json` 和 `tile-longrun-tiled.json` 对应 HTTP 对照，`tile-longrun-small-pan.json` 对应 `TILE_AUDIT_SMALL_PAN=1` 的小幅平移，`raster-audit-results/tile-longrun-lifecycle.json` 对应 180 秒拖动和循环。主实验 JSON 中包含阶段样本、Job ID、原始毫秒数及快照。

以下三行各在独立终端执行，Linux 示例从仓库根目录起步。Python 使用装有 API 依赖、GDAL 和 psutil 的解释器。替换 Chrome 路径。若测试重启，保留第一行创建的临时缓存目录，用同一目录重新启动隔离夹具。Tiled HTTP 对照把源换成 `tiled.tif`，将浏览器脚本以 `TILE_AUDIT_HTTP_ONLY=1` 运行。仅合成夹具开启 JPG 竞争选项。

```bash
SR_E2E_TILE_AUDIT=1 SR_E2E_IMAGE_CACHE="$(mktemp -d)" SR_E2E_TILE_SOURCE="$PWD/.e2e/fixtures/raster-audit/strip.tif" python .e2e/serve-image-open-api.py
node .e2e/serve-local-load.mjs
CHROME_PATH=/path/to/chrome TILE_AUDIT_IDLE_MS=60000 TILE_AUDIT_CYCLES=150 TILE_AUDIT_SPLIT=1 TILE_AUDIT_PREVIEW=1 TILE_AUDIT_OUT=.e2e/fixtures/tile-longrun-verified.json node .e2e/audit-tile-longrun.js
```

180 秒拖动和两轮资源循环使用同一套夹具服务，在另一轮串行运行。

```bash
CHROME_PATH=/path/to/chrome AUDIT_SECONDS=30 AUDIT_MODES=native,split AUDIT_LIFECYCLE=2 AUDIT_PYTHON=python AUDIT_TAG=tile-longrun-lifecycle node .e2e/audit-tile-drag.js
```

专项测试各为单行命令。前端命令从 `frontend/` 执行，后端命令从仓库根目录执行。

```bash
npm exec -- vitest run src/lib/__tests__/tileViewer.test.ts src/lib/__tests__/tileLongrunAudit.test.ts src/stores/__tests__/tileFirstPaint.test.ts
python -m pytest backend/tests/test_image_tiles.py backend/tests/test_image_open.py -q
```

本轮前端 20 项、后端 63 项及 `vue-tsc --noEmit` 均通过。

以下只读命令从真机服务主机运行。替换直连 Tile 地址及 TIFF 文件名，直连请求使用同一个已解析资产、请求 URL 和缓存验证条件。浏览器保留 Network waterfall、响应状态与操作时点。现场采样记录服务主机与浏览器时间、资产创建年龄、前后台及双格状态、部署协议、挂载设备类型，同时用已有 `raster_work`、`image_preview` 日志标记重任务重叠。采生产长时间样本时保持现有服务和缓存。

```bash
curl -sS --max-time 30 -o /dev/null -w 'http=%{http_code} connect=%{time_connect} ttfb=%{time_starttransfer} total=%{time_total} bytes=%{size_download}\n' 'http://127.0.0.1:8000/api/image-open/assets/ASSET_ID/tiles/0/X/Y?band=1&display=equal'
python -c "import sys; from osgeo import gdal; d=gdal.Open(sys.argv[1]); b=d.GetRasterBand(1); print(gdal.VersionInfo('RELEASE_NAME'),d.RasterXSize,d.RasterYSize,gdal.GetDataTypeName(b.DataType),b.GetBlockSize(),d.GetMetadata('IMAGE_STRUCTURE'),[(b.GetOverview(i).XSize,b.GetOverview(i).YSize) for i in range(b.GetOverviewCount())])" '/path/to/source.tif'
pid=$(systemctl show -p MainPID --value sr-api) && date -Is && sed -n '/^VmRSS:/p; /^VmSwap:/p; /^Threads:/p' "/proc/$pid/status" && ls -U "/proc/$pid/fd" | wc -l
iostat -xz 1 60
```

单独复测指定只读 TIFF 的窗口时，可交替对同一窗口重开和复用句柄。以下命令先取 Info，再测 12 对窗口，请把坐标设为症状 ROI 左上且确保在源范围内。输出首次及同句柄重复的 P50/P95/Max，保持系统页缓存现状。

```bash
python -c "import sys,math; from time import perf_counter as now; from backend.services.raster_window import RasterWindowReader,raster_revision; r=RasterWindowReader(); p=sys.argv[1]; v=raster_revision(p); read=lambda:r.read_window(p,int(sys.argv[2]),int(sys.argv[3]),512,512,band=1,revision=v,grid_step=1); timed=lambda:(lambda t:(read(),1000*(now()-t))[1])(now()); a=[(r.release(p),r.info(p,1,revision=v),timed(),timed())[2:] for _ in range(12)]; print([[round(sorted(c)[math.ceil(len(c)*q)-1],3) for q in (.5,.95,1)] for c in zip(*a)])" '/path/to/source.tif' 24576 24576
```
