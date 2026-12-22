#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate the Slurm deployment variant of the SR production script.

The production script ``SR_code/code_0817_prod.py`` is kept byte-for-byte
untouched (it is the single source of truth).  This generator derives a
deployment variant from it by mechanical anchor replacement, so every
difference is reviewable, reproducible and machine-checkable.

Contract
--------
* ``EDITS`` is an ordered list of ``(edit_id, anchor, replacement, expected)``.
  ``anchor`` must be the exact source substring *including indentation*.
* If an anchor does not occur exactly ``expected`` times, the generator prints
  the offending anchors and exits 2.  It never skips an edit silently.
* The source is normalised CRLF -> LF on read; the variant is written with
  a uniform ``\\n``.
* ``provenance.json`` carries no timestamp, so ``--check`` is byte-deterministic.

Usage
-----
    python SR_code/tools/gen_slurm_variant.py            # write SR_code/variants/
    python SR_code/tools/gen_slurm_variant.py --check    # verify, exit 1 if stale

Exit codes: 0 = ok, 1 = stale (only with ``--check``), 2 = anchor mismatch.
"""

import argparse
import difflib
import hashlib
import json
import os
import sys

GENERATOR_VERSION = "1.1.0"
GENERATOR_REL = "SR_code/tools/gen_slurm_variant.py"

SOURCE_REL = "SR_code/code_0817_prod.py"
OUT_DIR_REL = "SR_code/variants"
VARIANT_NAME = "code_0817_prod_slurm.py"
DIFF_NAME = "code_0817_prod_slurm.diff"
PROVENANCE_NAME = "code_0817_prod_slurm.provenance.json"
GITATTRIBUTES_NAME = ".gitattributes"
GITATTRIBUTES_TEXT = "* text eol=lf\n"

BANNER_RULE = "# " + "=" * 75

# ---------------------------------------------------------------------------
# The edit table. Order matches the numbering,
# not the file position; the anchors are disjoint so order does not matter.
# ---------------------------------------------------------------------------

DENSE_POST = """    img_no_wrap = util.cut_down_wrap(result_sr_wrap, tl_obj["ori_ht"], tl_obj["ori_wd"], tl_obj["wrap_top"], tl_obj["wrap_lt"], scl)
    del result_sr_wrap

    torch.cuda.empty_cache()
    print("torch.cuda.EMPTY_CACHE()")
    checkpoint('crop_and_cache')

    if resize_scale == 2:
        result_sr = img_no_wrap
    else:
        result_sr = util.resize_by_sat_rcsc_2(img_no_wrap, img_name, resize_scale, sr_previous_step)
    checkpoint('resize')

    # clip value range; redundant for scale=2 (tiles already clipped in tensor2img)
    if resize_scale != 2:
        np.clip(result_sr, ori_min, ori_max, out=result_sr)

    del img_no_wrap
    checkpoint('clip')

    msg = "Output min {:.1f}, max {:.1f}, mean {:.1f}, dtype {:s}, shape {:s}".format(
        result_sr.min(), result_sr.max(), result_sr.mean(), str(result_sr.dtype), str(result_sr.shape))
    _log(msg, opt)
    checkpoint('output_stats')

    if suffix is not None:
        util.writeTiff(result_sr, lq_path + "/" + img_name[0:-4] + "_" + suffix, tiftype=tiftype,
                       del_ori_tif=del_ori_tif)
    else:
        util.writeTiff(result_sr, lq_path + "/" + img_name[0:-4], tiftype=tiftype,
                       del_ori_tif=del_ori_tif)

    del result_sr
    checkpoint('write_tiff')
"""

MODEL_LOOP = """    models, streams = [], []
    for _ in range(NUM_CTX):
        if is_trt:
            import torch_tensorrt  # must be imported here
            models.append(torch.jit.load('/DiskArray/ProductionSchedule/exe_CentOS7/SR_bundle/mmsr_bundle/codes/tools/trt/t2trt_fp16_realESRGAN_1640.trt'))
        else:
            models.append(create_model(opt))
        streams.append(torch.cuda.Stream())
"""
WARMUP = """    dummy = torch.zeros(1, 1, t_ht + 2 * pad, t_wd + 2 * pad).cuda()
    for m in models:
        m.feed_data_grid(dummy, need_GT=False)
        m.test()
    torch.cuda.synchronize()
    del dummy
    logger.info("Multi-context warmup done, {} replica(s) ready".format(NUM_CTX))
"""


def _indent(source):
    return "".join("    " + line for line in source.splitlines(True))


EDITS = [
    # E1 -- module-level load_library() with no guard: a missing .so kills the
    # process during import, before any log file exists.  Mirror the precedent
    # in code_0820_prod_windows.py:25-28.
    (
        "E1",
        'lib = npct.load_library("/DiskArray/ProductionSchedule/exe_CentOS7/'
        'SR_bundle/mmsr_bundle/codes/tools/ImgHistMatch", ".")',
        'try:\n'
        '    lib = npct.load_library("/DiskArray/ProductionSchedule/exe_CentOS7/'
        'SR_bundle/mmsr_bundle/codes/tools/ImgHistMatch", ".")\n'
        'except Exception:\n'
        '    lib = None',
        1,
    ),
    # E2 -- unconditional CUDA_VISIBLE_DEVICES="0" wipes the Slurm allocation
    # and piles every --gres=gpu:1 job onto physical card 0.
    (
        "E2",
        '    os.environ[\'CUDA_VISIBLE_DEVICES\'] = "0"',
        '    # CUDA_VISIBLE_DEVICES is injected by Slurm (--gres=gpu:1). '
        'Never overwrite it.',
        1,
    ),
    # E3 -- gpuid feeds pynvml/log reporting (a *physical* index).  Read it from
    # the environment with an int() fallback: Slurm may inject a UUID or a MIG
    # device form, and int(gpuid) later would raise ValueError.
    (
        "E3",
        "    gpuid = '0'",
        '    # gpuid is used only for pynvml/log reporting (physical index).\n'
        '    # Slurm may inject a UUID or MIG form; fall back to \'0\' if it is not\n'
        '    # a plain integer so the int(gpuid) calls below cannot raise.\n'
        '    try:\n'
        '        _cvd = os.environ.get(\'CUDA_VISIBLE_DEVICES\', \'0\').split(\',\')[0]\n'
        '        gpuid = str(int(_cvd))\n'
        '    except (ValueError, TypeError):\n'
        "        gpuid = '0'",
        1,
    ),
    # E4 -- same as E2, in the __main__ guard.
    (
        "E4",
        '    os.environ[\'CUDA_VISIBLE_DEVICES\'] = "1"',
        '    # CUDA_VISIBLE_DEVICES is injected by Slurm (--gres=gpu:1). '
        'Never overwrite it.',
        1,
    ),
    # E5 -- pynvml counts *physical* cards and ignores the injected device list;
    # on a 4-card node it always reports 4.  Count what this job can see.
    (
        "E5",
        "    pynvml.nvmlInit()\n"
        "    gpu_count = pynvml.nvmlDeviceGetCount()\n"
        "    pynvml.nvmlShutdown()",
        "    # Count the devices this job can actually see.  nvml reports the\n"
        "    # host's physical cards and ignores the list Slurm injects.\n"
        "    gpu_count = torch.cuda.device_count()",
        1,
    ),
    # E6 -- "!= 4" is always true for a single-GPU allocation, so every job
    # fails.  Mirror code_0820_prod_windows.py:717 ("< 1").
    (
        "E6",
        "    if gpu_available is False or gpu_count != 4:",
        "    if gpu_available is False or gpu_count < 1:",
        1,
    ),
    # E7 -- stopping slurmd inside a job either fails on permissions (job hangs
    # around dead) or, as root, really evicts the node from the pool.
    (
        "E7",
        '        cmd = "systemctl stop slurmd.service"\n'
        "        os.system(cmd)",
        "        # Slurm job: never stop the node daemon.  A failed job must not\n"
        "        # evict the node from the pool; report it via the exit code.",
        1,
    ),
    # E8 -- the shared log used to mean "node offlined"; keep writing it, but
    # with wording that does not imply the node was taken out of service.
    (
        "E8",
        '                srlog.writelines("{:s} stop {:s}\\n".format('
        "util.get_timestamp(), hostname))",
        '                srlog.writelines("{:s} gpu-error {:s}\\n".format('
        "util.get_timestamp(), hostname))",
        1,
    ),
    # E9 -- the cloud-limit skip exits 0 before SRLOG is created, which is
    # indistinguishable from a silent failure (and gets cached as a success).
    # Create the log and write an explicit terminal line instead.
    (
        "E9",
        "    if cloudpercent > cloudlimit:\n"
        "        exit(0)",
        "    if cloudpercent > cloudlimit:\n"
        "        # Legitimate policy skip.  Create SRLOG and write an explicit\n"
        "        # terminal line so this stays distinguishable from a silent\n"
        "        # failure (exit 0 with no SRLOG).\n"
        '        _skip_log = osp.join(lq_path, "Debug", img_name[:-4] + "_SRLOG.txt")\n'
        "        os.makedirs(osp.dirname(_skip_log), exist_ok=True)\n"
        "        with open(_skip_log, 'w') as _srlog:\n"
        "            _srlog.writelines('CloudPercent {:d} > CloudLimit {:d}, SR "
        "not needed.\\n'\n"
        "                              .format(cloudpercent, cloudlimit))\n"
        '            _srlog.writelines("Run skipped: cloud limit exceeded\\n")\n'
        "        print('CloudPercent {:d} > CloudLimit {:d}, SR skipped by policy.'\n"
        "              .format(cloudpercent, cloudlimit))\n"
        "        exit(0)",
        1,
    ),
    (
        "E10",
        "    result_sr_wrap = util.init_res_img(tl_obj, scl)\n",
        "    window_output = None\n",
        1,
    ),
    (
        "E11",
        "        # Phase B: parallel bicubic (CPU)\n"
        "        t_bic = time.perf_counter()\n"
        "        if bicubic_tiles:\n",
        "        # Same-grid repair can deliver cropped SR windows to the adapter.\n"
        "        window_factory = globals().get('repair_window_output')\n"
        "        if window_factory and resize_scale in (2, '2', '2.0') and scl == 2 and tiles_skip_count:\n"
        "            stem = img_name[:-4] + ('_' + suffix if suffix is not None else '')\n"
        "            # The XML value is usually text, so preserve the dense path's final clip.\n"
        "            clip_bounds = None if resize_scale == 2 else (ori_min, ori_max)\n"
        "            window_output = window_factory(osp.join(lq_path, stem + tiftype), tl_obj, scl, clip_bounds)\n"
        "        if window_output is None:\n"
        "            result_sr_wrap = util.init_res_img(tl_obj, scl)\n"
        "        else:\n"
        "            result_sr_wrap = window_output\n"
        "            logger.info('Repair window output: skipping %d background tiles', tiles_skip_count)\n"
        "            tiles_skip_count = 0\n"
        "\n"
        "        # Phase B: parallel bicubic (CPU) for dense output\n"
        "        t_bic = time.perf_counter()\n"
        "        if bicubic_tiles and window_output is None:\n",
        1,
    ),
    (
        "E12",
        "        # full-image SR: all tiles through GPU worker\n",
        "        # full-image SR: all tiles through GPU worker\n"
        "        result_sr_wrap = util.init_res_img(tl_obj, scl)\n",
        1,
    ),
    (
        "E13",
        DENSE_POST,
        "    if window_output is not None:\n"
        "        window_output.finish(tiles_sr_count)\n"
        "        checkpoint('window_finish')\n"
        "    else:\n"
        + "".join("    " + line if line.strip() else line for line in DENSE_POST.splitlines(True)),
        1,
    ),
    (
        "E14", MODEL_LOOP,
        "    cache = globals().get('repair_model_cache')\n"
        "    key_for = globals().get('repair_model_key')\n"
        "    key = key_for(ymlpath, opt) if cache is not None and not is_trt else None\n"
        "    reused = key is not None and key == cache.get('key')\n"
        "    if reused:\n"
        "        models, streams, model_opt = cache['loaded']\n"
        "        model_opt['log_abs_path'] = opt['log_abs_path']\n"
        "        print('[REPAIR MODEL CACHE] hit', flush=True)\n"
        "    else:\n"
        "        if cache is not None:\n"
        "            cache.clear()\n"
        "            torch.cuda.empty_cache()\n"
        + _indent(MODEL_LOOP),
        1,
    ),
    (
        "E15", WARMUP,
        "    if not reused:\n"
        + _indent(WARMUP)
        + "        if key is not None:\n"
        "            cache.update(key=key, loaded=(models, streams, opt))\n",
        1,
    ),
    (
        "E16",
        "    util.setup_logger('gpu', level=logging.INFO, screen=True)",
        "    if globals().get('repair_model_cache') is None or not logging.getLogger('gpu').handlers:\n"
        "        util.setup_logger('gpu', level=logging.INFO, screen=True)",
        1,
    ),
    (
        "E17",
        '    max_DN = (2 << (int(util.get_cfg_value(meta_abs_path, "DataBits")) - 1)) - 1',
        '    import xml.etree.ElementTree as ET\n    cfg = ET.parse(sfsr_config_file)\n    if cfg.findtext("ExperimentMaxDN") is not None:\n        max_DN = int(cfg.findtext("ExperimentMaxDN"))\n        if not 1 <= max_DN <= 65535:\n            raise ValueError("Invalid ExperimentMaxDN")\n    elif cfg.findtext("NormalizeUInt16") == "1":\n        max_DN = 65535\n    else:\n        max_DN = (2 << (int(util.get_cfg_value(meta_abs_path, "DataBits")) - 1)) - 1',
        1,
    ),
]

# One-line rationale per edit id, copied into provenance.json for review.
EDIT_NOTES = {
    "E17": "opt in to UInt16 normalization for both input and output",
    "E1": "guard module-level load_library() so a missing .so cannot kill import",
    "E2": "drop the hard-coded GPU selection in main() (Slurm --gres decides)",
    "E3": "derive gpuid from the environment with an int() fallback",
    "E4": "drop the hard-coded GPU selection in __main__",
    "E5": "count visible devices instead of physical cards (nvml)",
    "E6": "GPU guard: '< 1' instead of '!= 4'",
    "E7": "never systemctl stop slurmd from inside a job",
    "E8": "GPU-error log wording no longer claims the node was stopped",
    "E9": "cloud-limit skip writes SRLOG + 'Run skipped:' before exit(0)",
    "E10": "defer dense output allocation until the output mode is known",
    "E11": "use the repair window writer for same-grid SR and skip background bicubic",
    "E12": "allocate the dense output in the full-image SR branch",
    "E13": "close window output or run the original dense post-processing",
    "E14": "reuse the single CUDA model and stream with a matching repair model key",
    "E15": "warm up and retain newly loaded models only after successful warmup",
    "E16": "reuse the worker GPU logger without adding duplicate handlers",
}


class AnchorError(Exception):
    """One or more anchors did not match the expected number of times."""

    def __init__(self, problems):
        # problems: list of (edit_id, expected, got, anchor)
        self.problems = problems
        super(AnchorError, self).__init__("anchor mismatch")

    def render(self, source_rel):
        lines = ["", "anchor mismatch -- refusing to write a partial variant:",
                 "  source: %s" % source_rel, ""]
        for edit_id, expected, got, anchor in self.problems:
            lines.append("  %s: expected %d occurrence(s), found %d"
                         % (edit_id, expected, got))
            for raw in anchor.split("\n"):
                lines.append("      | %s" % raw)
            lines.append("")
        lines.append("  Fix the anchor in %s so it matches the source exactly,"
                     % GENERATOR_REL)
        lines.append("  or update the source and re-derive the edit table.")
        lines.append("")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def normalize(text):
    """CRLF/CR -> LF so the variant is identical on every checkout."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_source(path):
    with open(path, "rb") as fh:
        return normalize(fh.read().decode("utf-8"))


def repo_root():
    """d:/.../sr_agent_platform -- SR_code/tools/this_file.py -> up 3."""
    here = os.path.abspath(__file__)
    return os.path.dirname(os.path.dirname(os.path.dirname(here)))


def rel_or_abs(path, root):
    path = os.path.abspath(path)
    try:
        rel = os.path.relpath(path, root)
    except ValueError:  # different drive on Windows
        return path.replace("\\", "/")
    if rel.startswith(".."):
        return path.replace("\\", "/")
    return rel.replace("\\", "/")


def check_anchors(source, edits):
    """Return a list of (edit_id, expected, got, anchor) for every mismatch."""
    problems = []
    for edit_id, anchor, _replacement, expected in edits:
        got = source.count(anchor)
        if got != expected:
            problems.append((edit_id, expected, got, anchor))
    return problems


def apply_edits(source, edits):
    """Apply every edit.  Call only after check_anchors() returned empty."""
    out = source
    for _edit_id, anchor, replacement, _expected in edits:
        out = out.replace(anchor, replacement, 1)
    return out


def render_banner(source_rel, source_sha256):
    return (
        BANNER_RULE + "\n"
        "# GENERATED FILE \u2014 DO NOT EDIT\n"
        "#\n"
        "# Slurm deployment variant of the SR production script.  Edit the\n"
        "# source and regenerate; hand edits here are lost and fail --check.\n"
        "#\n"
        "# Generator : %s v%s\n"
        "# Source    : %s\n"
        "# Source sha256 (CRLF->LF normalised) : %s\n"
        "# Regenerate: python %s\n"
        "# Verify    : python %s --check\n"
        % (GENERATOR_REL, GENERATOR_VERSION, source_rel, source_sha256,
           GENERATOR_REL, GENERATOR_REL)
        + BANNER_RULE + "\n"
    )


def build_artifacts(source_text, source_rel=SOURCE_REL, out_dir_rel=OUT_DIR_REL,
                    variant_name=VARIANT_NAME):
    """Return {file_name: text} for every artifact, or raise AnchorError.

    Pure function: same inputs -> byte-identical outputs, no timestamps.
    """
    problems = check_anchors(source_text, EDITS)
    if problems:
        raise AnchorError(problems)

    source_sha = sha256_text(source_text)
    variant_text = render_banner(source_rel, source_sha) + apply_edits(source_text, EDITS)

    # lineterm="" + explicit "\n".join keeps control lines on their own line;
    # no filename timestamps (they would break --check determinism).
    diff_text = "\n".join(difflib.unified_diff(
        source_text.splitlines(),
        variant_text.splitlines(),
        fromfile=source_rel,
        tofile=out_dir_rel + "/" + variant_name,
        lineterm="",
    )) + "\n"

    provenance = {
        "generator": GENERATOR_REL,
        "generator_version": GENERATOR_VERSION,
        "source": {
            "path": source_rel,
            "sha256": source_sha,
            "normalisation": "CRLF->LF before hashing",
        },
        "variant": {
            "path": out_dir_rel + "/" + variant_name,
            "sha256": sha256_text(variant_text),
        },
        "diff": {
            "path": out_dir_rel + "/" + DIFF_NAME,
            "sha256": sha256_text(diff_text),
        },
        "edits": [
            {
                "id": edit_id,
                "note": EDIT_NOTES.get(edit_id, ""),
                "anchor_sha256": sha256_text(anchor),
                "occurrences": source_text.count(anchor),
            }
            for edit_id, anchor, _replacement, _expected in EDITS
        ],
    }
    provenance_text = json.dumps(provenance, indent=2, ensure_ascii=False) + "\n"

    return {
        variant_name: variant_text,
        DIFF_NAME: diff_text,
        PROVENANCE_NAME: provenance_text,
        GITATTRIBUTES_NAME: GITATTRIBUTES_TEXT,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def write_artifacts(out_dir, artifacts):
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    for name in sorted(artifacts):
        path = os.path.join(out_dir, name)
        with open(path, "wb") as fh:
            fh.write(artifacts[name].encode("utf-8"))
        print("wrote %s" % path.replace("\\", "/"))


def check_artifacts(out_dir, artifacts):
    """Return a list of human-readable staleness descriptions."""
    stale = []
    for name in sorted(artifacts):
        path = os.path.join(out_dir, name)
        want = artifacts[name].encode("utf-8")
        if not os.path.isfile(path):
            stale.append("%s: missing" % path.replace("\\", "/"))
            continue
        with open(path, "rb") as fh:
            have = fh.read()
        if have != want:
            stale.append("%s: differs (on disk %d bytes, expected %d bytes, sha256 %s)"
                         % (path.replace("\\", "/"), len(have), len(want),
                            hashlib.sha256(have).hexdigest()[:12]))
    return stale


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate / verify the Slurm deployment variant of %s" % SOURCE_REL)
    parser.add_argument("--check", action="store_true",
                        help="compare on-disk artifacts, do not write; exit 1 if stale")
    parser.add_argument("--source", default=None,
                        help="override the source script (default %s)" % SOURCE_REL)
    parser.add_argument("--out-dir", default=None,
                        help="override the output directory (default %s)" % OUT_DIR_REL)
    args = parser.parse_args(argv)

    root = repo_root()
    source_path = args.source or os.path.join(root, SOURCE_REL)
    out_dir = args.out_dir or os.path.join(root, OUT_DIR_REL)
    source_rel = rel_or_abs(source_path, root)
    out_dir_rel = rel_or_abs(out_dir, root)

    if not os.path.isfile(source_path):
        sys.stderr.write("source not found: %s\n" % source_path)
        return 2

    source_text = read_source(source_path)

    try:
        artifacts = build_artifacts(source_text, source_rel=source_rel,
                                    out_dir_rel=out_dir_rel)
    except AnchorError as exc:
        sys.stderr.write(exc.render(source_rel) + "\n")
        return 2

    if args.check:
        stale = check_artifacts(out_dir, artifacts)
        if stale:
            sys.stderr.write("STALE -- variant artifacts do not match the source:\n")
            for line in stale:
                sys.stderr.write("  %s\n" % line)
            sys.stderr.write("\nRe-run: python %s\n" % GENERATOR_REL)
            return 1
        print("OK -- %d artifact(s) up to date in %s"
              % (len(artifacts), out_dir_rel))
        return 0

    write_artifacts(out_dir, artifacts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
