# Qwen 离线训练、量化与内网部署任务书

## 给执行 Agent 的提示词

请在家用台式机的外网工作目录 `E:\Qwen3.8-finetune` 审计现有交付物，补齐两套模型、训练环境、量化工具和可复用的离线依赖库。按下文顺序实际构建、测试、打包并生成内网操作手册。目标是一次跨网后，内网人员无需访问镜像源，即可从本地运行 4B LoRA、验证 9B 和 27B、合并适配器并量化为 GGUF。最终目标是完成 27B 参数高效微调。

保留原文件，在 `releases/<版本号>/` 新建交付目录。只把该版本的完整目录传入内网。先核算可用空间，避免重复复制权重。不得覆盖原环境、修改生产服务、上传业务数据或把令牌写入交付物。遇到阻塞时保留日志，继续独立模块。没有内网或 GPU 时交付真机脚本并标记待验证。禁止把下载成功、导入成功写成训练通过。

## 1. 目标机与约束

| 项目 | 已知条件与操作约束 |
|---|---|
| node81-135 | CentOS 7.6 x86_64，内核 3.10，glibc 2.17。重新采集版本和可用内存 |
| GPU | 4 × RTX 3090 24 GiB，sm_86，驱动 535.183.01。系统 nvcc 11.0，驱动显示的 CUDA 12.2 不能代替编译工具链 |
| 生产服务 | GPU 0 保留给 llama.cpp，127.0.0.1:8080。sr-api 可能使用其他卡。运行前检查占用，默认只试一张空闲卡。四卡实验须另有维护窗口 |
| 隔离 | 不改系统 glibc、驱动、CUDA、base、/opt/sr-venv、systemd 或生产模型。禁止开启 preserve_reasoning。不要假定有 Docker、Apptainer 或联网条件 |
| SSD | 历史余量约 547 GB，部署前重测。运行根目录为 `/run/media/root/SSD/workspace/wangrz/sr-sft` |
| 盘阵 | 候选归档根目录为 `/DiskArray/tmp/wangrz/llm-offline`。确认保留策略、配额和权限后才可作为长期副本。否则使用已确认的持久目录，保留原始转运介质 |

## 2. 先审计，再构建

### 2.1 沿用现有构建方式

家用台式机统一使用 E 盘存放模型、原始脚本、离线依赖及最终交付包。WSL2 默认路径为 `/mnt/e/Qwen3.8-finetune`。构建前在 WSL2 Bash 中核实挂载和容量，若缺少已有 27B 权重或旧包，先核对实际存放位置，避免重复下载。

```bash
export SFT_ROOT="$(wslpath -u 'E:\Qwen3.8-finetune')" && test -d "$SFT_ROOT" && df -h "$SFT_ROOT" / && docker system df
```

Docker 将 `$SFT_ROOT/scripts` 只读挂载到 `/scripts`，将预先创建的 `$SFT_ROOT/releases/<版本号>` 读写挂载到 `/out`。适配旧脚本中相对路径读取的 check.py 和 install.sh。Conda 环境及 CUDA 编译临时文件留在 Linux 原生文件系统。单独检查 WSL2 和 Docker 虚拟磁盘所在盘的余量，E 盘工作目录不会自动改变虚拟磁盘位置。

外网在 Windows 上通过 WSL2 启动 Docker，使用 manylinux2014 x86_64 容器构建。内网直接运行迁移后的 Linux 环境，无需安装 Docker、WSL2 或新的 Conda。交付时保存 Dockerfile、镜像摘要、启动命令、挂载路径、Miniconda 安装器版本与校验值。

1. 在容器中核对 glibc 2.17。通过 Miniconda 创建独立 Python 3.10 环境，沿用原脚本的 `/opt/sft-env` 构建路径。使用该环境的 pip 安装并锁定依赖，运行 pip check。复查 Pillow 图像读写和 SoundFile 的 libsndfile 加载。
2. 用构建工具环境中的 conda-pack 打包。原脚本使用 0.8.1。将新包输出到独立版本目录，避免原脚本的 --force 覆盖旧包。
3. 在断网的干净容器中解压到不同路径，不挂载原构建环境和下载缓存。执行新路径下的 conda-unpack，复测依赖、真实模型配置和微型 LoRA CPU 训练。保留原始压缩包用于跨网，切勿重新打包已修复路径的测试副本。
4. 生成 SHA256 清单，跨网后按第 5 节部署，在内网最终路径重新解压和修复路径，按第 6 节完成 GPU 验收。

**已有结果（据原构建记录）**　swift-el7.tar.gz 约 3.19 GiB，采用 Python 3.10、PyTorch 2.6.0+cu118、MS-SWIFT 4.6.2。已处理 Pillow 编译依赖及 SoundFile 动态库缺失，通过异地解压、框架导入和微型 Qwen3 LoRA CPU 测试。上述结果只适用于旧包。内网 GPU、真实 Qwen3.8-27B 加载和 QLoRA 均待验证。

### 2.2 审计与兼容性验证

1. 读取原 `packages/{install.sh,check.py,requirements.lock,SHA256SUMS,swift-el7.tar.gz}` 和 `scripts/{build.sh,build.log}`。校验哈希，在隔离 Linux 目录解包，比对真实包清单、Python ABI、动态库和构建记录。旧安装脚本有固定目标路径，禁止直接复用到新版本。
2. 目前锁文件记录 torch 2.6.0+cu118、MS-SWIFT 4.6.2、Transformers 4.57.3。已有 27B 配置声明 `Qwen3_5ForConditionalGeneration` 和 `qwen3_5`。旧 check.py 仅测微型 Qwen3。先用真实目录离线加载 AutoConfig、Tokenizer、Processor 和工具调用模板，记录完整异常。不要通过修改 model_type 绕过问题。
3. 在 Linux x86_64 构建并复测。Windows 只作存储和调度。对 Python 扩展及二进制检查 GLIBC、GLIBCXX、缺失共享库、CUDA 架构和驱动要求。在旧用户空间测试后仍需真机验证内核、GPU 和 NCCL。容器共享宿主内核。
4. 建立兼容矩阵，每行填写候选版本、取得来源、构建平台、依赖约束、实测平台、结果、失败原因和替代方案。若旧系统无法承载现代框架，保留旧包并单独列出现代 Linux 备选环境及迁移条件，不承诺原机可用。

## 3. 模型资产

| 官方仓库 | 操作 | 验收用途 |
|---|---|---|
| [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B) | 新下载 | 单卡端到端闭环 |
| [Qwen3.5-9B](https://huggingface.co/Qwen/Qwen3.5-9B) | 新下载 | 中等规模业务训练 |
| [Qwen3.8-27B](https://huggingface.co/Qwen/Qwen3.8-27B) | 校验现有约 55.6 GB，按同一修订补缺 | 生产规模训练 |

下载表中完整官方后训练版本，避免另选 Base、FP8 或 GGUF。固定每个仓库的 commit，记录许可、大小和逐文件 SHA256。保留全部分片、索引、配置、词表、对话模板、图像与视频处理器。核对索引引用的每个分片，排除 Git LFS 指针、空文件和指向外部缓存的链接。断开下载缓存后重测。三个模型约 82 GB，以实际清单为准。

## 4. 环境与依赖储备

**扩大离线库存，每个运行环境只安装一套验证过的组合。** 每个组合单独提供 conda-pack 包、精确版本锁、构建脚本、匹配的 wheel 及传递依赖。需从零重建 Conda 时还应携带对应 Linux 安装器、Conda 包缓存和本地可解析的显式清单。仅有 pip wheel 无法恢复 Python 和系统运行库。

| 组合 | 构建与验证要求 |
|---|---|
| legacy | 原包及配套脚本完整留存，单独归档 |
| train | 沿用 Python 3.10 和 torch 2.6.0+cu118，优先验证 MS-SWIFT 4.6.2、Transformers ≥5.9、qwen-vl-utils ≥0.0.14。联合解析 torch、torchvision、PEFT、Accelerate、TRL、datasets、pyarrow、safetensors、tokenizers、sentencepiece、protobuf、Pillow。若依赖冲突，记录具体约束，再单独试验 Python 3.11 或其他 torch 组合 |
| 分布式与量化训练 | 验证 FSDP 或 DeepSpeed ZeRO-3 权重分片。另测 bitsandbytes NF4 双重量化和 BF16 计算。当前官方 bnb Linux 包要求 glibc ≥2.24，需兼容构建或明确阻塞。不能用普通 DDP 或 ZeRO-2 解决单卡放不下基座的问题 |
| 转换与量化 | 单独锁定 llama.cpp 对应的 Python 转换依赖和 gguf-py。若与 train 一致可复用，否则交付独立轻量环境。提供兼容 EL7 的 CPU 量化程序和共享库 |
| 评测 | TensorBoard、pandas、scipy、scikit-learn、matplotlib、nvidia-ml-py、jsonschema、OpenAI 客户端，禁用外部遥测和实验上传 |
| 备用库存 | Transformers 4.57.3、主用 5.x、打包日最新稳定版分别配套依赖。储备 flash-linear-attention、causal-conv1d、flash-attn、Triton、CMake、Ninja、编译工具链。按空间再备 LLM Compressor、GPTQModel、torchao、LLaMA-Factory、vLLM、SGLang。区分已验证包和仅留源码的候选 |

参考 [MS-SWIFT 训练指南](https://swift.readthedocs.io/en/v4.6/BestPractices/Qwen3_8-Best-Practice.html)、[bitsandbytes 安装要求](https://huggingface.co/docs/bitsandbytes/installation)。检查打包日版本要求，禁止无上限升级已通过的主环境。

每套 wheel 放在独立的平铺目录中，包含完整依赖。pip 的 --find-links 不递归搜索子目录。用空缓存、禁网、全新路径执行安装和 pip check。源码包须附构建依赖，优先提前编译，排查首次训练时 JIT 编译或下载行为。

## 5. 交付目录和跨网流程

整个版本目录原样归档到持久存储。下表列出归档后还需复制或解压到 SSD 的内容。无需把全部备用依赖安装到内网。

| 版本目录 | 内网操作 |
|---|---|
| models/ | 按需复制完整模型到 SSD 的 models/，先 4B，再 9B、27B |
| packages/ | 压缩包留档。解压到 SSD 的 envs/版本号/环境名，最终路径执行一次 conda-unpack，之后不搬动 |
| wheelhouse/ | 保留在归档区，按环境名离线补包，先在独立副本测试 |
| sources/ | 保留源码、补丁和版本号，编译时复制到 SSD 工作区 |
| binaries/ | 复制所需程序及配套动态库到 SSD 的 binaries/版本号，按进程设置库路径 |
| scripts/ | 复制到 SSD 的 scripts/版本号，归档路径与运行路径由参数传入 |
| examples/ | 无敏感信息的工具调用 JSONL、训练配置、预期结果，按需复制 |
| manifests/ | 存放环境锁、修订、许可证、构建参数和兼容矩阵 |
| reports/ | 保存外网验收报告。内网新增结果单独写入 SSD 的 reports/，不要改动已校验的归档 |
| README.md、SHA256SUMS | 根目录保存操作手册和全量相对路径校验表，排除校验表自身 |

1. 外网生成文件数量、字节数、哈希清单和独立保存的清单摘要。按 200 GB 初估转运容量，先计算实际需要。若经 Windows 或非 POSIX 文件系统中转，用 tar 保留 Linux 权限和链接，避免重复压缩模型。
2. 内网先验证介质及归档完整性，再复制运行子集。SSD 计算峰值时计入环境解压、模型、检查点、合并权重、浮点 GGUF、量化输出和临时缓存。空间不足时按模型分批处理。
3. 安装器从归档路径读取，禁止写回归档。创建独立版本目录，已有同名目录时校验后复用或退出。设置 PYTHONNOUSERSITE、HF_HUB_OFFLINE、HF_DATASETS_OFFLINE、PIP_NO_INDEX，隔离旧环境变量。打印 PyCharm 可直接选择的绝对 bin/python 路径。
4. 数据集与训练产物写入 SSD 的 datasets/、outputs/。备份到已确认持久的内网目录。升级失败时切回旧解释器及脚本，保留失败目录和日志。

内网手册所有命令必须为单行。以下是部署前可直接执行的只读检查。

```bash
hostname; uname -mr; ldd --version | head -1; free -h; df -h /run/media/root/SSD /DiskArray/tmp/wangrz; findmnt -T /DiskArray/tmp/wangrz
```

```bash
nvidia-smi --query-gpu=index,name,driver_version,memory.used,memory.free --format=csv
```

进入已解包的版本根目录后执行完整性检查。

```bash
sha256sum -c SHA256SUMS
```

## 6. 必须交付的脚本及测试顺序

下列为待实现接口。每个脚本提供 --help、绝对路径参数、日志、失败退出码和一条可直接复制的真机命令。禁止自动停止服务、自动抢卡或覆盖既有输出。

| 脚本 | 通过条件 |
|---|---|
| preflight.sh、install.sh | 检查机器、磁盘、哈希、动态库，断网解压到新路径，pip check 和 swift sft --help 通过 |
| check_models.py | 三套真实配置和处理器可加载。渲染含工具定义、调用、返回的对话，验证训练模板和监督范围 |
| smoke_lora.sh | 真实 4B 跑至少两个优化步，loss 有限、目标层梯度非零、Adapter 参数变化，保存并重载，续训成功 |
| check_multi_gpu.sh | 空闲卡 NCCL all-reduce 结果正确，记录每卡峰值显存、通信错误和退出状态 |
| train_lora.sh、train_qlora.sh | 9B 和 27B 分别验证。27B 至少一种路线完成真实优化步并保存。逐项注明未通过的后端 |
| merge.sh | 用同修订原始浮点基座合并 Adapter，重载并与合并前固定输入比较，记录误差 |
| convert.sh、quantize.sh | 同一提交的 [llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/tools/quantize/README.md) 转换脚本和 llama-quantize，先生成 F16/BF16 GGUF，再生成 Q4_K_M。记录内存、耗时、体积和哈希 |
| evaluate.sh | 独立本地推理实例加载量化模型，工具调用可解析。对比原始、微调、量化三个阶段，记录失败样本 |

首先跑文本工具调用。冻结视觉编码器和投影层，LoRA 仅覆盖语言模型，检查可训练参数名。初始 rank 16、alpha 32、batch 1、梯度检查点开启。2048 仅作冒烟起点，统计实际模板长度，不能截掉目标动作。27B 根据资源选择 BF16 分片或 NF4 QLoRA，量化分片另行验证。若恢复多模态推理，必须另测视觉投影兼容性和实际图片输入。

业务数据沿用现有 Dataset Builder 的 next_action 样本和消息级监督。固定 30 题按场景隔离，不得进入训练、调参或量化校准。使用 Fixture 或 Replay 避免真实生产副作用。上报任务成功数/总数、工具选择、参数、审批、超时和失败类别，附时延、吞吐及显存。跨版本模型差异不能仅归因于参数量。

### 6.1 V2 单卡两步试训

将项目代码另行同步到内网，不改已经封包的 V2 目录。确认 install_qlora.sh 的 GPU 验收通过、GPU 3 空闲，在项目根目录执行。以下示例假设模型已复制到 SSD，Dataset Builder 的 manifest.json、train.jsonl 和 dev.jsonl 位于 datasets/pilot。根据实际位置替换路径，每次使用新的输出目录。

```bash
ROOT=/run/media/root/SSD/workspace/wangrz/sr-sft; ENV_DIR="$ROOT/envs/20261222-v2/qlora"; env -u PYTHONHOME -u PYTHONPATH PYTHONNOUSERSITE=1 PATH="$ENV_DIR/bin:/usr/bin:/bin" LD_LIBRARY_PATH="$(find "$ENV_DIR/lib/python3.10/site-packages/nvidia" -type d -name lib | paste -sd: -):$ENV_DIR/lib" "$ENV_DIR/bin/python" -m training.qlora --gpu 3 --model "$ROOT/models/Qwen3.5-4B" --dataset "$ROOT/datasets/pilot" --output "$ROOT/outputs/4b-smoke-01"
```

入口复用 training.export_swift.preflight 和 MS-SWIFT 4.6.2 的 swift.cli.sft。仅训练 train.jsonl，默认长度 4096，超长样本会被跳过。核对日志中的有效样本量、实际量化设置、可训练层和 loss。成功时输出 checkpoint-2，检查标准 LoRA 初始化下 B 权重非零且所有适配器张量有限。后续仍需独立验证重载、续训和评测。该入口不负责多卡或正式长训练。

## 7. 最终回报格式

输出版本根目录、总容量、各模型修订、环境锁、外网已通过项、内网待测项、阻塞项和回退步骤。每项标记「通过 / 失败 / 待真机 / 仅储备」，附命令、日志路径、机器与退出码。分别给出首次部署、仅补依赖、日常训练、量化、回滚五组单行命令。最后明确回答能否离线重装、4B 是否闭环、27B 是否实际训练、GGUF 是否实际加载。缺少真机证据时保持待验证状态。
