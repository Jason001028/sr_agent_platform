# Agent 模型算力归属与 GPU 探针

> 日期：2026-12-05 · 状态：评审（命令按仓库接口核对，目标节点待实测）

算力面板将 Agent 显存归到**运行模型推理进程的节点**，包括模型权重常驻占用。Agent 发起的超分作业仍计入 SR，按作业进程及其执行节点识别。排查顺序为模型进程 → 节点采样 → 平台汇总 → 面板。

命令面向部署环境的 Linux Bash，每个代码块都是一条可独立粘贴的命令。示例使用模型节点 `gpu02`、模型服务 `vllm.service`、采样端口 `8792` 和本机平台 API 端口 `8000`，执行前替换为实际值。

## 1. 在模型节点查 GPU 进程与 cgroup

确认当前主机名与时钟，后续与平台 API 主机上的同一结果比较。

```bash
hostname; date -u '+%Y-%m-%dT%H:%M:%SZ %s'
```

查询物理 GPU 与计算进程。使用 GPU UUID 关联两份输出，显存单位为 MiB。

```bash
nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used --format=csv,noheader,nounits
```

```bash
nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory --format=csv,noheader,nounits
```

查看模型 systemd 单元的主进程及 cgroup。非 systemd 托管时，直接从上一条命令取得 GPU PID，再查看该 PID 的 cgroup。

```bash
systemctl show vllm.service -p ActiveState -p SubState -p MainPID -p ControlGroup
```

```bash
gpu_pid=12345; ps -p "$gpu_pid" -o pid,ppid,user,comm; awk -F: '{print $3}' "/proc/$gpu_pid/cgroup"
```

PID 应填 NVML 看到的宿主机 PID。实际使用 GPU 的常是模型服务的 worker，核对它是否位于对应的服务 cgroup 或子组。容器场景在宿主机执行，以采样服务可见的 PID 和 cgroup 为准。配置多个模型 worker 组时，用逗号分隔其精确路径。

## 2. 检查采样配置

| 部署位置 | 配置项 | 示例与判据 |
|---|---|---|
| 模型节点的采样服务 | `SR_GPU_NODE_NAME` | `gpu02`，与平台映射的键和节点接口返回的 `node` 一致 |
| 模型节点的采样服务 | `SR_GPU_AGENT_CGROUPS` | `/system.slice/vllm.service`，以第 1 节查到的实际路径为准 |
| 模型节点与平台 API | `SR_GPU_NODE_TOKEN` | 两边使用同一个令牌，通过各自服务环境配置 |
| 平台 API | `SR_GPU_REMOTE_NODES` | `{"gpu02":"http://gpu02:8792/api/telemetry/node"}` |
| 平台 API | `SR_GPU_AGENT_NODE` | 模型 URL 经过反代或使用别名时显式指定 `gpu02` |

未显式配置 `SR_GPU_AGENT_NODE` 时，平台用 `SR_LLM_BASE_URL` 的主机匹配已配置的远端节点；本机地址匹配本机采样器。模型与平台 API 同机时，在 API 服务环境配置 `SR_GPU_AGENT_CGROUPS`，直接检查汇总接口即可。若启用 `SR_LLM_MOCK`，汇总的 `agent_node` 为 `null`。

如需核对平台 API 进程读到的配置，在平台主机执行以下命令。输出只含指定节点、远端节点名、模型 URL 主机及令牌是否已设置。

```bash
api_pid=$(systemctl show -p MainPID sr-api.service | cut -d= -f2); [ "$api_pid" -gt 0 ] && sudo python3 -c 'import json,sys; from pathlib import Path; from urllib.parse import urlsplit; e=dict(x.split(b"=",1) for x in Path(sys.argv[1]).read_bytes().split(b"\0") if b"=" in x); print("agent_node",e.get(b"SR_GPU_AGENT_NODE",b"").decode()); print("agent_cgroups",e.get(b"SR_GPU_AGENT_CGROUPS",b"").decode()); print("model_host",urlsplit(e.get(b"SR_LLM_BASE_URL",b"https://api.openai.com/v1").decode()).hostname); print("remote_nodes",list(json.loads(e.get(b"SR_GPU_REMOTE_NODES",b"{}")))); print("token_set",bool(e.get(b"SR_GPU_NODE_TOKEN"))); print("llm_mock",e.get(b"SR_LLM_MOCK")==b"1")' "/proc/$api_pid/environ"
```

需要单独部署远端采样服务时，使用部署说明中的启动命令。以下步骤针对已经运行的采样服务。 [算力面板部署说明](../../deploy/README.md#服务器算力面板)

## 3. 从平台主机请求节点采样接口

从实际发起汇总请求的主机执行。按提示输入采样令牌，令牌不会回显，也不会作为 `curl` 的命令行参数传入。

```bash
(read -rsp '采样令牌: ' gpu_token && printf '\n' >&2 && printf 'header = "Authorization: Bearer %s"\n' "$gpu_token" | curl -q --config - --noproxy '*' --fail --silent --show-error --max-time 5 'http://gpu02:8792/api/telemetry/node')
```

在模型已经加载时检查响应：

| 字段 | 预期 |
|---|---|
| `node` | 与 `SR_GPU_REMOTE_NODES` 的键逐字一致 |
| `state` | 完整采样为 `ok`，`partial` 表示部分设备数据可用 |
| `sampled_at` | Unix 秒，与平台主机当前时间相差不超过 12 秒 |
| `agent_configured` | 目标节点为 `true`，表示已配置模型 cgroup |
| `gpus[].claims.agent` | 模型所在 GPU 的 Agent 进程显存，单位为字节 |
| `gpus[].process_complete` | `true` 表示该卡的进程显存采集可用 |

如果节点使用 `source: "nvidia-smi"` 回退，节点接口仍可返回整卡已用量，进程归属则显示待确认。可在模型节点用采样服务实际使用的 Python 环境检查 NVML。

```bash
python -c "import pynvml as nv; nv.nvmlInit(); print('devices=',nv.nvmlDeviceGetCount()); nv.nvmlShutdown()"
```

## 4. 从平台汇总接口核对前端数据

在平台 API 主机执行。保留完整 JSON 方便对照节点名、GPU UUID 和显存分类，面板读取的是同一接口。

```bash
curl --fail --silent --show-error --max-time 5 'http://127.0.0.1:8000/api/telemetry/gpus' | python3 -m json.tool
```

| 检查项 | 通过条件 |
|---|---|
| 模型节点 | 顶层 `agent_node` 与实际模型节点一致 |
| 节点状态 | 对应节点在 `nodes` 内，采样可用且 `agent_configured: true` |
| GPU 归属 | 模型所在卡的 `agent_bytes` 有实测值，与节点接口按 UUID 对得上 |
| SR 归属 | 已有 SR 作业期间，执行节点上对应 GPU 的 `sr_bytes` 有实测值。Agent 和 SR 共用一张卡时可分别显示 |
| 整卡显存 | `used_bytes = agent_bytes + sr_bytes + other_bytes`，`total_bytes = used_bytes + free_bytes` |

模型进程持有常驻权重时，空闲也可能有 `agent_bytes`。这是模型服务级显存指标。两次查询相隔不同采样时刻，进程与整卡统计也可能短时不同步；以相同 GPU UUID、相近采样时刻和趋势为准。

## 5. 常见结果与排查顺序

| 结果 | 先查哪里 |
|---|---|
| 节点接口返回 401 | 检查两端令牌配置与 Bearer 请求头 |
| 节点接口连不上，或汇总显示 `unavailable` | 从平台主机直连采样端点，检查管理网、节点名、时间差与采样服务日志 |
| 汇总的 `agent_node` 为 `null` 或指向代理 | 核对 `SR_LLM_MOCK` 与模型端点，必要时设置实际的 `SR_GPU_AGENT_NODE` |
| 节点可用但 `agent_configured: false` | 查采样服务环境中的 `SR_GPU_AGENT_CGROUPS`，同机时查 API 服务环境 |
| 模型进程在 GPU 上但 `claims.agent` 为零 | 按 GPU PID 核对模型 worker 的 cgroup，并检查采样服务账号能否读取宿主机 `/proc` |
| `source: "nvidia-smi"` 或 `process_complete: false` | 查采样服务的 Python 环境、NVML 可用性及进程可见性 |
| 节点接口有 `claims.agent`，汇总却没有相应的 `agent_bytes` | 先比较节点返回名、远端映射键与顶层 `agent_node`，再核对 GPU UUID 是否重复 |

如果采样服务由 systemd 管理，替换下列示例单元名查看最近日志。

```bash
journalctl -u sr-gpu-telemetry.service -n 80 --no-pager
```

面板验收可选平台使用期间的一次真实 Agent 回复与一条已有 SR 作业，分别对照 GPU UUID、节点和归属字段。保留节点与汇总 JSON 样本，分享前移除环境敏感信息。

[部署配置](../../deploy/README.md#服务器算力面板) · [节点与汇总接口](../../backend/api/gpu_telemetry.py) · [采样与归属规则](../../backend/services/gpu_telemetry.py)
