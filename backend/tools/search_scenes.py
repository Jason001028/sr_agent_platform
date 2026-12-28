"""search_scenes — satellite-archive lookup agent tool (thin wrapper).

Defines the search interface; the service (backend/services/scene_search.py)
switches between the real disk-array backend (SR_SCENES_ROOT set) and a fake
backend for local development. Fake rows carry `fake: True` — the agent should
never hand placeholder paths to run_sr.

Archive scopes (repair separately reads daily QC documents):

  * workspace — the images in the message's Viewer workspace snapshot. This is
    the default. Items are opaque scene ids; every id is re-resolved through
    backend.api.paths (whitelist + existence) before it becomes a row, so the
    snapshot never grants path authority.
  * library — the whole SR_SCENES_ROOT archive. The model must only ask for it
    when the user explicitly widens the scope. With no workspace snapshot at
    all (CLI, REST /api/tools/search_scenes, old messages) the tool falls back
    to library and says so in `scope_reason`; it never pretends to be scoped.

Both scopes exclude scenes the user hid from the scene library (persisted in
SQLite, see Store.hide_scenes). The exclusion is applied before filtering and
limiting, so `count` is the real visible total.

The hidden set is read live (once per call), not frozen with the message: the
workspace is an observation from the message, but "what is hidden" is a
server-side setting that may change while the conversation runs. If the set
cannot be read the tool fails instead of searching as if nothing were hidden —
a silent empty set would quietly widen visibility.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from backend.api.paths import PathDeniedError, scene_id_to_abs
from backend.services import scene_search as svc
from backend.services import store as store_mod
from .contract import Tool, err, ok, tool

_DESC = (
    "继续找/恢复生产检索只传 resume_id=latest，沿用原目标和导入设置；再找N景加 additional=N，最多再查N景加 budget=N。"
    "生产日期与成像日期不同。精确云量、地理范围无法核实，用 unverified 说明；少云等外观条件可写入 visual_criterion。"
    "收集生产影像用 scope=library、production_date=today/yesterday/YYYY-MM-DD、satellite=GF07、product=PAN、limit=目标景数。"
    "收集/添加到左侧传 import_cards=true，纯查询不要传。地物筛选用 visual_criterion（如农田），不要放进 query。"
    "明确移除左侧第N张已关联影像时用 scope=workspace,remove_positions=[N]，从1开始。"
    "仅元数据查询不填 visual_criterion，禁止视觉时 vision=off，不能推断地物。普通生产检索默认20景，视觉默认5景。"
    "按反馈再挑地物可组合 repair 和 visual_criterion，追加匹配卡片并保留当前清单。"
    "查今日/指定日修复需求、质检反馈用 scope=repair，query 可筛选问题或景名，日期用 repair_date。仅用户明确要求导入或添加卡片才传 import_cards=true。"
    "workspace 和 library 用于场景库发现与检索。禁止用于查询当前打开的影像、已导入的当前待修复清单、已知 Batch Item 或 SR Job。工作区查询为空，不代表需要搜索全库。"
    "只读检索遥感场景库，返回可用影像的元数据。默认检索当前 Viewer 工作区"
    "（workspace）：用户从场景库打开或手工解析过的那些影像。只有用户明确要求"
    "“检索整个场景库/盘阵”时才做无 production_date 的全库检索。指定生产日按日定位。"
    "两种范围都排除用户已从场景库隐藏的场景。工作区为空时返回真实空状态，不扩大范围。"
    "无消息快照的 CLI/REST 兼容入口保留全库检索，并在 scope_reason 里说明原因。"
    "当前 Viewer 本地或离线影像的信息"
    "应使用 get_current_image_info；检索零匹配不代表当前影像不存在。"
    "各条件同时生效；workspace 按工作区顺序返回，library 按日期及 id 降序返回。"
    "scanned 是参与检索的场景数，count 是匹配总数，results 最多 limit 条。"
    "结果带 scope（实际使用的范围）、scope_reason（为何没用工作区："
    "no_workspace_snapshot 无快照、empty_workspace 工作区为空、"
    "explicit_library_scope 本次调用写了 scope=library）、workspace_version、"
    "excluded_hidden（被隐藏排除的数量）。场景行含 id、path（影像文件路径）、"
    "satellite、sensor、date、size_bytes 和 fake，元数据解析不到时可为空。"
    "未配置有效场景根目录时返回 source=fake 的测试数据；fake 路径仅供测试，"
    "不得传给 run_sr。"
)

_PARAMS = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "对场景 id 或影像文件路径作不区分大小写的子串匹配，例如 GF07；省略或空串不限制。",
        },
        "satellite": {
            "type": "string",
            "description": "对解析出的卫星标识作不区分大小写的子串匹配，例如 GF07A03；省略或空串不限制。",
        },
        "sensor": {
            "type": "string",
            "description": "对解析出的传感器标识作不区分大小写的子串匹配，例如 PMS01；省略或空串不限制。",
        },
        "date_from": {
            "type": "string",
            "description": "成像日期下界（含当天），格式 YYYY-MM-DD；省略或空串不限制下界，指定后排除日期未知的场景。",
        },
        "date_to": {
            "type": "string",
            "description": "成像日期上界（含当天），格式 YYYY-MM-DD；省略或空串不限制上界，指定后排除日期未知的场景。",
        },
        "limit": {
            "type": "integer", "minimum": 1, "maximum": 500, "default": 20,
            "description": "results 的条数上限，1..500，省略为 20（导入卡片时为 500）；count 仍是匹配总数，模型收到的结果还可能受结果预算截断。",
        },
        "random_order": {"type": "boolean", "description": "随机收集时传 true，随机候选顺序，保留地物条件"},
        "resume_id": {"type": "string", "description": "latest 或历史生产检索返回的 resume_id"},
        "additional": {"type": "integer", "minimum": 1, "maximum": 500, "description": "在已命中数量上追加，视觉最多100"},
        "budget": {"type": "integer", "minimum": 1, "maximum": 500, "description": "本轮最多检查候选景数"},
        "unverified": {"type": "string", "description": "无法验证的条件，向用户说明后等待调整"},
        "production_date": {"type": "string", "description": "按生产日定向检索，独立于成像日"},
        "product": {"type": "string", "enum": ["PAN", "MSS"], "description": "生产产品类型，默认 PAN"},
        "visual_criterion": {"type": "string", "maxLength": 200, "description": "仅需观察生产缩略图时填入地物条件"},
        "vision": {"type": "string", "enum": ["auto", "off"], "description": "用户禁止视觉判断时设置 off"},
        "remove_positions": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1, "maxItems": 50, "description": "明确要求移除的工作区位置，从 1 开始"},
        "repair_date": {"type": "string", "description": "北京时间 today（默认）、yesterday 或 YYYY-MM-DD"},
        "import_cards": {"type": "boolean", "description": "显式要求时追加生产影像，repair 同时导入只读清单"},
        "scope": {
            "type": "string", "enum": ["workspace", "library", "repair"], "default": "workspace",
            "description": "检索范围：repair=每日修复需求；workspace=当前 Viewer 工作区（默认）；library=整个场景库。按日收集生产影像也用 library 并指定 production_date。",
        },
    },
    "required": [],
}


def _row_from_path(abs_path: Path) -> dict:
    """把一个真实的场景输入文件包成与库检索同形的行。"""
    meta = svc.parse_filename(abs_path)
    return {**meta, "id": abs_path.stem, "path": str(abs_path),
            "size_bytes": abs_path.stat().st_size, "fake": False}


class _HiddenReadError(RuntimeError):
    """隐藏集合读不出来。宁可让检索失败，也不能当作「没有隐藏」放行。"""


def _hidden_from_default_store() -> set[str]:
    """未显式注入隐藏集合时（REST / CLI）从同一个平台库读。

    只在库文件已经存在时返回空集：没有库的新环境不该因为一次只读检索就凭空建库，
    也确实没有任何隐藏记录。库存在但读失败时抛 `_HiddenReadError` —— 吞掉异常
    当空集会静默放宽过滤，把用户藏起来的场景又放回检索结果。
    读来的 Store 用完就 close()：这条路在 REST / CLI 里没有应用生命周期兜底，
    漏一个 sqlite 句柄会让 Windows 上删临时库失败（测试收尾会撞 WinError 32）。
    """
    if not os.path.exists(store_mod.default_db_path()):
        return set()
    store = None
    try:
        store = store_mod.default_store()
        return {e["scene_dir"] for e in store.list_hidden_scenes()}
    except Exception as e:  # noqa: BLE001 — 统一换成契约边界的错误
        raise _HiddenReadError(f"{type(e).__name__}: {e}") from e
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


def _workspace_rows(workspace: dict, root,
                    hidden: set[str]) -> tuple[list[dict], list[dict], int]:
    """工作区场景 id → 行。返回 (命中前的候选行, 无法解析的项, 被隐藏排除的数)。

    只信场景 id 的位置（parent），不信快照里的任何路径：解析走
    `scene_id_to_abs`（白名单 + 存在性），再要求那个目录满足场景目录判据，
    最后把行归一到**场景输入影像**（`input_scene_path`）。这样从产物/NOSR
    卡片进来的同一景也只算一景、返回同一个 id。
    """
    rows: list[dict] = []
    unresolved: list[dict] = []
    hidden_hits = 0
    seen: set[str] = set()
    for item in workspace.get("items") or []:
        name = item.get("name") or item.get("scene_id") or "未命名影像"
        try:
            abs_path = scene_id_to_abs(item["scene_id"], root)
        except (PathDeniedError, KeyError, OSError) as e:
            unresolved.append({"name": name, "reason": str(e)})
            continue
        scene_dir = abs_path.parent
        if svc.dir_key(scene_dir) in hidden:
            hidden_hits += 1
            continue
        inp = svc.input_scene_path(scene_dir)
        if inp is None or not svc.is_scene_file(inp):
            unresolved.append({"name": name,
                               "reason": "不是可检索的场景目录（缺少 meta.xml 或输入影像）"})
            continue
        if svc.dir_key(inp.parent) in hidden:
            hidden_hits += 1
            continue
        key = svc.dir_key(inp)
        if key in seen:
            continue
        seen.add(key)
        rows.append(_row_from_path(inp))
    return rows, unresolved, hidden_hits


def _run(params: dict, *, workspace=None, hidden_dirs=None,
         hidden_provider=None, progress=None, vision_chat=None) -> dict:
    try:
        if not isinstance(params, dict):
            raise TypeError("arguments must be an object")
        query = params.get("query", "")
        satellite = params.get("satellite")
        sensor = params.get("sensor")
        date_from = params.get("date_from")
        date_to = params.get("date_to")
        limit = int(params.get("limit", 20))
        scope = params.get("scope") or ("library" if params.get("resume_id") else "workspace")
        if params.get("production_date") or params.get("resume_id"):
            unknown = set(params) - set(_PARAMS["properties"])
            if unknown:
                return err("无法验证以下条件：" + "、".join(sorted(unknown)))
        if params.get("unverified"):
            return err("无法验证以下条件，请调整后重试：" + str(params["unverified"]))
        if params.get("resume_id") and scope != "library":
            return err("续搜仅用于生产检索")
        if params.get("additional") and not params.get("resume_id"):
            return err("追加数量需要续搜编号")
        if "budget" in params and not (params.get("production_date") or params.get("resume_id")):
            return err("候选预算仅用于生产检索")
        if date_from and date_to and date_from > date_to:
            return err("成像起始日期不能晚于结束日期")
    except (KeyError, TypeError, ValueError) as e:
        return err(f"bad params: {e}")

    if scope not in ("workspace", "library", "repair"):
        return err("scope must be 'workspace' or 'library' or 'repair'")
    if not (1 <= limit <= 500):
        return err("limit must be in 1..500")
    if scope == "repair" and not params.get("visual_criterion"):
        from backend.services.daily_repair import search_daily
        try:
            load = params.get("import_cards") is True
            return ok(search_daily(params.get("repair_date", "today"), query or "",
                                   500 if load and "limit" not in params else limit, load))
        except (ValueError, TypeError, OSError) as exc:
            return err(f"修复需求检索失败：{exc}")
    for name, value in (("date_from", date_from), ("date_to", date_to)):
        if value:
            try:
                datetime.strptime(str(value), "%Y-%m-%d")
            except ValueError:
                return err(f"{name} must be 'YYYY-MM-DD'")

    # 隐藏集合每次调用现读：工作区是「这条消息看到的」，隐藏是「服务端此刻的」。
    if hidden_provider is not None:
        try:
            hidden = hidden_provider()
        except Exception as e:  # noqa: BLE001 — contract boundary
            return err(f"无法读取场景库隐藏设置：{type(e).__name__}: {e}")
    elif hidden_dirs is not None:
        hidden = hidden_dirs
    else:
        try:
            hidden = _hidden_from_default_store()
        except _HiddenReadError as e:
            return err(f"无法读取场景库隐藏设置：{e}")

    # 统一成 Path：库行的工作区 id 是「相对场景根的 rel」，要靠 `root / rel`
    # 解析，直接传环境变量的 str 会在 paths.scene_id_to_abs 里抛 TypeError。
    root_env = os.environ.get("SR_SCENES_ROOT")
    root = Path(root_env) if root_env else None
    workspace = workspace or None

    if params.get("remove_positions"):
        items = (workspace or {}).get("items") or []
        positions = params["remove_positions"]
        if scope != "workspace" or not items or any(not 1 <= i <= len(items) for i in positions):
            return err("请指定当前工作区内有效的影像序号")
        return ok(dict(scope="workspace", source="remove_cards", count=len(set(positions)),
                       scene_ids=[items[i - 1]["scene_id"] for i in sorted(set(positions))],
                       note="移除请求已发送，实际结果以 Viewer 回执为准，文件不变"))
    if scope == "repair" and params.get("visual_criterion"):
        from backend.services.daily_repair import search_daily
        from backend.services.production_search import collect
        try:
            feedback = search_daily(params.get("repair_date", "today"), query or "", 500, True)
            return ok(collect(params, hidden, workspace, root, progress, vision_chat, feedback))
        except (PathDeniedError, OSError, ValueError, TypeError) as exc:
            return err(f"需求筛选失败：{exc}")
    if params.get("resume_id") or params.get("production_date") or params.get("visual_criterion") or params.get("import_cards"):
        if scope != "library" or not (params.get("production_date") or params.get("resume_id")):
            return err("生产检索请设置 scope=library 和 production_date")
        from backend.services.production_search import collect
        try:
            return ok(collect(params, hidden, workspace, root, progress, vision_chat))
        except (PathDeniedError, OSError, ValueError, TypeError) as exc:
            return err(f"生产检索失败：{exc}")

    # Empty message workspace must never silently expand to the archive.
    if scope == 'workspace' and workspace is not None and not workspace.get('items'):
        return ok({'source': 'message_workspace_snapshot', 'scope': 'workspace',
                   'scope_reason': 'empty_workspace', 'count': 0, 'scanned': 0,
                   'results': [], 'note': '工作区为空；只有明确检索其他场景时才使用 scope=library。'})
    if scope == "workspace" and workspace is not None and workspace.get("items"):
        rows, unresolved, excluded_hidden = _workspace_rows(
            workspace, root, hidden)
        matched = [r for r in rows
                   if svc.matches(r, query, satellite, sensor, date_from, date_to)]
        # 工作区顺序本身就是语义（左侧列表怎么看就怎么返回），不按日期重排。
        return ok({
            "source": "disk",
            "scope": "workspace",
            "scope_reason": None,
            "workspace_version": workspace.get("version"),
            "workspace_truncated": bool(workspace.get("truncated")),
            "workspace_local_only": int(workspace.get("local_only") or 0),
            "scanned": len(rows),
            "count": len(matched),
            "excluded_hidden": excluded_hidden,
            "unresolved_count": len(unresolved),
            "unresolved": unresolved[:10],
            "results": matched[:limit],
        })

    # library：显式扩大范围，或消息里根本没有工作区快照（CLI / REST / 旧消息）。
    try:
        result = svc.search_scenes(
            root, query=query, satellite=satellite, sensor=sensor,
            date_from=date_from, date_to=date_to, limit=limit,
            exclude_dirs=hidden)
    except Exception as e:  # noqa: BLE001 — contract boundary
        return err(f"{type(e).__name__}: {e}")
    result = dict(result)
    result["scope"] = "library"
    if workspace is None:
        result["scope_reason"] = "no_workspace_snapshot"
    elif scope == "library":
        # 只陈述「这次调用自己要求了全库」。模型传参证明不了用户授权，
        # 不要把它写成用户意图，否则后续推理/审计会错信这个声明。
        result["scope_reason"] = "explicit_library_scope"
    else:
        result["scope_reason"] = "empty_workspace"
    result["workspace_version"] = (workspace or {}).get("version")
    return ok(result)


@tool(name="search_scenes", description=_DESC, params_schema=_PARAMS)
def run_search_scenes(**params) -> dict:
    """未绑定工作区的入口（CLI、REST `/api/tools/search_scenes`、旧消息）。"""
    return _run(params)


def bound_tool(*, workspace=None, hidden_dirs=None, hidden_provider=None, progress=None, vision_chat=None) -> Tool:
    """把工作区快照与隐藏集合绑进工具，供 `services.viewer_context.bind_registry`。

    `workspace` 随消息冻结；`hidden_provider` 是**每次调用时**执行的可调用对象，
    用来读服务端当前的隐藏集合（隐藏/恢复在对话进行中也要立刻生效）。
    `hidden_dirs` 是给测试用的静态集合，两者都传时 provider 优先。

    `run.__name__` / `__module__` 保持与内置工具一致：工具契约测试与清单按这两项
    认「哪个模块实现了这个工具」，绑定不该改变身份。
    """
    frozen_workspace = workspace
    frozen_hidden = hidden_dirs

    def run_search_scenes(**params):
        return _run(params, workspace=frozen_workspace, hidden_dirs=frozen_hidden,
                    hidden_provider=hidden_provider, progress=progress, vision_chat=vision_chat)

    run_search_scenes.__module__ = __name__
    return Tool(name="search_scenes", description=_DESC, params_schema=_PARAMS,
                run=run_search_scenes)
