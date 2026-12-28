"""Disk-array scene preview JPEG generation (server-side).

规则 v4：优先使用已有无压缩条带 Overview；**长宽各为源图的 1/div**（长边再按
平台设置里的「真分辨率长边上限」封顶，默认 32768），显示值用**直方图均衡**。
div 由调用方按用户的滑块档位传入（`div ∈ PREVIEW_DIVISORS`，缺省 `LEGACY_PREVIEW_DIV`）。

    ps   = min(1, max_edge / max(W, H))，max_edge = round(max(W,H) / div)
    pw   = round(W * ps),  ph = round(H * ps)
    out(i, j) = src[ round(i * (H-1) / (ph-1)), round(j * (W-1) / (pw-1)) ]

  * 采样逐行进行：只读采样行的条带字节、行内只留采样列，绝不用整个文件（与浏览器
    稀疏路径同一手法）。1/div 采样下恰好只读源文件 1/div 的字节 —— 这是所有读法里最
    省的（块读 / memmap / 整文件顺序读都会多读整数倍，实测更慢）。
  * 读取按行分段并行，**每线程开自己的句柄**（Windows 没有 os.pread，句柄不能共享）。
    这条是为**延迟**而非带宽优化的：1/2 尺度要发约 1.2 万次读，盘阵上单次读若有
    毫秒级延迟，串行就是十几秒，8 路并发把它压回一秒量级；页缓存命中时它只快
    1.4 倍，所以开发机上几乎量不出收益。
  * Display = 直方图均衡，逐式镜像前端 tifDecode 的 stretchMap(mode='equal') +
    computeStats（min..max → 1024 bin 直方图 → CDF 查表）；WhiteIsZero
    (photometric 0) inverted first, matching stretchRgba + invert；常量图沿用前端
    规则（全零 → 黑 0，其它常量 → 中灰 128）。
  * Encoded as grayscale JPEG via Pillow (already a dev dep).

**缓存失效靠写进 JPEG 注释的规则签名**，不是只看 mtime：升级后旧规则生成出来的图
mtime 比源新，只看 mtime 会把它判为有效而永不重生成，真机上换包后看不到任何变化。
兼容文件的规则签名仍包含 div、max_edge 和 quality。版本件按源修订、实际尺寸、
采样/拉伸规则和质量寻址，多个档位可以读取同一个版本件。

Pure-struct TIFF header/IFD parsing — no new runtime dependency, classic TIFF
(42) and BigTIFF (43) both handled. The reader targets the confirmed real
layout (compression=1, one strip per row, single band); compressed / tiled /
unsupported layouts fall back to Pillow for *small* files only (Pillow decodes
fully — a 1.1 GB scene would blow memory) and raise otherwise.

Cache policy lives at the call site (api layer): the caller derives jpg_path;
ensure_preview_jpg() skips generation when an existing file is not older than
the source *and* carries the current rule stamp.
"""

from __future__ import annotations
from typing import Optional

import hashlib
import math
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from functools import lru_cache, wraps
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from pathlib import Path

import numpy as np
from PIL import Image
from backend.services.raster_tone import valid_dn

from backend.services import platform_settings

#: 预览下采样档位：1 为原档尺寸，其余长宽各为源图的 1/div。**档位的唯一真源** ——
#: HTTP 层的 `?div=` 与前端滑块都只能取这里面的值。
PREVIEW_DIVISORS = (1, 2, 4, 8, 16, 32)

#: 「真分辨率」长边上限的**默认值**：32768。实际生效值由平台设置
#: `preview_max_edge` 决定（4096 / 8192 / 16384 / 32768，服务端 SQLite 持久化，所有机器
#: 共用）。这里保留常量是为了「读不到设置时仍有安全默认」与测试基准；
#: 生成/缓存判据一律走 `configured_preview_max_edge()`，不要再直接引用它。
PREVIEW_TRUE_MAX_EDGE = platform_settings.DEFAULT_PREVIEW_MAX_EDGE


def configured_preview_max_edge() -> int:
    """当前生效的长边上限（平台设置；读不到时回落默认 32768）。"""
    return platform_settings.configured_preview_max_edge()


#: 缺档位参数时用的值。取 2（逐字节等于 v2 那套「各边 1/2」）而不是产品的默认 4：
#: 只换 backend、没换 dist 的部署不会因为少一个 query 参数就把盘上所有预览判废。
#: 「产品默认 ÷4」只活在前端的 `DEFAULT_PREVIEW_DIV` 一个常量里。
LEGACY_PREVIEW_DIV = 2

PREVIEW_JPG_QUALITY = 85         # 服务端预览质量（显示用；1/2 尺度下 q90 约 117MB）
PILLOW_FALLBACK_MAX_PX = 1 << 26  # 67M px：Pillow 兜底只敢接小文件（整图解码）

#: 规则版本戳：改动「尺寸 / 档位 / 拉伸 / 质量」任一规则都必须 bump，否则旧缓存不会失效。
#: v3（2026-09-20）：尺度从写死的 1/2 变成可调档位，戳里必须带上 div，
#: 否则同一落点上换个档位会被判成缓存命中 —— 界面滑了、盘上的图一个字节都不变。
PREVIEW_RULE_VERSION = "v5"  # Preserve native grayscale DN through Pillow resampling.
#: 并行读的行数阈值：小图线程开销盖过收益，保持串行（也让小 fixture 的测试确定）。
PARALLEL_MIN_ROWS = 512
#: 并行度。盘阵若是单块 HDD，磁头竞争可能让更高并发反而更慢，故取保守的 8。
READ_THREADS = 8
preview_read_threads = ContextVar("preview_read_threads", default=READ_THREADS)
#: 直方图均衡的桶数，与前端 computeStats 的 BINS 一致。
EQUAL_BINS = 1024
#: 拉伸的行块大小（4M px ≈ 32MB float64）：避免在 1.5 亿像素量级上整图转 float64。
_STRETCH_CHUNK = 1 << 22

# Pillow 默认的像素上限（8948 万）是防「小文件声明巨大尺寸」的炸弹的，但它会
# **误伤我们自己的产物**：1/2 尺度下 2.4 万像素级的源生成出来就是 1.5 亿像素，超过
# 1× 阈值只是警告，超过 2×（1.79 亿）会直接抛 DecompressionBombError —— 那会让
# cache_hit 的 Image.open 失败、缓存永远判不中，于是每次打开都重生成一遍。
# 这里放到 1<<30（约 10.7 亿，仍能挡住声明 21 亿像素以上的文件），给合法产物留
# 出 10 倍余量。本模块打开的都是本地盘阵上的可信文件。
Image.MAX_IMAGE_PIXELS = 1 << 30

# TIFF type sizes（与前端 parseStrips tsize 表一致；index 0 无效）
_TYPESIZE = (None, 1, 1, 2, 4, 8, 1, 1, 2, 4, 8, 4, 8,
             4, None, None, 8, 8, 8)
_TAG_W = 256
_TAG_H = 257
_TAG_BITS = 258
_TAG_COMP = 259
_TAG_PHOTO = 262
_TAG_OFFS = 273
_TAG_BYTES = 279
_TAG_RPS = 278
_TAG_SPP = 277
_TAG_SF = 339
_TAG_PLANAR = 284
_TAG_TILE_W = 322
_TAG_TILE_H = 323

_ENVI_DIM_RE = re.compile(r"^\s*(samples|lines|bands)\s*=\s*(\d+)", re.I)


class PreviewError(Exception):
    """Raised when a scene cannot produce a preview (reason in message)."""


# --------------------------------------------------------------------------
# ENVI header dimensions（优先：很多盘阵场景带 .hdr）
# --------------------------------------------------------------------------
def dims_from_envi_header(path) -> Optional[dict]:
    """Read samples/lines/bands from `<basename>.hdr`; None if absent/unusable."""
    hdr = Path(path).with_suffix(".hdr")
    if not hdr.is_file():
        return None
    try:
        text = hdr.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    dims: dict = {}
    for line in text.splitlines():
        m = _ENVI_DIM_RE.match(line)
        if m:
            key = m.group(1).lower()
            dims[key] = int(m.group(2))
    if dims.get("samples", 0) > 0 and dims.get("lines", 0) > 0:
        return {"W": dims["samples"], "H": dims["lines"],
                "bands": dims.get("bands", 1)}
    return None


# --------------------------------------------------------------------------
# TIFF header / IFD 解析（纯 struct，classic + BigTIFF）
# --------------------------------------------------------------------------
def _parse_tiff_header(path) -> tuple[bool, str, int]:
    """Return (is_big, endian, ifd_offset). Raises PreviewError if not TIFF."""
    with open(path, "rb") as f:
        head = f.read(16)
    if len(head) < 8:
        raise PreviewError("文件过小，无法解析 TIFF 头")
    if head[0:2] == b"II":
        endian = "little"
    elif head[0:2] == b"MM":
        endian = "big"
    else:
        raise PreviewError("不是 TIFF 文件（缺 II/MM 字节序标记）")
    magic = int.from_bytes(head[2:4], endian)
    if magic == 42:
        is_big, need = False, 8
    elif magic == 43:
        is_big, need = True, 16
    else:
        raise PreviewError(f"不是 TIFF/BigTIFF（magic={magic}）")
    if len(head) < need:
        raise PreviewError("TIFF 头不完整")
    ifd_off = int.from_bytes(
        head[8:16] if is_big else head[4:8], endian)
    return is_big, endian, ifd_off


def _read_ifd(path, is_big, endian, ifd_off) -> tuple[dict, dict]:
    """Parse one IFD. Returns (scalars, array_refs).

    scalar_tags: tag → int  （count == 1 的标量）
    array_refs:  tag → (count, item_size, data_bytes | file_offset)
                inline 数组给字节，外部数组给文件偏移（读取按需）。
    """
    with open(path, "rb") as f:
        f.seek(ifd_off)
        if is_big:
            cnt = int.from_bytes(f.read(8), endian)
            esz, val_at, inline = 20, 12, 8
        else:
            cnt = int.from_bytes(f.read(2), endian)
            esz, val_at, inline = 12, 8, 4
        if cnt > 4096:
            raise PreviewError("TIFF IFD 条目过多")
        raw = f.read(cnt * esz)
        if len(raw) != cnt * esz:
            raise PreviewError("TIFF IFD 不完整")
    scalars, arrays = {}, {}
    for i in range(cnt):
        e = i * esz
        tag = int.from_bytes(raw[e:e + 2], endian)
        typ = int.from_bytes(raw[e + 2:e + 4], endian)
        if not (0 < typ < len(_TYPESIZE)):
            continue
        size = _TYPESIZE[typ]
        if size is None:
            continue
        c = int.from_bytes(raw[e + 4:e + (8 if is_big else 4) + 4], endian) \
            if is_big else int.from_bytes(raw[e + 4:e + 8], endian)
        if c <= 0:
            continue
        valsz = size * c
        if valsz <= inline:
            data = bytes(raw[e + val_at:e + val_at + valsz])
            if c == 1:
                scalars[tag] = int.from_bytes(data[:size], endian)
            else:
                arrays[tag] = (c, size, data)
        else:
            off = int.from_bytes(
                raw[e + val_at:e + val_at + (8 if is_big else 4)], endian)
            if c == 1:
                with open(path, "rb") as f:
                    f.seek(off)
                    scalars[tag] = int.from_bytes(f.read(size), endian)
            else:
                arrays[tag] = (c, size, off)
    return scalars, arrays


def _read_array(path, ref, endian) -> np.ndarray:
    """Resolve array_ref (count, size, bytes|offset) to int64 ndarray."""
    c, size, loc = ref
    if isinstance(loc, (bytes, bytearray)):
        data = bytes(loc)
    else:
        with open(path, "rb") as f:
            f.seek(loc)
            data = f.read(c * size)
    if len(data) < c * size:
        raise PreviewError("TIFF 数组越界/不完整")
    if size == 1:
        dt = np.dtype("u1")
    elif size == 2:
        dt = np.dtype("<u2" if endian == "little" else ">u2")
    elif size == 4:
        dt = np.dtype("<u4" if endian == "little" else ">u4")
    elif size == 8:
        dt = np.dtype("<u8" if endian == "little" else ">u8")
    else:
        raise PreviewError(f"不支持数组元素大小 {size}")
    return np.frombuffer(data, dtype=dt).astype(np.int64)


_TAG_GDAL_NODATA = 42113


def tiff_nodata(path, scalars, arrays) -> Optional[float]:
    """读 GDAL_NODATA（ASCII）标签；读不到或不是数字时返回 None。"""
    try:
        if _TAG_GDAL_NODATA in arrays:
            count, size, loc = arrays[_TAG_GDAL_NODATA]
            if count * size > 256:
                return None
            if isinstance(loc, (bytes, bytearray)):
                data = bytes(loc)
            else:
                with open(path, "rb") as f:
                    f.seek(int(loc))
                    data = f.read(int(count) * int(size))
        elif _TAG_GDAL_NODATA in scalars:
            value = int(scalars[_TAG_GDAL_NODATA])
            data = bytes([value]) if 0 <= value <= 255 else b""
        else:
            return None
        text = data.rstrip(b"\x00").decode("ascii", "ignore").strip()
        if not text:
            return None
        return float(text)
    except Exception:  # noqa: BLE001 - 标签损坏不影响读取
        return None


def probe_tiff(path) -> dict:
    """Dimension / layout probe of a TIFF header (never decodes pixels).

    Returns {W,H,bits,spp,compression,sample_format,photometric,big,tiled,
             planar}. Raises PreviewError if not a readable TIFF.
    """
    p = Path(path)
    if not p.is_file():
        raise PreviewError("场景文件不存在")
    is_big, endian, ifd_off = _parse_tiff_header(path)
    scalars, arrays = _read_ifd(path, is_big, endian, ifd_off)
    W, H = scalars.get(_TAG_W, 0), scalars.get(_TAG_H, 0)
    if not W or not H:
        raise PreviewError("TIFF 缺 ImageWidth/ImageLength")
    bits = scalars.get(_TAG_BITS)
    if bits is None and _TAG_BITS in arrays:   # BitsPerSample 多采样点 → 各波段必须一致
        vals = _read_array(path, arrays[_TAG_BITS], endian)
        if vals.size == 0:
            raise PreviewError("BitsPerSample 为空")
        if int(vals.min()) != int(vals.max()):
            raise PreviewError("各波段 BitsPerSample 不一致，暂不支持")
        bits = int(vals[0])
    # SampleFormat 也常以数组形式出现（标准三波段 float32 就是 [3,3,3]）。
    # 只看标量会把数组默认成无符号整数，原始 DN 会被整段读错。
    sf = scalars.get(_TAG_SF)
    if sf is None and _TAG_SF in arrays:
        vals = _read_array(path, arrays[_TAG_SF], endian)
        if vals.size == 0:
            raise PreviewError("SampleFormat 为空")
        if int(vals.min()) != int(vals.max()):
            raise PreviewError("各波段 SampleFormat 不一致，暂不支持")
        sf = int(vals[0])
    return {
        "W": W, "H": H,
        "nodata": tiff_nodata(path, scalars, arrays),
        "bits": bits if bits is not None else 8,
        "spp": scalars.get(_TAG_SPP, 1),
        "compression": scalars.get(_TAG_COMP, 1),
        "sample_format": sf if sf is not None else 1,
        "photometric": scalars.get(_TAG_PHOTO),
        "big": is_big,
        "tiled": (_TAG_TILE_W in scalars or _TAG_TILE_W in arrays),
        "planar": scalars.get(_TAG_PLANAR, 1),
    }


def scene_dims(path, *, prefer_tiff=False) -> Optional[dict]:
    """W/H for a scene path: ENVI .hdr preferred, else TIFF header probe.

    JPG/JPEG（最小原型 §4.7 盘阵里的显示就绪图）走 Pillow 头解析：只读标记段取
    W/H，不解码像素（`Image.open` 本身是懒的，几十 MB 的图也是毫秒级）。
    """
    suffix = Path(path).suffix.lower()
    if prefer_tiff and suffix in (".tif", ".tiff"):
        try:
            big, endian, offset = _parse_tiff_header(path)
            fields, _ = _read_ifd(path, big, endian, offset)
            if fields.get(_TAG_W, 0) > 0 and fields.get(_TAG_H, 0) > 0:
                return {"W": fields[_TAG_W], "H": fields[_TAG_H]}
        except (PreviewError, OSError):
            pass
    dims = dims_from_envi_header(path)
    if dims:
        return {"W": dims["W"], "H": dims["H"]}
    if suffix in (".tif", ".tiff"):
        try:
            info = probe_tiff(path)
            return {"W": info["W"], "H": info["H"]}
        except PreviewError:
            return None
    if suffix in (".jpg", ".jpeg"):
        try:
            with Image.open(path) as im:
                return {"W": im.width, "H": im.height}
        except Exception:  # noqa: BLE001 — 坏文件/非图片：无尺寸比抛错好
            return None
    return None


#: Chromium 画布面积上限（16384²）。32768 档只放宽**长边**，整幅面积仍不能越过它。
PREVIEW_CANVAS_AREA_MAX = 16384 * 16384


def preview_target_edge(width: int, height: int, div: int, cap: int) -> int:
    """本次预览的目标长边：min(平台上限, 源长边 / div, 面积上限允许的长边)。

    32768 档下，32768×8192 这类窄长图仍按 32768 采样；32768×32768 或
    32768×25127 则会按画布面积（16384²）退回更小的长边 —— 整幅画布装不下，
    继续生成更大的图只会白占内存。目标尺寸由长边等比缩放，故面积约束可写成
    `short_edge * edge² / long_edge <= 16384²`。
    """
    if div not in PREVIEW_DIVISORS:
        raise PreviewError(
            f"下采样档位非法：{div}（只认 {'/'.join(map(str, PREVIEW_DIVISORS))}）")
    width, height = int(width), int(height)
    if width <= 0 or height <= 0:
        raise PreviewError("影像尺寸非法")
    long_edge, short_edge = max(width, height), min(width, height)
    edge = min(int(cap), max(1, int(round(long_edge / div))))
    area_edge = max(1, int(math.floor(
        math.sqrt(PREVIEW_CANVAS_AREA_MAX * long_edge / short_edge))))
    return max(1, min(edge, area_edge))


def _scaled_dimensions(width, height, edge):
    scale = min(1, edge / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def preview_dimensions(width, height, edge):
    w, h = _scaled_dimensions(width, height, edge)
    # Rounding the short edge up can otherwise exceed the integer canvas budget.
    if w >= h:
        h = min(h, PREVIEW_CANVAS_AREA_MAX // w)
    else:
        w = min(w, PREVIEW_CANVAS_AREA_MAX // h)
    return w, h


def preview_plan(width, height, div, cap, *, source=None, delivered=None):
    edge = preview_target_edge(width, height, div, cap)
    target = preview_dimensions(width, height, edge)
    w, h = delivered or target
    requested = max(1, round(max(width, height) / div))
    reasons = []
    if requested > cap:
        reasons.append("long-edge")
    if edge < min(requested, cap) or target != _scaled_dimensions(width, height, edge):
        reasons.append("area")
    if (w, h) != target:
        reasons.append("reader")
    return dict(source=source or dict(width=width, height=height), requestedDiv=div,
                width=w, height=h, scaleX=w / width, scaleY=h / height,
                pixels=w * h, decodedBytes=w * h * 4, dnBytes=w * h * 4,
                mode="whole-jpeg", limits=reasons)


@lru_cache(maxsize=1024)
def preview_source(path, width, height, revision, *, uploaded=False):
    meta = dict(width=width, height=height, identity=source_key(path),
                version=revision, serverWindowRead=False, localFile=uploaded)
    if Path(path).suffix.lower() in (".tif", ".tiff"):
        try:
            probe = probe_tiff(path)
            meta["bandCount"] = probe["spp"]
            meta["dtype"] = _np_dtype(probe["bits"], probe["sample_format"], "=").name
            meta["serverWindowRead"] = (probe["compression"] == 1 and not probe["tiled"]
                                        and probe["spp"] == 1 and probe["sample_format"] in (1, 2, 3))
            if probe["nodata"] is not None:
                value = probe["nodata"]
                meta["noData"] = value if math.isfinite(value) else str(value)
        except (PreviewError, OSError, TypeError, ValueError):
            pass
    return meta


def preview_max_edge(source_path, div: int = LEGACY_PREVIEW_DIV, *,
                     cap: Optional[int] = None) -> int:
    """本次预览生成的长边 = min(源图长边 / div, 平台设置的上限, 画布面积上限)。

    上限默认 32768，长边超过 16384 的窄长图也能按真分辨率装下；设置里可降到
    4096 / 8192 / 16384（低内存机器，或只按画布面积给整幅上限）。32768 只放宽
    长边，整幅面积仍受 16384² 画布面积约束，见 `preview_target_edge`。服务端生成、
    前端解码与缓存判据用的是同一个值。只读头 / `.hdr` 拿尺寸，极便宜
    （`scene_dims`），不解码任何像素。

    `cap` 用于调用方已经读过一次设置、要把「像素尺寸」与「规则戳里的上限」钉在
    同一个值上：不传时现读平台设置。**注意返回值是实际生成尺寸，不是上限本身** ——
    小图 / 浅档位时它小于上限；写规则戳时要用 `cap`，不能用这个返回值。

    `div` 非法一律抛 `PreviewError`：HTTP 层会先校验成 400，走到这儿还不合法就是
    调用方漏了校验 —— 宁可报错，也不要拿一个奇怪的尺寸生成出一张图来。
    """
    src = Path(source_path)
    if not src.is_file():
        raise PreviewError("场景文件不存在")
    dims = scene_dims(src, prefer_tiff=True)
    if not dims:
        raise PreviewError(f"无法读取图像尺寸：{src.name}")
    limit = configured_preview_max_edge() if cap is None else int(cap)
    return preview_target_edge(dims["W"], dims["H"], div, limit)


# --------------------------------------------------------------------------
# 稀疏采样（前端 sparseSample / stretchMap 语义的 Python 镜像）
# --------------------------------------------------------------------------
def _np_dtype(bits: int, sf: int, endian: str) -> np.dtype:
    if sf not in (1, 2, 3):
        raise PreviewError(f"不支持的 SampleFormat={sf}（只认无符号/有符号/浮点）")
    if bits == 8:
        return np.dtype("u1" if sf == 1 else "i1")
    if bits == 16:
        kind = "u2" if sf == 1 else ("i2" if sf == 2 else "f2")
        return np.dtype((("<" if endian == "little" else ">") + kind))
    if bits == 32:
        kind = "u4" if sf == 1 else ("i4" if sf == 2 else "f4")
        return np.dtype((("<" if endian == "little" else ">") + kind))
    raise PreviewError(f"仅支持 8/16/32bit 采样（bits={bits}）")


def _strip_tables(path, endian, scalars, arrays):
    def strip_ints(tag, label):
        if tag in arrays:
            return _read_array(path, arrays[tag], endian)
        if tag in scalars:
            return np.array([scalars[tag]], dtype=np.int64)
        raise PreviewError(f"缺 {label}")

    return strip_ints(_TAG_OFFS, "StripOffsets"), strip_ints(_TAG_BYTES, "StripByteCounts")


def sample_strips(path, endian, scalars, arrays, max_edge: int, *, output_shape=None, source_nodata=None, progress=None):
    """Sparse-sample band 1 of an uncompressed strip TIFF to <=max_edge.

    Returns stretched uint8 grayscale (ph, pw). Raises PreviewError when the
    layout is not supported uncompressed strips.
    """
    W = scalars.get(_TAG_W, 0)
    H = scalars.get(_TAG_H, 0)
    spp = scalars.get(_TAG_SPP, 1)
    bits = scalars.get(_TAG_BITS)
    if bits is None and _TAG_BITS in arrays:
        bits = int(_read_array(path, arrays[_TAG_BITS], endian)[0])
    bits = bits or 8
    sf = scalars.get(_TAG_SF, 1)
    comp = scalars.get(_TAG_COMP, 1)
    photo = scalars.get(_TAG_PHOTO)
    planar = scalars.get(_TAG_PLANAR, 1)
    tiled = (_TAG_TILE_W in scalars or _TAG_TILE_W in arrays)
    if spp < 1:
        raise PreviewError(f"Invalid SamplesPerPixel: {spp}")
    # The preview is grayscale: sample band 1 without decoding the full MSS.
    for tag, expected in ((_TAG_BITS, bits), (_TAG_SF, sf)):
        if tag in arrays and np.any(_read_array(path, arrays[tag], endian) != expected):
            raise PreviewError("Mixed band sample types are unsupported")
    if comp != 1:
        raise PreviewError(f"仅支持无压缩（compression={comp}）")
    if tiled:
        raise PreviewError("不支持 tiled 布局")
    if planar not in (1, 2):
        raise PreviewError(f"仅支持 chunky（planar={planar}）")
    bpp = bits // 8
    if bits % 8 or not (1 <= bpp <= 8):
        raise PreviewError(f"采样位深不支持（bits={bits}）")
    rps = scalars.get(_TAG_RPS)
    if not rps:
        rps = H                     # 缺 RowsPerStrip → 整幅单条带
    offs, lens = _strip_tables(path, endian, scalars, arrays)
    n_strips = int(np.ceil(H / rps))
    if len(offs) < n_strips or len(lens) < n_strips:
        raise PreviewError("条带数量与图像高不匹配")

    pw, ph = preview_dimensions(W, H, max_edge)
    if output_shape is not None:
        ph, pw = output_shape
    stride = spp if planar == 1 else 1
    row_bytes = W * bpp * stride
    dt = _np_dtype(bits, sf, endian)

    out = np.empty((ph, pw), dtype=dt)
    col_idx = (np.round(np.arange(pw) * (W - 1) / (pw - 1)).astype(np.int64)
               if pw > 1 else np.zeros(1, dtype=np.int64))
    col_idx *= stride
    # ph == 1 时没有「第 ph-1 行」可除；与上面的单列一样取首行。
    row_idx = ([int(round(i * (H - 1) / (ph - 1))) for i in range(ph)]
               if ph > 1 else [0])

    def read_rows(start: int, end: int) -> None:
        """把采样行 [start, end) 读进 out。

        每段开自己的文件句柄 —— 线程间不能共享（seek 位置是句柄状态），而
        Windows 没有 os.pread，所以这是唯一可移植的并行读法。
        """
        with open(path, "rb") as f:
            buffer = bytearray(row_bytes)
            view = memoryview(buffer)
            for i in range(start, end):
                r = row_idx[i]
                si = r // rps
                row_off = (r % rps) * row_bytes
                avail = int(lens[si])
                if row_off >= avail:
                    raise PreviewError("条带偏移越界")
                length = min(avail - row_off, row_bytes)
                f.seek(int(offs[si]) + row_off)
                received = f.readinto(view[:length])
                if received < length:
                    raise PreviewError("读取条带失败（文件截断？）")
                arr = np.frombuffer(view, dtype=dt, count=received // bpp)
                if arr.size < W * stride:
                    raise PreviewError("条带宽度小于图像宽度")
                out[i] = arr[col_idx]
                if progress is not None and ((i-start+1) % 32 == 0 or i+1 == end):
                    progress(start + ((i-start)//32)*32, i+1, ph)

    n_rows = len(row_idx)
    read_threads = preview_read_threads.get()
    if read_threads > 1 and n_rows >= PARALLEL_MIN_ROWS:
        step = -(-n_rows // read_threads)
        spans = [(s, min(s + step, n_rows)) for s in range(0, n_rows, step)]
        with ThreadPoolExecutor(max_workers=len(spans)) as ex:
            # 必须消费 map 的结果：异常在线程里抛出，迭代时才转交给调用方
            list(ex.map(lambda se: read_rows(*se), spans))
    else:
        read_rows(0, n_rows)

    nodata = tiff_nodata(path, scalars, arrays)
    if nodata is None:
        nodata = source_nodata
    u8 = stretch_equal(out, nodata)
    if photo == 0:
        u8 = 255 - u8
        if nodata is not None or out.dtype.kind == "f":
            u8[~valid_dn(out, nodata)] = 0
    return u8, ph, pw


def stretch_equal(arr: np.ndarray, nodata=None) -> np.ndarray:
    """直方图均衡（镜像前端 stretchMap(mode='equal') + computeStats）。

    逐式对齐前端，两处公式故意不同、不要"顺手统一"：
      * 直方图入桶：`q = ((v - lo) * BINS / (hi - lo)) | 0`（computeStats 的 sc）
      * 查表下标：  `k = ((v - lo) / (hi - lo) * (BINS - 1)) | 0`（stretchMap 的 t）
    常量/退化图沿用前端规则：全零 → 黑 0，其它常量 → 中灰 128。

    按行块处理：1/2 尺度下 out 有 1.5 亿像素，整图 astype(np.float64) 会产生
    1.2GB 副本，分块后额外峰值只有 ~32MB。
    """
    flat = arr.reshape(-1)
    is_float = arr.dtype.kind == "f"
    has_mask = is_float or nodata is not None
    if has_mask:
        extrema = []
        for s in range(0, flat.size, _STRETCH_CHUNK):
            chunk = flat[s:s + _STRETCH_CHUNK]
            finite = chunk[valid_dn(chunk, nodata)]
            if finite.size:
                extrema.append((float(finite.min()), float(finite.max())))
        if not extrema:
            return np.zeros(arr.shape, dtype=np.uint8)
        lo, hi = min(a for a, _ in extrema), max(b for _, b in extrema)
    else:
        lo, hi = float(flat.min()), float(flat.max())

    out = np.empty(flat.shape, dtype=np.uint8)
    if not hi > lo:
        out.fill(0 if lo == 0 else 128)
        if lo != 0 and has_mask:
            for s in range(0, flat.size, _STRETCH_CHUNK):
                out[s:s + _STRETCH_CHUNK][~valid_dn(flat[s:s + _STRETCH_CHUNK], nodata)] = 0
        return out.reshape(arr.shape)

    hist = np.zeros(EQUAL_BINS, dtype=np.int64)
    sc = EQUAL_BINS / (hi - lo)
    for s in range(0, flat.size, _STRETCH_CHUNK):
        chunk = flat[s:s + _STRETCH_CHUNK]
        c = np.asarray(chunk[valid_dn(chunk, nodata)] if has_mask else chunk, dtype=np.float64)
        if c.size == 0:
            continue
        q = ((c - lo) * sc).astype(np.int64)
        np.clip(q, 0, EQUAL_BINS - 1, out=q)
        hist += np.bincount(q, minlength=EQUAL_BINS)

    total = int(hist.sum())
    if total == 0:
        return np.zeros(arr.shape, dtype=np.uint8)
    # 前端把结果写进 Uint8ClampedArray，那是「四舍五入（ties-to-even）」；
    # 直接 astype(uint8) 是截断，会整体差 1 个灰阶。np.rint 同为 ties-to-even。
    lut = np.clip(np.rint(np.cumsum(hist) / total * 255.0), 0, 255).astype(np.uint8)

    for s in range(0, flat.size, _STRETCH_CHUNK):
        c = np.asarray(flat[s:s + _STRETCH_CHUNK], dtype=np.float64)
        t = (c - lo) / (hi - lo)
        np.clip(t, 0.0, 1.0, out=t)
        # NaN 在剪裁后仍是 NaN，而 `(NaN * n) | 0` 在前端是 0 → 这里同样落到 0 号桶
        np.nan_to_num(t, copy=False, nan=0.0, posinf=1.0, neginf=0.0)
        k = (t * (EQUAL_BINS - 1)).astype(np.int64)
        np.clip(k, 0, EQUAL_BINS - 1, out=k)
        out[s:s + _STRETCH_CHUNK] = lut[k]
        if has_mask:
            out[s:s + _STRETCH_CHUNK][~valid_dn(c, nodata)] = 0
    return out.reshape(arr.shape)


# --------------------------------------------------------------------------
# 出口：Pillow 兜底 / 生成 / 幂等
# --------------------------------------------------------------------------
def _pillow_preview(path, max_edge: int) -> np.ndarray:
    """Pillow fallback for small / non-sparse TIFFs (full decode is guarded)."""
    try:
        with Image.open(path) as im:
            if im.width * im.height > PILLOW_FALLBACK_MAX_PX:
                raise PreviewError(
                    "Pillow 兜底仅限小文件；该图须走无压缩条带稀疏采样")
            target = preview_dimensions(im.width, im.height, max_edge)
            if im.mode not in ("I;16", "I;16B", "I;16L", "I;16N", "I", "F"):
                im = im.convert("L")
                if im.size != target:
                    im = im.resize(target, Image.LANCZOS, reducing_gap=2.0)
                return np.asarray(im, dtype=np.uint8)
            # Pillow's grayscale Lanczos accepts F without clipping values at 255.
            # Pillow has already applied WhiteIsZero interpretation on TIFF decode.
            dn = np.asarray(im, dtype=np.float32)
            tag = im.tag_v2.get(42113)
            nodata = float(tag) if tag is not None else None
            if im.size != target:
                def resize(values):
                    return np.asarray(Image.fromarray(values).resize(target, Image.LANCZOS))
                valid = valid_dn(dn, nodata)
                if valid.all():
                    dn = resize(dn)
                else:
                    weight = resize(valid.astype(np.float32))
                    numerator = resize(np.where(valid, dn, 0))
                    dn = np.full(numerator.shape, np.nan, dtype=np.float32)
                    np.divide(numerator, weight, out=dn, where=weight > 1e-6)
                nodata = None
            return stretch_equal(dn, nodata)
    except PreviewError:
        raise
    except Exception as e:  # noqa: BLE001 — Pillow 失败转业务错误
        raise PreviewError(f"Pillow 兜底失败：{e}") from e


def _overview_preview(path, max_edge, is_big, endian, root, base, source_nodata=None):
    """Read only reduced-resolution IFDs; never build or modify a pyramid.

    Bound traversal (cycles/corrupt offsets included). Ordinary multipage pages
    and masks are not overviews. Unsupported encodings use the legacy reader.
    """
    w, h = base.get(256, 0), base.get(257, 0)
    if not w or not h:
        return None
    shape = preview_dimensions(w, h, max_edge)[::-1]
    pending, seen, candidates = [root], set(), []
    file_size = os.path.getsize(path)
    count_size, entry_size, ptr_size = (8, 20, 8) if is_big else (2, 12, 4)
    while pending and len(seen) < 64:
        offset = pending.pop()
        if offset in seen or not 0 < offset < file_size:
            continue
        seen.add(offset)
        try:
            s, a = _read_ifd(path, is_big, endian, offset)
            with open(path, 'rb') as f:
                f.seek(offset)
                count = int.from_bytes(f.read(count_size), endian)
                f.seek(offset + count_size + count * entry_size)
                nxt = int.from_bytes(f.read(ptr_size), endian)
            if nxt:
                pending.append(nxt)
            if 330 in s:
                pending.append(s[330])
            elif 330 in a and a[330][0] <= 64:
                pending.extend(map(int, _read_array(path, a[330], endian)))
            ow, oh = s.get(256, 0), s.get(257, 0)
            if (offset != root and s.get(254, 0) & 1
                    and not s.get(254, 0) & 4
                    and shape[1] <= ow < w and shape[0] <= oh < h
                    and abs(ow / w - oh / h) <= 1 / min(w, h)
                    and all(s.get(t, default) == base.get(t, default)
                            for t, default in ((277, 1), (262, 1), (339, 1), (274, 1)))
                    and s.get(259, 1) == 1 and 322 not in s):
                candidates.append((ow * oh, s, a))
        except Exception:
            continue  # Broken optional IFD must not break a valid base image.
    for _, s, a in sorted(candidates, key=lambda c: c[0]):
        try:
            return sample_strips(path, endian, s, a, max_edge,
                                 output_shape=shape, source_nodata=source_nodata)[0]
        except Exception:
            continue
    return None


def build_preview_pixels(path, max_edge: Optional[int] = None) -> np.ndarray:
    """uint8 grayscale preview pixels (h×w) for a scene TIFF.

    max_edge 省略时按 `LEGACY_PREVIEW_DIV`（各边 1/2）从源图尺寸推出 —— 只有直接
    调本函数的地方（测试）会走那个分支；`ensure_preview_jpg` 一定显式算好再传进来。

    Prefers a compatible existing reduced IFD, then the sparse strip sampler
    (real-array layout); falls back to Pillow
    for anything the sampler cannot handle (compressed / tiled),
    as long as it is small enough. Structural errors (corrupt file, unsupported
    bit depth …) raise so the caller reports the real cause.
    """
    p = Path(path)
    if not p.is_file():
        raise PreviewError("场景文件不存在")
    if p.suffix.lower() not in (".tif", ".tiff"):
        raise PreviewError(f"仅支持 TIFF 生成预览（{p.suffix}）")
    if max_edge is None:
        max_edge = preview_max_edge(p)
    is_big, endian, ifd_off = _parse_tiff_header(path)
    scalars, arrays = _read_ifd(path, is_big, endian, ifd_off)
    try:
        overview = _overview_preview(path, max_edge, is_big, endian, ifd_off, scalars,
                                     tiff_nodata(path, scalars, arrays))
        if overview is not None:
            return overview
    except Exception:
        pass  # Optimization failure preserves the original error/fallback contract.
    try:
        pixels, _ph, _pw = sample_strips(path, endian, scalars, arrays,
                                         max_edge)
        return pixels
    except PreviewError as e:
        if is_uncompressed_strip_error(str(e)):
            try:
                return _pillow_preview(path, max_edge)
            except PreviewError as fallback:
                if (scalars.get(_TAG_W, 0) * scalars.get(_TAG_H, 0) > PILLOW_FALLBACK_MAX_PX
                        and (scalars.get(_TAG_COMP, 1) != 1 or _TAG_TILE_W in scalars or _TAG_TILE_W in arrays)):
                    # The legacy small-image paths keep their sampling and tone. Large
                    # compressed/tiled images had no JPEG when Pillow declined them.
                    from backend.services.raster_window import RasterReadError, RasterUnavailable, RasterWindowReader
                    try:
                        w, h = preview_dimensions(scalars[_TAG_W], scalars[_TAG_H], max_edge)
                        dn, nodata = RasterWindowReader().read_preview(p, w, h)
                        gray = stretch_equal(dn, nodata)
                        if scalars.get(_TAG_PHOTO) == 0:
                            np.subtract(255, gray, out=gray)
                            if nodata is not None or dn.dtype.kind == "f":
                                for start in range(0, h, max(1, _STRETCH_CHUNK // w)):
                                    rows = slice(start, start + max(1, _STRETCH_CHUNK // w))
                                    gray[rows][~valid_dn(dn[rows], nodata)] = 0
                        return gray
                    except (RasterReadError, RasterUnavailable, RuntimeError, OSError) as exc:
                        fallback = PreviewError(f"{fallback}; GDAL preview: {exc}")
                info = probe_tiff(path)
                raise PreviewError(f"{fallback}; TIFF layout={info}; sparse reader: {e}") from fallback
        raise


def source_key(path) -> str:
    """源文件的稳定身份标识：解析后绝对路径的哈希（不含 size / mtime）。

    用途是**把同名不同源在缓存落点上也分开**：`same.tif` 与同目录的 `same.tiff`
    撞 stem 时，光靠扩展名拼出的 `_tif` 段本身又可以是另一份源的 stem
    （`same_tif.tif`），所以落点名要带一个与 stem 无关的身份段。路径哈希不随
    文件内容更新而变化 —— 同一份源换档位仍复用同一个落点，靠戳里的档位判废。
    """
    try:
        real = Path(path).resolve().as_posix()
    except OSError:
        real = Path(path).as_posix()
    return hashlib.sha1(real.encode("utf-8")).hexdigest()[:12]


def source_revision(path) -> Optional[str]:
    """源文件的身份串：路径哈希 + 字节数 + mtime_ns。

    写进规则戳，用来识破「源被换上另一份内容、但 mtime 仍不晚于预览」这种陈旧
    缓存。只用 size/mtime_ns 无法识破同尺寸同时间戳的替换（那要读全文件哈希，
    在 GB 级源上不可接受）；但这已覆盖「保留时间戳的复制」里尺寸发生变化的那类，
    再加上路径哈希，同名不同源也不会互相认成同一份。
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{source_key(path)}-{st.st_size}-{st.st_mtime_ns}"


def rule_stamp(quality: int = PREVIEW_JPG_QUALITY,
               div: int = LEGACY_PREVIEW_DIV, *,
               source=None, source_rev: Optional[str] = None,
               max_edge: Optional[int] = None) -> bytes:
    """当前预览生成规则的签名（写进 JPEG 注释，用来判缓存是否还符合现规则）。

    **div 进戳**（v3 起）：同一个落点上换个档位必须判废重生成 —— 只按落点判的话，
    界面上的滑块动了、盘上那张图一个字节都不会变。v2 那代戳是 `…:half+equal:…`，
    与这里的 `…:div2+equal:…` 字符串本就不同，所以 v2 产物一律重生成一轮（预期内）。

    **max 也进戳**（2026-11-10 起）：真分辨率长边上限可在设置里改。只按尺寸判废
    能处理「调低」，处理不了「调高」—— 32768 档恢复后，盘上那份 16384 的旧图
    尺寸并不超限，会被当成命中，界面永远看不到更清晰的版本。把上限写进戳后，
    两个方向都会重生成一轮；旧戳没有 `;max=`，升级后也一次性判废（预期内）。

    `max_edge` 参数是**平台设置里的上限**（4096 / 8192 / 16384 / 32768），不是本次按
    `min(上限, 源长边/div)` 算出的实际尺寸 —— 小图在浅档位下两者不同，戳必须记
    上限，`cache_meta` 才能按「当前设置」逐个对得上。

    `source` / `source_rev`（v4 内追加，不换版本）：把源文件身份一并写进戳的
    `;src=` 尾巴。缓存判据除了「规则相同」还要「源仍是同一份」—— 只靠 mtime 会被
    「保留时间戳的复制」骗过。
    """
    cap = max_edge if max_edge is not None else configured_preview_max_edge()
    stamp = f"srprev:{PREVIEW_RULE_VERSION}:div{div}+equal:q{quality};max={cap}"
    rev = source_rev if source_rev is not None else (
        source_revision(source) if source is not None else None)
    if rev:
        stamp += f";src={rev}"
    return stamp.encode("ascii")


#: 规则签名的形态。`ver` 宽松匹配（v1 那代是 `8192+linear2`，本式匹配不上）。
#: `;max=` / `;src=` 尾巴可选：旧缓存没有它们，仍然解得出版本 / 档位 / 质量；
#: 是否**命中**由 `cache_meta` 另行要求当前上限与源身份，不靠这个正则判。
_STAMP_RE = re.compile(
    r"^srprev:(?P<ver>[^:]+):div(?P<div>\d+)\+equal:q(?P<q>\d+)"
    r"(?:;max=(?P<max>\d+))?"
    r"(?:;src=(?P<src>[0-9a-f]+-\d+-\d+))?$")


def stamp_div(stamp) -> Optional[int]:
    """解出这份产物**是按哪一档生成的**；解不出（缺戳 / 旧格式 / 非法档位）→ None。

    场景行的 `previewDiv` 用它：前端据「盘上这份的档位 ≠ 当前档位」决定要不要重生成。
    v2 那代戳解不出 div —— 返回 None 会让前端重生成一次，这正是想要的
    （那代图迟早要按新档位重生成，而且换包后本来就要生成一轮）。
    """
    if isinstance(stamp, (bytes, bytearray)):
        try:
            stamp = bytes(stamp).decode("ascii")
        except UnicodeDecodeError:
            return None
    m = _STAMP_RE.match(str(stamp or "").strip())
    if not m:
        return None
    div = int(m.group("div"))
    return div if div in PREVIEW_DIVISORS else None


def stamp_src(stamp) -> Optional[str]:
    """解出戳里的源身份（`;src=` 尾巴）；没有 / 旧戳 / 解不出 → None。

    **端点发字节前要用它核对「这份预览确实由本次请求的源生成」**：档位对得上
    还不够 —— 两个同名不同源的落点万一撞在一起，同档位的图照样会串源。
    """
    if isinstance(stamp, (bytes, bytearray)):
        try:
            stamp = bytes(stamp).decode("ascii")
        except UnicodeDecodeError:
            return None
    m = _STAMP_RE.match(str(stamp or "").strip())
    return m.group("src") if m else None


def _comment_of(jpg_path):
    """JPEG 注释原文（规范化成 str）；读不出 → None。

    只读文件头，**不解码像素**。`info["comment"]` 由 Pillow 从 COM 段取，形态随
    Pillow 版本可能是 bytes 也可能是 str，所以在这里统一成 str —— 下游（`stamp_div`
    / `has_rule_stamp`）就不必各写一遍 bytes 分支。多段 COM 时 Pillow 可能给出
    bytes 以外的形态（元组/列表），那种情况 `str()` 之后前缀判不过、就是「判不出」，
    对调用方都是安全的保守结论。
    """
    try:
        with Image.open(jpg_path) as im:
            stamp = im.info.get("comment")
    except Exception:  # noqa: BLE001 — 读不出就当「不知道」
        return None
    if stamp is None:
        return None
    if isinstance(stamp, (bytes, bytearray)):
        try:
            return bytes(stamp).decode("ascii")
        except UnicodeDecodeError:
            return None
    return str(stamp)


def preview_div_of(jpg_path) -> Optional[int]:
    """盘上某个预览 JPG 是按哪一档生成的；文件不在 / 读不出 / 旧格式 → None。

    只 `Image.open` 读头拿注释，**不解码像素** —— 与 `scene_dims` 同级，可以在
    列表路径上逐行调。
    """
    return stamp_div(_comment_of(jpg_path))


#: 规则签名的前缀。三代戳都以此开头 —— v1 那代是 `srprev:8192+linear2`（`_STAMP_RE`
#: 那套严格形态匹配不上它，但前缀照样在），所以「这份文件是不是我们生成的」只判前缀。
_STAMP_PREFIX = "srprev:"


def has_rule_stamp(jpg_path) -> bool:
    """这份 JPG 带不带**本平台的预览生成规则签名**（只读头，不解码像素）。

    判据取「前缀是 `srprev:`」而不是 `_STAMP_RE` 那套完整形态：后者认不出 v1 那代
    （`srprev:8192+linear2` 没有 `:divN+equal:qN` 尾巴），而 v1/v2 生成的图同样是
    我们写的、同样该被清理。读不出注释（不是 JPEG / 没戳 / 文件不在）→ False。

    只有一处调用方：**删除前**的判据（`services/preview_clear.py`）。它的意义是
    「只删自己生成出来的那份」—— 盘阵上别人手放的 `*_preview.jpg`、以及万一后缀
    恰好叫 `preview` 的**产物**（`<源 stem>_preview.jpg` 会与产物同名），都没有这
    个戳，因此一个都不会被误删。
    """
    return str(_comment_of(jpg_path) or "").strip().startswith(_STAMP_PREFIX)


def cache_meta(dst: Path, *, quality: int = PREVIEW_JPG_QUALITY,
               source=None, source_rev: Optional[str] = None, size=None) -> Optional[dict]:
    """盘上这份预览的元信息 `{w, h, div}`；不符合当前规则 / 源身份 → None。

    与 `cache_hit` 是同一套判据，但不要求调用方**先知道档位**：场景列表要回填
    「盘上这份是哪一档」，再让前端据此判断要不要重生成（见 `api/app.py` 的行构造）。
    有有效尺寸计划时，核对 JPEG 实际尺寸、规则和源修订。静态兼容入口没有计划时，
    继续核对戳里的档位和设置上限。

    读头拿注释，再检查 JPEG 结束标记，不解码像素。
    """
    try:
        with Image.open(dst) as im:
            # A valid header and rule stamp can survive a truncated pixel stream.
            im.fp.seek(-2, os.SEEK_END)
            if im.format != 'JPEG' or im.fp.read(2) != b'\xff\xd9':
                return None
            stamp = im.info.get("comment")
            w, h = im.width, im.height
    except Exception:  # noqa: BLE001 — 缓存损坏按重新生成处理
        return None
    raw = stamp
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("ascii")
        except UnicodeDecodeError:
            return None
    m = _STAMP_RE.match(str(raw or "").strip())
    if not m:
        return None
    div = int(m.group("div"))
    max_edge = configured_preview_max_edge()
    stamp_cap = m.group("max")
    if (m.group("ver") != PREVIEW_RULE_VERSION
            or int(m.group("q")) != quality
            or div not in PREVIEW_DIVISORS
            or not stamp_cap
            or (size is None and stamp_cap != str(max_edge))):
        return None
    if source is not None or source_rev is not None:
        rev = source_rev if source_rev is not None else source_revision(source)
        if not rev or m.group("src") != rev:
            return None
    if (size is not None and (w, h) != size) or max(w, h) > max_edge or w * h > PREVIEW_CANVAS_AREA_MAX:
        return None
    return {"w": w, "h": h, "div": div}


def cache_hit(dst: Path, quality: int, div: int, *,
              source=None, source_rev: Optional[str] = None, size=None) -> Optional[dict]:
    """缓存可用则返回 {w, h}，否则 None（缺戳 / 旧规则 / 换档 / 换源 / 损坏一律重生成）。

    公开（无下划线）是因为**产物急生成**（`api/app.py::_eager_bake_tick`）要在动手读
    大图之前先问一遍：用户可能刚打开过这份产物、盘上那份就是当前档位的 —— 那时
    再读一遍 GB 级文件纯属白干。判据与 `cache_meta` **逐字相同**，没有第二套。

    传 `source` / `source_rev` 时还要求戳里的 `;src=` 与源当前身份一致。旧戳没有
    这一节 → 判为不命中（升级后一次性重生成），否则保留时间戳的替换永远看不出来。
    """
    meta = cache_meta(dst, quality=quality, source=source,
                      source_rev=source_rev, size=size)
    if meta is None or (size is None and meta["div"] != div):
        return None
    return {"w": meta["w"], "h": meta["h"]}


_PREVIEW_LOCKS = [threading.RLock() for _ in range(64)]
_RECENT_PREVIEW_SOURCES = OrderedDict()
_RETENTION_LOCK = threading.Lock()


def _preview_lock(path):
    return _PREVIEW_LOCKS[hash(str(Path(path).absolute())) % len(_PREVIEW_LOCKS)]


def track_scene_preview(source, destination):
    """Remember known cache directories without listing the scene tree."""
    item = Path(source).absolute(), Path(destination).absolute()
    with _RETENTION_LOCK:
        _RECENT_PREVIEW_SOURCES.setdefault(item, None)
        while len(_RECENT_PREVIEW_SOURCES) > 1024:
            _RECENT_PREVIEW_SOURCES.popitem(last=False)


def purge_scene_preview_versions(*, now=None, limit=8):
    from backend.pathguard import ensure_preview_allowed, PathDeniedError

    with _RETENTION_LOCK:
        known = list(islice(_RECENT_PREVIEW_SOURCES, limit))
        for item in known:
            _RECENT_PREVIEW_SOURCES.move_to_end(item)
    cutoff = (time.time() if now is None else now) - 7 * 86400
    cap = configured_preview_max_edge()
    removed = 0
    for source, destination in known:
        try:
            if ensure_preview_allowed(source, kind="file") != source.resolve() or destination.parent.resolve() != destination.parent:
                continue
            revision = source_revision(source)
            dims = scene_dims(source, prefer_tiff=True)
            if not revision or not dims:
                continue
            keep = set()
            for div in PREVIEW_DIVISORS:
                plan = preview_plan(dims["W"], dims["H"], div, cap)
                keep.update(preview_candidates(destination, revision, div, (plan["width"], plan["height"]), cap=cap))
            prefix = source_key(source) + "-"
            with os.scandir(destination.parent) as entries:
                for entry in islice(entries, 2048):
                    path = Path(entry.path)
                    if path in keep or not re.fullmatch(r"v_[0-9a-f]{24}_preview\.jpg", entry.name):
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    old = path.lstat()
                    if old.st_mtime >= cutoff:
                        continue
                    raw = _comment_of(path)
                    stamp = _STAMP_RE.fullmatch(str(raw or "").strip())
                    if not stamp or not (stamp.group("src") or "").startswith(prefix):
                        continue
                    try:
                        with Image.open(path) as image:
                            size = image.size
                    except OSError:
                        continue
                    canonical = versioned_preview_path(destination, stamp.group("src"), int(stamp.group("div")),
                                                       int(stamp.group("q")), size=size)
                    legacy_id = hashlib.sha256(destination.name.encode() + raw.encode()).hexdigest()[:24]
                    if path != canonical and entry.name != f"v_{legacy_id}_preview.jpg":
                        continue
                    lock = _preview_lock(destination)
                    if not lock.acquire(blocking=False):
                        continue
                    try:
                        current = path.lstat()
                        if (current.st_ino, current.st_mtime_ns, current.st_size) != (old.st_ino, old.st_mtime_ns, old.st_size):
                            continue
                        if source_revision(source) == revision:
                            path.unlink(missing_ok=True)
                            removed += 1
                    finally:
                        lock.release()
        except (OSError, PathDeniedError, PreviewError):
            continue
    return removed


def _serialize_preview(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        index = 1 if fn.__name__ == "ensure_preview_jpg" else 0
        dst = args[index] if len(args) > index else kwargs["jpg_path"]
        with _preview_lock(dst):
            return fn(*args, **kwargs)
    return wrapped


def versioned_preview_path(jpg_path, source_rev, div, quality=PREVIEW_JPG_QUALITY,
                           *, max_edge: Optional[int] = None, size=None):
    """Immutable cache identity, still matching the guarded preview clear rule."""
    dst = Path(jpg_path)
    if size is None:
        rule = rule_stamp(quality, div, source_rev=source_rev, max_edge=max_edge)
    else:
        rule = preview_pixel_key(source_rev, size, quality=quality).encode()
    identity = hashlib.sha256(dst.name.encode("utf-8") + rule).hexdigest()[:24]
    return dst.with_name(f"v_{identity}_preview.jpg")


def preview_pixel_key(source_rev, size, *, quality=PREVIEW_JPG_QUALITY, is_tiff=True):
    # v4 versions the overview/base sampling, first display band and equal stretch.
    rule = f"{PREVIEW_RULE_VERSION}:band0:equal" if is_tiff else "pillow-rgb-v1"
    return f"{source_rev}:{size[0]}x{size[1]}:{rule}:q{quality}"


def preview_candidates(jpg_path, revision, div, size, *, cap=None, quality=PREVIEW_JPG_QUALITY):
    """Canonical size-addressed JPEG, then the previous variant and static path."""
    return (versioned_preview_path(jpg_path, revision, div, quality, size=size),
            versioned_preview_path(jpg_path, revision, div, quality, max_edge=cap),
            jpg_path)


@_serialize_preview
def write_preview_jpg(jpg_path, pixels, *,
                      quality: int = PREVIEW_JPG_QUALITY,
                      div: int = LEGACY_PREVIEW_DIV,
                      source=None, source_rev: Optional[str] = None,
                      max_edge: Optional[int] = None, before_publish=None) -> dict:
    """把灰度像素落成预览 JPEG（先写临时文件再 `os.replace`，原子替换）。

    从 `ensure_preview_jpg` 里抽出来，是为了让**产物急生成**能在「像素已读出」与
    「落盘」之间插一次源文件复核（见 `api/app.py::_eager_bake_tick`）：作业重跑会
    覆盖同一个产物路径，若不复核就可能把一份半截产物的图永久留在盘上，而缓存判据
    是「不比源旧」，它不会自愈。

    规则签名按 `div` 写进 JPEG 注释 —— 与 `ensure_preview_jpg` 同一件事，别在这里
    另起一套。返回 `{path, w, h}`。
    """
    dst = Path(jpg_path)
    h, w = pixels.shape
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=dst.name + ".", suffix=".tmp",
                               dir=str(dst.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            Image.fromarray(pixels).save(
                f, format="JPEG", quality=quality,
                comment=rule_stamp(quality, div, source=source,
                                   source_rev=source_rev, max_edge=max_edge))
        if before_publish is not None:
            before_publish()
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    rev = source_rev if source_rev is not None else (
        source_revision(source) if source is not None else None)
    if rev is not None:
        _copy_preview(dst, versioned_preview_path(dst, rev, div, quality,
                                                  max_edge=max_edge, size=(w, h)))
        if source is not None:
            track_scene_preview(source, dst)
    return {"path": str(dst), "w": w, "h": h}


@_serialize_preview
def ensure_preview_jpg(source_path, jpg_path, div: int = LEGACY_PREVIEW_DIV,
                       quality: int = PREVIEW_JPG_QUALITY) -> dict:
    """Return the immutable JPEG for this source revision and effective grid."""
    src, dst = Path(source_path), Path(jpg_path)
    track_scene_preview(src, dst)
    # 上限读一次，像素尺寸与规则戳共用，避免生成途中改设置造成「旧尺寸配新戳」。
    cap = configured_preview_max_edge()
    # 源身份在动手前记一次、落盘前再核一次：读到一半源被换掉（重跑覆盖产物、
    # 有人保留时间戳换了一份文件）就不能把半新半旧的像素写成长期缓存。
    rev = source_revision(src)
    dims = scene_dims(src, prefer_tiff=True)
    if not dims:
        raise PreviewError(f"无法读取图像尺寸：{src.name}")
    plan = preview_plan(dims["W"], dims["H"], div, cap)
    size = plan["width"], plan["height"]
    candidates = preview_candidates(dst, rev, div, size, cap=cap, quality=quality)
    variant = candidates[0]
    if rev is not None:
        for candidate in candidates:
            hit = cache_hit(candidate, quality, div, source_rev=rev, size=size)
            if hit is not None:
                if candidate != variant:
                    _copy_preview(candidate, variant)
                return {"status": "cached", "path": str(variant), **hit, "error": None}
    pixels = build_preview_pixels(str(src), max(size))
    if source_revision(src) != rev:
        raise PreviewError("源在预览生成途中被改写")
    out = write_preview_jpg(dst, pixels, quality=quality, div=div,
                            source_rev=rev, max_edge=cap)
    actual = out["w"], out["h"]
    variant = versioned_preview_path(dst, rev, div, quality, max_edge=cap, size=actual)
    return {"status": "generated", "path": str(variant),
            "w": out["w"], "h": out["h"], "error": None}


def _copy_preview(source, target):
    """Publish a byte-identical snapshot atomically, including on Windows."""
    import shutil
    fd, tmp = tempfile.mkstemp(prefix="pv.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
            shutil.copyfileobj(inp, out)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def publish_preview_snapshot(target, data):
    """Atomically publish a previously validated immutable JPEG snapshot."""
    target = Path(target)
    fd, tmp = tempfile.mkstemp(prefix="pv.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, target)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def is_uncompressed_strip_error(msg: str) -> bool:
    return any(k in msg for k in ("无压缩", "tiled", "单波段", "chunky"))
