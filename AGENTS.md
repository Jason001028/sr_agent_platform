# sr_agent_platform — 项目导航

> **默认开发规则（高优先级）**：本仓库的开发规划与代码实现默认使用 `karpathy-guidelines` skill，无需用户重复指定。规划时明确假设与验收标准，开发时优先采用简单方案，只修改与任务直接相关的代码，并验证结果。

> **真机命令**：给用户粘贴到终端执行的命令一律整理成**单行**。多行粘贴、heredoc 和续行会被终端截断。Python 使用 `-c "..."`，用分号连接语句。`find` 的多条件使用 `\( ... -o ... \)` 连成一行。

> **内网机 sr-api Python**：使用 `/opt/sr-venv/bin/python`。systemd 单元通过同一 venv 的 `/opt/sr-venv/bin/uvicorn` 启动，注释标为 Python 3.9。运行后端探针或检查 API 依赖时，直接使用该解释器的绝对路径。登录 shell 中的裸 `python` 曾解析到系统 Python 2.7。详见 [部署路径记录](docs/status/config_locations.md)。

> 本文件帮 Codex 会话快速定位文档与代码。文档全部归档于 `docs/`，分类索引见 [docs/README.md](docs/README.md)。

## 文档（先读哪个）

- **新手指南**：新接触本项目、想系统理解前后端结构/设计取舍，先读 [docs/knowledge/platform-tutorial.md](docs/knowledge/platform-tutorial.md)（从 0 开发教程），再进窗口交接。
- **窗口交接**：新会话先读 [docs/status/current-question.md](docs/status/current-question.md)（平台现状与交接入口），再读 [docs/experience/gui-experience.md](docs/experience/gui-experience.md)（经验），即可无断点继续。追溯某个决定的来历查 [docs/status/timeline-archive.md](docs/status/timeline-archive.md)（历史时间线），真机勾选查 [docs/status/real-machine-acceptance.md](docs/status/real-machine-acceptance.md)。
- **分类速查**：需求/计划 → [docs/planning/](docs/planning/)；经验 → [docs/experience/](docs/experience/)；规范 → [docs/conventions/](docs/conventions/)；背景知识 → [docs/knowledge/](docs/knowledge/)。
- **SR_CODE 生产管线**（局部超分算法 / 调用契约 / Windows 移植环境 / 生产场景命名）：问算法、对接契约、移植/环境踩坑、盘阵目录名怎么反推 → [docs/sr_code/](docs/sr_code/)（主题域类目，见 docs/README §二）。
- **新增文档**：先看 [docs/README.md](docs/README.md) §三分类规则，再落盘对应类目。

## 代码主产物

- [tif_viewer/tif-viewer.html](tif_viewer/tif-viewer.html) —— 遥感大 TIF 查看器（UTIF / geotiff 分块 / 稀疏条带 三路分派 + JPG 中间产物导出）。本地 vendor，离线可用。
- [quick-look.html](quick-look.html) —— 快速查看器（旧）。
- 测试：[.e2e/](.e2e/)（puppeteer-core + 无头 Chrome，本地 vendor；脚本**入库**、只忽略 `node_modules/`，跑法见 [docs/status/current-question.md](docs/status/current-question.md) §5）；测试图 [test-tifs/](test-tifs/)（gitignore）。

## 硬性约束（详见 gui-experience.md §1）

浏览器单次分配 ~2GB、Canvas 面积上限 16384²、CDN 不可达（必须本地 vendor）、真实大图仅在内网机盘阵（外网开发机读不到，结构靠用户回传 ENVI 头信息推断）。
