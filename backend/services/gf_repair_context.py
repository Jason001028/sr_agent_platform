"""Read-only preflight for the current message's GF repair scene."""

import hashlib
import json
import os
import re
import time
from pathlib import Path

from backend.api import paths
from backend.pathguard import PathDeniedError, ensure_allowed
from backend.services import (
    batch_manifest, batch_snapshot, preview_jpg, repair_application, run_sr,
    scene_resolve, scene_search, slurm,
)
from backend.services.repair_workspace import item_summary, safe
from backend.services.goal_runtime import TERMINAL as TERMINAL_GOAL_STATUSES
from backend.services.spatial_identity import resource_identity
from backend.tools.contract import Tool, ok
from SR_code.variants import repair_sr, verify_sr_run


TOOL_NAME = 'inspect_gf_repair_context'
_TERMINAL = {'COMPLETED', 'FAILED', 'CANCELLED'}
_ITEM_ACTIVE = (batch_snapshot.DETECTION_PENDING | batch_snapshot.PREPARING
                | batch_snapshot.ACTIVE_JOB_STATUSES)


def _scene_file(path):
    """Fixed scene siblings must not redirect to a different resource."""
    if ensure_allowed(path).resolve() != path:
        raise PathDeniedError('场景派生文件指向其他位置')
    return path


def _raster(path):
    result = {'name': path.name, 'available': False}
    try:
        if not _scene_file(path).is_file():
            return result, None
        revision = preview_jpg.source_revision(path)
        info = preview_jpg.probe_tiff(path)
        if not revision or revision != preview_jpg.source_revision(path):
            raise preview_jpg.PreviewError('文件版本已变化')
    except (PathDeniedError, OSError, ValueError, preview_jpg.PreviewError):
        result['reason'] = '文件不可读、已变化或不符合受控 TIFF 路径'
        return result, None
    sample = {1: 'UInt', 2: 'Int', 3: 'Float'}.get(info['sample_format'])
    return {**result, 'available': True, 'source': 'raster_header', 'revision': revision,
            'width': info['W'], 'height': info['H'], 'bands': info['spp'],
            'data_type': f"{sample}{info['bits']}" if sample else None}, info


def _opened_role(opened, body, nosr, step):
    scene = opened.parent
    if opened == body:
        return 'pan'
    if scene_search.is_scene_mask_tiff(scene, opened):
        return 'mask'
    stage = scene_search.gf07_tiff_stage(scene, opened, body or scene / 'PAN.tif')
    if stage == ('product', 'SC'):
        return 'sc_product' if step else 'unknown'
    if opened == nosr or stage == ('nosr', ''):
        return 'nosr'
    source = scene_search.input_scene_path(scene)
    if source:
        variant = scene_search.stage_of_jpg(scene, source, opened.stem)
        if variant and variant[2] == opened:
            return {'nosr': 'historical_nosr', 'sr': 'sr_product',
                    'old': 'backup'}.get(variant[0], variant[0])
    return 'unknown'


def _mask(scene, body, pan, nosr):
    from backend.services.mask import saved_geometry

    path = Path(scene_search.derived_mask_path(scene))
    if body is not None and scene_search.is_gf07_scene(scene):
        # When PAN is missing, the generic UI path may derive a name from the SC product.
        path = body.with_name(body.stem + '_mask.tif')
    view, info = _raster(path)
    view.update(expected_name=path.name, source='existing_scene_mask' if info else 'derived_path',
                status='unreadable' if view.get('reason') else 'missing', grid=None,
                content_verified=False, usable_for_existing_plan=False, frozen_plan=False)
    if not info:
        return view, path
    size = (info['W'], info['H'])
    grid = ('pan' if size == (pan.get('width'), pan.get('height')) else
            'nosr' if size == (nosr.get('width'), nosr.get('height')) else None)
    # The adapter accepts either grid; prepare_repair(existing) freezes PAN only.
    usable = grid == 'pan' and (info['spp'], info['bits'], info['sample_format']) == (1, 8, 1)
    status = 'header_checked' if usable else 'adapter_grid_only' if grid == 'nosr' and info['spp'] == 1 else 'invalid'
    view.update(grid=grid, status=status, usable_for_existing_plan=usable)
    try:
        _scene_file(path.with_suffix(path.suffix + '.geometry.json'))
        geometry = saved_geometry(path)
    except (PathDeniedError, OSError, ValueError, AttributeError):
        geometry = None
    if geometry and geometry.get('mask_sha256'):
        view.update(source='saved_manual_geometry', recorded_sha256=geometry['mask_sha256'])
    return view, path


def _verified_receipt(task, body, nosr):
    """Use the real verifier with a persisted Job verdict and fixed scene paths."""
    from backend.services.goal_worker import sr_contract
    if not task.get('config_xml') or not task.get('job_id'):
        return False
    config = Path(task['config_xml'])
    try:
        raw = config.read_bytes()
        doc = verify_sr_run._parse_xml(str(config))
        if (doc is None or verify_sr_run._cfg_value(doc, 'RepairMode') != 'pan-nosr-v1'
                or Path(verify_sr_run._cfg_value(doc, 'DatarootLQ')).resolve() != body.parent
                or Path(verify_sr_run._cfg_value(doc, 'RepairNOSR')) != nosr
                or verify_sr_run._repair_body_name(str(body.parent), doc) != body.name):
            return False
        debug = body.parent / 'Debug'
        receipt = debug / ('_SRREPAIR_' + hashlib.sha256(raw).hexdigest() + '.json')
        verdict_path = Path(run_sr.exit_code_file_for(config, task['job_id']))
        if verdict_path.parent != debug:
            return False
        log = Path(verify_sr_run.srlog_path_for(str(body.parent), body.name))
        for path in (receipt, verdict_path, log, body, nosr,
                     *(body.with_name(body.stem + suffix) for suffix in ('_old_latest.tif', '_old_2.tif'))):
            _scene_file(path)
        verdict = slurm.terminal_from_exit_file(task['job_id'], verdict_path)
        if verdict['state'] != 'COMPLETED':
            return False
        checked = sr_contract(task, verdict)
        return (checked['ok'] and not checked['skip'] and Path(checked['output']).resolve() == body
                and config.read_bytes() == raw)
    except (OSError, ValueError, TypeError, PathDeniedError):
        return False


def _history(store, session_id, scene, body, nosr, backup_names, mask, mask_path):
    marker = scene / 'Debug' / '_SRREPAIR.lock'
    lock = _scene_file(marker).exists() if marker.resolve() == marker else True
    result = {'source': 'session_database_and_scene_files' if store else 'scene_files',
              'backup_present': bool(backup_names), 'backups': backup_names,
              'receipt_verified': False, 'active_job': None, 'job_status': None,
              'review_status': None, 'repair_lock_present': lock}
    if store is None:
        return result, 'needs_reconciliation'
    tasks = [task for task in store.list_sr_tasks_for_scene(scene)
             if not (task.get('params') or {}).get('_batch_demo_executor')]
    completed = [task for task in tasks if str(task.get('status')).upper() == 'COMPLETED'
                 and (task.get('params') or {}).get('repair')]
    active = [task for task in tasks if str(task.get('status') or '').upper() not in _TERMINAL]
    uncertain = next((task for task in active if not task.get('job_id') or
                      str(task.get('status') or '').upper() == 'UNKNOWN'), None)
    task = uncertain or (active or tasks or [None])[0]
    result['active_job'] = None if uncertain else bool(active)
    if task and session_id and (task['session_id'] == session_id or
                                (task['job_id'] and store.session_owns_sr_job(session_id, task['job_id']))):
        result.update(job_status='UNKNOWN' if uncertain else str(task['status']).upper(),
                      job_id=task['job_id'])
    if body and backup_names:
        result['receipt_verified'] = any(_verified_receipt(row, body, nosr) for row in completed)
    if body and body.is_file() and store.batch_resource_active(resource_identity(body)['image_key']):
        result['resource_busy'] = True

    items = store.list_scene_repair_items(scene, session_id=session_id) if session_id else []
    # Show the item requiring attention before an older completed one.
    unknown_item = next((row for row in items if
                         (row['checkpoint'].get('sr_status') == 'UNKNOWN'
                          or row['checkpoint'].get('unknown_checks'))
                         and row['status'] not in batch_snapshot.CONVERGED), None)
    attention = next((row for row in items if row['status'] in _ITEM_ACTIVE
                      and row['goal_status'] not in TERMINAL_GOAL_STATUSES), None)
    unresolved = next((row for row in items if row['status'] == 'BLOCKED' and (
        row.get('capacity_reserved') or
        (row['checkpoint'].get('quality_closure') or {}).get('state') == 'restore_blocked')), None)
    item = unknown_item or unresolved or attention or (items[0] if items else None)
    if item:
        summary = item_summary(store, item)
        checkpoint = item['checkpoint']
        result.update(goal_id=item['goal_id'], item_id=item['item_id'], item_status=item['status'],
                      item_reason=summary['error'], review_status=summary['review_status'],
                      review_evidence='recorded_not_revalidated')
        result['active_batch'] = (item['status'] in _ITEM_ACTIVE
                                  and item['goal_status'] not in TERMINAL_GOAL_STATUSES)
        if result['job_status'] is None:
            result['job_status'] = summary['job_status']
        if checkpoint.get('mask') and checkpoint['mask'].get('sha256'):
            frozen = checkpoint['mask']
            mask['batch_mask'] = {'source': 'frozen_batch_item', 'sha256': frozen['sha256'],
                                  'version': frozen.get('version'), 'content_verified': False}

    plans = store.list_scene_repair_plans(scene, session_id=session_id) if session_id else []
    now = time.time()
    plan = next((row for row in plans if row['status'] in {'READY', 'CONFIRMED'}
                 and row['expires_at'] > now and (row['status'] != 'CONFIRMED'
                     or (row['confirmation_expires_at'] or 0) > now)), None)
    if plan:
        revisions = {role: (path, preview_jpg.source_revision(path))
                     for role, path in (('pan', body), ('nosr', nosr)) if path}
        stable = len(revisions) == 2 and any(
            identity['scene_ref'] == scene.as_posix()
            and {image['role']: (Path(image['path']), image['revision']) for image in identity['images']} == revisions
            for identity in plan.get('identities', []))
        plan_mask = plan.get('mask') or {}
        mask_bound = (bool(mask.get('revision')) and plan_mask.get('revision') == mask['revision']
                      and Path(plan_mask.get('path') or '') == mask_path)
        result['plan'] = {'plan_id': plan['plan_id'], 'status': plan['status'],
                          'input_revisions_match': stable,
                          'mask_revision_matches': mask_bound if plan_mask else None}
        mask['frozen_plan'] = stable and mask_bound

    if uncertain or unknown_item or unresolved:
        return result, 'needs_reconciliation'
    if active or result.get('resource_busy'):
        return result, 'active_work'
    restored = False
    if completed and body and not backup_names and not lock:
        # A successful restore consumes the backup and invalidates the publication verdict.
        try:
            config = _scene_file(Path(completed[0]['config_xml']))
            publication = '_SRREPAIR_' + hashlib.sha256(config.read_bytes()).hexdigest() + '.json'
            for path in (body.parent / 'Debug').glob('_SRRESTORE_*.json'):
                receipt = json.loads(_scene_file(path).read_text(encoding='utf-8'))
                if (receipt.get('version') == 'pan-restore-v1' and receipt.get('body') == body.name
                        and receipt.get('repair_receipt') == publication
                        and receipt.get('body_signature_after') == repair_sr.signature(body)
                        and receipt.get('revision_after') == preview_jpg.source_revision(body)):
                    restored = True
                    break
        except (OSError, ValueError, TypeError, KeyError, AttributeError, PathDeniedError):
            pass
    if lock or ((backup_names or completed) and not result['receipt_verified'] and not restored):
        return result, 'needs_reconciliation'
    if attention:
        return result, 'active_work'
    return result, 'blocked' if backup_names else None


def inspect_gf_repair_context(current, store, session_id, preferences, *, raster_runner=None):
    report = {'kind': 'gf_repair_context.v1', 'source': 'message_viewer_snapshot',
              'scene': None, 'repair_target': None, 'nosr': None, 'mask': None,
              'repair_history': None, 'blocking': [], 'warnings': [],
              'execution': {'mode': 'production', 'environment_allowed': None,
                            'plan_options': [], 'default_mask_policy': None}}

    def finish(status, action, code=None, message=None):
        report['status'] = status
        report['execution'].update(allowed=status == 'ready_for_plan', next_action=action)
        if code:
            report['blocking'].append({'code': code, 'message': message})
        return report

    if not current:
        return finish('needs_image', 'open_image', 'no_current_image', '请在 Viewer 打开并激活要检查的影像')
    scene_view = report['scene'] = {
        'name': Path(str(current.get('name') or '').replace('\\', '/')).name[:180],
        'viewer_binding': 'current', 'backend_bound': False, 'is_gf': None,
    }
    try:
        scene_id = current.get('scene_id')
        if not isinstance(scene_id, str) or not scene_id:
            raise PathDeniedError('no scene id')
        opened = ensure_allowed(paths.scene_id_to_abs(scene_id, paths.scenes_root()), kind='file').resolve()
        ensure_allowed(opened, kind='file')
    except (PathDeniedError, OSError, ValueError):
        scene_view['observed_source'] = safe(current.get('source'))
        if all(type(current.get(axis)) is int and current[axis] > 0 for axis in ('width', 'height')):
            scene_view['observed_size'] = [current['width'], current['height']]
        return finish('needs_backend_binding', 'bind_production_image', 'unbound_image',
                      '当前影像缺少可读取的生产盘阵绑定，请从场景库或盘阵重新打开')

    scene = opened.parent
    identity = scene_search.parse_filename(scene.name)
    is_gf = bool(re.fullmatch(r'(?:JX)?GF[0-9][A-Z0-9]*', identity['satellite'] or '', re.I))
    scene_view.update(name=opened.name, scene_id=scene_id, backend_bound=True, is_gf=is_gf,
                      satellite=identity['satellite'], sensor=identity['sensor'])
    report['source'] = 'verified_backend_context'
    if not is_gf:
        return finish('not_applicable', 'use_general_repair_workflow')
    opened_revision = preview_jpg.source_revision(opened)
    scene_view['opened_revision'] = opened_revision
    image_key = current.get('image_key') or ''
    if (current.get('source_revision') and current['source_revision'] != opened_revision
            or isinstance(image_key, str) and image_key.startswith('scene-v1:')
            and image_key != resource_identity(opened)['image_key']):
        return finish('blocked', 'reload_current_image', 'stale_viewer_image', '当前影像文件已变化，请重新加载')
    try:
        _scene_file(scene / (scene.name + '_meta.xml'))
    except (PathDeniedError, OSError):
        return finish('needs_input', 'check_scene_metadata', 'untrusted_metadata', '生产元数据路径不可用')
    step = scene_search.previous_step(scene)
    gf07 = scene_search.is_gf07_scene(scene)
    body = (scene_search.gf07_pan_body(scene) or scene / 'PAN.tif') if gf07 else scene_search.body_path(scene)
    if step:
        try:
            production_step, production_body = repair_sr.repair_body(
                scene, 'PAN.tif' if gf07 else None)
        except (OSError, ValueError):
            step = None
        else:
            if production_step != step:
                step = None
            body = production_body
    nosr = scene_search.repair_nosr_path(scene)
    role = _opened_role(opened, body, nosr, step)
    scene_view.update(production_stage=step, opened_role=role, opened_on_pan_grid=bool(step and opened == body))
    if role == 'sc_product':
        _, opened_info = _raster(opened)
        if opened_info:
            scene_view['opened_size'] = [opened_info['W'], opened_info['H']]

    pan, pan_info = _raster(body) if body else ({'available': False}, None)
    reference, nosr_info = _raster(nosr)
    report['repair_target'] = {**pan, 'role': 'PAN', 'header_readable': bool(pan_info),
                               'available': bool(step and pan_info)}
    if step and pan_info:
        report['repair_target']['scene_id'] = paths.scene_id_abs(body)
    report['nosr'] = reference
    reference.update(source=('gf07_pan_ori' if gf07 and nosr.name == 'PAN_ori.tif'
                             else 'standard_nosr') if nosr_info else 'unavailable',
                     grid_relation='unverified', contract_ok=None)
    mask, mask_path = _mask(scene, body, pan if step else {}, reference)
    report['mask'] = mask
    backup_names = repair_application._backup_names(scene, body)
    history, history_status = _history(store, session_id, scene, body, nosr, backup_names, mask, mask_path)
    report['repair_history'] = history
    gate = repair_application.probe_execution('production')
    report['execution'].update(environment_allowed=gate['allowed'], reason=safe(gate.get('reason')))
    if not scene_view['opened_on_pan_grid'] and pan_info:
        report['warnings'].append('当前 Viewer 像素坐标未绑定到修复 PAN；在 PAN 本体上核对或绘制掩码')
    if mask['status'] in {'invalid', 'adapter_grid_only', 'unreadable'}:
        report['warnings'].append('已有掩码不能用于现有人工掩码计划；该计划要求 PAN 网格的单波段 UInt8 掩码')
    if step and pan_info and nosr_info:
        try:
            if body.suffix.lower() != '.tif' or body.samefile(nosr):
                raise scene_resolve.SceneLookupError('修复本体须为 TIFF，且 PAN 与 NOSR 须为不同文件')
            batch_manifest.validate_repair_pair(pan_info, nosr_info)
        except (scene_resolve.SceneLookupError, OSError) as exc:
            reference.update(contract_ok=False, reason=safe(str(exc)))
        else:
            reference.update(contract_ok=True, grid_relation='lower_resolution_same_scene',
                             spatial_registration_verified=False)

    if history_status == 'needs_reconciliation':
        return finish(history_status, 'reconcile_repair_history', 'unresolved_history',
                      '修复锁、备份、作业或历史记录存在未决状态，请核对原作业及发布回执')
    if history_status == 'active_work':
        if history.get('active_batch') and history.get('goal_id'):
            return finish(history_status, 'query_existing_repair', 'repair_in_progress',
                          '本景已有当前会话的修复批次，可查询批次进度')
        if history.get('active_job') and history.get('job_id') is not None:
            return finish(history_status, 'query_existing_job', 'repair_in_progress',
                          '本景已有当前会话可读取的 SR Job，可查询作业状态')
        return finish(history_status, 'wait_for_existing_repair', 'repair_in_progress',
                      '本景已有进行中的修复。可在阻塞提示中查看所属对话；若占用方是活动批次，可在当前对话取消后续派发。')
    if history_status == 'blocked':
        reason = {'AWAITING_REVIEW': '本景等待人工质量审核',
                  'REVIEW_REJECTED': '本景人工审核已驳回，请核对审核意见',
                  'BLOCKED': history.get('item_reason') or '本景的修复项已阻塞'}.get(
                      history.get('item_status'), '本景已经发布修复结果并保留备份，请核对现有成果')
        return finish('blocked', 'review_existing_repair', 'existing_repair', reason)
    if not step:
        return finish('needs_input', 'check_scene_metadata', 'unknown_production_stage', 'meta.xml 无法确定 RC 或 SC')
    if not pan_info or not nosr_info:
        missing = '、'.join(name for name, info in (('PAN', pan_info), ('NOSR', nosr_info)) if not info)
        return finish('needs_input', 'resolve_repair_inputs', 'missing_repair_input', f'缺少可读取的 {missing} 修复输入')
    if not reference['contract_ok']:
        return finish('blocked', 'check_pan_nosr_pair', 'incompatible_pair', reference['reason'])
    if not gate['allowed'] or preferences.get('inspection_only') or not os.access(scene, os.W_OK):
        message = ('本条消息为仅质检模式' if preferences.get('inspection_only') else
                   safe(gate.get('reason')) if not gate['allowed'] else '场景目录不可写')
        return finish('blocked', 'check_execution_admission', 'execution_unavailable', message)

    options = report['execution']['plan_options']
    if mask['usable_for_existing_plan']:
        options.append('existing')
    if preferences.get('require_mss_land') is False:
        options.insert(0, 'auto')
    else:
        from backend.services import mss_land
        try:
            if raster_runner:
                raster_runner(lambda: mss_land.preflight(body))
            else:
                mss_land.preflight(body)
        except mss_land.WaterUnavailable as exc:
            message = safe(str(exc))
            if not options:
                return finish('needs_input', 'check_automatic_mask_prerequisites', 'mss_land_unavailable', message)
            report['warnings'].append(message)
        else:
            options.insert(0, 'auto')
    if any(preview_jpg.source_revision(path) != view.get('revision')
           for path, view in ((body, pan), (nosr, reference))
           + (((mask_path, mask),) if 'existing' in options else ())):
        options.clear()
        return finish('blocked', 'reload_current_image', 'inputs_changed', '体检期间修复输入版本已变化，请重新核对')
    plan = history.get('plan') or {}
    if 'auto' in options:
        report['execution']['default_mask_policy'] = 'auto'
    if plan.get('input_revisions_match') and plan.get('mask_revision_matches') is not False:
        action = 'query_existing_plan'
    else:
        action = 'prepare_repair' if 'auto' in options else 'check_automatic_mask_prerequisites'
    return finish('ready_for_plan', action)


def bound_tool(snapshot, store, session_id, preferences, *, raster_runner=None):
    current = (snapshot or {}).get('current')

    def inspect():
        return ok(inspect_gf_repair_context(current, store, session_id, preferences, raster_runner=raster_runner))

    return Tool(TOOL_NAME,
                '只读体检本条消息当前绑定的 GF 影像。检查或修复当前 GF、核对生产阶段/PAN/NOSR/掩码/历史作业和准入时优先用。'
                '返回可准备的计划类型及下一步。默认自动生成掩码，只在盘阵有合规掩码时报告复用选项。'
                '按 next_action 和当前会话返回的标识查询；plan_id 不能用于查询批次。'
                '不分析缺陷像素，不搜索场景库，不创建计划，不提交 SR，不作人工验收。',
                {'type': 'object', 'properties': {}, 'additionalProperties': False}, inspect)
