# sr_agent_platform 离线部署（阶段2 前端 + 阶段4 盘阵场景 API + 阶段5 平台 API）

PAN 局部修复部署契约见 [pan_repair_contract.md](../docs/sr_code/pan_repair_contract.md)。
后端更新包包含 `backend/` 与 `SR_code/variants/` 下的 SR 适配器、校验器及四个共享模块（`repair_samples.py`、`repair_tuning.py`、`repair_effect_metrics.py`、`repair_quality.py`）。重新打包后，用同版本部署脚本执行 `--check`；旧包缺少这些模块时应重新生成。
适配层使用生产 SR Python 的 GDAL/NumPy，从完整生产名 `_NOSR.tif` 计算，旧 PAN 保留为 `PAN_old_latest.tif`，新结果发布为 `PAN.tif`。

> 产物自包含、全离线，无任何 CDN/外网依赖。本包 = `dist/`（前端产物）+ `nginx.conf`
> + `backend/`（FastAPI 平台 API）+ `sr-api.service`（systemd）+ `requirements-api.txt`
> + 本说明。开发机（Windows，外网）打包 → 拷到内网机（CentOS7）解压 → nginx + FastAPI 托管。

阶段4 数据路径（09-02 决策）：浏览器**不再读盘阵原始 TIF**。盘阵场景由后端懒生成
「稀疏采样 + 直方图均衡拉伸」的灰度 JPG，nginx 整块静态直出；检索走 FastAPI。
本地文件路径（选择 TIF…）保持原有稀疏 TIF 读法，零回归。

> **预览文件名统一成下划线一条（09-22）**：全平台的预览 JPG 现在只有一个名字
> `<源栅格 stem>_preview.jpg`（此前分两套：缓存那份叫 `<stem>.preview.jpg`，拖入链那份叫
> `<stem>_preview.jpg`，同一场景目录里躺着两个几乎同名的文件）。三条链（惰性打开 / 急生成 /
> 拖入）都落这个名字，差别只剩目录（配了 `SR_PREVIEWS_ROOT` 时缓存那份进镜像树）。
> **换包须知**：① `frontend/dist` 与 `backend` **必须同包更新** —— 认「这是生成出来的预览」
> 的那条正则两边各有一份，只换一个会让 `?div=` 拼不上（换档位后最长一小时看到旧图）；
> ② 旧的点号文件由服务端**顺手删**（每条链处理到那份栅格时，生成之前一次、命中缓存一次），
> **没有全盘清扫** —— 平台不列目录，所以没被任何链碰过的场景目录里那份会一直留着，
> 它不再被任何代码读写，只是占地方，可以人工删。
> 详见 [knowledge/preview-bake-pipeline.md](../docs/knowledge/preview-bake-pipeline.md) §4.8/§4.10。

> **预览生成规则 v3：档位可调（09-19）**：尺寸从「各边严格 1/2」改为**各边 ÷2 · ÷4 · ÷8 ·
> ÷16 · ÷32 五档可选，默认 ÷4**，由查看器工具栏定位组件右侧那条拖动条定（全局：拖入 /
> 场景库 / 粘路径三条入口同档，存浏览器 localStorage）。拉伸仍为直方图均衡；规则签名写进
> JPEG 注释（`srprev:v3:div<N>+equal:q<Q>`），**档位进了签名**。旧缓存（`v2` 戳）在首次
> 打开时会被判定失效并原地重生成（覆盖同名文件，不产生第二份）。
> **换包须知**：这一轮盘上所有预览都必然重生成一次（惰性，逐个场景首次
> 打开时触发；把滑块停在 ÷2 也一样）；`frontend/dist` 与 `backend` **必须同包更新** ——
> 端点改了名（`/preview-tmp` → `/preview-drop`），只换一个会 404。
> 详见 [knowledge/preview-bake-pipeline.md](../docs/knowledge/preview-bake-pipeline.md) §4.4/§4.6。

> **拖拽入口改落盘阵（09-18 起走服务端预览生成，09-19 改落点）**：把盘阵上的 `.tif` 拖进查看器
> 不落盘阵时，走服务端预览生成的下采样预览 JPG（与场景库同一条渲染路径），不在浏览器里重新
> 解码整幅原图。产物落**源文件同目录的 `<stem>_preview.jpg`**（09-19 起；此前落
> `SR_TEMP_PREVIEWS_ROOT` 的当天桶里，次日 0 点整桶删 —— 等于每天第一次拖入都要重生成）。
> 命中判据是**文件名 + 字节数**双指纹（后端 `_fingerprint_mismatch`），对不上就退回浏览器
> 本地解码 —— 绝不静默关联到一张不是用户拖进来的影像上。
> `SR_TEMP_PREVIEWS_ROOT` **降级为兜底**：场景目录不可写时（服务账号对盘阵目录的写权限在
> 真机上仍是待确认项）才落到那里，按 `YYYY-MM-DD` 分桶、每天 0 点整桶删，并在响应头
> `X-SR-Preview-Fallback: tmp` 里如实告诉前端。仍建议显式配这个变量：默认值是系统临时目录，
> CentOS7 的 `/tmp` 常是 tmpfs，而单张可能上百 MB；要放在 `User=nginx` 可写的大盘上，
> 且**不要**放在 `SR_SCENES_ROOT` 之下。
> 场景库 / 粘路径的长期预览缓存（源同目录或 `SR_PREVIEWS_ROOT` 镜像树）不受影响。
> **磁盘预算注意**：新落点的 `<stem>_preview.jpg` **没有任何清理者**（原地覆盖，不堆积，
> 它与缓存那份**同一个名字**，差别只在目录），且它**不吃 `SR_PREVIEWS_ROOT`**，恒在场景目录里。

> **产物预览急生成 + 显示件 jpg 改从同名栅格生成（09-20）**：两件事，都在服务端。
> ① **急生成**：作业转 COMPLETED 后，后台循环顺手把**产物那一份**预览生成掉（只生成产物；
> 输入影像与 `_NOSR` 两份仍按打开时惰性生成），用户跑完立刻打开就不必等一次读盘 + 采样。
> 两个新 env 都有默认值、不配即生效：`SR_PRODUCT_PREVIEW_DIV`（默认 4，**0 = 关**，
> 取值非法当 0 处理并在启动日志写一行）与 `SR_PRODUCT_PREVIEW_MAX_AGE_SEC`（默认 86400）。
> 结局随 `GET /api/queue` 的 `preview_state` / `preview_note` 两列带出（另有 SSE 帧
> `preview_update`）。**升级当天建议先置 `SR_PRODUCT_PREVIEW_DIV=0` 起一次确认无异常再打开**：
> 那两列是 ALTER TABLE 加的、**不回填**，老行的值全是 `NULL`，挡历史行全量重生成的唯一屏障
> 就是那道年龄窗口。沙箱**实际生效**时（作业跑在私有副本上）急生成自动 `skipped: sandbox`
> —— 判据是沙箱有没有真生效，**不是** `SR_SANDBOX_ROOT` 在不在，详见 §7.5 末条。
> ② **显示件 jpg**：拖入/打开的 `.jpg` 若同目录配着一位更清晰的栅格、且当前档位下服务端
> 从它生成出来的比它更清晰，显示源就换成服务端那份（`/preview` 与 `/preview-drop` 都改，
> 落点与 `?div=` 照旧）；否则行为**一个字节都不变**。默认档位 ÷4 下基本不触发（24000 源 +
> 8192 显示件时只有 ÷2 才赢）—— 这是算术，不是没生效。
> **nginx 不用改**（没有新 URL 形态：静态那条仍是 `/disk-array/…/*_preview.jpg`）。
> 详见 [knowledge/preview-bake-pipeline.md](../docs/knowledge/preview-bake-pipeline.md) §4.1/§4.8/§4.9。

阶段5 平台 API（09-02 定稿，契约 = `docs/planning/api-contract.md`）：FastAPI 在既有场景
端点上新增 `/api/chat/*`（会话 REST + 单回合 SSE）、`/api/queue*`（共享 SR 队列 REST + SSE
状态广播）、`/api/tools`（工具直调）、`/api/masks`（掩码预览生成到原图目录）、
`/api/qclist/write`（《待修复清单》原地写回盘阵，09-18）；前端新增 `/chat`
聊天页、`/queue` 共享队列页，查看器点「提交 SR」→ 带入当前场景目录 → 跳 `/queue` 预填
（不自动提交）。离机验收走 mock LLM + 假执行器；**真机必须显式关 fake**（见下方 systemd env）。

> **《待修复清单》写回（09-18）**：查看器的清单面板把标记结果原地写回盘阵上那份 `.txt`。
> 原先走浏览器 File System Access API，可那个 API 在规范里是 `[SecureContext]` 标的，
> 而本机页面是 `http://内网IP`（nginx `listen 80`）—— 在真机上永远点不通，不是偶发；
> 现改由后端写（`User=nginx`，与掩码/SR 产物/预览 JPG 同一条路），顺带把 GBK 清单
> 真按 GBK 写回（浏览器编不出 GBK）。契约见 `docs/planning/api-contract.md` §3.7。
> **两条部署注意**：① 写回目标由操作员在面板里**粘完整路径**（不再弹本机文件选择器），
> 所以清单必须落在 `SR_ALLOWED_ROOTS` 之内；② 写回是「同目录临时文件 + `os.replace`
> 原子替换」，**替换后文件属主变成 nginx**（nginx 无权 chown 回去，权限位保留）。
> 质检部门若还要直接编辑这份 txt，清单所在目录得给组写权限。
> 幂等排查见 §四的 `POST /api/qclist/write` 一条。

> **SR 最小原型（09-14）改了三处**，详见 `docs/planning/sr-minimal-prototype-plan.md` 与 §7.6：
> ① 掩码不再由浏览器预览生成——`POST /api/masks` 保留但前端已不调用，改为用场景目录里**已有的**
> `<目录名>_mask.tif`；② 作业由 **sr-api 本机 `bash` 直跑**（`SR_EXECUTOR=local`，单槽串行），
> 不经过调度器；③ 浏览器端 JPG 导出 / FS Access「输出目录」授权整条链路已删除（掩码下载还在）。

## 一、开发机打包

```bash
cd frontend
npm run build            # 产出 dist/（全离线，含 vue/router/pinia/vendor 三库）
npm run package:offline  # 产出仓库根 release/ 下三个包（也可 -- build 先构建再打包）
```

默认同步打包前端、后端、训练工具。内网更新使用 §5.5 的新版部署脚本。Training 包只包含代码、固定题集、配置、依赖清单与说明，复用已部署的 backend。

```
release/
├── dist-<日期>-<时分>-<版本>.tar.gz       # 顶层 dist/    ← 前端产物（Vite base:'./'，相对路径，随便放哪）
├── training-<日期>-<时分>-<版本>.tar.gz   # 由部署脚本安装到 training-runtime/
└── backend-<日期>-<时分>-<版本>.tar.gz    # 顶层 backend/ ← FastAPI 场景 API（含 api/ + services/，已去 pycache/测试）
```

> **机器配置模板不进包**（`nginx.conf` / `sr-api.service` / 本 README）：
> 它们是机器配置模板，真机上已被手工 `sed` 成真实路径，进包解压会把真路径盖回出厂示例
> （正是 §5.6 那类事故）。首次部署从仓库 `deploy/` 直接拷，见 §二；这三个包只用于
> 「已装好的机器换新版本」。打包脚本每次还会清掉 `release/` 里同族的旧包（`dist-*` /
> `backend-*` / 历史 `sr-agent-platform-*`），无关文件不碰；清掉的清单会逐条打印。
>
> 后端包包含 `backend/requirements-api.txt`，由 `deploy/requirements-api.txt` 原样生成。
> 更新后先在 API 的 Python 环境安装该清单并预检，再重启；清单不会覆盖 nginx 或 systemd 的机器配置。

## 二、内网机部署：前端 + 盘阵静态（nginx，CentOS7）

### 浏览器并发连接

在内网反代启用 HTTPS 和 HTTP/2，瓦片、预览和 SSE 可以在同一浏览器连接上并发传输。若 TLS 终止在网关，由网关启用 HTTP/2。若由本机 nginx 终止 TLS，将内网 CA 签发的证书路径及监听指令写入 `/etc/nginx/sr-agent-listeners/tls.conf`。模板读取该目录下的配置，现有 HTTP 入口可用于兼容验证。

    listen 443 ssl http2;
    ssl_certificate /etc/nginx/tls/sr-platform.crt;
    ssl_certificate_key /etc/nginx/tls/sr-platform.key;

上例适用于部署基线 nginx 1.20。支持独立 `http2` 指令的版本可使用 `listen 443 ssl;` 和 `http2 on;`。部署后用 `sudo nginx -t` 检查配置，在浏览器 Network 的 Protocol 列确认瓦片及 SSE 显示 `h2`，并确认 SSE 仍逐帧到达。

1. **装 nginx**（EPEL 源，联网装一次即可，后续部署不再需要外网）：

   ```bash
   yum install -y epel-release && yum install -y nginx
   systemctl enable nginx
   ```

   > ⚠️ 部分内网机**没有任何启用的 yum 源**——`yum install` 报 `There are no enabled repos`
   > （09-05 node81-135 实测），EPEL 装不了，**nginx 用户也不存在**（连带 `sr-api.service` 的
   > `User=nginx` 起不来）。此时先找内网 yum 镜像：`ls /etc/yum.repos.d/` + 探 nexus 仓库
   > `curl -s http://nexus.jl1.cn/service/rest/v1/repositories | grep -o '"name":"[^"]*"'`
   > （看有无 centos/epel 代理仓库）配好 repo；或外网机下 EPEL `nginx-1.20.x.el7.x86_64.rpm`
   > + 依赖（gperftools-libs 等）U 盘拷入 `rpm -ivh`。**别默认 EPEL 可达。**

2. **拷包并解压**（U 盘 / scp 均可）：

   ```bash
   mkdir -p /data/www/sr-agent-platform
   tar xzf dist-*.tar.gz    -C /data/www/sr-agent-platform     # → /data/www/sr-agent-platform/dist
   tar xzf backend-*.tar.gz -C /data/www/sr-agent-platform     # → /data/www/sr-agent-platform/backend
   # 首次安装还要把仓库 deploy/ 里的 nginx.conf / sr-api.service / requirements-api.txt 拷进来
   # （这四份**不在包里**，理由见 §一）；首次安装后按 §5.5 独立安装 Training，日常升级走部署脚本。
   ```

3. **放 nginx 配置并生效**：

   ```bash
   cp /data/www/sr-agent-platform/nginx.conf /etc/nginx/conf.d/sr-agent-platform.conf
   nginx -t                       # 语法检查通过再 reload
   systemctl reload nginx         # 或 nginx -s reload
   ```

   > nginx.conf 里三处按真机收紧：`root`（dist 目录）、`alias /data/scenes/`
   > （盘阵根，与后端 `SR_SCENES_ROOT` 必须一致）、`proxy_pass 127.0.0.1:8000`
   > （FastAPI 监听，勿改端口否则同步改 systemd）。

4. **防火墙放行 80**（按内网实际策略，通常不拦内网）：

   ```bash
   firewall-cmd --permanent --add-service=http && firewall-cmd --reload
   ```

5. **放顶栏 logo**（可选，与后面几节都无关的独立一步）：

   ```bash
   cp /tmp/logo.png /data/www/sr-agent-platform/dist/logo.png
   chown nginx:nginx /data/www/sr-agent-platform/dist/logo.png
   ```

   > 平台名（顶栏左上角「长光卫星-修图智能体平台」）左边预留了 28×28 的 logo 区。
   > **文件名固定 `logo.png`、位置固定 `<APP>/dist/` 根**（`index.html` 边上）—— 前端按
   > `base:'./'` 的相对路径取它，写死别的路径或换文件名都不会被认出来。
   > 高度缩到 28px、宽度按 png 自己的宽高比走（上限 160px），方形 mark 与横长字标都放得下。
   > **没有这个文件就是正常的部署态**：预留区留空、显示那颗占位小方块，不会出现破图。
   > 素材最好是**透明底**的；带白底的 png 会在孔雀石深带上显出一个白方块。
   > 放上去之后浏览器 **Ctrl+F5 硬刷一次** —— 前端对缺失的 logo 不再重试（省掉每次刷新
   > 一个白跑的请求），所以补文件不会自动生效。

## 三、内网机部署：FastAPI 场景 API（阶段4）

1. **Python ≥ 3.8**（⚠️ CentOS7 自带 `python3` = **3.6.8，不满足**）：后端依赖整链要求 ≥3.8，
   在 3.6 上 `pip install -r` 只会解析到 2021 旧版——`openai 0.10.5` 无 1.x `OpenAI()` 客户端、
   agent 代码跑不了；`fastapi 0.11x` 时代 / `numpy≤1.19.5` / `pillow≤8.4` / `uvicorn≤0.17`。
   镜像本身有新版（实测 py3.10 从同一 nexus 源装到过 numpy 1.26.4），pip 显示旧版是**按解释器
   版本过滤**，别据此降代码。

   **落地方案（09-05 真机实测）**：`sr-api.service` 的 `ExecStart` 默认就是 `/opt/sr-venv/bin/uvicorn`，
   所以拿一个**现成的 py3.8+ 解释器**建出这个 venv 即可，依赖全走 cgwx-pypi（pip 代理）。先认清本机
   conda 现状，别在死频道上耗——内网 nexus 的 **conda 频道 `cgwx-anaconda` 404 已废**、`defaults` 断网
   （`conda create` 触网报 HTTP 000；`--clone` 报 HTTPError；加 `--offline` 报 remote error）；若包缓存也
   不全（`ls <conda>/pkgs | grep -E '^python-3\.9'` 为空）则**本机造不出新 conda 环境**。因此：

   ```bash
   conda env list    # 找一个现成 py3.8+ 环境（本机实测：destriping_py39 = python 3.9）
   <conda>/envs/<py3.8+ 环境>/bin/python -m venv /opt/sr-venv   # 只借解释器二进制，不碰源环境任何包
   ```

   无现成 ≥3.8 解释器时再向 IT 索取 python3.9+ rpm；若执意要真 conda 环境，只能在**有活频道或有完整
   conda 包缓存**的机器上建好（`conda create -n web-sr-agent python=3.9`）再拷入，目标机不合适。

2. **装运行依赖**（内网机从 nexus 镜像装；无镜像时用同版本 wheel 拷 U 盘）：

   ```bash
   /opt/sr-venv/bin/pip install -i http://nexus.jl1.cn/repository/cgwx-pypi/simple --trusted-host nexus.jl1.cn \
       -r /data/www/sr-agent-platform/requirements-api.txt
   ```

3. **放 systemd 单元**，按真机核对下面几处后启动：

   ```bash
   cp /data/www/sr-agent-platform/sr-api.service /etc/systemd/system/
   ```

   - `WorkingDirectory=` → 解压根（默认 `/data/www/sr-agent-platform`，保证能 import `backend` 包）；
   - `Environment=SR_SCENES_ROOT=` → 盘阵根（**必填**，须与 nginx `alias` 同值）；
   - `Environment=SR_AGENT_DB=` → SQLite 库（阶段5 起 chat 会话 + sr_tasks 同库；**父目录**须 `nginx` 可写）。
     ⚠️ 指向**应用解压根之外**的专用目录（模板已给 `/DiskArray/tmp/wangrz/sr_agent_db/`）——
     塞在解压根里时 nginx 写不动，库一被碰就 `unable to open database file`（2026-09-11 实机实测）；
   - `Environment=SR_LLM_MOCK=0` → **真机显式关假实现**（service 已带默认，勿改成 1）；
   - SR 执行相关 env（`SR_EXECUTOR=local` / `SR_PYTHON` / `SR_BUNDLE_DIR` / `SR_SLURM_WORK_DIR` /
     `SR_SR_SCRIPT` / `SR_LOCAL_GPU`）→ 见 **§七 本机执行 SR**；缺任一项 SR 作业提交必失败；
   - 真 LLM 再配 `SR_LLM_BASE_URL/API_KEY/MODEL`（内网端点，见 service 注释）；不配则 loop 默认连外网端点（离机/MVP 用 mock，见 §四）；
   - `ExecStart=` 的 venv 路径若不同则改；用 conda 环境则填 `<conda>/envs/web-sr-agent/bin/uvicorn backend.api.app:create_app --factory --host 127.0.0.1 --port 8000`。

   > 权限：systemd 默认以 `nginx` 用户跑（`User=` 已设）。该用户需能**读**盘阵 TIF、
   > **写**预览 JPG 缓存（默认写源同目录 `<源 stem>_preview.jpg`）、**写** `SR_AGENT_DB` 库。
   > 盘阵目录可写、所有组即可：`chgrp -R nginx <SR_SCENES_ROOT> && chmod -R g+rwX <SR_SCENES_ROOT>`；
   > 库目录单独给写权（**只给这一个目录，别 chown 整棵应用树**）：
   > `mkdir -p <SR_AGENT_DB 父目录> && chown nginx:nginx <SR_AGENT_DB 父目录> && chmod 750 <SR_AGENT_DB 父目录>`。

   ```bash
   systemctl daemon-reload
   systemctl enable --now sr-api
   journalctl -u sr-api -f        # 查启动日志；首启无报错即就绪
   ```

## 四、验证

```bash
# 前端
curl -s http://127.0.0.1/ | head -5                            # index.html
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/viewer   # 200（SPA fallback）

# FastAPI（health / 场景列表）
curl -s http://127.0.0.1/api/health                            # {"status":"ok",...}
curl -s 'http://127.0.0.1/api/scenes?limit=5' | head -c 400    # 场景 JSON（含 W/H/jpgUrl）

# 盘阵静态直出（取列表里第一行 rel 拼 /disk-array/<rel>）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/disk-array/<某个rel>  # 200

# 反代自查（2026-09-24 起每次动过 nginx.conf 都跑一遍）：拿一个不存在的场景 id 打 /preview
curl -s -o /dev/null -w '反代=%{http_code} ct=%{content_type}\n' \
     'http://127.0.0.1/api/scenes/__none__/preview?div=4'
     # ✓= 反代=404 ct=application/json  ← 请求走到了后端（后端如实说没有这个场景）
     # ✗= 反代=404 ct=text/html        ← nginx 自己回的，这个 location 少了 proxy_pass
```

> **这一条为什么必做**：nginx 只选**一个** location，嵌套的 location 不继承外层同名的
> `proxy_pass`（它是 final-location-handling 指令），但**继承** `proxy_set_header` /
> `proxy_buffering` / `proxy_read_timeout` 这些普通指令。所以 `/api/` 里那个只为了让
> `/preview` 带 `Cache-Control` 而套的子 location，光写 `add_header` 是不够的——子块里少了
> `proxy_pass`，请求就落回 `root` 下的静态查找、由 nginx 自己回 404 HTML。
> 2026-09-23 线上正是这么坏的：页面上「老景打开失败」，前端拿到非 JSON 的 404，误判成
> 「盘阵上文件已被自动清除」（前端自 2026-09-24 起已收紧判据，只认 `/disk-array/…` 静态链
> 上的 404，并把这种「没走到后端」的情况单独报出来）。跑上面的自查即可区分。

浏览器打开 `http://<内网机IP>/scenes` → 过滤/点「打开」→ 场景图出在查看器，文件列表项带
「盘阵」标记、拉伸下拉禁用（提示"盘阵 JPG 已按直方图均衡预览生成"）。首次打开会懒生成预览
（大图几十秒，进度在 Network 里能看到 `/api/scenes/.../preview`），此后秒开（JPG 已落盘 +
浏览器缓存）。F12 Network 里应只有本站请求（`./assets/*`、`/api/*`、`/disk-array/*`），
**没有任何外网域名**。

盘阵目录里**本来就是 JPG** 的影像（09-14 起）也作为场景行列出，行内标签显示「JPG 源」：
`hasPreview` 恒真、`jpgUrl` 指向源文件本身，点「打开」不经过懒生成（列表里 `W/H` 由 Pillow
读头得到）。后端自己预览生成的 `<basename>_preview.jpg` 缓存不会被当成场景列进去。

### 阶段5 平台 API（聊天 / 队列 / 掩码）

> 真 LLM 就绪前，可先用 mock 验链路（与开发机离机验收同基准）：把 service 的 `SR_LLM_MOCK`
> 临时置 `1` → `systemctl restart sr-api` → 验完改回 `0`。队列这条链不要靠 fake 验：当前路线
> 跑本机真子进程，调度器分支的假执行器（`SR_SLURM_FAKE=1`）不参与。

```bash
# 工具清单 / 队列列表
curl -s http://127.0.0.1/api/tools | head -c 300            # {"tools":[…]}
curl -s http://127.0.0.1/api/queue | head -c 400            # {"tasks":[…]}

# 聊天：建会话 → 发消息看 SSE 帧（mock=1 固定先 search_scenes 再回最终回复）
curl -s -X POST http://127.0.0.1/api/chat/sessions          # 201 {"session_id":…}
curl -s -N -X POST http://127.0.0.1/api/chat/sessions/<id>/messages \
     -H 'content-type: application/json' -d '{"content":"看看盘阵上有什么"}'
     # 逐帧 data: {"type":"turn_start"|"tool_call"|"tool_result"|"assistant"|"turn_done",…}

# 队列 SSE：挂起看 job_update（后台校准器广播）
curl -s -N http://127.0.0.1/api/queue/events

# 《待修复清单》写回（先备份那份 txt 再试）：路径形态与面板里粘的一致（W:\ 或 /DiskArray/）
curl -s -X POST http://127.0.0.1/api/qclist/write \
     -H 'content-type: application/json' \
     -d '{"path":"W:\\GSHC2IMPS\\PRODUCT\\<y>\\<m>\\<d>\\<卫星型号>\\<段级>\\<景级>\\待修复清单.txt",
          "text":"<整份文档>","encoding":"gbk"}'
     # {"path":"/DiskArray/…/待修复清单.txt","bytes":1234,"encoding":"gbk"}
     # 400 = 请求侧被拒（路径不在白名单 / 不存在 / 非 .txt / 编码写不出 / mtime 冲突），detail 是原因；
     # 422 = 写盘本身失败（多为目录不可写或文件被占用）
```

浏览器：`http://<内网机IP>/chat` 发一条 → 工具行 ✓ + 最终回复（SSE 逐帧渲染），刷新可恢复
历史；`/queue`「提交 SR 作业」手填 `lq_path` → 提交 → 状态徽标随 SSE 从 提交中/排队/运行中
推进到「完成」（本机直跑：起 bash 子进程，耗时取决于算力与场景大小）；查看器画完掩码点「提交 SR」
→ 自动跳 `/queue` 表单预填掩码与原图目录 → 检查后点「提交」。F12 Network 里
`/api/chat/.../messages` 与 `/api/queue/events` 是 **SSE 长连接**（`text/event-stream`），nginx 已
`proxy_buffering off`，应看到事件逐帧到达而非攒批。

## 五、升级 / 重部署 / 回滚

> 核心一句话：**改了哪一层就只动哪一层**。前端改动不需要重启后端，后端改动不需要重打前端。
> 服务器路径用 `<APP>` 代指解压根：本文示例 `/data/www/sr-agent-platform`；真机 node81-135 的
> 实际值是 `/run/media/root/SSD/workspace/wangrz/sr-agent-platform`（本机全部固定值速查见
> `docs/status/real-machine-bringup.md` 开头表，命令结构不变、把 `<APP>` 换成真值即可）。
>
> ⚠️ **真机路径 ≠ 仓库示例路径——拷配置先换路径，否则静态页全 500**。`nginx.conf` / `sr-api.service`
> 里写的 `/data/www/...` 是**示例**；真机实际值见 `docs/status/real-machine-bringup.md` 开头速查表
> （node81-135 = `/run/media/root/SSD/workspace/wangrz/...`）。**照拷不换的病征**（2026-09-08 实测踩中）：
> 后端 `/api/*` 全 200、前端首页/各路由**全 500**（错误页带 `nginx/x.y.z`），`/var/log/nginx/error.log`
> 刷 `rewrite or internal redirection cycle while internally redirecting to "/index.html"`——这是 SPA
> `try_files` **死循环**，根源 = conf 的 `root` 还指着不存在的示例目录、读不到 `index.html`，**不是后端坏**。
> 处置：把 `root`（及 `alias`）换成真机路径 → `nginx -t && nginx -s reload` → 复测（见下方冒烟两条）。
> 同理 `sr-api.service` 的 `WorkingDirectory`/`ExecStart` 不换真值 = 服务起不来或 import 崩。

### 判定：这次改了什么，就做哪几节

| 改了哪里 | 开发机产物 | 服务器要动 | 用不到的 |
| --- | --- | --- | --- |
| 前端（`frontend/` 下 .vue/.ts/css） | `frontend/dist/`（重打） | reload nginx | restart sr-api、daemon-reload |
| 后端（`backend/` 下 .py） | 拷 `backend/*` | restart sr-api | reload nginx、重打前端 |
| systemd 环境变量 / 端口 / ExecStart（改 `sr-api.service`） | 拷 unit 文件 | daemon-reload + restart sr-api | 碰前端 |
| nginx 站点（`nginx.conf`：root/alias/proxy 等） | 拷站点文件 | nginx -t + reload nginx | 碰后端 |

> 盘阵根两处必须同值：`sr-api.service` 的 `SR_SCENES_ROOT` 与 `nginx.conf` 的 `alias`。只改其中一处
> 会出现「列表有但图读不出来」或反过来，改完两边各自 reload/restart 一次。

**改完无论哪层，先本地冒烟两条，别直接开浏览器**（哪条非 200 对症看对应日志）：

```bash
curl -s -o /dev/null -w '静态=%{http_code}\n' http://127.0.0.1/           # 前端页：应 200
curl -s -o /dev/null -w '健康=%{http_code}\n' http://127.0.0.1/api/health # 后端：应 200
```

静态非 200 → 看 `/var/log/nginx/error.log`（改 nginx/dist 后）；健康非 200 → 看
`journalctl -u sr-api`（改 backend/sr-api.service 后）。

### 5.1 前端（Vue）改动 → 重打 dist → reload nginx

只在开发机打包，产物就一个目录 `frontend/dist/`，后端进程全程不用动。

开发机（Windows，git-bash）：

```bash
export PATH="/c/Users/lenovo/AppData/Local/nvm/v20.19.5:$PATH"   # node 在 nvm20，默认 PATH 里没有
cd frontend
npm run build                      # 产出 frontend/dist/
```

把产物拷到服务器并覆盖 `<APP>/dist/`（scp 目录内容，不是拷 dist 目录本身）：

```bash
scp -r frontend/dist/* root@<内网机IP>:<APP>/dist/
```

服务器上两步收尾：

```bash
chown -R nginx:nginx <APP>/dist    # 每次覆盖后都要重跑：新文件属主是 root，此前 chown 过 ≠ 新文件可读
systemctl reload nginx             # 前端热更：只 reload，别 restart sr-api
```

浏览器 **Ctrl+F5 强刷**一次（去掉浏览器缓存的旧页面）。带 hash 的资源名每次变化，
immutable 缓存不卡旧版。判定：刷新后页面出现本次改动。

> 顶栏那颗 `logo.png`（§二 第 5 步放的）**不受升级影响** —— `scp -r dist/*` 是覆盖式拷贝，
> 不删多余文件，所以换版本不用重放 logo；但手工 `rm -rf dist` 重建会连它一起清掉，那就得重放一次。

> 只覆盖 conf `root` 指着的那个 `<APP>/dist`，**别新建/挪目录**——root 与文件一错位就是
> 上面那个静态 500。真机 node81-135 的应用根在移动盘 `/run/media/root/SSD/...`：机器重启/
> 重新插拔后挂载点一变，`nginx root`、`sr-api.service` 的 `WorkingDirectory` 会整片失效，同样
> 症状复现。**真机重启后先确认 SSD 挂载与这些绝对路径还活着，再谈更新。**

### 5.2 后端（`backend/` 代码）改动 → restart sr-api

```bash
# 开发机：
scp -r backend/* root@<内网机IP>:<APP>/backend/
```

```bash
# 服务器：
chown -R nginx:nginx <APP>/backend
# 必须使用 systemctl cat sr-api 中 ExecStart 对应的 Python；以下路径为默认 API venv。
/opt/sr-venv/bin/python -m pip install -i http://nexus.jl1.cn/repository/cgwx-pypi/simple --trusted-host nexus.jl1.cn \
    -r <APP>/backend/requirements-api.txt
/opt/sr-venv/bin/python <APP>/backend/check_runtime.py
/opt/sr-venv/bin/python -m pip check
# 在应用根目录仅验证导入，不启动服务或提交 SR 作业。
(cd <APP> && /opt/sr-venv/bin/python -c 'from backend.api.app import create_app; print("API import OK")')
# 上述命令全部成功后再重启。
systemctl restart sr-api           # 预览 JPG 缓存保留，重启不会触发重生成
systemctl status sr-api            # 判定： active (running)
curl -s http://127.0.0.1:8000/api/health   # 判定： {"status":"ok",...}
```

> 只更新代码不会自动安装新增依赖。MSS 水体与生产修复计划使用 `tifffile`，运行依赖预检会检查服务解释器是否能找到该包。`jsonschema` 用于工具参数校验，`PyYAML` 用于 Skill 读取；
> 缺少任一项都可能在 import 阶段退出。不要使用系统 Python 或 SR 的 torch/GDAL 环境安装平台依赖。
> 无内网镜像时，按 §三.2 准备与目标 Linux / Python 版本匹配、包含全部传递依赖的 wheel 目录，再使用
> `<API-Python> -m pip install --no-index --find-links=/tmp/sr-api-wheels -r <APP>/backend/requirements-api.txt`。
> 源码方式部署、尚无包内清单时，改用仓库 `deploy/requirements-api.txt`。
>
> **漏了 `chown` 的病征**（2026-09-15 实测踩中）：scp / 网盘拖拽进来的文件属主是 **root**
> （且常见 600），而服务以 `User=nginx` 跑（`sr-api.service:28`），nginx 连 import 都读不到。
> 表现是重启后 `curl :8000/api/health` 返回 **`000`**（连接被拒 = 没人监听）、
> `ss -ltnp | grep :8000` 空，`journalctl -u sr-api -n 25` 末尾：
>
> ```text
> PermissionError: [Errno 13] Permission denied: '<APP>/backend/api/app.py'
> ```
>
> **这不是代码坏了**——`chown` 补上、restart 即恢复，别去回滚 `backend/`。
> 另注：`systemctl is-active` 只反映 systemd 这一刻的状态，服务起来又立刻挂掉时它可能恰好
> 打印 `active`；**判定以 `health=200` 为准**。
> 同理 ⚠️ §5.1 那句「此前整树 chown 过可省」**对新拷进来的文件不成立**：每次覆盖 `backend/`
> 或 `dist/` 之后，`chown` 都要重跑一遍。

### 5.3 配置层（systemd / nginx 站点）改动

改了 `sr-api.service`（env 或端口）——本地改 `deploy/sr-api.service` 后拷到服务器，注意路径按
真机替换：

```bash
cp deploy/sr-api.service /etc/systemd/system/   # 开发机 scp 亦可
systemctl daemon-reload          # 改了 unit 文件必须 daemon-reload，restart 不读新 unit
systemctl restart sr-api
```

#### 5.3.1 线上加 / 改 env：用 drop-in，别改已部署的 unit

已部署的 `/etc/systemd/system/sr-api.service` 通常已按真机改过路径，包里的那份是**模板**，
覆盖它会把真机路径冲掉。加 env 走 drop-in：

```bash
printf '[Service]\nEnvironment=SR_EXECUTOR=local\n' \
  > /etc/systemd/system/sr-api.service.d/40-local-exec.conf
systemctl daemon-reload && systemctl restart sr-api
```

`/etc/systemd/system/sr-api.service.d/` 下的 `NN-<名字>.conf`，`NN` 决定加载顺序，
**后加载的同名变量覆盖先前的**（本机现有：`10-slurm.conf`、`20-agentdb.conf`、
`30-srscript.conf`、`40-local-exec.conf`、`99-locked-dir.conf`）。

> ⚠️ **第一行必须是 `[Service]`**（或其它合法段头）。漏了它 systemd **不报错、不警告，
> 整个文件被静默忽略**：`systemctl cat sr-api` 照常把那几行打印出来，看着像生效了，实际
> 一条都没进进程环境。2026-09-15 实测踩中——机上遗留的 `override.conf` 只有三行
> `Environment=`、没有段头，`SR_EXECUTOR=local` 因此从未生效，后端一直退回默认的 `slurm`，
> 一提交就走已冻结的调度分支而不是本机直跑。
>
> **判定是否生效只能看 `systemctl show`，不能看 `systemctl cat`**（前者是合并后进程真正拿到的
> 值，后者只是文件文本的拼接，含被忽略的死行）：

```bash
systemctl show -p Environment sr-api | tr ' ' '\n' | grep SR_   # 生效值
systemctl cat sr-api | grep -n Environment=                     # 文本（可能含死行）
```

改了 `nginx.conf`（root/alias/proxy 等）——本地改 `deploy/nginx.conf` 后拷到服务器：

```bash
nginx -t                          # 语法不过会拒绝 reload，先过这关
systemctl reload nginx
curl -s -o /dev/null -w '反代=%{http_code} ct=%{content_type}\n' \
     'http://127.0.0.1/api/scenes/__none__/preview?div=4'   # 判定：ct=application/json（见 §四）
```

### 5.4 回滚

- **前端**：把上一版 `dist` 覆盖回来（或保留旧目录、把站点 `root` 指回旧 dist）→ `systemctl reload nginx`。
- **后端**：恢复上一版 `backend/`（git 检出旧提交再拷）→ `systemctl restart sr-api`。
- 预览 JPG 缓存随源图目录存、跨回滚保留，一般无需重生成。**例外：预览生成规则变更**（如 09-17 v2：各边
  1/2 + 直方图均衡）——旧图缺新规则签名，回滚/升级后首次打开会被判定失效并**原地重生成一次**（覆盖同名
  `<stem>_preview.jpg`），属预期行为，见 [docs/experience/gui-experience.md](../docs/experience/gui-experience.md) §9.1。另注意 nginx 给
  预览 JPG 的 `max-age=3600`：升级后浏览器可能还在用旧图，硬刷新一次即可。

### 5.5 走完整离线包发布时的等价动作

开发机在 frontend 目录使用 Git Bash。全量构建可执行 `npm run package:offline -- build isolated`，输出在 release/bundle-日期-时分-版本 下。仅训练工具执行 `npm run package:offline -- training`，输出在 release/training-only 下。打包机需有 Python 3.6+。完整交付文件为 platform.zip 或 training-only.zip，内含同版部署脚本、SOP 和报告依赖清单。只需将所选 ZIP 解压到内网空目录，在该目录执行。APP 默认指向现有生产平台，其他安装位置请先设置 APP。

全量预检查后，暂停提交并确认 SR 无活动作业，再执行第二条。新版 backend 包绑定 Training 包 SHA256，缺失或错配会在停服前拒绝。旧后端包保持原逻辑。训练代码在服务健康检查通过后切换。

```bash
bash deploy_v1.3_logo.sh --check
CONFIRM_SR_IDLE=1 bash deploy_v1.3_logo.sh
```

独立更新仅需 training 包和新版脚本。以下两条命令不会重启服务，不安装依赖，也不会启动任务。请在训练任务间隙更新，避免长进程延迟导入新版代码。

```bash
bash deploy_v1.3_logo.sh --check-training
bash deploy_v1.3_logo.sh --training-only
```

更新后回到平台根目录验证。COMMIT 记录打包时 HEAD，未提交内容以 SHA256SUMS 为准。代码目录由部署脚本管理，旧版本保存于 .training-backup.*/training-runtime。历史数据、实验和模型保存在外部 work 或独立目录。独立回退可用上一个完整 training 包重跑独立更新。

```bash
PYTHONPATH="$PWD/training-runtime:$PWD" /opt/sr-venv/bin/python -c "import training.verifier as v; print(v.__file__)"
PYTHONPATH="$PWD/training-runtime:$PWD" /opt/sr-venv/bin/python training-runtime/weekend_v5.py --help
```

报告使用独立依赖环境，参考 training-runtime/docs/planning/phase3c.md。运行 `bash training-runtime/report.sh --check` 验证报告模块及中文字体，使用 REPORT_PY 和 REPORT_FONT 指定报告解释器与字体。仅输出经典配色的 SVG 素材，文件在输出目录的 figures/ 下，无需 Office 依赖。更新 PAN 单行修复图需全量部署。微调仍使用单独的 MS-SWIFT 解释器。

### 5.6 整包拷贝时代的操作纪律（2026-09-09 实测教训）

如果你每次更新是**整份拷贝 `sr-agent-platform/` 文件夹**（U 盘/rsync 整包），先分清包里的两类文件，
处置完全不同：

| 文件 | 性质 | 每次更新 |
| --- | --- | --- |
| `dist/`、`backend/` | **代码产物**，里面没有本机路径 | **直接覆盖即可** |
| `nginx.conf`、`sr-api.service` | **机器配置模板**，里面是出厂示例路径 `/data/www/...` | **别 cp 回 `/etc`**，除非真改了配置逻辑 |

**为什么**：这两份配置在部署时被手工 sed 成真机路径（`root`/`WorkingDirectory`/venv 等）。它们只以
`/etc/nginx/conf.d/`、`/etc/systemd/system/` 里的那份为准；包里的同名文件**永远停留在出厂示例值**。
整包覆盖后再把模板 cp 回 `/etc` = 把真路径盖回 `/data/www` → 静态页全 500（nginx 找不到
`index.html`、try_files 死循环）、或后端起不来（`status=200/CHDIR`）。§五顶部 ⚠️ 即此症状。

**正确姿势**：更新只覆盖 `dist/` + `backend/` → `chown nginx:nginx` → reload/restart（§5.1/5.2）。
`/etc` 那两份配置只在**配置内容真变了**才动，动完必须带路径替换。

**如果已经误覆盖**（把出厂模板 cp 进 `/etc` 了），一次性救回——把两份配置里的示例路径改回真值：

```bash
# node81-135 真路径；其它机器把 APP 换成自己的
APP=/run/media/root/SSD/workspace/wangrz/sr-agent-platform

# nginx：root（及 alias 如需要）改回真路径
sed -i "s#/data/www/sr-agent-platform/dist#$APP/dist#g" /etc/nginx/conf.d/sr-agent-platform.conf
nginx -t && systemctl reload nginx
curl -s -o /dev/null -w '静态=%{http_code}\n' http://127.0.0.1/        # 应 200

# systemd：WorkingDirectory / SR_AGENT_DB 改回真路径
sed -i "s#/data/www/sr-agent-platform#$APP#g" /etc/systemd/system/sr-api.service
systemctl daemon-reload && systemctl restart sr-api
curl -s -o /dev/null -w '健康=%{http_code}\n' http://127.0.0.1:8000/api/health   # 应 200
```

> `sed` 幂等：路径已是真值时执行无副作用，可以无脑补跑。
> 更稳的做法：把上面救回逻辑存成盒上脚本 `/root/sr-conf-fix.sh`，整包拷贝后顺手跑一次，把
> `/etc` 两份里残留的 `/data/www` 一律改回真路径，杜绝再次带病上线。

## 六、硬性约束（移植期红线）

- **vendor 已打进 dist，全离线**：pako/utif(补丁版)/geotiff 均来自 `frontend/src/vendor/`，Vite 构建打进产物。
- **utif.js 为补丁版（cmpr 8/32946 走 pako inflate），绝不能被 npm 重装覆盖**——只能从 `src/vendor/utif.js` 本地引入。
- **盘阵双层保险**：nginx `alias` 整块暴露 + 后端按 `SR_SCENES_ROOT` 白名单校验（拒绝 `../` 穿越、白名单外绝对路径、fake 占位）。URL 全用相对场景根的 `/disk-array/<rel>`。
- **浏览器单次分配约 2GB、Canvas 面积上限 16384²**——盘阵场景因此由服务端预览 JPG（v3：各边 ÷2…÷32，默认 ÷4），浏览器只解码 JPG（远低于上限）。
- 真实大图只在有盘阵的内网机（外网开发机读不到），解码回归用 `.e2e/` 本机资产 + `frontend/fixtures/` 入库小图；真机验收项见 `docs/status/real-machine-acceptance.md`。

## 七、本机执行 SR（SR 作业提交链路）

> 当前路线（2026-09-14 定）：`/queue` 或 `/chat` 提交 → 后端写 config.xml + 运行脚本 → **sr-api
> 本机起 `bash` 子进程**（`SR_EXECUTOR=local`）→ 作业就地跑在 `lq_path` → 作业内校验器写判定文件
> → 后端读盘判终态 → SSE 推前端。没有调度器，也没有跨主机依赖。
> 运行期规则（单槽串行、重启与 UNKNOWN、判定文件格式）见
> `docs/status/sr-local-execution.md`；调用契约见 `docs/sr_code/sr-pipeline-interface.md` v1.5。
>
> 本文档位于 `deploy/`，本节引用的 `docs/...` 与 `SR_code/...` 都在**仓库**里，**不在离线包内**；
> 上车前从仓库另拷。
>
> 调度器路线 2026-09-14 已中止：`backend/services/slurm.py`、`SR_SLURM_PARTITION/TIME/CPUS/...`
> 与 `deploy/slurm/` 下的探针保留为存量，上线部署不读（§7.7）。

四个部件，缺一不可：

| 部件 | 位置 | 作用 |
| --- | --- | --- |
| 部署变体 | `SR_code/variants/code_0817_prod_slurm.py` | 与生产脚本并置在 `$SR_BUNDLE_DIR` 下，由 `SR_SR_SCRIPT` 指定。文件名沿用历史命名。运行 `python SR_code/tools/gen_slurm_variant.py --check` 可验证产物与生成器一致。 |
| 契约校验器 | `SR_code/variants/verify_sr_run.py` | 作业内第二个进程：判「退出码 0 + SRLOG 末行 `Run finished.` + 输出 tif」三条件，写判定文件，**契约不满足时以退出码 90 结束**（纯标准库、py3.6 兼容） |
| 平台侧代码 | `backend/services/run_sr.py`（生成运行脚本 / 幂等指纹 / 判定文件路径）+ `backend/services/local_exec.py`（单槽串行、起子进程、读判定文件定终态） | 随 `backend/` 一起升（§5.2） |
| 只读探针（存量） | `deploy/slurm/probe_slurm.sh` | 调度器路线的上机探针，当前部署**不需要**跑。`--deep` 会真提交一个 2 分钟作业，**默认不开** |

### 7.1 装什么（两份脚本 + env）

脚本——`$BUNDLE` 即 `SR_BUNDLE_DIR`。**并置即可，不覆盖生产脚本**：

```bash
cd $BUNDLE
cp <上车目录>/code_0817_prod_slurm.py ./code_0817_prod_slurm.py   # 变体：与原脚本并排
cp <上车目录>/verify_sr_run.py        ./verify_sr_run.py
head -3 code_0817_prod_slurm.py                                  # ✓= "GENERATED FILE — DO NOT EDIT" 横幅
ls -l code_0817_prod.py                                          # ✓= 生产原脚本仍在，未被改动
```

> ⚠️ `verify_sr_run.py` 的仓库副本 **2026-11-02 起为 22370 B / `e3eb2fc5…`**（含
> PAN/SC 修复契约与判定文件的编码锁定，见 `docs/status/timeline-archive.md`）。
> 机上若还是 09-11 拷的 16419 B 旧版，跑任何真实作业前都重新拷一次——旧版会把终态判歪。
> 注意：平台当前所有提交都走 repair 分支，作业实际执行的是
> `<APP>/SR_code/variants/verify_sr_run.py`（绝对路径）；bundle 里这份只在非 repair
> 提交时才会被读取。

> **为什么可以不顶替**：运行脚本里那两个程序名是 `SR_SR_SCRIPT` / `SR_VERIFY_SCRIPT` 两个 env
> 决定的（`run_sr.py`），后端在生成脚本时把名字写进文本。所以变体只要跟原脚本放在同一目录、
> 名字与 `SR_SR_SCRIPT` 对上就会被执行。好处是生成器的对照物（生产原文件）始终字节不变，
> 回滚只是把 `SR_SR_SCRIPT` 改回 `code_0817_prod.py` + restart。

#### 服务器算力面板

模型节点、进程 cgroup、采样接口和平台汇总的单行探针见 [Agent 模型算力归属与 GPU 探针](../docs/status/agent_gpu_telemetry_probes.md)。

平台 API 通过 `nvidia-ml-py` 直接读取本机 NVIDIA 驱动的 NVML 数据。更新 API 后按本目录的依赖清单安装新增依赖。使用实际 Slurm 节点名配置 `SR_GPU_NODE_NAME`，尤其是操作系统主机名与 Slurm 节点名不一致时。无 NVIDIA 驱动或设备的节点会返回不可用状态。

- **远端采样**。在每台 SR 计算节点或 Agent 模型节点启动只读采样服务。单行启动命令为 `python -m uvicorn backend.api.gpu_telemetry:create_node_app --factory --host 0.0.0.0 --port 8792`。通过服务环境设置该节点的 `SR_GPU_NODE_NAME` 和与平台 API 一致的 `SR_GPU_NODE_TOKEN`。端口应仅在管理网络对平台 API 开放，跨不可信网络使用 HTTPS。
- **平台汇总**。在 API 服务配置 `SR_GPU_REMOTE_NODES`，值为节点名到采样端点的 JSON，例如 `{"gpu02":"http://gpu02:8792/api/telemetry/node"}`。节点名字必须匹配返回的采样身份。集群时钟需要同步，超过 12 秒的快照显示为不可用。
- **模型归属**。在实际运行模型的 Linux 节点，将 `SR_GPU_AGENT_CGROUPS` 配成模型进程所属的精确 cgroup 路径，多个路径用逗号分隔。例如独立 systemd 服务的 `/system.slice/vllm.service`。平台按 `SR_LLM_BASE_URL` 的主机匹配已配置节点。代理、容器别名或独立服务节点通过 API 端的 `SR_GPU_AGENT_NODE` 显式指定实际运行模型的节点。面板统计该模型服务的进程显存，包含常驻权重。
- **SR 归属**。Local 依照本机执行器验证过的作业进程树。Slurm 依照平台作业 ID、调度器分配节点和该节点上进程的 Slurm Job cgroup。采样进程部署在宿主机可读的 PID / cgroup 命名空间。缺少设备进程字节数或归属证据时，已用显存仍由设备 NVML 读数计入，剩余部分进入「其他」。

内部接口 `GET /api/telemetry/gpus` 只返回节点、设备和显存分类数据。浏览器展开时每 2 秒刷新，收起时每 12 秒刷新，隐藏时暂停。节点失联会保留节点名和状态，汇总只计算成功采到的设备。

#### PAN 修复加速

随同发布前端和后端修复适配器。作业会在推理期间准备 PAN 候选，直到回填时才等待剩余复制。首笔预制和 GPU 保温可分别启用。

- **首笔预制**。设置 `SR_PAN_CACHE_DIR` 为与 PAN 同一文件系统上的专用目录，由 API 和作业账号共同访问。每个缓存目录同一时间预制一景，最多存四份完成的候选。接管只等待当前 PAN 版本的复制。接口返回 `ready`、`busy` 或 `unavailable`，Viewer 对忙碌和网络失败做有限重试。待用副本在 180 秒后过期，每 30 秒清理一次。启用 Slurm 场景沙箱时使用作业内复制。
- **作业回收**。Linux 使用场景锁和作业所有权记录。适配器退出后，独立清理进程回收未发布候选及私有输入。如果调度器结束整个作业控制组，下次获取场景锁时会回收可识别的遗留工件。缺少所有权记录的旧版场景锁仍需人工核实。
- **GPU 保温**。在 Linux 本机执行器上部署最新的 `code_0817_prod_slurm.py` 到 `SR_BUNDLE_DIR` 并设置 `SR_SR_SCRIPT=code_0817_prod_slurm.py`。设置 `SR_GPU_WARM_IDLE_SEC=120` 开启，设为 `0` 关闭。每个服务账号在每张选定 GPU 上最多一个工作进程，推理串行。保温启动失败时可在派发前回退到冷启动。物理卡默认 1 号，可通过 `SR_REPAIR_GPU` 指定。生产预检同时校验执行器配置和实际修复用卡。
- **验收**。分别跑冷启动、连续两单、空闲超时后三组，查作业计时报告里的 `copy_candidate` 来源、`wait_candidate`、`first_mask_to_publish`、模型加载、缓存命中和显存字节数。比较作业提交到发布的时间，并在首笔预制期间观察 Viewer L0 响应。使用合成场景验证通过后，真实盘阵和 GPU 数据需在部署环境采集。

#### 超分局部微调

在 Viewer 的工具栏中打开已完成局部 SR 的正式 PAN，选中已有 ROI 或把调整区域移到视野中央。默认从视野中心取 1024×768 像素，选区边长上限 1280 像素，四周保留最多 96 像素上下文。支持带原生地理参考的自包含单波段 UInt16 TIFF。预览与应用都要求服务端 GDAL 和匹配的 NumPy 绑定可用。

- 版本绑定使用已完成作业的配置、发布回执及掩码身份。新版回执包含发布掩码身份，旧回执仅在提交配置有可验证的掩码版本时可用。
- 预览和发布都以当前成品为基准。先对同一原修复掩码内的有效四邻域计算锐化残差，再围绕所选调整区域的固定 DN 均值应用对比度和亮度，最后按最近偶数取整并裁剪到实际位深。产生 NoData 的参数组合会被拦截。边界 DN 差取调整范围内与原掩码外相邻的有效像元差值均值。
- 「应用本次微调」在场景锁内创建完整候选和独立备份，逐块校验候选后原子替换正式 PAN。日志和备份保存在场景的 `Debug/.sr-fine-tune/`，预留两份完整 TIFF 的工作空间。旧 SR 回执保留作历史依据。撤销也通过候选校验和原子替换完成。
- 若进程在发布中断，下次打开同景时根据持久事务记录核验正式路径并收尾。遇到无法匹配的外部版本时，接口会要求核对记录。Viewer 在应用或撤销后按新源版本刷新概览及瓦片。
> 生成器文件名 `gen_slurm_variant.py` 是历史遗留，生成的是与执行器无关的平台变体。
>
> ⚠️ **没配 `SR_SR_SCRIPT` 就等于跑原脚本**，而原脚本有三处会咬人：`gpu_count != 4` 守卫在
> 单卡下恒真 ⇒ 作业 `exit(3)`；强行把 `CUDA_VISIBLE_DEVICES` 写成 `0` ⇒ 并发作业全挤 0 号
> 卡；失败时执行 `systemctl stop slurmd.service`（本机直跑时以 `User=nginx` 身份执行是权限拒绝；
> 若有 root 进程跑它，会**真把节点从调度池里摘掉**）。

env——`sr-api.service` 里除工作目录新旧名二选一外，下面其余项必填；node81-135 实测值（详见 service 内注释）：

| env | node81-135 实测值 | 说明 |
| --- | --- | --- |
| `SR_EXECUTOR` | `local` | `slurm`（仓库默认）/ `local` 二选一。**真机必须显式写 `local`**，否则会走已冻结的调度分支 |
| `SR_PYTHON` | `/run/media/root/SSD/program/anaconda/installed/envs/torch1.9.1py36/bin/python` | **SR 生产解释器**（py3.6 + torch + GDAL + ImgHistMatch.so），与平台 venv `/opt/sr-venv`（py3.9）平行、互不污染——后端不 import SR/torch/GDAL，只在运行脚本里写一行解释器路径，由子进程解析。2026-09-14 实测：**torch 1.10.2+cu113 / GDAL 2.4.0**（目录名里的 1.9.1 ≠ 实际版本）。2026-09-15 `ls -d` 复核：该前缀存在，可直接照抄（备选的 `/media/node81-135/SSD` 不存在） |
| `SR_BUNDLE_DIR` | `/DiskArray/tmp/wangrz/mmsr_bundle_240617/codes` | `code_0817_prod.py` / `models` / `utils` / `options` 所在目录；拼写以 `code_0817_prod.py:27` 的 `load_library()` 为准 |
| `SR_WORK_DIR` | `/DiskArray/tmp/wangrz/sr_agent_work` | **执行器中立的新名字**（推荐）。config.xml、运行脚本、子进程日志、`.local_job_seq` 与 `.local_jobs.json` 的落盘处；优先于旧变量，必须是 **nginx 可写**的本机/盘阵路径 |
| `SR_SLURM_WORK_DIR` | 同上 | **历史变量名**，继续兼容；`SR_WORK_DIR` 未设时生效。**不要同时给两者设不同值** |
| `SR_SR_SCRIPT` | `code_0817_prod_slurm.py` | 作业跑哪个超分脚本（相对 `SR_BUNDLE_DIR`）。**不配 = 跑生产原脚本**，见上面的警告 |
| `SR_VERIFY_SCRIPT` | `verify_sr_run.py` | 作业内契约校验器（相对 `SR_BUNDLE_DIR`）。不配也会跑这个名字，显式写出来是为了可审计。⚠️ 该文件必须是本批版本，否则终态可能判错（§7.3） |
| `SR_LOCAL_GPU` | `0` | 透传成子进程的 `CUDA_VISIBLE_DEVICES`（本机多卡时选哪张）。只有 `SR_EXECUTOR=local` 时生效 |

选配：

| env | 说明 |
| --- | --- |
| `SR_LOCKED_DIR` | **一旦设置，`POST /api/queue` 只接受这一个 `lq_path`**（两侧去尾部 `/` + `realpath` 后比较），不匹配返回 400；不设 = 任意白名单内路径 |
| `SR_SANDBOX_ROOT` | 只对调度器分支有效；`SR_EXECUTOR=local` 时被强制忽略（§7.5） |
| `SR_LOCAL_JOB_TIMEOUT_SEC` | 本机子进程墙钟上限（秒）；0/不配 = 不设上限。超时杀整棵进程树并报 TIMEOUT |
| `SR_PREFLIGHT_IMPORTS` / `SR_PREFLIGHT_*_TIMEOUT_SEC` | 本机生产预检的导入模块（缺省 `torch,osgeo,numpy`）与 Python/GPU 超时（缺省 30s / 5s）；模型权重按 config.py 默认 OPT 检查 |

改完 `systemctl daemon-reload && systemctl restart sr-api`（`backend/config.sr_runtime()` 在进程内缓存
一次，不 restart 不生效；已经生成并提交的作业不受影响——脚本名是**生成时**写进运行脚本文本的）。

### 7.2 两个权限坑（都用 `sudo -u nginx` 验）

- 平台以 `User=nginx` 运行，它起的 SR 子进程**也以 nginx 身份执行**——不是 root；
- 因此 `SR_SLURM_WORK_DIR` 与 `SR_BUNDLE_DIR` 都要 **nginx 可读写/可读可执行**：

  ```bash
  sudo -u nginx touch <WORK_DIR>/w && echo OK                      # ✓= OK
  sudo -u nginx test -r <BUNDLE>/code_0817_prod.py && echo OK      # ✓= OK
  sudo -u nginx <SR_PYTHON> -c "import torch, osgeo" && echo OK    # ✓= OK
  ```

  写不了 `SR_SLURM_WORK_DIR` 的直接后果：API 自己就写不出 config.xml/运行脚本，提交必失败。
- **`lq_path` 必须 nginx 可写**（本机直跑没有沙箱这层缓冲）：SR 就地写产物与 `Debug/`，
  校验器的判定文件 `_SREXIT_<job_id>.txt` 也写在那里。写不出的后果是该任务永远 `UNKNOWN`。

  ```bash
  sudo -u nginx touch <lq_path>/Debug/w && echo OK                 # ✓= OK
  ```

### 7.3 终态怎么判（**只看判定文件，不看进程退出码**）

终态由作业内校验器写盘、平台读盘：

```text
<DatarootLQ>/Debug/_SREXIT_<job_id>.txt        # job_id=… / sr_exit_code=… / verdict=0|90 / skip=0|1 / reason=…
```

映射：`verdict=0` → **COMPLETED**（含 `skip=1` 的云量跳过——合法跳过不是失败）；`verdict!=0` → **FAILED**。

关键点：**进程退出码 0 不代表成功**。有一批静默失败（输入 PAN 缺失、RC 步尺寸不符、config 缺失等）
同样是 `exit(0)`，且都发生在 SRLOG 建立之前——过去会被固化成 COMPLETED。退出码 90 就是为此引入的
（契约 §2.3）：*退出码 0，但契约不满足*。

> 调度器账务（`sacct`）在真机上永久不可用（`AccountingStorageType=accounting_storage/none`），
> 所以终态从来不走它；当前本机直跑路线更是完全不查调度器，`local_exec.status()` 只读这个文件。

### 7.4 就绪与否的三条判定

```bash
sudo -u nginx $SR_PYTHON -c "import torch, osgeo" && echo PY_OK        # 解释器链得到
sudo -u nginx touch $SR_SLURM_WORK_DIR/w && echo WORK_OK               # 工作目录可写
curl -s http://127.0.0.1/api/health                                    # 服务活着
```

这三条只验「环境具备不具备」，不验链路。真正的验收按
`docs/status/real-machine-acceptance.md` §D 走：真实提交 → 单槽串行 → 静默失败不被标成成功 →
幂等回归 → 云量跳过 → 取消 → 重启校准；运行期规则见 `docs/status/sr-local-execution.md`。

### 7.5 沙箱（仅调度器存量；本机路线强制关闭）

> 本节解释「SR 会写 `DatarootLQ`」这件事，那部分与执行器无关，是选 `lq_path` 时该知道的；
> 但**沙箱本身只对调度器分支生效**——`SR_EXECUTOR=local` 时 `run_sr.sandbox_scene_paths`
> 恒返回 `None`，配了 `SR_SANDBOX_ROOT` 也不生效（产物就是要落在输入旁边）。

**SR 对它的 `DatarootLQ` 不是只读的。** [`SR_code/util.py:1282`](../SR_code/util.py#L1282)
（`writeTiff`）把产物 tif、`Debug/` 日志与 meta.xml 更新都写进这个目录；写产物之前还会把
**输出路径上已存在的同名文件**改名：

```python
os.rename(path + tiftype, path + "_NOSR" + tiftype)   # 首跑时该文件不存在，改名不生效
```

`path` 是**输出路径**（[`code_0817_prod.py:582`](../SR_code/code_0817_prod.py#L582)：
`<输入名>_<Suffix>.tif`），不是输入。平台恒定非空 `Suffix`，所以这一步平时碰不到源图——首跑时
目标不存在（`FileNotFoundError` 被吞掉），重跑时被改名为 `<输出名>_NOSR.tif` 的是上一次的产物。
只有 `Suffix` 为空、输出名 == 输入名时才会动到源图（契约 §2.4 第 1 条），平台不接受空 `Suffix`。

但「写产物 + 写 `Debug/` + 改 meta」本身就够了：所以「用户在前端填了一个盘阵路径」的准确含义是
**「那个目录会被写入」**。写生产目录 = 动生产数据。

配了 `SR_SANDBOX_ROOT` 之后，作业的**第一步**是复制，SR 全程只碰副本：

```text
<SR_SANDBOX_ROOT>/<任务指纹前12位>/
└── <场景目录名>/      ← cp -a 自 lq_path，**目录名必须原样**
    ├── <目录名>.tif          ← SC 步的输入名由目录名推导：osp.basename(lq_path) + file_type
    ├── <目录名>_<suffix>.tif   ← SR 写的产物（输入 <目录名>.tif 原样不动）
    └── Debug/               ← SRLOG + 退出码文件
```

**每次作业都重新复制**（先 `rm -rf` 再 `cp -a`），不做「已存在就跳过」的优化：同一组参数
失败后重跑时，源可能已经修好，跳过复制会让人对着旧副本排查——省几分钟，赔一下午。

三件事因此成立：**生产目录只读**；`exit_code_file_for()` 从 config.xml 的 `DatarootLQ`
（已指向副本）反推出同一个退出码文件路径，平台照旧能读到终态；`/api/queue` 每行多一个
`run_dataroot` 字段，说明产物到底落在哪儿（`params.lq_path` 是用户填的原路径，两者在开启沙箱时
不同）。

注意事项：

- **空间**：每任务一份完整副本。一个 ~5 GB 的场景目录，跑完约 15 GB（副本 5 + 产物 5 + 源目录
  里自带的 `_NOSR` / `_ori` 等派生件）。
  验收跑完手工清：`rm -rf <SR_SANDBOX_ROOT>/<指纹前12位>`；
- **权限**：`SR_SANDBOX_ROOT` 要 **nginx 可写**（作业以 nginx 身份跑），装法：

  ```bash
  mkdir -p /DiskArray/tmp/wangrz/sr_sandbox
  chown nginx:nginx /DiskArray/tmp/wangrz/sr_sandbox
  sudo -u nginx touch /DiskArray/tmp/wangrz/sr_sandbox/w && echo OK   # ✓= OK
  ```

- **值的格式**：必须是不含空格 / 引号 / `` ` `` / `..` 的绝对路径——它会拼进作业脚本里一行
  `rm -rf "<根>/<指纹>"`。非法值在**提交时**报 `ValueError`，不会静默降级；
- **时间**：复制发生在作业内，算进 `--time`（默认 2h）。大场景 + 慢盘时留意；
- **不配就是阶段 6 的生产形态**：SR 直接写 `lq_path`（产物 + `Debug/` + meta 更新），平台恒定
  非空 `Suffix`，源图不改名也不删除。上游生产管线用空 `Suffix` 就地写时才会把原图改名为
  `*_NOSR.tif`（契约 §2.4 第 1 条），平台不走那条路。所以阶段 6 之后关掉沙箱是正常的，
  只是那一刻起，前端填什么路径就写什么路径。
- **与产物预览急生成的关系（2026-09-20）**：作业转 COMPLETED 后，后端会顺手把**产物那一份**
  预览生成掉（见 `deploy/sr-api.service` 里 `SR_PRODUCT_PREVIEW_DIV` 那段）。沙箱**实际生效**时
  产物落在私有副本上、盘阵里根本没有产物，这项会自动跳过并在队列行上写
  `skipped: sandbox`（如实跳过，不是故障，也不会往临时盘撒文件）。
  **判据是沙箱有没有真生效，不是这个 env 在不在**：`run_sr.sandbox_scene_paths` 在
  `SR_EXECUTOR=local`（§7.6 那条最小原型路线）时恒返回 `None` —— 所以真机上现在配着
  `SR_SANDBOX_ROOT` 但跑 local，**急生成照生成**，别照「配了沙箱就不会生成」去理解。

### 7.6 运行期行为与产物命名（`SR_EXECUTOR=local`）

要的是「前端点一下 → 本机直接跑对应目录的掩码和 `.tif`」，不经过调度器。实现方式是把提交动作
换成起 `bash` 子进程：`run_sr.build_batch_script()` 生成的运行脚本本身是合法 bash（`#SBATCH`
行在 bash 眼里就是注释），所以整条链路（config.xml → 作业内校验器 → 判定文件 → 读盘定终态）
一行不改地复用。

```ini
Environment=SR_EXECUTOR=local
Environment=SR_LOCKED_DIR=<试验目录>      # 可选，见 §7.1
Environment=SR_LOCAL_GPU=0
```

**产物后缀的来源（2026-09-16 改）**：请求不带 `suffix` 时，平台读 `$SR_BUNDLE_DIR` 下
SR 团队自己的配置文件（`sfsr_confgig_test_espan2_cuda1.xml`，同时兼容另一种拼写
`sfsr_config_...`）里的 `<Suffix>` 作为默认值，读不到或不合法才回落到内置的 `sr`。
原 `SR_SUFFIX_DEFAULT` 环境变量同日**作废**，设了也不会被读（`tests/test_config.py`
有回归测试钉住）。改后缀请改那份 XML，不要再往 systemd 单元里加变量。

执行器的行为（`backend/services/local_exec.py`）：

- **单槽串行**：同一时刻只跑一个作业（模块级锁当槽位），后到的排队 `PENDING`，前一个结束才
  `RUNNING`。日志 `<工作目录>/<运行脚本名>.<job_id>.out`（工作目录 = `SR_WORK_DIR`，未设时
  回退旧 `SR_SLURM_WORK_DIR`）；
- **job_id**：自增整数，序号持久化在 `<工作目录>/.local_job_seq`，sr-api 重启不重复
  （`_SREXIT_<job_id>.txt` 靠它不串号）。作业脚本里显式带 `--job-id <id>`；
- **重启恢复**：队列与 PID 写入 `<工作目录>/.local_jobs.json`。sr-api 启动时恢复 queued
  记录、按 PID 接管仍存活的 running 记录；同一 job_id 不会启动第二个子进程。service 用
  `KillMode=process` 让子进程跨重启存活。已被系统杀掉且无判定文件的作业仍是 UNKNOWN；
- **超时**：`SR_LOCAL_JOB_TIMEOUT_SEC` 到点杀整棵进程树，状态 `TIMEOUT`；
- **生产预检**：local + `SR_BATCH_PRODUCTION=1` 时检查 bash、工作目录、`SR_PYTHON` 导入、
  算法入口、模型权重与 GPU；结果按 env 快照缓存，计划卡轮询不重复探测；
- **子进程环境**：从 sr-api 的环境复制后只改四件事——删 `VIRTUAL_ENV`/`PYTHONHOME`/`PYTHONPATH`
  （sr-api 跑在 `/opt/sr-venv` py3.9，别让这些变量漏进 conda py3.6）、`PATH` 前置
  `dirname(SR_PYTHON)`、设 `CUDA_VISIBLE_DEVICES`、设 `SR_EXECUTOR=local`；其余原样保留
  （**`LD_LIBRARY_PATH` 必须留**，torch/GDAL 靠它）；
- **终态判定不变**：仍然读 `<lq_path>/Debug/_SREXIT_<job_id>.txt`，`verdict=0` → COMPLETED、
  `90` → FAILED，**不看进程退出码**（§7.3 那批静默失败照旧）。读不到 = `UNKNOWN`；
- **cancel**：排队中的直接标记取消；已在跑的对整个进程组 `SIGTERM`（POSIX `killpg`；Windows 上
  退回 `taskkill /F /T`，否则只杀 bash 外壳、python 孙子进程会孤儿化并占着日志句柄）。

两条与本机直跑绑定的环境要求：

1. **不要指望 `SR_SANDBOX_ROOT`**。沙箱会把 `DatarootLQ` 指到副本目录，产物就落在那儿，
   直接违背「输出与原图同目录」这条需求——所以 `SR_EXECUTOR=local` 时代码强制关掉它，
   配了也不生效。写入目标就是用户填的 `lq_path`；
2. **`lq_path` 必须 nginx 可写**（没有沙箱这层缓冲）：SR 在同目录写产物
   `<目录名>_<suffix>.tif` 与 `Debug/`（输入 tif 不改名也不删除）。**每次真跑都要知道一次：
   同名旧产物会被改名为 `<同名>_NOSR.tif`，然后被新产物覆盖。**

掩码规则：请求里不传 `mask_path` 时，后端取 `<lq_path>/<目录名>_mask.tif`；文件不存在直接 400
（不静默退化成全图超分）。前端「提交 SR」按钮只对**盘阵场景**（有 `lq_path` 的行）可用，
本地打开的文件没有目录语义，按钮禁用。

验收步骤见工作单 §5.2：A 段只验后端（curl 提交 → `GET /api/queue` 看 PENDING → RUNNING →
COMPLETED → 看 `Debug/_SREXIT_<job_id>.txt` 的 `verdict=0` → 确认产物落在锁定目录）；
B 段换前端点击。完整勾选见 `docs/status/real-machine-acceptance.md` §D。

### 7.7 调度器存量（2026-09-14 中止，部署不读）

`backend/services/slurm.py`、`SR_SLURM_PARTITION` / `SR_SLURM_TIME` / `SR_SLURM_CPUS` /
`SR_SLURM_GRES` / `SR_SLURM_MEM` / `SR_SLURM_NODELIST` / `SR_SLURM_FAKE`、
`deploy/slurm/probe_slurm.sh` 与 `deploy/slurm/probe_structure.sh` 都是那条路线的留存物。
它们**不影响当前部署**：`SR_EXECUTOR=local` 时提交走 `local_exec`，`SR_SLURM_FAKE` 只有在
`executor=slurm` 时才被读。重启那条路线前先读 `docs/status/sr-local-execution.md` §三 与
`docs/status/timeline-archive.md` 里 2026-09-14 前后的记录，不要把本节当现状。
