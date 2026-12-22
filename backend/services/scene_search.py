"""Scene search over the satellite-image archive (intranet disk array).

Defines the search interface and provides two backends behind it:

  * disk — walk a real directory (set SR_SCENES_ROOT) for TIFF/IMG/JPG files and
    parse scene metadata (satellite, sensor, date) from the filename. This is
    the real-array shape; pointing the root at the array mount is all the
    "integration" needed.
  * fake — deterministic synthetic rows used on the dev machine where the
    array is unreachable. Fake rows carry `fake: True` so callers never
    mistake placeholder paths for real files.

Filename convention (matches SR_code, e.g.
JL1KF02B03_PMS05_20260722125045_200524168_102_0034_001_L1_PAN_mask.txt):
the first `_`-separated parts are satellite and sensor, and the first
8..14-digit run is the acquisition timestamp (YYYYMMDD...). Unknown parts → None.

What counts as a scene (disk backend) is a whitelist, not a blacklist: the file
must sit in a *scene directory* — one containing `<dirname>_meta.xml` — and be
named either `<dirname>.<ext>` (the SC step's input) or `PAN.<ext>` (the RC
step's). Everything else in a scene directory is something else's input or
output: SR products and the input backup (_sr/_NOSR/_ori), the cloud map
(_cloud), thumbnails (_thumb), the ROI mask (_mask — it is an *input* to
"submit SR", not a scene), the backend's own `<stem>_preview.jpg` cache, and the
dozens of debug renders under `Debug/`. See is_scene_file.

Dragging a jpg in is a separate, equally closed rule (2026-09-21): its name must cut
cleanly to the scene directory name plus one of the three stage tails, *and* that
stage's own raster must sit next to it — `<目录名>.jpg` / `<目录名>_<suffix>.jpg` /
`<目录名>_<suffix>_NOSR.jpg`. See stage_of_jpg. Nothing here ever lists a directory.

产物名的规则本身是**按输入影像名**拼的，不是按目录名（SR_code/code_0817_prod.py:
`img_name[:-4] + "_" + suffix`，即 product_candidates）：SC 场景的输入是
`<目录名>.tif`，所以产物正好是 `<目录名>_<suffix>`；RC 场景的输入是 `PAN.tif`，产物
就是 `PAN_<suffix>.jpg` / `PAN_<suffix>_NOSR.tif`。**这个名字是对的，但里面没有任何
场景身份**（没有卫星段、没有成像时刻）—— 反推不出它是哪一天哪一景的目录，所以拖不
进来（resolve_scene 在反推那一步就 400 了，走不到这里）。RC 的产物今天只能从
`/siblings` 那条路看，它是拿输入影像名拼的。
"""

from __future__ import annotations
from typing import Optional

import re
from datetime import datetime
from pathlib import Path

# Raster extensions treated as scenes (TIFF primary; IMG common on the array).
# 有序元组是给 input_candidates 用的（"试过哪些"的诊断信息要求顺序稳定）；
# 集合供成员测试。
_RASTER_EXT_ORDER = (".tif", ".tiff", ".img")
_RASTER_EXTS = set(_RASTER_EXT_ORDER)
# 最小原型 §4.7：盘阵目录里预生成的 JPG 也要能列出并直接打开（8bit 显示就绪，
# 不需要后端再预览生成预览）。真值见 docs/status/phase4 —— 盘阵读 JPG 是既有做法。
_IMAGE_EXTS = {".jpg", ".jpeg"}
_SCENE_EXTS = _RASTER_EXTS | _IMAGE_EXTS
#: 场景目录的判据：目录里躺着一份 <目录名>_meta.xml。SR 脚本靠它判 RC/SC
#: （util.check_sr_previous_step），没有它的目录提交也跑不起来 —— 所以它同时也是
#: 「这个目录里的东西能不能提交」的判据。
_META_SUFFIX = "_meta.xml"

#: RC 步骤的输入文件名（util.get_l1_pan_tif_rcsc 的 RC 分支读的就是 PAN.tif）。
_RC_INPUT_STEM = "pan"

_TS_RE = re.compile(r"\d{8,14}")
_GF07_SCENE_RE = re.compile(r"(?:JX)?GF07[A-Z0-9]*_", re.IGNORECASE)
_KF_SCENE_RE = re.compile(r"(?:JL[0-9]+)?KF[0-9][A-Z0-9]*_", re.IGNORECASE)
_GF07_NOSR_NAME = "PAN_ori.tif"

#: `<SolarAzimuth/>`（无内容）与 `<SolarAzimuth></SolarAzimuth>` 都算 RC；
#: 有任何文本（含空白节点）都算 SC —— 与 util.check_sr_previous_step 的
#: minidom `childNodes.length == 0` 判据一致。
_SOLAR_AZIMUTH_RE = re.compile(
    r"<SolarAzimuth(?:\s*/>|>(.*?)</SolarAzimuth>)", re.S)


def is_scene_dir(path) -> bool:
    """该目录是不是一个可提交的场景目录（内含 <目录名>_meta.xml）。"""
    d = Path(path)
    return d.is_dir() and (d / (d.name + _META_SUFFIX)).is_file()


def is_scene_file(path) -> bool:
    """该文件是否算一个可列出的盘阵场景。

    白名单，两条同时成立：所在目录是场景目录（is_scene_dir），且文件名要么等于目录名
    （SC 步骤的输入 `<目录名>.<ext>`），要么是 `PAN.<ext>`（RC 步骤的输入）。

    这样一次挡住全部「别的东西的输入/产物」：SR 产物与输入备份（_sr/_NOSR/_ori）、
    云量图（_cloud）、缩略图（_thumb）、提交 SR 的输入掩膜（_mask）、后端自己预览生成的
    `<stem>_preview.jpg` 缓存，以及 Debug/ 下十几张调试图。此前用的是黑名单，每冒出
    一类新派生件就得补一条 —— 2026-09-15 真机接上盘阵时，18 行里有 16 行是这种脏数据。
    """
    p = Path(path)
    if not p.is_file():
        return False
    if p.suffix.lower() not in _SCENE_EXTS:
        return False
    if not is_scene_dir(p.parent):
        return False
    stem = p.stem.lower()
    return stem == p.parent.name.lower() or stem == _RC_INPUT_STEM


def input_candidates(dir_path) -> list[Path]:
    """场景目录里输入影像的候选路径（有序，恰好 6 个）。

    顺序即优先级：SC 步骤读 `<目录名>.<ext>`，RC 步骤读 `PAN.<ext>`；扩展名按
    `_RASTER_EXT_ORDER`。**只拼名字，不 stat、不列举** —— 调用方自己挑第一个
    存在的，或者把整串拿去做"试过哪些"的诊断信息。
    """
    d = Path(dir_path)
    return [d / f"{stem}{ext}"
            for stem in (d.name, _RC_INPUT_STEM.upper())
            for ext in _RASTER_EXT_ORDER]


def is_gf07_scene(dir_path) -> bool:
    return bool(_GF07_SCENE_RE.match(Path(dir_path).name))


def kf_ori_candidates(directory, body):
    directory = Path(directory)
    if not re.match(r"^(?:JL\d+)?KF\d", directory.name, re.I):
        return []
    stems = dict.fromkeys((body.stem + "_ori", directory.name + "_ori", "PAN_ori", "ori"))
    return [directory / (stem + ext) for stem in stems for ext in (".tif", ".tiff")]


def gf07_pan_body(dir_path) -> Optional[Path]:
    d = Path(dir_path)
    pan = d / "PAN.tif"
    return pan if is_gf07_scene(d) and pan.is_file() else None


def gf07_tiff_stage(directory: Path, source: Path, body: Path) -> Optional[tuple[str, str]]:
    if not is_gf07_scene(directory):
        return None
    if source.name.lower() == _GF07_NOSR_NAME.lower():
        return "nosr", ""
    if body.name == "PAN.tif" and source.stem == directory.name:
        return "product", "SC"
    return None


def is_scene_mask_tiff(directory: Path, source: Path) -> bool:
    scene = directory.name.lower()
    return source.suffix.lower() in ('.tif', '.tiff') and source.stem.lower() in (
        'pan_mask', f'{scene}_mask', f'{scene}_pan_mask',
    )


def kf_tiff_parent_stems(name: str) -> list[str]:
    """Candidate scene stems for a production-named KF stage TIFF."""
    if not _KF_SCENE_RE.match(name):
        return []
    stem = Path(name).stem
    candidates = [stem[:part.end()] for part in re.finditer(r"_(?:PAN|MSS)(?=_)", stem, re.IGNORECASE)]
    return [base for base in reversed(candidates) if jpg_stage_name(stem, base)]


def input_scene_path(dir_path) -> Optional[Path]:
    """该场景目录里的输入影像（= 提交 SR 时的 `lq_path` 指向的那份文件）。

    与 `is_scene_file` 同一套判据，但**只试 6 个固定文件名、绝不列举目录**
    （盘阵数据量大，任何形式的目录扫描都不可接受）。目录不是场景目录（缺
    `<目录名>_meta.xml`）、或 6 个候选一个都不在 → None。

    这里的判据同时决定两件事：能不能打开/提交，以及掩码该叫什么名字
    （见 `api/platform.derived_mask_path`）—— 两处必须同源，否则 PAN
    场景会写成 `PAN_mask.tif` 而提交时找的是 `<目录名>_mask.tif`。
    """
    if not is_scene_dir(dir_path):
        return None
    d = Path(dir_path)
    if pan := gf07_pan_body(d):
        return pan
    # NOSR is a backup, not a signal to replace an existing named input with PAN.
    # Keep SC-before-RC priority shared by resolve, masks and SR metadata.
    for cand in input_candidates(dir_path):
        if cand.is_file():
            return cand
    return None


def previous_step(dir_path) -> Optional[str]:
    """RC / SC，按 `<目录名>_meta.xml` 的 `<SolarAzimuth>` 判定。

    判据与 SR 脚本同源（util.check_sr_previous_step）：没有文本 → RC，
    有文本 → SC。meta 缺失、读不出或没有 `<SolarAzimuth>` 时返回 None，
    调用方自己决定退回什么口径。
    """
    d = Path(dir_path)
    try:
        text = (d / (d.name + _META_SUFFIX)).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _SOLAR_AZIMUTH_RE.search(text)
    if match is None:
        return None
    return "RC" if (match.group(1) or "") == "" else "SC"


def body_path(dir_path) -> Optional[Path]:
    """场景当前**本体影像**的路径 —— 修复会发布回的那一份。

    RC 步骤的本体是 `PAN.tif`，SC 是 `<目录名>.tif`（util.get_l1_pan_tif_rcsc
    只认这两个名字）。`input_scene_path` 不能直接拿来当本体：它按 SC 优先挑
    存在的文件，混合目录里会给 RC 场景挑到上游 SC 遗留的 `<目录名>.tif`。

    只拼名字、不列举目录；扩展名按 _RASTER_EXT_ORDER 试存在的，都不在时回报
    `.tif` 那个名字，让调用方统一按 exists 口径交代。meta 判不出步骤 → None。
    """
    d = Path(dir_path)
    step = previous_step(d)
    if step is None:
        return None
    if pan := gf07_pan_body(d):
        return pan
    stem = _RC_INPUT_STEM.upper() if step == "RC" else d.name
    for ext in _RASTER_EXT_ORDER:
        candidate = d / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    return d / f"{stem}{_RASTER_EXT_ORDER[0]}"


def repair_nosr_path(dir_path) -> Path:
    """Resolve the original low-resolution input used by PAN repair."""
    directory = Path(dir_path)
    normal = directory / (directory.name + "_NOSR.tif")
    alias = directory / _GF07_NOSR_NAME
    if is_gf07_scene(directory) and not normal.is_file() and alias.is_file():
        return alias
    return normal


def mask_stem(lq_path) -> str:
    """掩码文件名的主干：**输入影像的 stem**，不是目录名。

    SC 场景里两者相同（`<目录名>.tif` 躺在以目录名命名的目录里），RC 场景里
    不同（输入叫 `PAN.tif`）。以前 `derived_mask_path` 取目录名、`bake_mask`
    取输入文件名，RC 场景下掩码写进去叫 `PAN_mask.tif`、提交时却去找
    `<目录名>_mask.tif` → 必然 400。`<MaskPath>` 是平台自己写进配置 XML 的
    （services/run_sr.py），SR 脚本只照读，所以只要这两处同源即可。

    目录不构成场景目录（缺 meta.xml）时退回目录名：`derived_mask_path`
    也服务于"目录里手工放了掩码"的诊断，不该因为拿不到输入文件就变空。
    """
    d = str(lq_path).replace("\\", "/").rstrip("/") or "/"
    inp = input_scene_path(d)
    return inp.stem if inp is not None else d.rsplit("/", 1)[-1]


def derived_mask_path(lq_path) -> str:
    """场景目录该带的掩码：`<输入名>_mask.tif`，与影像同目录。

    这就是 `POST /api/masks` 写出去的那份，也是提交 SR 时去找的那份；不传
    `mask_path` 时由它推导（REST 与 agent 工具两个入口共用 —— 各自推一份的话
    同一次提交会算出两个 `task_fingerprint`，幂等层失效、重复投作业）。

    不用 os.path.join、且把反斜杠一并转正：这条路径会被存进 params、参与
    `task_fingerprint`，还必须在「resolve 告诉前端的掩码路径」与「提交侧自己
    推导的掩码路径」之间逐字节相同，不能随宿主平台（谁的分隔符）变。传进来的
    lq_path 可能还是宿主形态（`str(Path(...))` 在 Windows 上带反斜杠）。
    """
    base = str(lq_path).replace("\\", "/").rstrip("/")
    return base + "/" + mask_stem(lq_path) + "_mask.tif"


# --------------------------------------------------------------------------
# SR 三类图（输入影像 / 本轮超分产物 / NOSR）的命名推导
# --------------------------------------------------------------------------
#: 产物的扩展名候选。SR 侧 `writeTiff(result_sr, lq_path + "/" + img_name[0:-4]
#: + "_" + suffix, tiftype=tiftype, ...)` 里的 `tiftype` 是配置给定值，生产上是
#: `.tif`；`.tiff` 一并试是因为盘阵上两种拼写都出现过。加名字是一行的事。
_PRODUCT_EXT_ORDER = (".tif", ".tiff")


def sibling_raster_path(image_path) -> Optional[Path]:
    """与 `image_path` **同目录同名**的栅格文件（只换后缀），没有则 None。

    用来认「盘阵里的显示件 jpg 配着一张同名栅格」：SC 场景里 `<目录名>.jpg` 配
    `<目录名>.tif`，RC 场景里 `PAN.jpg` 配 `PAN.tif`。按 `_RASTER_EXT_ORDER` 拼
    候选名逐个 `is_file()`，**只拼名字、不列举目录**（与 input_candidates 同一纪律）。

    `.hdr` 之类伴随文件不参与：调用方要的是能拿去预览生成像素的栅格。
    """
    p = Path(image_path)
    for ext in _RASTER_EXT_ORDER:
        cand = p.with_suffix(ext)
        if cand.is_file():
            return cand
    return None


def product_candidates(input_path, suffix: str) -> list[Path]:
    """本次 SR 产物的候选路径（有序，恰好 `len(_PRODUCT_EXT_ORDER)` 个）。

    真源是 `SR_code/code_0817_prod.py`：`img_name = basename(输入影像)`，
    `writeTiff(..., lq_path + "/" + img_name[0:-4] + "_" + suffix, ...)` —— 产物就
    躺在**输入影像的目录**里，名字是「输入名去掉最后 4 个字符 + 下划线 + suffix」。

    **必须字面切片 `[:-4]`，不能用 `Path.with_suffix`**：`verify_sr_run.py::
    output_path_for` 用的也是 `img_name[:-4]`，而输入名是 `a.tiff` 时
    `with_suffix("")` 得 `a`、字面切片得 `a.ti` —— 两者不等，用 with_suffix 会在
    `.tiff` 场景下永远算出「产物不存在」。这里的字符串运算与 SR 侧同源，不要
    「顺手改漂亮」。

    只拼名字，**不 stat**：调用方自己挑第一个存在的，或把整串拿去做「试过哪些」的
    诊断信息（`GET /api/scenes/{id}/siblings` 就是这么用的）。
    """
    p = Path(input_path)
    base = p.name[:-4]
    return [p.parent / f"{base}_{suffix}{ext}" for ext in _PRODUCT_EXT_ORDER]


def nosr_path_for(product_path) -> Path:
    """NOSR的路径：`<产物 stem>_NOSR<ext>`，与产物同目录。

    对齐 `SR_code/util.py::writeTiff` 的改名规则 —— 它改的是**输出路径**
    （`os.rename(path + tiftype, path + "_NOSR" + tiftype)`），改名的前提是目标
    已存在。所以这个文件：

      * 是**上一次**同一 suffix 的产物，**不是**输入影像的备份（输入影像全程不动）；
      * 只在同一 suffix 跑过**两次以上**时才存在 —— 首跑那次 rename 撞
        `FileNotFoundError` 被 `except` 吞掉，什么都不留下。

    调用方不能把它当成恒定存在的第三项。特例 `_ori`（输出名恰好等于 `PAN`、即空
    suffix 跑 RC）走不到：平台侧 `run_sr.normalize_suffix` 保证 suffix 非空。
    """
    p = Path(product_path)
    return p.with_name(p.stem + "_NOSR" + p.suffix)


# --------------------------------------------------------------------------
# 拖进来的 jpg 属于哪个环节（2026-09-21：中间产物也要能关联到盘阵）
# --------------------------------------------------------------------------
#: 平台已知的**非环节**派生件尾段：云量图、缩略图、掩码、上一次的输入备份。
#: 真机上这些栅格可能真的存在，只靠下面的「同级栅格在」挡不住它们 —— 显式点名。
#: 与 is_scene_file 的黑名单不同，这里没有「每冒一类就得补一条」的负担：这个名单
#: 不决定什么能**提交**，只决定拖进来的 jpg 能不能被认成「产物」这个身份标签。
_NON_STAGE_TAILS = ("cloud", "thumb", "mask", "ori", "preview")

#: SR 产物/NOSR的后缀上限（与 services.run_sr.SUFFIX_RE 同口径：1..16 个
#: `[A-Za-z0-9_-]`）。这里自己写一份正则而不是 import run_sr，是为了让 scene_search
#: 保持「纯文件名推导、无服务依赖」——app.py 那边仍会用 run_sr 的权威值。
_SUFFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")

#: NOSR的尾标记（对齐 SR_code/util.py 的改名规则）。两种形态各一个常量，理由与
#: `_PREVIEW_SEG` / `_PREVIEW_TAIL` 那一对相同：尾段里**分隔符已经被剥掉**，
#: `endswith` 要的是带上它的形态，而整段就是它本身时要的是不含下划线的形态。
_NOSR_SEG = "NOSR"
_NOSR_TAIL = "_" + _NOSR_SEG

#: 平台自生成的预览缓存尾标记（`api/paths.drop_preview_path` 产出的
#: `<栅格 stem>_preview.jpg`）。它在 `_NON_STAGE_TAILS` 里也有一份，但**是唯一
#: 能剥掉的那一个** —— 剥掉它就是那份栅格的 stem：
#: * `<目录名>_preview` 剥出来正好等于场景目录名（本体显示件的预览）；
#: * `<目录名>_sr_preview` 剥出来是 `<目录名>_sr`，即产物的栅格 stem。
#: 另四个（cloud/thumb/mask/ori）是盘阵侧的派生件，剥掉会正好落到真实场景目录上，
#: 云量图就被认成本体了 —— 剥与不剥的界线在这里（见 `de_suffixed_stems`）。
#:
#: 两个形态各一个常量，因为它们在不同的比较里：`_NON_STAGE_TAILS` 那份名单比的是
#: **切出来的尾段**（不含前导下划线），`endswith` / 切片要的是**带上它**的形态。
_PREVIEW_SEG = "preview"
_PREVIEW_TAIL = "_" + _PREVIEW_SEG


def strip_preview_tail(stem: str) -> str:
    """`<栅格 stem>_preview` → `<栅格 stem>`；不带这个尾巴的原样返回。

    拖入链生成的那份（后台静默生成、长期落盘在场景目录里）名字长这样，用户把它再拖
    回来时按它代表的那份栅格认：本体那份等价于拖场景显示件，产物那份等价于拖
    `<目录名>_sr.jpg`。**只剥一层** —— 盘阵上不存在 `..._preview_preview`。
    """
    if stem.lower().endswith(_PREVIEW_TAIL):
        return stem[:-len(_PREVIEW_TAIL)]
    return stem


def de_suffixed_stems(name: str, max_segments: int = 2) -> list[str]:
    """「去掉环节尾段」的候选 stem（拖进来的 jpg 是中间产物时反推目录名用）。

    场景目录名 = 生产全名，而中间产物的文件名是**在生产全名后面**再粘一段
    （`<目录名>_sr.jpg`、`<目录名>_sr_NOSR.jpg`，见 `jpg_stage_name`）；按原名字
    反推出的目录名会带上那条尾巴，盘阵上没有那个目录。

    切成几条候选，而不是只认一条：**suffix 里可以带下划线**
    （`SUFFIX_RE` 允许 `_`，用户的 suffix 是自定短串），所以「切一段」与「切两段」
    两种读法都成立 —— `<目录名>_sr_2.jpg` 可能是 `<目录名>` 的 `sr_2` 产物，也可能是
    `<目录名>_sr` 的 `2` 产物。哪一条是真的由盘阵回答（目录在不在、同级栅格在不在、
    名字对不对得上），这里不猜。

    `_NOSR` 尾段**照常走这一轮切**（它像 `preview` 一样是「必须剥掉才回到真名」的
    尾段，目录名里从不含它），别在循环外先剥：先剥掉再切的话，`<目录名>_NOSR` 剥完
    剩下的正好是目录名，而循环恒要切至少一段 —— 那个真名反而一条候选都进不去，
    于是拖平台生成的那份裸 NOSR jpg 会报「目录不存在」，理由列的还是两个被多切一段的
    假目录（2026-09-24 实测；带 `_preview` 尾巴的那份走的是另一条路，一直是对的）。

    每一条都要求切出来的尾巴是**干净的 suffix 形态**（与 `jpg_stage_name` 同一套
    字符约束）：不干净（` - 副本`、`.preview` 那种）就不再往下切，一条也不生成 ——
    免得拿一个明明是别的名字的东西去反推目录，把 404 的原因写得莫名其妙。

    平台自己生成的那份（`<栅格 stem>_preview.jpg`）也走这条路：`preview` 是
    `_NON_STAGE_TAILS` 里唯一能剥的尾巴，剥掉就回到了那份栅格的真名 ——
    `<目录名>_preview` 剥出 `<目录名>`（本体），`<目录名>_sr_preview` 剥出
    `<目录名>_sr` 再切一段才得到 `<目录名>`（产物，见 `_PREVIEW_TAIL`）。

    返回的是**去后缀的 stem**（调用方自己拼回原后缀再交给 pathguard）：这条链上
    下游看后缀分流（`_fingerprint_mismatch`），也看后缀读 W/H。
    """
    stem = Path(name).stem
    out: list[str] = []
    rest, cut = stem, []
    for _ in range(max_segments):
        i = rest.rfind("_")
        if i <= 0:
            break
        cut.insert(0, rest[i + 1:])
        rest = rest[:i]
        tail = "_".join(cut)
        if not _SUFFIX_RE.match(tail):
            break
        # `_NON_STAGE_TAILS` 里只有 `preview` 能剥（见 `_PREVIEW_TAIL`）：它是平台自己
        # 生成的那份，剥掉才是真名字。剥完**接着往下切**而不是就地停 —— `<目录名>_sr_preview`
        # 要先剥 preview 才切得出 `<目录名>`。另四个照旧当场停：它们剥掉会落到真实场景
        # 目录上。`_NOSR` 不在这份名单里（它在 `jpg_stage_name` 那是一段真的环节尾段），
        # 于是这一轮切到它时不会停 —— 剥掉它得的那条候选正是 `<目录名>_NOSR` 的目录名，
        # 见函数文档里那一节。
        if tail.lower() in _NON_STAGE_TAILS and tail.lower() != _PREVIEW_SEG:
            break
        if rest not in out:
            out.append(rest)
    return out


def jpg_stage_name(stem: str, base: str) -> Optional[tuple[str, str]]:
    """纯词法：`<基准名>_<suffix>` / `<基准名>_<suffix>_NOSR` / `<基准名>_NOSR` → (环节, suffix)。

    **不 stat、不查任务库、不查配置**。返回 `('product', suffix)` /
    `('nosr', suffix)` / `('nosr', '')`，三种形状都不符合时 None（调用方要么按本体
    处理，要么报「这不是场景里的图」）。

    为什么 suffix 从**文件名本身**切，而不是查最近跑过的任务：SR 常常在平台外跑
    （用户在别的机器上直接调 SR 脚本），库里没有记录时照样得认得出这三类图；而且
    「名字写着 `_sr`」本身就是比库里那条记录更直接的事实。查库那条路留给
    `/siblings`（它要在不知道 suffix 的情况下**拼**产物名，只能靠配置与任务）。

    基准名（`base`）是**那份被超分的影像的 stem**，不是目录名 —— 产物名按输入影像名
    拼（模块头「产物名的规则」那段）：SC 场景输入是 `<目录名>.tif`，基准名与目录名
    恰好相同（所以这条判据以前写成「目录名 + 尾段」也一直对）；RC 场景输入是
    `PAN.tif`，基准名就是 `PAN`，产物叫 `PAN_<suffix>`。调用方把该场景**所有**输入
    影像候选的 stem 都试一遍（`input_candidates`，只拼名字不 stat），因为混合目录
    里「上游 SC 遗留的 `<目录名>.tif`」与「RC 真读的 `PAN.tif`」可能同时在。

    尾段三种形态，且 NOSR 只在末尾、只出现一次：

    * `<基准名>_NOSR` —— **未超分那份**（2026-09-24 用户口径：SC 场景叫
      `<目录名>_NOSR.tif`，RC 场景叫 `PAN_NOSR.tif`）。整段就是标记本身，没有属于
      自己的 suffix，返回 `('nosr', '')`。它**不能**走下面那条 `ends_with(_NOSR_TAIL)`：
      `tail` 里已经不含分隔下划线（上面切掉了），`"nosr".endswith("_nosr")` 恒假，
      这条会掉进「suffix 名叫 NOSR 的产物」，环节被判成 `product` —— 标签文案侥幸
      还是 `NOSR`（suffix 大写），配色与工具提示却是产物那一套，错得无声。
    * `<基准名>_<suffix>_NOSR` —— `writeTiff` 改名留下的**上一次产物**（见
      `nosr_path_for`），suffix 是自己的，返回 `('nosr', suffix)`。
    * `<基准名>_<suffix>` —— 本轮超分产物，返回 `('product', suffix)`。

    残留歧义：`SUFFIX_RE` 允许用户把 suffix 起名叫 `NOSR`，那种情况下
    `<输入名>_NOSR.tif` 既是「未超分那份」也是「suffix = NOSR 的产物」。按用户口径
    （`app.py::_bake_nosr_preview` 一开始就是照这个读法写的）认前一种。
    """
    if not stem.lower().startswith(base.lower() + "_"):
        return None
    tail = stem[len(base) + 1:]
    if not tail:
        return None
    if tail.lower() == _NOSR_SEG.lower():
        return "nosr", ""
    is_nosr = tail.lower().endswith(_NOSR_TAIL.lower())
    suffix = tail[:-len(_NOSR_TAIL)] if is_nosr else tail
    if not suffix or not _SUFFIX_RE.match(suffix):
        return None
    if suffix.lower() in _NON_STAGE_TAILS:
        return None
    return ("nosr" if is_nosr else "product"), suffix


def stage_bases(dir_path, input_path) -> list[str]:
    """判定产物名时可用的**基准名**（= 各份输入影像的 stem），按优先级排序。

    第一项恒是 `input_scene_path` 挑中的那份（SC 与 RC 谁在就谁，与提交口径一致），
    其余按 `input_candidates` 的顺序补上 —— 混合目录里「上游 SC 遗留的 `<目录名>.tif`」
    与「RC 真读的 `PAN.tif`」可能同时躺着，而产物是按**当初真跑的那份**命名的：
    RC 跑出来的叫 `PAN_<suffix>`，即便平台挑中的输入是 `<目录名>.tif`。

    只拼名字、不 stat、不列举（`input_candidates` 的 6 个固定名）。
    """
    first = Path(input_path).stem
    out = [first]
    for cand in input_candidates(dir_path):
        if cand.stem != first and cand.stem not in out:
            out.append(cand.stem)
    directory = Path(dir_path)
    if _KF_SCENE_RE.match(directory.name) and directory.name.upper().endswith("_MSS") and "MSS" not in out:
        out.append("MSS")
    return out


def nosr_candidates(dir_path, input_path, product_path=None) -> list[Path]:
    """**未超分那份**的候选路径（有序，只拼名字，与 `product_candidates` 同形制）。

    用户口径（2026-09-24 当面确认）：未超分那份叫**输入影像的 stem + `_NOSR`** ——
    SC 场景即 `<目录名>_NOSR.tif`，RC 场景即 `PAN_NOSR.tif`。基准名取 `stage_bases`，
    于是 SC / RC / 混合目录（上游 SC 遗留件与 RC 真读的那份同在）全覆盖，与产物名的
    拼法同一套规则。扩展名沿用产物那一组（生产上 `.tif` 与 `.tiff` 两种拼写都出现过）。
    GF07 场景在这些候选之后补试同目录的 `PAN_ori.tif`。

    `product_path` 给了就把 `nosr_path_for(product_path)` 追加为**最后一条次选**：
    那是 `SR_code/util.py::writeTiff` 的改名产物（上一次同一 suffix 的**超分结果**，
    只在同一 suffix 跑过两次以上时存在，见 `nosr_path_for`）。它与用户口径那份不是
    一回事，优先级排在后面；两条名字在盘上同时存在时先认输入 stem 那条。

    命中哪一个**由调用方如实报出名字**，这里不猜（`/siblings` 会把试过的名字一起
    回报）。只拼名字，**不 stat、不列举** —— 调用方自己挑第一个存在的。
    """
    d = Path(dir_path)
    bases = list(dict.fromkeys([d.name] + (stage_bases(d, input_path) if input_path else [])))
    out = [d / f"{base}{_NOSR_TAIL}{ext}"
           for base in bases for ext in _PRODUCT_EXT_ORDER]
    if _GF07_SCENE_RE.match(d.name):
        out.append(d / _GF07_NOSR_NAME)
    if product_path is not None:
        out.append(nosr_path_for(product_path))
    return out


def stage_of_jpg(dir_path, input_path, stem: str) -> Optional[tuple[str, str, Path]]:
    """拖进来的这份 jpg 是该场景的哪个环节 →
    `(('input'|'product'|'nosr'), suffix, **这一环节自己的栅格**)`；不是 → None。

    返回栅格路径是这条判据的一半用处：命中之后这一行要**描述那个环节自己**，
    不是描述本体（产物的 W/H 是本体的倍数，拿本体的尺寸建画布整张比例都是错的）。
    所以三个值一起给，调用方不必再拼一次名字 —— 也就不可能拼错。

    判据有两条，**两条都得成立**：

    1. 名字切得干净：要么就是本体的显示件（stem == 目录名，或 == 输入影像的 stem
       —— RC 场景的 `PAN.jpg`），要么是「某份输入影像的 stem + 一段尾段」这种产物名
       （见 `jpg_stage_name`）。基准名按 `input_candidates` 逐个试：SC 场景里
       `<目录名>.tif` 与 RC 场景里 `PAN.tif` 各是一条，混合目录（上游 SC 遗留件与
       RC 真读的那份同在）两条都算；
    2. **同级栅格真的在**：`<目录>/<stem>.tif|.tiff` 存在（按 `_PRODUCT_EXT_ORDER`
       的顺序试，命中即止）。

    第 2 条才是真门。第 1 条只说明「名字切得干净」，而盘阵上一个场景目录里躺着
    十几样东西，`<目录名>_cloud.jpg` 这种名字同样切得干净 —— 只有「它有一份同名的
    栅格」才能说明这份 jpg 是**某个环节影像的显示件**，而不是随手导出的图。
    `_NON_STAGE_TAILS` 挡的是另一半（云量图这类真有同名栅格的派生件）。

    第 2 条与基准名无关（栅格名只由这份 jpg 的 stem 决定），所以基准名那一轮循环
    只做词法判断，**stat 仍只花在栅格那一轮**。

    本体那两种形态**不花任何额外 stat**（不试同级栅格）：它们是既有的关联对象，
    判据在 `is_scene_file` 与 `_fingerprint_mismatch` 里已经写过一遍了。

    `stem` 先过一遍 `strip_preview_tail`：平台自己生成的 `<栅格 stem>_preview.jpg`
    被拖回来时，判的是**它代表的那份栅格**（`_PREVIEW_TAIL`）。这一步不改本体的
    零 stat 性质 —— 剥完照样先与目录名比。
    """
    p = Path(dir_path)
    stem = strip_preview_tail(stem)
    low = stem.lower()
    if low == p.name.lower() or low == Path(input_path).stem.lower():
        # 本体的显示件：环节的栅格就是本体的输入影像（`input_path` 非空由调用方
        # 保证 —— 它是「这个目录算不算场景」的另一半判据）。
        return "input", "", Path(input_path)
    named = None
    for base in stage_bases(p, input_path):
        named = jpg_stage_name(stem, base)
        if named is not None:
            break
    if named is None:
        return None
    kind, suffix = named
    for ext in _PRODUCT_EXT_ORDER:
        cand = p / (stem + ext)
        if cand.is_file():
            return kind, suffix, cand
    return None


def dir_key(path) -> str:
    """场景目录的**规范键**：POSIX 分隔符、去尾斜杠。

    这个键只做字符串比对（隐藏集合、任务归并），不用于取文件。所有写键与读键的
    地方都必须调它 —— `<目录名>.tif` 与 `PAN.tif` 同处一个场景目录，隐藏要按目录
    生效，不能按文件生效。
    """
    return str(path).replace("\\", "/").rstrip("/")


def parse_filename(path) -> dict:
    """Extract {satellite, sensor, date} from a scene filename; unknown → None."""
    parts = Path(path).stem.split("_")
    sat = parts[0] if parts else None
    sensor = parts[1] if len(parts) > 1 else None
    date = None
    ts = next((p for p in parts if _TS_RE.fullmatch(p)), None)
    if ts:
        try:
            datetime.strptime(ts[:8], "%Y%m%d")
            date = f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}"
        except ValueError:
            date = None
    return {"satellite": sat, "sensor": sensor, "date": date}


def scan_root(root) -> list[dict]:
    """Recursively list raster scenes under root with parsed metadata."""
    scenes = []
    if not root:
        return scenes
    base = Path(root)
    if not base.is_dir():
        return scenes
    # Bound the legacy fallback: result limit alone does not bound traversal.
    # Refuse rather than presenting a partial archive as complete.
    for visited, p in enumerate(base.rglob("*"), 1):
        if visited > 20000:
            raise ValueError('场景库旧版递归检索超过 20000 条目预算；请使用精确场景引用或缩小服务端场景根目录')
        if is_scene_file(p):
            meta = parse_filename(p)
            scenes.append({**meta, "id": p.stem, "path": str(p),
                           "size_bytes": p.stat().st_size, "fake": False})
    return scenes


def fake_scenes(n=12) -> list[dict]:
    """Deterministic synthetic scene rows for local testing (fake=True)."""
    combos = [
        ("GF07A03", "PMS01"), ("KF02B04", "PMS05"), ("JL1KF02B03", "PAN"),
        ("GF04", "PMS02"), ("ZY302", "MUX"), ("GF07A03", "PAN"),
    ]
    dates = ["20260722", "20260723", "20260724", "20260801", "20260805", "20260810"]
    scenes = []
    for i in range(n):
        sat, sensor = combos[i % len(combos)]
        # date advances every len(combos) rows → no duplicate scene ids
        ts = f"{dates[(i // len(combos)) % len(dates)]}120000"
        sid = f"{sat}_{sensor}_{ts}"
        scenes.append({"id": sid, "path": f"<fake>/{sid}.tif",
                       "satellite": sat, "sensor": sensor,
                       "date": f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}",
                       "size_bytes": 0, "fake": True})
    return scenes


def matches(scene, query="", satellite=None, sensor=None,
            date_from=None, date_to=None) -> bool:
    """一条场景是否满足检索条件（库检索与工作区检索共用同一套判据）。"""
    q = (query or "").strip().lower()
    sat = (satellite or "").strip().lower()
    sen = (sensor or "").strip().lower()
    if q and q not in scene["id"].lower() and q not in scene["path"].lower():
        return False
    if sat and sat not in (scene.get("satellite") or "").lower():
        return False
    if sen and sen not in (scene.get("sensor") or "").lower():
        return False
    if scene.get("date"):
        if date_from and scene["date"] < date_from:
            return False
        if date_to and scene["date"] > date_to:
            return False
    elif date_from or date_to:
        return False
    return True


def sort_key(scene) -> tuple:
    """库检索的默认顺序：日期、id 双降序。"""
    return (scene.get("date") or "", scene["id"])


def search_scenes(root, query="", satellite=None, sensor=None, date_from=None,
                  date_to=None, limit=20, exclude_dirs=None):
    """Search the archive; returns {"source", "scanned", "count", "results"}.

    root — real directory (disk backend) or None/not-a-dir (falls back to fake).
    query — case-insensitive substring on scene id/path.
    satellite — case-insensitive substring on the parsed satellite id.
    sensor — case-insensitive substring on the parsed sensor id.
    date_from/date_to — inclusive "YYYY-MM-DD" bounds; scenes without a parsed
    date are excluded once a bound is given.
    exclude_dirs — 场景目录键集合（`dir_key`），这些目录里的场景不参与命中。
    过滤发生在**截断之前**，所以 count 是排除后的真实命中数，limit 不会把列表
    填成一堆随后又被前端摘掉的行。
    """
    base = Path(root) if root else None
    if base and base.is_dir():
        scenes = scan_root(root)
        source = "disk"
    else:
        scenes = fake_scenes()
        source = "fake"

    hidden = exclude_dirs or set()
    matched, hidden_hits = [], []
    for s in scenes:
        if not matches(s, query, satellite, sensor, date_from, date_to):
            continue
        (hidden_hits if dir_key(Path(s["path"]).parent) in hidden else matched).append(s)
    matched.sort(key=sort_key, reverse=True)
    return {"source": source, "scanned": len(scenes), "count": len(matched),
            "excluded_hidden": len(hidden_hits), "results": matched[:limit]}
