"""Viewer requests run in the originating tab. Production scans are read-only."""
from collections import Counter
from datetime import timedelta
from threading import Event
import time

from backend.agent import turn_stop
from backend.services import production_search as prod
from backend.tools.contract import Tool, ok, err

NAMES = {"manage_collection", "control_viewer", "production_report"}


def schema(**fields):
    return dict(type="object", properties=fields, required=["action"], additionalProperties=False)


def choices(*values):
    return dict(type="string", enum=list(values))


def command(action, **params):
    if action in ("undo", "invert", "sort") and params.keys() - ({"sort_by"} if action == "sort" else set()):
        return err("排序、反选和撤销作用于整个列表，不接受局部筛选条件")
    if action != "sample" and params.get("balanced"):
        return err("均衡抽样请使用 sample")
    if "production_date" in params:
        params["production_date"] = prod.production_day(params["production_date"]).isoformat()
    required = {"open": ["position"], "pixel": ["x", "y"]}
    if any(key not in params for key in required.get(action, [])):
        return err("操作缺少位置或坐标")
    if action in ("keep", "remove", "select") and not any(params.get(k) for k in
            ("positions", "production_date", "query", "satellite", "product", "selected_only", "count")):
        return err("请指定筛选条件或位置")
    if action == "sample" and not params.get("count"):
        return err("请指定抽取数量")
    return ok(dict(action=action, **params, status="等待当前浏览器执行，以界面回执为准"))


def report(hidden, chat, action, days=1, end_date="today", satellite="", product="ALL",
           visual_criterion=""):
    end = prod.production_day(end_date)
    cancel = turn_stop.current.get() or Event()
    started = time.monotonic()
    counts, daily = Counter(), Counter()
    seen, serials, missing = set(), [], []
    batch = []
    checked = unknown = unchecked = 0

    def screen():
        nonlocal checked, unknown
        decisions = prod.classify(chat, batch, visual_criterion)
        for (name, _), decision in zip(batch, decisions):
            checked += 1
            if decision['match'] is True:
                serials.append(name)
            elif decision['match'] is None:
                unknown += 1
        batch.clear()

    if visual_criterion and (not chat or action != 'export'):
        return err("地物筛选用于导出，需视觉服务")
    for offset in range(days):
        day = end - timedelta(days=offset)
        folder = prod.day_directory(day, allow_missing=True)
        if not folder.is_dir():
            missing.append(day.isoformat())
            continue
        for kind in (("PAN", "MSS") if product == "ALL" else (product,)):
            stats = dict(satellites=0, segments=0, excluded=0)
            for source in prod.candidates(folder, satellite, kind, "", hidden, cancel, stats, lambda _: None):
                if time.monotonic() - started > 120:
                    return err("统计超时，请缩短日期范围或指定型号")
                name = source.parent.name
                if name in seen:
                    continue
                seen.add(name)
                counts[name.split('_')[0] + '/' + kind] += 1
                daily[day.isoformat()] += 1
                if action != "export":
                    continue
                if visual_criterion:
                    if len(seen) > 100:
                        unchecked += 1
                        continue
                    try:
                        batch.append((name, prod.jpeg(source)))
                    except (OSError, SyntaxError, ValueError):
                        unknown += 1
                    if len(batch) == 4:
                        screen()
                else:
                    serials.append(name)
                if len(serials) > 5000:
                    return err("导出超过5000景，请缩短日期范围")
            if cancel.is_set():
                return err("统计已停止")
    if batch:
        screen()
    if cancel.is_set():
        return err("统计已停止")
    return ok(dict(action=action, start=(end-timedelta(days=days-1)).isoformat(), end=end.isoformat(),
                   counts=dict(sorted(counts.items())), daily=dict(sorted(daily.items())), total=len(seen),
                   missing_days=missing, visual_checked=checked, unknown=unknown, unchecked=unchecked,
                   exported=len(serials),
                   serials=sorted(serials)))


def tools(store, chat):
    positive = dict(type="integer", minimum=1)
    coordinate = dict(type="integer", minimum=0)
    text = dict(type="string", minLength=1, maxLength=80)
    yield Tool("manage_collection",
               "当前左侧列表操作。select勾选、keep仅保留、remove移除、sample随机勾选(balanced按型号均衡)、invert反选、deduplicate去重、sort排序、undo撤销列表操作、export下载TXT。positions从1起，query匹配名称或已有地物标签，production_date支持today/yesterday/YYYY-MM-DD，satellite型号，product产品，selected_only仅选中，count取前N或抽样数量。以浏览器回执为准。",
               schema(action=choices("select","keep","remove","sample","invert","deduplicate","sort","undo","export"),
                      positions=dict(type="array", items=positive, minItems=1, uniqueItems=True),
                      count=positive, satellite=text, query=text, product=choices("PAN","MSS"),
                      production_date=text, balanced=dict(type="boolean"), sort_by=choices("serial","date","satellite"),
                      selected_only=dict(type="boolean")), command)
    yield Tool("control_viewer",
               "控制Viewer：open打开左侧第position张(从1起)，next/previous切图，fit全图，native原生100%，center居中定位，pixel定位原图零基x,y，show_mask/hide_mask显示或隐藏ROI掩码。以界面回执为准。",
               schema(action=choices("open","next","previous","fit","native","center","pixel","show_mask","hide_mask"),
                      position=positive, x=coordinate, y=coordinate), command)

    def scan(**params):
        hidden = {e["scene_dir"] for e in store.list_hidden_scenes()}
        return report(hidden, chat, **params)

    yield Tool("production_report",
               "按生产日统计可见影像并按卫星型号/产品分组。days为含end_date的天数，end_date默认today，可用yesterday或YYYY-MM-DD。默认全部型号及PAN和MSS。export同时下载完整序列号TXT，可用visual_criterion筛选导出(最多100景)，统计仍含全部候选。仅明确要求导出时用export。",
               schema(action=choices("count","export"), days=dict(type="integer", minimum=1, maximum=31),
                      end_date=text, satellite=text, product=choices("ALL","PAN","MSS"), visual_criterion=text), scan)
