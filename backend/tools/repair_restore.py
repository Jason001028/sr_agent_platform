"""Inspect whether the current repaired scene can go back to its backup.

The actual restore is a production write and must be confirmed by a real user
in the Viewer.  This tool never writes; it only reads the repair receipt and
backup identities so the Agent can explain the available action.
"""
from dataclasses import replace

from backend.api import paths
from backend.pathguard import PathDeniedError
from backend.services import repair_restore, scene_search
from .contract import err, ok, tool

TOOL_NAME = 'restore_repair'
BOUND_NAMES = {TOOL_NAME}


@tool(TOOL_NAME,
      '检查当前影像是否有可执行的「恢复现场」：当前本体、修复前备份和修复回执三者签名一致时可用。'
      '返回本体、备份、归档名与恢复后建议。恢复是生产写入，必须由用户在影像工作台点击「恢复现场」并确认；'
      '本工具不写影像、不替代用户确认。',
      {'type': 'object', 'properties': {}, 'additionalProperties': False})
def restore_repair():
    return err('请从影像工作台对话发送请求，以绑定当前影像。')


def bound_tool(item, *, snapshot):
    current = (snapshot or {}).get('current')
    scene_id = current.get('scene_id') if isinstance(current, dict) else None
    revision = current.get('source_revision') if isinstance(current, dict) else None

    def run():
        if not isinstance(scene_id, str) or not scene_id:
            return err('本条消息没有绑定盘阵影像，请在工作台打开已完成的局部超分成果后重试。')
        try:
            source = paths.scene_id_to_abs(scene_id, paths.scenes_root()).resolve()
            scene = source.parent
            body = scene_search.body_path(scene)
            if body is None or source != body.resolve():
                return err('当前影像不是已完成局部超分的正式本体。')
            state = repair_restore.inspect_scene(scene)
            if not state.get('available'):
                return ok({**state, 'instruction': '当前影像没有可恢复的修复记录。'})
            if isinstance(revision, str) and revision and state.get('revision') != revision:
                reason = 'Viewer 中的影像已变化，请刷新后再核对恢复。'
                return ok({**state, 'available': False, 'reason': reason, 'instruction': reason})
            return ok({**state,
                       'instruction': '恢复会先把当前超分产物归档，再把修复前备份换回本体。'
                                      '必须由用户在影像工作台点击「恢复现场」并确认；本工具不执行写入。'})
        except PathDeniedError:
            return err('当前影像无法访问。')
        except (OSError, ValueError):
            return err('无法核对当前本体、备份或修复回执，请重新打开该景后重试。')

    return replace(item, run=run, permissions=('scene:read',))
