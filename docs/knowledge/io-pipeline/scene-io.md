# 链路 B：盘阵场景到画布

> 日期：2026-09-23 · 状态：草稿（对照当日 `backend/api/app.py`、`services/preview_jpg.py`、`api/paths.py`）
>
> **目标读者**：要改场景检索、路径反推、预览预览生成或缓存规则的人。
> **一句话摘要**：盘阵上的原始 TIF 不进浏览器；服务端就地生成一张降采样的灰度 JPEG，
> 浏览器读那张 JPEG。缓存在不在、还合不合当前规则，由写在 JPEG 注释里的规则签名决定。
>
> **细节不在本文件重复**：预览生成的采样公式、拉伸对齐、缓存失效的逐条理由见
> [preview-bake-pipeline.md](../preview-bake-pipeline.md)。本文只讲**链路上谁调谁**。

---

## 1. 为什么这条链路是这个形状

浏览器有两项硬上限：单次 `ArrayBuffer` 分配约 2GB，Canvas 面积上限 16384²。
盘阵上的真实场景是 GB 级、两万四千像素级，像素数据本身与转 RGBA 后的体积都超出上限，
所以浏览器侧不存在「整幅解码」这个选项。

历史方案「浏览器 + nginx Range 按需读 TIF 字节」已废弃。现在盘阵路径完全不碰原始 TIF 字节。

---

## 2. 三个入口，一个端点族

```mermaid
flowchart TD
  E1["场景库检索 → 点「打开」"] --> ROW["场景行 row"]
  E2["路径栏：粘场景目录或单张 .tif"] --> RES["POST /api/scenes/resolve"]
  E3["拖本机文件进查看器"] --> LINK["POST /api/scenes/resolve<br/>裸文件名 + 字节数"]
  RES --> ROW
  LINK --> ROW
  ROW --> JPG["取预览字节<br/>见 §5"]
```

三条入口的差别只在 **row 从哪来**，之后的取字节与显示完全共用。

### 2.1 检索是唯一会列举目录的端点

`GET /api/scenes` 对 `SR_SCENES_ROOT` 递归列举，用白名单筛出场景：
文件所在目录须含 `<目录名>_meta.xml`，且文件名是 `<目录名>.<ext>` 或 `PAN.<ext>`。

**准确口径**：仓库里「后端禁止扫盘」这条约束指的是**请求路径上不得列举目录**，
`resolve` / `preview` / `siblings` 由测试钉住（把 `rglob` / `glob` / `iterdir` /
`listdir` / `scandir` / `walk` 打成 `AssertionError`）。检索端点本身当然要列举——
它就是干这个的。`current-question.md` §5 把这条写成了全局约束，读时按本段口径理解。

白名单的代价是明确的：没有那份 `_meta.xml` 的目录整个不显示。

### 2.2 resolve 不提候选路径

```mermaid
flowchart TD
  B{"请求体"} -->|"name 与可选 date"| INF["infer_scene_paths<br/>反推候选目录"]
  B -->|"path"| NORM["to_posix_array_path 归一<br/>加白名单校验"]
  NORM --> KIND{"路径是什么"}
  KIND -->|"目录"| DIR["按场景目录处理"]
  KIND -->|".tif / .tiff"| BARE["按裸文件处理"]
  KIND -->|"其它"| E400["400"]
  INF --> DIR
  DIR --> HIT{"候选里有没有合法场景目录"}
  HIT -->|"都没有"| E404["404，逐个列出候选与原因"]
  HIT -->|"命中"| DIMS{"读得到 W / H"}
  BARE --> DIMS
  DIMS -->|"否"| E422["422：前端开图需要 W / H"]
  DIMS -->|"是"| OK["200：row + resolved"]
```

两条纪律：

- **命名规则的唯一真源在后端** `pathguard.py`。前端不实现那套正则，只发裸文件名或整条路径。
- **反推失败不静默换路径**。全部候选都不中才 404，并把每个候选落空的原因写进 `detail`
  ——是缺 `_meta.xml`、还是目录里没有输入影像、还是粘错了层，分别说清。

`resolved` 里带 `sr_capable`：目录分支恒为真；裸 `.tif` 分支只有在父目录恰好是合法
场景目录、且该目录的输入影像就是这个文件时才为真。前端据它决定「提交 SR」是否可用。

### 2.3 拖入的指纹是两个

拖进来的不是目录而是文件，所以要先认它属于哪个场景。判据是**文件名 + 字节数**两项：
只比字节数的话，用户拖进来的可能是一张不是 SR 实际会读的影像，之后画的掩码坐标
会整片落在别的图上。拖 `.jpg` 时比的对象不同（显示件与输入 TIF 是两份产物，字节数必然不等），
规则见 [api-contract.md](../../planning/api-contract.md) §3.5。

---

## 3. 预览生成与缓存

```mermaid
flowchart TD
  S["ensure_preview_jpg"] --> M{"产物存在<br/>且不比源旧"}
  M -->|"否"| EDGE["算目标尺寸"]
  M -->|"是"| STAMP{"规则签名等于当前规则"}
  STAMP -->|"是"| HIT["复用，不重生成"]
  STAMP -->|"否"| EDGE
  EDGE --> LAY{"布局是<br/>无压缩+条带+单波段"}
  LAY -->|"是"| SP["稀疏采样：只 seek 采样行"]
  LAY -->|"否"| SMALL{"像素数够小"}
  SMALL -->|"是"| PIL["Pillow 整图解码"]
  SMALL -->|"否"| E422["422"]
  SP --> EQ["直方图均衡"]
  PIL --> EQ
  EQ --> ENC["写 JPEG，注释段带规则签名"]
  ENC --> ATOMIC["临时文件 → os.replace"]
```

**命中要两条同时成立**：产物不比源旧，且注释里的规则签名等于当前规则。
只判修改时间会在换规则后失效——升级前生成的图修改时间就是比源新，只看时间会把它
永久判为有效，用户看不到任何变化。

规则签名形如 `srprev:v3:div4+equal:q85`，覆盖尺寸档位、拉伸规则、JPEG 质量三者。
改其中任何一项都要 bump 对应部分，否则旧缓存不会失效。

### 落点

预览的**文件名全平台只有一条**：`<源 stem>_preview.jpg`。目录有三种情形：

| 场景 | 目录 | 说明 |
|---|---|---|
| 库内 | 源同目录；配了 `SR_PREVIEWS_ROOT` 则搬进镜像树 | 镜像树必须在 `SR_SCENES_ROOT` 之下，否则 nginx 单根 alias 覆盖不到 |
| 库外（粘路径、裸 tif） | 源同目录 | 不走静态 URL，不需要在 URL 层面可映射 |
| 拖入 | 源同目录，**不吃** `SR_PREVIEWS_ROOT` | 要的是「生成一次长期可用」 |

三条链统一文件名之前，同一份栅格会生成出两份落点。改名后，每条链在处理到那份栅格时
顺手删掉旧的 `<stem>.preview.jpg`。

源文件本身就是 `.jpg` 时（盘阵里的显示件）不预览生成：缓存标志恒真，档位恒为空，
静态 URL 直接指向源文件。

---

## 4. 缓存状态与档位

```mermaid
stateDiagram-v2
  [*] --> 无缓存
  无缓存 --> 已生成: 首次请求触发生成预览
  已生成 --> 档位不符: 用户把档位从 N 改到 M
  档位不符 --> 已生成: 惰性重生成成 M
  已生成 --> 无缓存: 场景库「清除缓存」
  已生成 --> 已失效: 升级改规则签名版本
  已失效 --> 已生成: 下次打开时惰性重生成
  无缓存 --> 已生成: 后台急生成（仅 SR 产物）
```

两个容易判错的点：

- **`hasPreview` 为真不等于当前档位就对**。它只说明盘上有一份缓存。判据是
  「缓存存在 **且** 其档位等于当前档位」；档位读不出来（旧格式戳）同样按不符处理，
  代价只是一次惰性重生成。
- **档位必须读盘上那份 JPEG 的注释**，不能靠前端记住自己选了哪档。前端记住的只是
  本次会话的选择，换台机器或别人先生成过，记忆就是错的。

带下划线的落点还有一条副作用：它不在场景检索的白名单里，所以不会把预览件自己
收成一行场景。

---

## 5. 取字节的三条路

```mermaid
sequenceDiagram
  participant FE as 浏览器
  participant NG as nginx
  participant API as sr-api
  participant DISK as 盘阵

  FE->>API: POST /api/scenes/resolve
  API->>DISK: 只 stat 点名的路径
  API-->>FE: row 含 id W H hasPreview previewDiv jpgUrl

  alt 缓存缺失或档位不符
    FE->>API: GET /api/scenes/id/preview?div=N
    API->>DISK: 预览生成并原子落盘
    API-->>FE: JPEG 字节
  end

  alt 有静态 URL
    FE->>NG: GET /disk-array/..._preview.jpg?div=N
    NG->>DISK: 直接读文件
    NG-->>FE: JPEG 字节
  end

  FE->>FE: decodeJpgToCanvas → getImageData
```

| 情形 | 走哪条 | 为什么 |
|---|---|---|
| 库外（粘路径 / 裸 tif） | `/api/scenes/{id}/preview` 回字节 | 没有可映射成静态 URL 的位置 |
| 库内、缓存已就绪 | nginx 静态 URL | 由 nginx 原生缓存承担重复请求，不过后端进程 |
| 库内、缓存未就绪 | 先打一次 `/preview` 把它生成出来，再取静态 URL | nginx 不会去触发后端生成 |
| 拖入链 | `/api/scenes/{id}/preview-drop` 回字节 | 响应带 `Cache-Control: no-store` |

档位变化靠前端在静态 URL 上拼 `?div=N` 击穿 nginx 的 1 小时 `max-age`：
查询串变了，浏览器拿不到旧档位那张。

前端另有一层**按字节封顶的 LRU 缓存**（`lib/blobCache.ts`），键是
`场景 id | 档位 | jpg`。缓存的是压缩态 blob 而不是解码后的位图——位图一条就是几百 MB，
而已经在清单里的图，像素本来就常驻在记录里。清除服务端缓存时必须同步丢掉本地这一份，
否则同一会话里再打开会直接命中旧字节，用户以为清除没生效。

**掩码与 ROI 的坐标换算走场景行的 `W` / `H`**（源影像尺寸），不是 JPEG 的像素尺寸。
所以换档位重生成不影响掩码落点。

---

## 6. 另外两个只读与删除端点

| 端点 | 做什么 | 关键约束 |
|---|---|---|
| `GET /api/scenes/{id}/siblings` | 回报这个场景的三类图：输入影像 / 本轮产物 / NOSR | 纯只读：固定候选名的 `is_file()`，永不预览生成、永不写盘、永不列举目录 |
| `POST /api/scenes/clear-preview` | 清除预览缓存 | 唯一会删盘阵文件的端点 |

`siblings` 的 `suffix` 取值顺序是「用户断言 → 最近一条已完成任务的参数 → 配置缺省」，
并把**实际用了哪一个**如实回报——「按配置猜的名字」与「真跑过的名字」看起来一样，
不标出来就分不清。

`clear-preview` 返回 200 只代表请求被受理，逐条结论在 `results` 里：
`nothing`（本来就没有）/ `skipped`（不能清，带原因）/ `failed`（删不掉，带原因）
都是合法结局。**同一个场景的两行只清一次是设计**：`<目录名>.tif` 与 `PAN.tif`
指向同一个目录，按父目录归并后逐目录处理。

删除功能依赖 `nginx` 对盘阵目录的 `unlink` 权限，这一条真机尚未验证；
无权时该功能只逐条报失败，不删任何文件。

---

## 7. 后台的三个循环

它们不在任何请求路径上，由 lifespan 起：

| 循环 | 周期 | 做什么 |
|---|---|---|
| 队列状态校准 | `SR_QUEUE_POLL_SEC`，默认 2 秒 | 读每个未终结作业的终态并广播 |
| 临时预览桶清扫 | 启动先清一次，之后每本地 0 点 | 删过期的兜底缓存桶 |
| 产物预览急生成 | 同队列周期 | 每轮生成**一件**已完成的 SR 产物预览 |

急生成那条受 `SR_PRODUCT_PREVIEW_DIV` 控制（`0` = 关），并受
`SR_PRODUCT_PREVIEW_MAX_AGE_SEC` 的年龄窗口约束——那是升级当天不把历史已完成行
全部重生成一遍的唯一屏障。每轮只生成一件是有意的：生成一份大产物峰值内存几百 MB、
要把整个文件读一遍，并发会把内存与盘阵带宽一起乘上去。

---

## 8. 易判错点

- **`jpgUrl` 有值不等于缓存已存在**。库内的行给的是「缓存该在的位置」，
  判「这次会不会触发生成预览」要看缓存标志与档位，不是 URL 是否为空。
- **`W` / `H` 是源影像尺寸，不是 JPEG 尺寸**。两者差一个档位倍数，不是 bug。
- **改预览生成规则不需要清理盘上的旧缓存**。旧图没有新戳，首次打开时会被判失效并原地重生成，
  是惰性的，不是一次性全量。
- **库外与拖入两条链的落点同名**，差别只在目录，别按文件名区分它们。
- **检索的白名单是「有 `_meta.xml`」**。看不到某个目录时先查这份 xml，不要先怀疑路径。

## 9. MSS 水体与 PAN 网格匹配

- 在 Viewer 的生产场景 PAN/NOSR 上点「MSS 水体」。
  `POST /api/scenes/{scene_id}/mss-water` 返回 `ready`（带源版本、产物 ID、阈值和对齐状态），
  或 `unavailable`（带原因码与说明）。失败不会返回占位掩膜，也不写原 TIFF 或进入检测、修复、审核链路。
- 全生产名仅替换末尾产品段：按已有场景模板及成像日/次日查找，兼容平铺同级及 PAN/MSS 段级目录。
  只试 `<完整 MSS 名>.tif[f]` / `MSS.tif[f]` 和同一目录的 `<完整 MSS 名>_meta.xml`；精确命中多份则拒绝。
- 当前元数据契约：唯一的 `SensorID` 与场景传感器一致；若声明 `SatelliteID`，也必须一致。
  若声明 `SceneID` / `ProductType`，则分别必须与完整 MSS 场景名、`MSS` 一致；冲突或重复声明直接拒绝。
  缺少这两个字段仍可按文件名生成辅助预览，但与字段吻合一样，都不构成执行级身份凭证。
  XML 根、`ProductInfo` 或 `ProcessInfo` 内须有显式的逗号分隔 `BandOrder` / `BandNames`，
  确认第 2/4 波段为 Green/NIR。`ProcessInfo` 中的 `AbsCalibrationGain` / `AbsCalibrationBias`
  须各含四个有限数，Gain 为正。盘阵 XML 若没有显式波段定义，P0 不猜顺序，需先核对真实样本再扩展元数据契约。
- 在 MSS 原始网格逐行读取四波段无压缩条带 TIFF（像素交织或波段分离）；支持 8/16 位整数和 32 位浮点。
  先按 `DN × Gain + Bias` 定标，再以浮点计算 NDWI。Profile `mss-ndwi-reference` 的默认阈值是 0.3，
  可由 `SR_MSS_WATER_THRESHOLD` 配置（有限、[-1, 1]）；它是待标定参考值，不是经真机验证的分类标准。
  负定标值标为无效，不截断为零；发现内嵌 GDAL 联合或逐波段 NoData 声明时返回 `unavailable`，
  暂不推断其有效像素。二值判断用已量化的 float32 NDWI 与原 Profile 阈值比较，与导出栅格可复算。
- `GET /api/scenes/{scene_id}/mss-water/{id}/{asset}` 只提供当前源版本的产物：
  `ndwi.tif`（float32，NaN 为无效）、`water.tif`（0 陆地 / 1 水体 / 255 无效）、
  `valid.tif`（0 无效 / 1 有效）与 `metadata.json`（输入版本、波段、系数、阈值、算法版本等）。
  产物保留内嵌空间标签，不补造坐标，也不应用或复制外部 RPC；压缩/分块、外置有效性掩膜、
  PAM XML 和世界文件暂不支持，提示会列出触发拦截的文件名。
- Viewer 接口使用 GDAL 按内嵌 CRS 和仿射变换做分块最近邻映射。下载的 `pan-water.tif`
  使用 PAN 原始宽高、CRS 与仿射变换。有效区为 0 陆地或 1 水体，255 为 NoData，包含 MSS 覆盖外区域。
  `metadata.json` 记录输入版本、两侧网格与重采样方式。
- 服务端可设置 `SR_PAN_WATER_SHORELINE_RADIUS`（0–16 个 PAN 像素，默认 0）。
  正值生成单独的 `pan-shoreline.tif`，用方形邻域扩展水体并保留 NoData。
- Viewer 在显示源版本和原始尺寸匹配时叠加最长边 1024 像素的半透明预览，蓝色表示水体，棕灰表示无效。
  PAN 和 MSS 各有一份同景整景 RPC 文本、可选 WGS 84 `.prj`，且无冲突空间参考时，可生成 RPC 叠加预览。
  预览以 PAN RPC 的 `HEIGHT_OFF` 作为固定假设高程，近原像素缩放时按视口读取原像素窗口。
  「仅修复水面」的自动绘制无需差异分析，直接读取整景 PAN 像素网格上的 MSS 水体分类。
  P0 起整景直出不再做岸线内缩：按行生成精确水域选区，一次写入、一次撤销，导出仍是 `water_rows`。
  整景选区按 4 邻域连通分量过滤，小于 2400 px 的水塘与碎斑不进入掩码。
  Viewer 的「仅修复水面」统一走这条整景行选区，勾选候选不改变水体范围；API 仍保留候选水域矢量裁剪（按面积与轮廓校验，最多保留面积最大的 256 个区域），供其他调用方使用。
  空间参考无法核验或缺少 GDAL 时，显示原因和 MSS 原生预览。
- 「仅修复地物」的 Viewer 自动绘制（含单区快捷添加）使用 PAN 原始像素网格上的可信陆地分类。
  MSS 水体预览或执行 Profile 标记为水体的像素均排除，同时保护岸线、NoData 和不确定区。自动绘制在审批及写入选区前复核陆地证据版本。
  Agent 自动修复默认水陆都修，不启用 MSS 可信陆地校验；`mss-land.v3` 证据只用于显式要求可信陆地的自动绘制或计划。
- API 进程需安装部署依赖 `tifffile`，PAN 映射复用 Tile API 的 GDAL（≥ 3.4.1，需匹配 NumPy）。
  分析按需走后台栅格队列，产物原子发布到
  `SR_MSS_WATER_DIR`（缺省为数据库所在目录下 `mss_water/`），按源版本与 Profile 保存；旧版本目录暂由运维清理。
