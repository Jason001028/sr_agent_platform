"""run_sr orchestration: assemble an SFSR config.xml and submit it to Slurm.

Wraps SR_code/code_0817_prod.py (production, CentOS7 + Slurm) as an
asynchronous job: the tool returns a job_id and the agent polls it via
sr_job_status. The config XML and the batch script are written under a work
dir, then sbatch-submitted.

Host-specific paths come from the environment (see backend/config.sr_runtime,
which owns the defaults), so the same code runs on the dev machine (where
sbatch is absent → clean error) and the array server:

    SR_BUNDLE_DIR       dir containing code_0817_prod.py (mmsr_bundle/codes)
    SR_PYTHON           python interpreter on the Slurm node (default python)
    SR_SLURM_WORK_DIR   shared work dir for config.xml + batch scripts
    SR_SLURM_PARTITION  optional Slurm partition
    SR_SLURM_TIME       sbatch --time (default 02:00:00)
    SR_SLURM_CPUS       sbatch --cpus-per-task (default 4)
    SR_VERIFY_SCRIPT    contract verifier run after the SR script
                        (default verify_sr_run.py, resolved after the cd)
    SR_SR_SCRIPT        SR script the job runs (default code_0817_prod.py).
                        Point it at the Slurm deployment variant to run that
                        instead, leaving the production script untouched.
    SR_SANDBOX_ROOT     dir under which each job gets a private copy of its
                        lq_path (see sandbox_scene_paths). Unset → run in place,
                        which writes to lq_path: the result tif, its Debug/ log
                        and the meta.xml update all land in the scene directory
                        (util.writeTiff). Forced off when SR_EXECUTOR=local
                        (see sandbox_scene_paths).
    SR_EXECUTOR         "slurm" (default, sbatch) or "local" (backend/services/
                        local_exec.py runs the same generated script with bash
                        on this host, $SR_PYTHON, CUDA_VISIBLE_DEVICES=SR_LOCAL_GPU).
                        The generated script is valid either way — `#SBATCH`
                        lines are comments to bash.

Idempotency (§5.3 "必写层，现在就该设计"): submit is keyed on a stable
fingerprint of the params in the store's sr_tasks table. The intent is
recorded *before* sbatch and the job_id *after*, so a crashed-loop replay
resolves the stored job_id through squeue (active) / the job's exit-code file
(terminal) instead of re-submitting: an active or contract-satisfying job is
reused, a failed / forgotten one is re-submitted.

Terminal-state source (docs/status/sr-local-execution.md §2.3): the array
server runs with AccountingStorageType=none, so sacct is permanently unusable. The job
itself records its verdict at `<DatarootLQ>/Debug/_SREXIT_<job_id>.txt` via
SR_code/variants/verify_sr_run.py, and `exit_code_file_for()` below recomputes
that same path here — the naming contract is locked by test_sr_verify.py.
"""
from __future__ import annotations
from typing import Optional

import hashlib
import json
import logging
import os
import re
import shlex
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

from backend.config import SR_DEFAULT_BUNDLE_DIR, SR_DEFAULT_OPTIONS_YML
from backend.services import platform_settings, sr_timing
from backend.config import SR_DEFAULT_SUFFIX, SR_DEFAULT_WORK_DIR, sr_runtime

from . import local_exec
from . import scene_search
from . import slurm
from . import store as store_mod

# Re-exported under their historical names (callers import these); the values
# live in backend/config.py so the systemd unit, the batch script and the tests
# all read one set of defaults.
DEFAULT_BUNDLE_DIR = SR_DEFAULT_BUNDLE_DIR
DEFAULT_WORK_DIR = SR_DEFAULT_WORK_DIR
DEFAULT_OPTIONS_YML = SR_DEFAULT_OPTIONS_YML
DEFAULT_SUFFIX = SR_DEFAULT_SUFFIX

#: Exit-code file name written by SR_code/variants/verify_sr_run.py. Kept in
#: sync by test_sr_verify.py::TestNamingContract — do not change one alone.
EXIT_FILE_FMT = "_SREXIT_{job_id}.txt"

_JOB_NAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

#: An SR_SANDBOX_ROOT we are willing to bake into a generated shell script. The
#: sandbox step starts with `rm -rf "<root>/<key>"`, so a value carrying quotes,
#: spaces, `..` or a shell metacharacter would be an injection / traversal hole.
_SAFE_SANDBOX_ROOT = re.compile(r"^/[A-Za-z0-9._/-]+$")

#: Hex chars of the task fingerprint that name a sandbox. Long enough that two
#: tasks never share one, short enough to stay readable in `ls`.
SANDBOX_KEY_LEN = 12

#: A SR_SLURM_NODELIST we are willing to bake into the batch script. This is a
#: Slurm host list (`node81-132`, or the bracketed form `node81-[132-134]`),
#: written verbatim after `#SBATCH --nodelist=`; anything else (spaces, quotes,
#: newlines) would either break the directive or inject a second one. Empty
#: string means "no line". 2026-09-14: the real value is a **single** host — the
#: one 4×3090 machine every job must stay on (docs/status/timeline-archive.md,
#: 2026-09 node probe). Only affects the frozen scheduler branch.
_SAFE_NODELIST = re.compile(r"^[A-Za-z0-9_,\[\]-]+$")

#: Prefix on the SRLOG's last line for a legal policy skip (cloud cover over
#: <CloudLimit>); the deploy variant writes it so a skip stops looking like a
#: silent failure. See docs/sr_code/sr-platform-variant.md §3.2 (E9).
RUN_SKIPPED_PREFIX = "Run skipped:"
RUN_FINISHED_MARKER = "Run finished."

#: The SR team's own sfsr config inside SR_BUNDLE_DIR, read for the default
#: <Suffix> (see default_suffix). TWO spellings because the file on disk and the
#: name the interface doc records disagree: SR_code/ holds
#: `sfsr_confgig_test_espan2_cuda1.xml` (the SR team's own typo), while
#: docs/sr_code/sr-pipeline-interface.md §5 records `sfsr_config_...` as the real
#: one (2026-08-17 核对). Which spelling a given deployment has is unverified, so
#: both are probed; flip the order here once someone checks the array machine.
BUNDLE_SUFFIX_CONFIG_NAMES = (
    "sfsr_confgig_test_espan2_cuda1.xml",
    "sfsr_config_test_espan2_cuda1.xml",
)

#: <Suffix> is spliced into the output file name (`<stem>_<suffix>.tif`), so a
#: separator or shell character is a writable-path hole, and an empty one makes
#: the output name equal the input name — which SR turns into a rename of the
#: input (sr-pipeline-interface.md §2.4-1). One alphabet, checked in exactly one
#: place (normalize_suffix) so both submit entries agree.
SUFFIX_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
SUFFIX_RULE = "只允许字母/数字/下划线/短横，长度 1..16"

#: RC 场景修复前的本体备份名（本体 = PAN.tif）。SC 场景的本体是
#: `<目录名>.tif`，备份随之叫 `<目录名>_old_latest.tif`（见
#: scene_search.body_path）；本常量只固定 RC 那一条候选名。
#: 新旧顺序是 `<完整生产名>_old.tif`（上一轮产物）→ `<本体 stem>_old_latest.tif`
#: （本次修复前）→ 本体（修复后）；`latest` 直接表明它比 `_old` 新。固定一份，
#: 出现即拒绝再次修复，见 docs/sr_code/pan_repair_contract.md。
REPAIR_BACKUP_NAME = "PAN_old_latest.tif"

#: 改名前的平台产出名，只读兼容：现场已经存在的旧备份仍要能被 /siblings 找到。
#: 新任务不再写这个名字（2026-11-02 起）。SC 场景的 `<目录名>_old_2.tif`
#: 由 app.py 按 body_path 另拼，不在这里固定。
LEGACY_REPAIR_BACKUP_NAMES = ("PAN_old_2.tif",)

#: 与产线/平台派生件同名的后缀。它们作为产物后缀拼进 `<输入名>_<Suffix>.tif`
#: 时会与 `_old` / `_NOSR` / `_ori` / `_mask` 等尾段撞车，明确拒绝，不静默改名。
RESERVED_SUFFIXES = frozenset({
    "old", "old_latest", "nosr", "ori", "mask", "cloud", "thumb", "preview",
})


def _posix_basename(path) -> str:
    """Last component of a *disk-array* path, on any host.

    Deliberately not Path(...).name: these are POSIX paths being constructed on
    a Windows dev machine, and the drive/separator rules of the local OS have no
    business touching them.
    """
    return str(path).rstrip("/").rsplit("/", 1)[-1]


def sandbox_scene_paths(lq_path, fingerprint, sandbox_root=None) -> Optional[dict]:
    """Where a job's private copy of `lq_path` lives — or None when off.

    Returns ``{"root", "parent", "scene"}``. `scene` is a copy of the lq_path
    *directory itself*, basename preserved: the SC step derives its input name
    from it (`<basename>.tif`, see util.get_l1_pan_tif_rcsc), so renaming the
    copy would silently change which file the job reads.

    Keyed by the task fingerprint, which is what makes the layering work: the
    backend bakes this path into config.xml *before* sbatch, the job copies into
    it as its first step, and `exit_code_file_for()` later re-derives the very
    same verdict path from that config — so polling finds the result without any
    job-side handshake. A replay of the same submit resolves the same copy.
    """
    rt = sr_runtime()
    # Local execution runs SR *in* the locked directory on purpose: the
    # requirement is "products land next to the input" (plan §1.1), and a
    # sandbox copy would put them under <root>/<key>/ instead. So SR_EXECUTOR=
    # local switches the sandbox off no matter what SR_SANDBOX_ROOT says — one
    # choke point, so the submit path and the queue view (api/platform
    # ._run_dataroot) cannot disagree about where the product went.
    if sandbox_root is None and rt.executor == "local":
        return None
    root = rt.sandbox_root if sandbox_root is None else sandbox_root
    if not root or not str(root).strip():
        return None
    root = str(root).strip().rstrip("/")
    # `..` is spelled with allowed characters but would move the generated
    # `rm -rf "<root>/<key>"` out from under the root it is supposed to clean.
    if not _SAFE_SANDBOX_ROOT.match(root) or ".." in root.split("/"):
        raise ValueError(
            f"SR_SANDBOX_ROOT {root!r} rejected: must be an absolute POSIX path "
            "with no shell metacharacters or `..` segments (the job script is "
            "generated with a rm -rf under it)")
    key = str(fingerprint or "")[:SANDBOX_KEY_LEN]
    if not re.fullmatch(r"[A-Za-z0-9]+", key):
        raise ValueError(f"sandbox key {key!r} rejected: expected a hex digest")
    parent = f"{root}/{key}"
    return {"root": root, "parent": parent,
            "scene": f"{parent}/{_posix_basename(lq_path)}"}


#: delete_ori 在原型期禁用，两个提交入口（REST 的 api/platform.py 与 agent 工具
#: tools/run_sr.py）共用这一句话。原因：SR 侧（SR_code/util.py 的 writeTiff）在 True
#: 时删/覆盖的是**输出路径上的同名文件**、且不留备份 —— 小于 2GB 走 ``os.remove``，
#: 大于 2GB 由 ``driver.Create`` 直接覆盖。输出名 == 输入名时（``<Suffix>`` 为空）
#: 被删的就是原图；``Suffix`` 非空时被删的是上一次的同名输出。本机执行器没有沙箱
#: （写入目标就是 lq_path 本身），两种情形都不可恢复。空 ``Suffix`` 现在两个入口都
#: 到不了（normalize_suffix 会补上默认值），但仍留着这条说明：它是 SR 侧的真实语义，
#: 也解释了为什么默认后缀必须非空。
DELETE_ORI_MSG = (
    "delete_ori 已禁用：SR 不删源图而是删/覆盖输出路径上的同名文件、不留备份"
    "（<Suffix> 为空时输出名 == 输入名，被删的就是原图），"
    "而本机模式没有沙箱、写入目标就是 lq_path 本身，一旦执行不可恢复。"
    "如需删除原图，请在作业验收通过后手工处理")


def _reject_delete_ori(params: dict) -> None:
    """Reject a submit that asks for delete_ori — see DELETE_ORI_MSG."""
    if params.get("delete_ori"):
        raise ValueError(DELETE_ORI_MSG)


def repair_request(params: dict) -> dict:
    """Shared REST/tool repair semantics; a changed mask creates a new task."""
    result = {**params, 'repair': True}
    scene = Path(params['lq_path'])
    nosr = scene_search.repair_nosr_path(scene)
    result.pop('repair_body_name', None)
    if scene_search.gf07_pan_body(scene):
        result['repair_body_name'] = 'PAN.tif'
    result.pop('repair_nosr_name', None)
    if nosr.name == 'PAN_ori.tif':
        result['repair_nosr_name'] = nosr.name
    revision = {}
    for key, path in (('mask', params.get('mask_path')), ('nosr', nosr)):
        if path:
            try:
                st = os.stat(path)
                revision[key] = [st.st_size, st.st_mtime_ns, st.st_ino]
            except OSError:
                pass  # The SR-side preflight gives the authoritative failure.
    if revision:
        result['repair_revision'] = revision
    return result


WEIGHTS = ("Espan3.pth", "Espan2-50-newSRv3.pth", "Espan2-50w-newSRv4p2.pth", "Espan2-40w-newSRv4-261221.pth")


def options_for_model(model):
    import yaml

    if model not in WEIGHTS:
        raise ValueError("未知的权重")
    template = Path(DEFAULT_OPTIONS_YML)
    weight = template.parent / model
    if weight.is_symlink() or not weight.is_file() or not weight.stat().st_size:
        raise ValueError(f"权重缺失或为空：{weight}")
    text = template.read_text(encoding="utf8")
    # Preserve the original parser's scalar types, comments and option ordering.
    updated, count = re.subn(r"(?m)^([ \t]*pretrain_model_G:[ \t]*)[^#\n]*",
                             lambda m: m[1] + weight.as_posix() + " ", text)
    try:
        expected = yaml.safe_load(text)
        expected["path"]["pretrain_model_G"] = weight.as_posix()
        if count != 1 or yaml.safe_load(updated) != expected:
            raise ValueError("配置必须包含唯一的 path.pretrain_model_G")
    except (yaml.YAMLError, TypeError, KeyError) as exc:
        raise ValueError(f"无法读取配置 {template}") from exc
    return updated


def build_config_xml(params: dict, dataroot=None) -> str:
    """Serialize run_sr params into an <SFSR_Config> XML string.

    DatarootLQ is required. MaskPath is emitted only when given (absent → the
    SR script does full-image SR). GridAlign defaults on; emitted `false` only
    when disabled. DeleteOriTifNeeded is always emitted as False (see
    DELETE_ORI_MSG) so the generated config keeps its shape.

    `dataroot` overrides params["lq_path"] as <DatarootLQ> — the sandbox uses
    this to point the job at its private copy while the task keeps recording the
    path the user actually asked for.
    """
    root = ET.Element("SFSR_Config")

    def add(tag, value):
        if value is not None:
            e = ET.SubElement(root, tag)
            e.text = str(value)

    add("DatarootLQ", dataroot or params.get("lq_path"))
    add("GPUIDS", params.get("gpu", 0))
    add("CloudLimit", params.get("cloud_limit", 80))
    # Always False — delete_ori is disabled (DELETE_ORI_MSG). Emitted anyway so
    # the generated config.xml keeps the tag the SR side reads.
    add("DeleteOriTifNeeded", "False")
    add("SRScale", params.get("sr_scale", 2))
    add("Suffix", params.get("suffix") or "")
    if params.get("normalize_uint16"):
        add("NormalizeUInt16", "1")
    add("OPT", params.get("options_yml") or DEFAULT_OPTIONS_YML)
    add("MaskPath", params.get("mask_path"))
    if params.get("repair"):
        scene = Path(dataroot or params["lq_path"])
        add("RepairMode", "pan-nosr-v1")
        add("RepairBrightnessDN", params.get(platform_settings.REPAIR_BRIGHTNESS_DN_KEY, 0))
        add("RepairSharpnessPct", params.get(platform_settings.REPAIR_SHARPNESS_PCT_KEY, 0))
        add("RepairContrastPct", params.get(platform_settings.REPAIR_CONTRAST_PCT_KEY, 0))
        add("RepairBody", params.get("repair_body_name"))
        nosr_name = params.get('repair_nosr_name') or (scene.name + '_NOSR.tif')
        add("RepairNOSR", (scene / nosr_name).as_posix())
        if params.get('repair_revision'):
            add('RepairRevision', json.dumps(params['repair_revision'], sort_keys=True))
        if params.get('nosr_stage'):
            add('RepairNOSRStage', json.dumps(params['nosr_stage'], sort_keys=True))
        if params.get("land_constraint"):
            add("LandConstraint", json.dumps(params["land_constraint"], sort_keys=True))
        if params.get("repair_quality"):
            add("RepairQuality", json.dumps(params["repair_quality"], sort_keys=True))
    if params.get("grid_align") is False:
        add("GridAlign", "false")

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


def build_batch_script(config_xml_path, out_dir, python=None, bundle_dir=None,
                       partition=None, gres=1, job_name=None,
                       verify_script=None, sr_script=None,
                       sandbox_src=None, sandbox_parent=None,
                       nodelist=None, job_id=None, repair=False) -> str:
    """Job batch script: audit the allocation, run the SR script, verify it.

    The script is Slurm-shaped but executor-agnostic: the scheduler branch
    hands it to sbatch, the local branch (`SR_EXECUTOR=local`) runs it with
    bash, where every `#SBATCH` line is just a comment.

    Shape (P2):

      1. #SBATCH directives — gres / time / cpus / job-name / output, plus
         --export=NONE so the *submitting* environment cannot leak into the job.
         ⚠️ --export=NONE is an on-machine must-verify item: it also drops
         LD_LIBRARY_PATH that a real CentOS7 SR env may rely on (the SR env's
         torch + GDAL are built against system libs — node81-135 实测
         torch 1.10.2+cu113 / GDAL 2.4.0，2026-09-14). If the job fails to
         import torch/GDAL, the fallback is a ONE-LINE change here:
         `--export=NONE` → `--export=ALL`. See
         docs/sr_code/sr-platform-variant.md §6.2 and §6.4.
         (Under SR_EXECUTOR=local this directive is inert: `#SBATCH` lines are
         comments to bash, and local_exec narrows the child env itself while
         keeping LD_LIBRARY_PATH — docs/status/sr-local-execution.md.)
      2. An audit preamble echoing SLURM_JOB_ID / SLURM_JOB_GPUS /
         CUDA_VISIBLE_DEVICES / hostname / interpreter / which SR script /
         config, plus the GPU UUIDs nvidia-smi reports for the devices Slurm
         actually handed us. This is the evidence trail for "did --gres really
         give a card" *and* for "did the job run the production script or the
         deployment variant" — both are read off the same .out file.
      3. `cd` into the bundle with an explicit failure exit, then the SR script
         (SR_SR_SCRIPT, default the production one), then the contract verifier,
         whose exit code is passed straight out (0 = contract satisfied, 90 =
         not).

    Optional sandbox step (both args given): the job first copies `sandbox_src`
    into `sandbox_parent`, and the config's DatarootLQ already points at the
    copy. SR is not read-only against its DatarootLQ — util.writeTiff writes the
    result tif there, plus the Debug/ log and the meta.xml update — so without
    this step a submit writes to wherever the user pointed it.

    The copy is made unconditionally, never reused. A marker file would save a
    few minutes when the same task is re-run after a failure, but it would also
    mean a re-run silently executes against the *old* copy of a source that has
    since been fixed — the failure that wastes an afternoon instead of five
    minutes.

    `job_id` is for the local executor (backend/services/local_exec.py): the
    verifier names its verdict file after the job id, and with no Slurm there is
    no $SLURM_JOB_ID to fall back on, so the id has to be baked into the text at
    generation time. Under Slurm it stays None and the verifier reads the
    scheduler's id as before.

    Deliberate omissions: no `set -e` (it interacts subtly with `||` and
    pipelines in the middle of a job script), and no CUDA_VISIBLE_DEVICES
    assignment of any kind — GPU selection belongs to Slurm's --gres, and any
    value written here would clobber the allocation (production E2/E4). (The
    local executor sets the variable in the child's *environment* instead, which
    this script never touches — the audit line below only reads it.)
    """
    rt = sr_runtime()
    python = python or rt.python
    bundle_dir = bundle_dir or rt.bundle_dir
    partition = partition if partition is not None else rt.partition
    verify_script = verify_script or os.environ.get("SR_VERIFY_SCRIPT",
                                                    "verify_sr_run.py")
    repair_script = Path(__file__).resolve().parents[2] / 'SR_code' / 'variants' / 'repair_sr.py'
    if repair:
        verify_script = str(repair_script.with_name('verify_sr_run.py'))
    # The repair body is PAN.tif for RC scenes and <directory>.tif for SC ones;
    # name it in the audit line rather than always claiming PAN (the scene's
    # meta.xml is the same RC/SC switch the SR script reads).
    repair_body = "PAN.tif"
    if repair:
        try:
            lq = ET.parse(str(config_xml_path)).getroot().findtext("DatarootLQ")
        except (OSError, ET.ParseError):
            lq = None
        body = scene_search.body_path(lq) if lq else None
        if body is not None:
            repair_body = body.name
    # Which SR script the job runs (same shape as SR_VERIFY_SCRIPT above).  Both
    # names are resolved HERE, not in the job: the batch script carries
    # --export=NONE, so nothing set in this process survives into it — the name
    # has to be baked into the generated text.  Changing SR_SR_SCRIPT therefore
    # takes a `systemctl restart sr-api`, like every other SR_* env.
    #
    # Why a switch: the deployment variant (SR_code/variants/…) can sit next to
    # the production script instead of being renamed over it, so the production
    # file stays byte-for-byte the source of truth gen_slurm_variant.py derives
    # from, and rollback is one env line.
    sr_script = sr_script or os.environ.get("SR_SR_SCRIPT", "code_0817_prod.py")
    job_name = _sanitize_job_name(job_name or Path(str(config_xml_path)).stem)

    lines = ["#!/bin/bash",
             f"#SBATCH --gres=gpu:{gres}",
             f"#SBATCH --job-name={job_name}",
             f"#SBATCH --output={out_dir}/%j.out",
             f"#SBATCH --error={out_dir}/%j.err",
             f"#SBATCH --time={rt.time}",
             f"#SBATCH --cpus-per-task={rt.cpus}",
             "#SBATCH --export=NONE"]
    if partition:
        lines.append(f"#SBATCH --partition={partition}")
    if rt.mem:
        lines.append(f"#SBATCH --mem={rt.mem}")
    # --nodelist: restrict the job to a named set of nodes. Needed on the
    # CentOS7 cluster because the `gpu` partition spans two families and the
    # node104-* one cannot be resolved from the submitting host (a job that
    # lands there cannot be monitored from node81-135). Unset = no line =
    # the scheduler decides, which is what every cluster had before.
    nodelist = str(rt.nodelist if nodelist is None else nodelist).strip()
    if nodelist:
        if not _SAFE_NODELIST.match(nodelist):
            raise ValueError(
                f"SR_SLURM_NODELIST {nodelist!r} rejected: expected a Slurm "
                "host list (letters, digits, `-`, `,`, `[`, `]`); the value is "
                "written verbatim into the generated batch script")
        lines.append(f"#SBATCH --nodelist={nodelist}")
    lines += [
        "#",
        "# Generated by backend/services/run_sr.build_batch_script — do not edit",
        "# in place. GPU selection is Slurm's job (--gres): this script never",
        "# assigns CUDA_VISIBLE_DEVICES, it only reports what Slurm injected.",
        "# Contract verifier exit codes: 0 = satisfied, 90 = not satisfied.",
        "export PYTHONUNBUFFERED=1",
        # The UUID config identifies this physical attempt even if sbatch's
        # response never reaches the submitter. Publish only a complete line.
        *([] if job_id is not None or not repair else [
            'if [[ "$SLURM_JOB_ID" =~ ^[1-9][0-9]*$ ]]; then',
            f'    ( set -C; printf "%s\\n" "$SLURM_JOB_ID" > {shlex.quote(str(config_xml_path) + ".jobid")} ) || true',
            'fi',
        ]),
        'sr_wall() {',
        '    local label=$1; shift',
        '    local TIMEFORMAT="[SR WALL] ${label}: %3Rs"',
        '    { time "$@" 2>&3; } 3>&2 2>&1',
        '}',
        "",
        "# ---- audit preamble: what did Slurm actually give this job? ----",
        'echo "=== sr job audit ==="',
        'echo "SLURM_JOB_ID=${SLURM_JOB_ID}"',
        'echo "SLURM_JOB_GPUS=${SLURM_JOB_GPUS}"',
        'echo "CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES}"',
        'echo "hostname=$(hostname)"',
        f'echo "SR_PYTHON={python}"',
        f'echo "SR_SCRIPT={sr_script}"',
        # Which launcher produced this log — "slurm" (sbatch, the default) or
        # "local" (local_exec sets SR_EXECUTOR=local in the child env). Under
        # sbatch the var is absent because of --export=NONE, hence the default.
        'echo "SR_EXECUTOR=${SR_EXECUTOR:-slurm}"',
        f'echo "config={config_xml_path}"',
        # Running without a sandbox means SR writes *into* the scene directory:
        # the result tif lands next to the input, and an existing file at that
        # output path is renamed to `*_NOSR.tif` before being overwritten
        # (util.writeTiff). Say it in the log every single time (plan §4.2): the
        # log is what gets read when a run is being explained afterwards.
        *([f'echo "Repair: NOSR input; ROI model SR, background cubic; '
           f'old {repair_body} -> {Path(repair_body).stem}_old_latest.tif, '
           f'verified result -> {repair_body}."'] if repair else []),
        *([] if (sandbox_src and sandbox_parent) or repair else [
            'echo "WARNING: no sandbox — SR runs in place: it writes'
            ' <input>_<suffix>.tif into the scene directory and leaves the input'
            ' tif untouched; an existing file at that output path is renamed to'
            ' <output>_NOSR.tif before being overwritten."',
        ]),
        'echo "=== gpu index,uuid (filtered by CUDA_VISIBLE_DEVICES) ==="',
        "if command -v nvidia-smi >/dev/null 2>&1; then",
        "    nvidia-smi --query-gpu=index,uuid --format=csv,noheader 2>/dev/null"
        " | while IFS= read -r _gpu; do",
        '        _idx="${_gpu%%,*}"',
        '        _uuid="${_gpu#*, }"',
        '        case ",${CUDA_VISIBLE_DEVICES}," in',
        '            *",${_idx},"*) echo "gpu ${_gpu}" ;;',
        '            *",${_uuid},"*) echo "gpu ${_gpu}" ;;',
        "        esac",
        "    done",
        "else",
        '    echo "nvidia-smi not found"',
        "fi",
    ]
    if sandbox_src and sandbox_parent:
        scene = f"{sandbox_parent}/{_posix_basename(sandbox_src)}"
        lines += [
            "",
            "# ---- sandbox: work on a private copy, the source dir stays read-only ----",
            "# SR writes its product into <DatarootLQ> (it has to land next to the",
            "# input), so running against the source directory would write new",
            "# tifs and Debug/ logs into production data.",
            f'echo "sandbox_src={sandbox_src}"',
            f'echo "sandbox_scene={scene}"',
            f'SBX_SRC="{sandbox_src}"',
            f'SBX_PARENT="{sandbox_parent}"',
            'SBX_SCENE="$SBX_PARENT/$(basename "$SBX_SRC")"',
            'rm -rf "$SBX_PARENT"',
            'mkdir -p "$SBX_PARENT"'
            ' || { echo "sandbox mkdir $SBX_PARENT failed" >&2; exit 1; }',
            'sr_wall sandbox_copy cp -a "$SBX_SRC" "$SBX_PARENT/"'
            ' || { echo "sandbox copy failed: $SBX_SRC" >&2; exit 1; }',
            '# DatarootLQ in the config is SBX_SCENE — refuse to run against a',
            '# half-copied tree, which would look like a scene that SR cannot read.',
            'if [ ! -d "$SBX_SCENE" ]; then',
            '    echo "sandbox copy incomplete: $SBX_SCENE" >&2; exit 1',
            "fi",
        ]
    verify_line = (f'{shlex.quote(str(python))} {shlex.quote(str(verify_script))} --config {shlex.quote(str(config_xml_path))} '
                   '--sr-exit-code "$_sr_rc"')
    if job_id is not None:
        # No scheduler to name the verdict file after (local executor), so the
        # id is written in: verify_sr_run.py prefers --job-id over $SLURM_JOB_ID.
        verify_line += f" --job-id {int(job_id)}"
    lines += [
        "",
        f"cd {bundle_dir} || {{ echo \"cd {bundle_dir} failed\" >&2; exit 1; }}",
        "",
        "sr_wall sr_process " + (f"{shlex.quote(str(python))} {shlex.quote(str(repair_script))} -f {shlex.quote(str(config_xml_path))} --sr-script {shlex.quote(str(sr_script))}" if repair
         else f"{python} {sr_script} -f {config_xml_path}"),
        "_sr_rc=$?",
        "",
        "sr_wall contract_verifier " + verify_line,
        "exit $?",
    ]
    return "\n".join(lines) + "\n"


def _sanitize_job_name(name: str) -> str:
    """Slurm-safe --job-name: no whitespace/slashes, length-capped."""
    cleaned = _JOB_NAME_SAFE.sub("_", str(name or "").strip()).strip("_")
    return (cleaned or "run_sr")[:64]


def read_dataroot_lq(config_xml_path) -> Optional[str]:
    """<DatarootLQ> from a platform-written config.xml, or None.

    Used to locate the per-job verdict file (`exit_code_file_for`). Never
    raises — a config that cannot be read simply has no verdict file, which the
    caller reports as UNKNOWN rather than as an error.
    """
    try:
        root = ET.parse(str(config_xml_path)).getroot()
    except Exception:
        return None
    node = root.find("DatarootLQ")
    if node is None or not (node.text or "").strip():
        return None
    return node.text.strip()


def read_bundle_suffix(bundle_dir=None, config_name=None) -> Optional[str]:
    """`<Suffix>` out of the SR team's own sfsr config, or None.

    That file sits next to the SR code (`SR_BUNDLE_DIR`, i.e. beside
    `code_0817_prod.py`) and is the SR team's own hand-maintained sample — the
    platform reads it so its default output suffix matches what the production
    runs use (`<Suffix>260318</Suffix>` in the copy at SR_code/). ONLY <Suffix>
    is taken from it: its <DatarootLQ>/<MaskPath> are scene-specific values of
    someone's test run, not platform inputs.

    Two candidate names, probed in order, because the on-disk spelling and the
    spelling the interface doc records disagree (see BUNDLE_SUFFIX_CONFIG_NAMES).
    A candidate that cannot be parsed is skipped; one that parses but carries no
    non-empty <Suffix> does not shadow the next. Never raises — same contract as
    read_dataroot_lq: "no opinion" is always a legitimate answer, and the caller
    falls back rather than failing a submit.
    """
    base = str(bundle_dir if bundle_dir is not None else sr_runtime().bundle_dir)
    names = (config_name,) if config_name else BUNDLE_SUFFIX_CONFIG_NAMES
    for name in names:
        try:
            root = ET.parse(os.path.join(base, name)).getroot()
        except Exception:                  # missing / unreadable / malformed
            continue
        node = root.find("Suffix")
        value = (node.text or "").strip() if node is not None else ""
        if value:
            return value
    return None


def default_suffix() -> str:
    """The <Suffix> a submit that carries none gets.

    The file's value wins; anything unusable — file absent, unparseable, a
    value that fails SUFFIX_RE, or a reserved derived-file suffix (see
    RESERVED_SUFFIXES) — falls back to DEFAULT_SUFFIX. A bad value is
    DISCARDED rather than sanitised: it gets spliced into an output file name,
    so a separator or shell character must never reach the pipeline.

    Deliberately NOT cached, for the same reason sr_runtime() is not: the value
    feeds task_fingerprint, so a cached one would make the fingerprint a
    function of process start time — a restart (or a second worker) would then
    disagree about the same logical submit and produce a SECOND Slurm job
    writing the same output path, which is exactly what the idempotency layer
    exists to prevent. The visible consequence of reading live is that editing
    <Suffix> between two submits makes the second one a new task; that is
    correct (it names different output files) and shows up on the queue row.
    """
    value = read_bundle_suffix()
    if value and SUFFIX_RE.match(value) and value.lower() not in RESERVED_SUFFIXES:
        return value
    return DEFAULT_SUFFIX


def normalize_suffix(value) -> str:
    """explicit (stripped) → file <Suffix> → DEFAULT_SUFFIX; raises ValueError.

    The single choke point both submit entries share (api/platform.py and
    tools/run_sr.py), so an identical logical submit from REST and from the
    agent tool normalizes to the same params dict — and therefore to the same
    task_fingerprint. They used to diverge (REST defaulted and whitelisted,
    the tool did neither), which meant a duplicate job rather than a reuse.
    """
    raw = str(value).strip() if value is not None else ""
    if not raw:
        return default_suffix()
    if not SUFFIX_RE.match(raw):
        raise ValueError(f"suffix 非法：{raw!r}（{SUFFIX_RULE}）")
    if raw.lower() in RESERVED_SUFFIXES:
        raise ValueError(
            f"suffix 与平台/产线派生件重名：{raw!r}"
            f"（保留：{'、'.join(sorted(RESERVED_SUFFIXES))}）")
    return raw


def exit_code_file_for(config_xml_path, job_id) -> Optional[str]:
    """Path of the verdict file the job writes, or None when not derivable.

    Same convention as SR_code/variants/verify_sr_run.py (EXIT_FILE_FMT): the
    file sits in the scene's Debug/ dir, next to the SRLOG, and is keyed by job
    id so two submits of the same scene cannot read each other's verdict.
    """
    lq_path = read_dataroot_lq(config_xml_path)
    if not lq_path or job_id in (None, ""):
        return None
    try:
        job_id = int(job_id)
    except (TypeError, ValueError):
        return None
    return str(Path(lq_path) / "Debug" / EXIT_FILE_FMT.format(job_id=job_id))


def freeze_repair_compensation(params: dict, store) -> dict:
    """Snapshot settings before the first durable submission record."""
    # Brightness is present on both legacy and current snapshots. Missing new
    # fields on a legacy snapshot keep the neutral XML defaults.
    if not params.get("repair") or platform_settings.REPAIR_BRIGHTNESS_DN_KEY in params:
        return params
    settings = platform_settings.load_settings(store, refresh=True)
    return {**params, **{key: settings[key] for key in platform_settings.REPAIR_COMPENSATION}}


def task_fingerprint(params: dict) -> str:
    """Stable hash of the submit params; identical params collide, which is
    exactly what the idempotency layer keys on."""
    # Rebuilding a byte-identical staging copy must not change Job identity.
    identity = {k: v for k, v in params.items() if k != "nosr_stage"}
    for key in platform_settings.REPAIR_COMPENSATION:
        if identity.get(key) == 0:
            identity.pop(key)  # Old jobs without the field have the same effective value.
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def query_job_status(job_id, task: Optional[dict] = None, run_cmd=None, *, active_snapshot=None) -> dict:
    """Scheduler status for a task, pointing it at that task's verdict file.

    A job's *terminal* state lives in `<DatarootLQ>/Debug/_SREXIT_<job_id>.txt`
    rather than in sacct (accounting is disabled on the array server). The path
    is derived from the task's own config.xml, so every caller that has the
    task row — submit replay and the queue view — resolves the same file.

    Which scheduler answers depends on SR_EXECUTOR: Slurm (squeue → verdict
    file) or the local executor (in-memory process table → the same verdict
    file). Both return the same dict shape, and in both cases the verdict file
    is what decides COMPLETED vs FAILED.

    `run_cmd=None` means "module default _run"; passing it through explicitly
    would override the default with None and crash. It is a Slurm-only seam.
    """
    from backend.services import demo_exec
    if ((task or {}).get('params') or {}).get(demo_exec.MARKER) == 1:
        return demo_exec.status(job_id, task)
    local = sr_runtime().executor == "local"
    if not local and active_snapshot is not None and (active := active_snapshot.get(str(job_id))):
        return {"job_id": job_id, "active": True, "state": active, "exit_code": None}
    exit_file = exit_code_file_for((task or {}).get("config_xml"), job_id)
    if local:
        return local_exec.status(job_id, exit_code_file=exit_file)
    if active_snapshot is not None:
        return slurm.terminal_from_exit_file(job_id, exit_file)
    if run_cmd is not None:
        return slurm.job_status(job_id, run_cmd=run_cmd, exit_code_file=exit_file)
    return slurm.job_status(job_id, exit_code_file=exit_file)


def task_failure_reason(task: dict, status: dict) -> Optional[str]:
    """Prefer the execution exception from this attempt's bounded log tail."""
    for path in reversed(sr_timing.job_logs(task)):
        if not path.is_file():
            continue
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - 16384))
                lines = stream.read(16384).decode("utf-8", errors="replace").splitlines()
            if size > 16384:
                lines = lines[1:]
        except OSError:
            continue
        wrapper_error = None
        for line in reversed(lines):
            line = line.strip()
            if line.startswith("PAN repair failed: "):
                reason = line[len("PAN repair failed: "):]
                if reason.startswith("Command ") and "returned non-zero exit status" in reason:
                    wrapper_error = reason
                    continue  # An inference child may have logged the actual error first.
                return reason[:2048]
            if re.match(r"^[\w.]+(?:Error|Exception):\s", line) or ("can't open file" in line and "[Errno " in line):
                return line[:2048]
        if wrapper_error:
            return wrapper_error[:2048]
    return (status.get("reason") or "")[:2048] or None


def recover_repair_job(task):
    """Read only evidence tied to the exact attempt, never infer from scene names."""
    if not task.get("batch_script") or not task.get("config_xml"):
        return None
    script = Path(task["batch_script"])
    config = Path(task["config_xml"])
    if script != config.with_suffix(".sh") or not config.stem.startswith("run_sr_"):
        return None
    if sr_runtime().executor == "local":
        from backend.services import local_exec
        return local_exec.job_for_script(script)
    try:
        with Path(str(config) + ".jobid").open("rb") as file:
            data = file.read(32)
    except OSError:
        return None
    if data.endswith(b"\n") and data[:-1].isdigit() and 0 < int(data[:-1]) < 2**63:
        return int(data[:-1])
    return None


class SubmissionUnknown(RuntimeError):
    """An external effect cannot safely be replayed without reconciliation."""


def _resolve_existing(task: dict, run_cmd=None) -> dict:
    """Decide reuse-vs-rerun for a task that already has a stored job_id.

    Raises RuntimeError when the task records an *interrupted* submit (intent
    written, no job_id): the job may or may not have reached Slurm, so the safe
    answer is "outcome unknown" rather than a blind re-submit (deepseek-harness
    repair.ts semantics — never assume the side effect didn't happen).

    Returns reuse dicts for active / contract-satisfying jobs (do NOT
    resubmit); a `reuse: False` dict for known terminal failures. UNKNOWN
    raises SubmissionUnknown and requires reconciliation. Only a verdict file
    saying "0 exit, contract satisfied" counts
    as COMPLETED — a job that exited 0 without producing SRLOG + tif is the
    silent-failure case this whole layer exists to stop caching (see the module
    docstring and docs/status/sr-local-execution.md §2.3).
    """
    job_id = task["job_id"]
    if job_id is None:
        raise SubmissionUnknown(
            "run_sr: a previous submit for these params was interrupted before "
            "a job id was recorded; the job may or may not have reached Slurm. "
            "Do not blindly re-submit — verify the scheduler (squeue), then retry")
    st = query_job_status(job_id, task=task, run_cmd=run_cmd)
    base = {"job_id": job_id, "config_xml": task["config_xml"],
            "batch_script": task["batch_script"], "log_dir": task["log_dir"]}
    if st["active"]:
        return {"reuse": True, "status": "RESUMED_ACTIVE",
                "state": st["state"], "idempotent": True, **base}
    if st["state"] == "COMPLETED":
        return {"reuse": True, "status": "RESUMED_COMPLETED",
                "state": st["state"], "exit_code": st["exit_code"],
                "idempotent": True, **base}
    if st["state"] == "UNKNOWN":
        raise SubmissionUnknown("run_sr: previous job state is UNKNOWN; reconcile the external scheduler before retrying")
    # terminal failure (FAILED/CANCELLED/TIMEOUT...) may be explicitly retried.
    return {"reuse": False, "previous_state": st["state"],
            "previous_exit_code": st["exit_code"], "previous_job_id": job_id}


def submit_run_sr(params: dict, run_cmd=None, store=None) -> dict:
    """Assemble config + batch script and hand the job to the executor.

    Which executor is SR_EXECUTOR: "slurm" sbatch-submits on the cluster,
    "local" (backend/services/local_exec.py) starts the very same script as a
    child process on this host. Everything else — the config XML, the
    fingerprint, the store rows, the verdict-file terminal state — is identical
    on both paths, which is the point of reusing the batch script verbatim.

    Idempotent via the store's sr_tasks table (default store unless one is
    passed): before submitting, the task table is consulted and a stored
    job_id is resolved through squeue/sacct — an active or COMPLETED job is
    returned as-is (RESUMED_ACTIVE / RESUMED_COMPLETED, no new submit), so a
    crashed-loop replay cannot double-submit the same Slurm job.

    Raises RuntimeError (incl. "slurm not available") on any failure. Returns
    {"job_id", "status", "fingerprint", "config_xml", "batch_script", "log_dir"}, where status
    is SUBMITTED for a fresh submission (possibly with `previous_state` when
    it re-submitted after a failed job) or a RESUMED_* reuse marker.
    """
    if params.get('_batch_demo_executor'):
        raise ValueError('演示任务只能交给独立 Demo 执行器')
    _reject_delete_ori(params)      # 原型期禁用，见 DELETE_ORI_MSG；两个入口共用
    if params.get("repair") and params.get("mask_path") and not params.get("land_constraint"):
        from backend.services.batch_manifest import artifact_root

        mask = Path(params["mask_path"]).resolve()
        if (artifact_root() / "land-plans").resolve() in mask.parents:
            raise ValueError("可信陆地候选及执行掩膜须通过已确认的修复计划提交")
    if sr_runtime().executor == "local":
        # No scheduler involved: the API host runs the job itself. local_exec
        # is always available (it only needs bash); the real precondition is
        # that SR_PYTHON/SR_BUNDLE_DIR exist *on this host*, which the job's own
        # log will report if they do not.
        if not local_exec.available():
            raise RuntimeError("local executor unavailable on this host")
    elif not slurm.slurm_available():
        raise RuntimeError(
            "slurm not available on this host (sbatch not found) — run_sr "
            "targets the CentOS7 array server; set SR_BUNDLE_DIR/SR_PYTHON there")

    store = store or store_mod.default_store()
    params = freeze_repair_compensation(params, store)
    fp = task_fingerprint(params)

    # --- idempotency check BEFORE any side effect -------------------------
    previous = None
    task = store.get_sr_task(fp)
    if task is not None:
        resolved = _resolve_existing(task, run_cmd=run_cmd)
        if resolved.get("reuse"):
            return {**resolved, "fingerprint": fp}
        previous = resolved  # rerun: carry the prior failure info

    local = sr_runtime().executor == "local"
    lq_path = str(params["lq_path"])
    # None under the local executor — the product must land next to the input
    # (see sandbox_scene_paths).
    sandbox = sandbox_scene_paths(lq_path, fp)
    work = Path(sr_runtime().slurm_work_dir)
    attempt = uuid.uuid4().hex
    stem = f"run_sr_{params.get('suffix') or DEFAULT_SUFFIX}_{fp[:SANDBOX_KEY_LEN]}_{attempt}"
    cfg_path, script_path = work / f"{stem}.xml", work / f"{stem}.sh"
    from backend.services.goal_lease import current_tool, current_lease
    execution = current_tool.get()

    def check_current():
        existing = store.get_sr_task(fp)
        if ((previous is None and existing is not None)
                or (previous is not None and (existing is None or existing["job_id"] != previous["previous_job_id"]))):
            raise SubmissionUnknown("run_sr: concurrent or uncertain submission; reconcile before retry")

    with store.worker_transaction():
        check_current()
        if not store.claim_sr_preparation(fp, attempt):
            raise SubmissionUnknown("run_sr: concurrent submission is preparing its files")

    created = []
    try:
        work.mkdir(parents=True, exist_ok=True)
        config_params = params
        if params.get("model"):
            options = options_for_model(params["model"])
            options_path = work / f"espan_{attempt}.yml"
            with options_path.open("x", encoding="utf-8") as file:
                created.append(options_path)
                file.write(options)
            config_params = {**params, "options_yml": str(options_path)}
        job_id = local_exec.reserve_job_id() if local else None
        config = build_config_xml(config_params, dataroot=(sandbox or {}).get("scene"))
        # The legacy bundle script ignores NormalizeUInt16.
        variant = Path(__file__).resolve().parents[2] / "SR_code/variants/code_0817_prod_slurm.py"
        script = build_batch_script(cfg_path, work, sr_script=str(variant) if params.get("normalize_uint16") else None,
                                   sandbox_src=lq_path if sandbox else None,
                                   sandbox_parent=(sandbox or {}).get("parent"),
                                   job_id=job_id, repair=bool(params.get("repair")))
        for path, content in ((cfg_path, config), (script_path, script)):
            with path.open("x", encoding="utf-8") as file:
                created.append(path)
                file.write(content)

        # Atomically turn the recoverable preparation into an external intent.
        with store.worker_transaction():
            check_current()
            if not store.release_sr_preparation(fp, attempt):
                raise SubmissionUnknown("run_sr: submission preparation was replaced")
            store.put_sr_task(fp, params, status="new", job_id=None,
                              config_xml=str(cfg_path), batch_script=str(script_path),
                              log_dir=str(work))
            intent_goal = current_lease.get().goal_id if current_lease.get() else ("sr:" + fp)
            intent = execution["intent"] if execution else store.create_tool_intent(
                goal_id=intent_goal, tool_name="run_sr", args=params,
                idempotency_key=fp, side_effect_class="RECONCILE_REQUIRED",
                replay_policy="RECONCILE_BEFORE_REPLAY")
            store.update_tool_intent(intent["intent_id"], status="EXECUTING",
                                     result={"fingerprint": fp}, attempts_inc=not bool(execution))
    except BaseException:
        try:
            store.release_sr_preparation(fp, attempt)
        except Exception:
            logging.getLogger(__name__).exception("SR preparation claim cleanup failed")
        for path in created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).exception("SR preparation file cleanup failed for %s", path)
        raise

    if current_lease.get():
        current_lease.get().check(store)

    if local:
        # job_id reserved above → reuse it, do not draw a second one.
        job_id = local_exec.submit(script_path, job_id=job_id)
    else:
        # run_cmd=None → module default _run (see _resolve_existing).
        job_id = (slurm.sbatch_submit(script_path, run_cmd=run_cmd)
                  if run_cmd is not None else slurm.sbatch_submit(script_path))
    with store.worker_transaction():
        store.update_sr_task_job(fp, job_id=job_id, status="submitted",
                                config_xml=str(cfg_path),
                                batch_script=str(script_path), log_dir=str(work))
        store.update_tool_intent(intent["intent_id"], status="SUBMITTED",
                                external_job_id=int(job_id), result={"job_id": int(job_id)})

    out = {"job_id": job_id, "status": "SUBMITTED", "fingerprint": fp,
           "config_xml": str(cfg_path), "batch_script": str(script_path),
           "log_dir": str(work), "idempotent": False}
    if previous:
        out.update({"previous_state": previous["previous_state"],
                    "previous_exit_code": previous["previous_exit_code"],
                    "previous_job_id": previous["previous_job_id"]})
    return out
