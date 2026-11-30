"""平台级设置：服务端 SQLite 持久化，所有客户端机器共用一份。

与 `localStorage` 里的本机偏好分开：这些值改一次，连到同一后端的其它机器
（刷新页面 / 重新打开设置面板后）也看到同一份。设置按 key/value 存储。

为什么要有上限：长边 ≤ 上限的预览按该档位的真实采样交付；超过它浏览器画布
（16384² 面积）与渲染内存必然截断。上限放在服务端，前端解码、服务端生成和
缓存判据才能用同一个数；只改前端会出现「服务端给了 32768、前端仍按 16384 截」。
32768 档放宽的是**长边**，不是画布面积上限；窄长图可按 32768 真采样，接近方形的
大图仍受 16384² 面积约束。
"""
from __future__ import annotations
from typing import Optional

import os
import threading
import time

from backend.services.store import Store, default_store

PREVIEW_MAX_EDGE_KEY = "preview_max_edge"
REPAIR_BRIGHTNESS_DN_KEY = "repair_brightness_dn"
REPAIR_SHARPNESS_PCT_KEY = "repair_sharpness_pct"
REPAIR_CONTRAST_PCT_KEY = "repair_contrast_pct"
REPAIR_COMPENSATION = {
    REPAIR_BRIGHTNESS_DN_KEY: ("亮度", -65535, 65535, 25),
    REPAIR_SHARPNESS_PCT_KEY: ("锐化", 0, 100, 0),
    REPAIR_CONTRAST_PCT_KEY: ("对比度", -100, 100, 0),
}

#: 四档都以 2 的幂增长。16384 = 4096×4，正好是 Chromium 画布 16384² 的面积上限；
#: 默认取 32768，让**长边超过 16384、但整幅面积仍不超过 16384²** 的窄长图（例如
#: 32768×8192）按真实采样交付。面积超出画布上限的图仍会被前端按面积降采样，
#: 不会整幅摊进画布。16383 刻意不做选项：长边只差 1 像素却会误导用户以为
#: 「更安全」，实际面积开销几乎相同，反而让状态栏出现一个奇怪的分母。真要在
#: 低内存机器上省，选 8192。
PREVIEW_MAX_EDGE_OPTIONS = (4096, 8192, 16384, 32768)
DEFAULT_PREVIEW_MAX_EDGE = 32768

DEFAULTS = {PREVIEW_MAX_EDGE_KEY: DEFAULT_PREVIEW_MAX_EDGE,
            **{key: spec[3] for key, spec in REPAIR_COMPENSATION.items()}}

# 缓存 2 秒：一次场景列表会逐行走 cache_meta，不能每行开一次 SQLite 查询；
# 但改设置后要在下一拍生效，所以 TTL 不能太长。API 保存时会主动失效。
_CACHE_TTL = 2.0
_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


class SettingsError(ValueError):
    """非法设置值（HTTP 层转 400）。"""


def _valid_compensation(key, value) -> bool:
    _, minimum, maximum, _ = REPAIR_COMPENSATION[key]
    return type(value) is int and minimum <= value <= maximum


def _cache_key(store: Store) -> Optional[str]:
    # `:memory:` 每个 Store 都是独立库，路径相同却不能共用缓存。
    path = str(getattr(store, "path", "") or "")
    return None if not path or path == ":memory:" else path


def _normalize(values: dict) -> dict:
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key not in values:
            continue
        value = values[key]
        if key == PREVIEW_MAX_EDGE_KEY:
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value not in PREVIEW_MAX_EDGE_OPTIONS:
                # 坏值（手工改库、旧客户端）一律回落默认，不把预览打成 500。
                continue
        if key in REPAIR_COMPENSATION and not _valid_compensation(key, value):
            continue
        out[key] = value
    return out


def load_settings(store: Optional[Store] = None, *, refresh: bool = False) -> dict:
    """当前平台设置（缺省值补齐）。`refresh=True` 绕过 2 秒缓存。"""
    store = store or default_store()
    key = _cache_key(store)
    now = time.monotonic()
    if key is not None and not refresh:
        with _cache_lock:
            hit = _cache.get(key)
            if hit is not None and now - hit[0] < _CACHE_TTL:
                return dict(hit[1])
    if key is not None and not os.path.exists(key):
        # 库还没建过：直接回默认，别为了读一个设置把 sr_agent.db 建出来。
        return dict(DEFAULTS)
    try:
        saved = store.list_platform_settings()
    except Exception:  # noqa: BLE001 — 读库失败按默认值走，预览不能因此不可用
        saved = {}
    merged = _normalize(saved)
    if key is not None:
        with _cache_lock:
            _cache[key] = (now, dict(merged))
    return merged


def save_settings(patch: dict, store: Optional[Store] = None) -> dict:
    """校验并写入部分设置；返回写入后的全量值。"""
    if not isinstance(patch, dict) or not patch:
        raise SettingsError("设置内容不能为空")
    unknown = sorted(set(patch) - set(DEFAULTS))
    if unknown:
        raise SettingsError(f"未知设置项：{'、'.join(unknown)}")
    if PREVIEW_MAX_EDGE_KEY in patch:
        value = patch[PREVIEW_MAX_EDGE_KEY]
        if isinstance(value, bool) or not isinstance(value, int) \
                or value not in PREVIEW_MAX_EDGE_OPTIONS:
            raise SettingsError(
                "真分辨率长边上限只支持 "
                + " / ".join(map(str, PREVIEW_MAX_EDGE_OPTIONS)))
    for key, (label, minimum, maximum, _) in REPAIR_COMPENSATION.items():
        if key in patch and not _valid_compensation(key, patch[key]):
            raise SettingsError(f"局部 SR {label}补偿必须为 {minimum} 至 {maximum} 的整数")
    store = store or default_store()
    saved = store.save_platform_settings(patch)
    merged = _normalize(saved)
    key = _cache_key(store)
    if key is not None:
        with _cache_lock:
            _cache[key] = (time.monotonic(), dict(merged))
    return merged


def configured_preview_max_edge(store: Optional[Store] = None) -> int:
    """服务端生成 / 缓存判据共用的当前长边上限。"""
    return int(load_settings(store)[PREVIEW_MAX_EDGE_KEY])
