"""GF preflight against real TIFF headers, the deployed verifier and SQLite."""

import hashlib
import json
import shutil

import numpy as np
import pytest
import tifffile

from backend.api.paths import scene_id_abs
from backend.services import gf_repair_context, mask as mask_service, preview_jpg, repair_application, run_sr, scene_search
from backend.services.store import Store
from backend.services.tool_result_formatter import ResultBudget, format_result
from backend.services.viewer_context import bind_registry, validate_snapshot
from backend.tests import allowed_roots_env
from backend.tools.contract import ToolRegistry
from SR_code.variants import repair_sr, verify_sr_run


def raster(path, width=32, height=24, dtype=np.uint16):
    tifffile.imwrite(path, np.ones((height, width), dtype=dtype))
    return path


def make_scene(root, satellite='GF07B04', solar=''):
    scene = root / f'{satellite}_PMS_20261001000000_001_L1_PAN'
    scene.mkdir()
    (scene / (scene.name + '_meta.xml')).write_text(
        f'<Meta><SolarAzimuth>{solar}</SolarAzimuth></Meta>', encoding='utf-8')
    pan = raster(scene / 'PAN.tif')
    nosr = raster(scene / (scene.name + '_NOSR.tif'), 16, 12)
    return scene, pan, nosr


def current(path):
    return {'name': path.name, 'scene_id': scene_id_abs(path),
            'source_revision': preview_jpg.source_revision(path)}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for key, val in allowed_roots_env(tmp_path).items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv('SR_SCENES_ROOT', str(tmp_path))
    monkeypatch.setenv('SR_BATCH_ARTIFACT_DIR', str(tmp_path / 'artifacts'))
    monkeypatch.setattr(repair_application, 'probe_execution', lambda mode: {
        'allowed': True, 'mode': mode, 'reason': None})
    store = Store(tmp_path / 'gf-test.sqlite')
    sid = store.create_session()
    scene, pan, nosr = make_scene(tmp_path)
    yield store, sid, scene, pan, nosr
    store.close()


def bind(setup, image=None, *, settings=None, session_id=None):
    store, sid, _, pan, _ = setup
    snapshot = validate_snapshot({'version': 1, 'current': current(pan) if image is None else image,
                                  'agent_repair_settings': settings or {'require_mss_land': False}})
    return bind_registry(ToolRegistry(), snapshot, store=store, session_id=session_id or sid)


def inspect(registry):
    response = registry.invoke(gf_repair_context.TOOL_NAME, {})
    assert set(response) == {'ok', 'data', 'error'}
    assert response['ok'], response
    return response['data']


def test_tool_is_bound_read_only_and_fits_model_budget(setup, monkeypatch):
    store, sid, scene, pan, nosr = setup
    raster(scene / 'PAN_mask.tif', dtype=np.uint8)
    snapshot = validate_snapshot({'version': 1, 'current': current(pan),
                                  'selected_images': [current(nosr)],
                                  'displayed': [{'side': 'B', 'image': current(nosr)}],
                                  'agent_repair_settings': {'require_mss_land': False}})
    registry = bind_registry(ToolRegistry(), snapshot, store=store, session_id=sid)
    snapshot['current'] = current(nosr)
    for module, name in ((repair_application, 'prepare_repair'), (repair_application, 'start_repair'),
                         (run_sr, 'submit_run_sr'), (scene_search, 'scan_root'), (tifffile, 'imread')):
        monkeypatch.setattr(module, name, lambda *args, **kwargs: pytest.fail('unexpected write or pixel scan'))
    changes = store._db().total_changes
    files = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in scene.iterdir()}
    tool = registry.get(gf_repair_context.TOOL_NAME)
    assert tool.params_schema == {'type': 'object', 'properties': {}, 'additionalProperties': False}
    assert not registry.invoke(tool.name, {'path': str(pan)})['ok']
    data = inspect(registry)
    assert data['status'] == 'ready_for_plan'
    assert data['scene']['opened_role'] == 'pan'
    assert data['scene']['production_stage'] == 'RC'
    assert data['repair_target']['data_type'] == 'UInt16'
    assert data['repair_target']['scene_id'] == scene_id_abs(pan)
    assert data['nosr']['source'] == 'standard_nosr'
    assert data['nosr']['contract_ok'] and not data['nosr']['spatial_registration_verified']
    assert data['mask']['grid'] == 'pan' and data['mask']['usable_for_existing_plan']
    assert not data['mask']['content_verified'] and not data['mask']['frozen_plan']
    assert data['execution']['plan_options'] == ['auto', 'existing']
    assert data['execution']['default_mask_policy'] == 'auto'
    assert data['execution']['next_action'] == 'prepare_repair'
    model_view = format_result(tool.name, {'ok': True, 'data': data, 'error': None},
                               budget=ResultBudget(max_bytes=4000), tool=tool)
    assert model_view['data'] == data
    assert store._db().total_changes == changes
    assert {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in scene.iterdir()} == files
    wire = json.dumps(data)
    assert str(scene) not in wire and scene.as_posix() not in wire
    assert not store.list_repair_plans(session_id=sid)


def test_standard_nosr_precedes_alias_and_historical_nosr_is_never_used(setup):
    _, _, scene, _, nosr = setup
    raster(scene / 'PAN_ori.tif', 16, 12)
    raster(scene / 'PAN_260318_NOSR.tif', 16, 12)
    assert inspect(bind(setup))['nosr']['source'] == 'standard_nosr'
    nosr.unlink()
    data = inspect(bind(setup))
    assert (data['status'], data['nosr']['source'], data['mask']['status']) == (
        'ready_for_plan', 'gf07_pan_ori', 'missing')
    assert data['execution']['plan_options'] == ['auto']
    assert data['execution']['default_mask_policy'] == 'auto'
    assert data['execution']['next_action'] == 'prepare_repair'
    (scene / 'PAN_ori.tif').unlink()
    data = inspect(bind(setup))
    assert data['status'] == 'needs_input'
    assert 'NOSR' in data['blocking'][0]['message']


def test_sc_product_does_not_supply_the_pan_grid_even_if_pan_is_missing(setup):
    _, _, scene, pan, _ = setup
    (scene / (scene.name + '_meta.xml')).write_text('<Meta><SolarAzimuth>18</SolarAzimuth></Meta>')
    opened = raster(scene / (scene.name + '.tif'), 30, 22)
    data = inspect(bind(setup, current(opened)))
    assert (data['scene']['production_stage'], data['scene']['opened_role']) == ('SC', 'sc_product')
    assert not data['scene']['opened_on_pan_grid'] and data['warnings']
    assert (data['repair_target']['width'], data['repair_target']['height']) == (32, 24)
    raster(scene / (scene.name + '_mask.tif'), 30, 22, dtype=np.uint8)
    pan.unlink()
    data = inspect(bind(setup, current(opened)))
    assert data['status'] == 'needs_input' and not data['repair_target']['available']
    assert data['mask']['expected_name'] == 'PAN_mask.tif' and not data['mask']['available']


def test_other_gf_keeps_generic_sc_body_and_does_not_take_gf07_alias(setup):
    _, _, root_scene, _, _ = setup
    scene, _, nosr = make_scene(root_scene.parent, 'GF02', solar='18')
    opened = raster(scene / (scene.name + '.tif'), 30, 22)
    raster(scene / 'PAN_ori.tif', 16, 12)
    data = inspect(bind(setup, current(opened)))
    assert data['repair_target']['name'] == opened.name
    assert data['status'] == 'ready_for_plan'
    nosr.unlink()
    assert inspect(bind(setup, current(opened)))['status'] == 'needs_input'


@pytest.mark.parametrize('size,grid,status', [((16, 12), 'nosr', 'adapter_grid_only'),
                                               ((23, 11), None, 'invalid')])
def test_mask_grid_and_plan_contract_are_distinct(setup, size, grid, status):
    _, _, scene, _, _ = setup
    raster(scene / 'PAN_mask.tif', *size, dtype=np.uint8)
    data = inspect(bind(setup))
    assert (data['mask']['grid'], data['mask']['status']) == (grid, status)
    assert not data['mask']['usable_for_existing_plan']
    assert data['execution']['plan_options'] == ['auto']


def test_saved_mask_provenance_does_not_claim_content_was_rechecked(setup):
    _, _, scene, _, _ = setup
    mask = raster(scene / 'PAN_mask.tif', dtype=np.uint8)
    mask_service.save_geometry(mask, 32, 24, [[[1, 1], [5, 1], [5, 5]]])
    data = inspect(bind(setup))
    assert data['mask']['source'] == 'saved_manual_geometry'
    assert data['mask']['recorded_sha256'] == hashlib.sha256(mask.read_bytes()).hexdigest()
    assert data['mask']['content_verified'] is False


def test_stale_viewer_and_invalid_production_xml_are_not_ready(setup):
    _, _, scene, pan, _ = setup
    old = current(pan)
    raster(pan, 33, 24)
    assert inspect(bind(setup, old))['blocking'][0]['code'] == 'stale_viewer_image'
    (scene / (scene.name + '_meta.xml')).write_text('<Meta><SolarAzimuth/>')
    assert inspect(bind(setup))['blocking'][0]['code'] == 'unknown_production_stage'


def test_auto_plan_respects_mss_preflight_for_the_message(setup, monkeypatch):
    from backend.services import mss_land

    _, _, scene, _, _ = setup
    def blocked(_):
        raise mss_land.WaterUnavailable('execution_profile', '需要可信的 MSS 执行 Profile')

    monkeypatch.setattr(mss_land, 'preflight', blocked)
    settings = {'require_mss_land': True}
    data = inspect(bind(setup, settings=settings))
    assert data['blocking'][0]['code'] == 'mss_land_unavailable'
    raster(scene / 'PAN_mask.tif', dtype=np.uint8)
    data = inspect(bind(setup, settings=settings))
    assert data['status'] == 'ready_for_plan' and data['execution']['plan_options'] == ['existing']
    assert data['execution']['default_mask_policy'] is None
    assert data['execution']['next_action'] == 'check_automatic_mask_prerequisites'
    assert any('MSS' in warning for warning in data['warnings'])


def test_unbound_unknown_stage_non_gf_and_execution_gate(setup, monkeypatch):
    _, _, scene, pan, _ = setup
    assert inspect(bind_registry(ToolRegistry(), None))['status'] == 'needs_image'
    assert inspect(bind(setup, {'name': 'GF07_local.tif', 'source': 'tiff'}))['status'] == 'needs_backend_binding'
    assert inspect(bind(setup, {'name': 'uploaded.tif', 'asset_id': 'asset'}))['status'] == 'needs_backend_binding'
    assert inspect(bind(setup, current(raster(scene.parent / 'not-production.tif'))))['status'] == 'not_applicable'
    meta = scene / (scene.name + '_meta.xml')
    meta.write_text('<Meta/>')
    assert inspect(bind(setup))['blocking'][0]['code'] == 'unknown_production_stage'
    meta.write_text('<Meta><SolarAzimuth/></Meta>')
    data = inspect(bind(setup, settings={'inspection_only': True}))
    assert data['status'] == 'blocked' and not data['execution']['allowed']
    monkeypatch.setattr(repair_application, 'probe_execution', lambda _: {'allowed': False, 'reason': '生产准入关闭'})
    data = inspect(bind(setup, current(pan)))
    assert data['status'] == 'blocked' and data['execution']['reason'] == '生产准入关闭'


def test_ui_finds_other_conversation_holding_pan_until_release(setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.repair import router
    from backend.services.spatial_identity import resource_identity

    store, _, _, pan, _ = setup
    owner = store.create_session()
    key = resource_identity(pan)['image_key']
    goal = store.create_batch_goal(title="占用计划", request_key="holder", content_sha256="x",
                                  checkpoint={}, session_id=owner, items=[{
                                      'item_id': 'item', 'ordinal': 1, 'name': 'PAN',
                                      'status': 'PENDING', 'checkpoint': {}, 'resource_key': key}])
    assert store.claim_batch_resource(goal['goal_id'], 'item', key)
    app = FastAPI()
    app.state.store = store
    app.include_router(router)
    with TestClient(app) as client:
        def lookup():
            response = client.post('/api/repairs/scene-blockers', json={'scene_id': scene_id_abs(pan)})
            assert response.status_code == 200
            return response.json()
        row, = lookup()
        assert (row['goal_id'], row['session_id']) == (goal['goal_id'], owner)
        store.release_batch_resource(goal['goal_id'], 'item', key)
        assert lookup() == []


def test_task_ownership_active_and_unknown_and_backup(setup):
    store, sid, scene, _, _ = setup
    params = {'lq_path': scene.as_posix(), 'repair': True}
    other = store.create_session()
    store.put_sr_task('running', params, session_id=other, status='RUNNING', job_id=412)
    data = inspect(bind(setup))
    assert data['status'] == 'active_work'
    assert data['repair_history']['active_job'] and data['repair_history'].get('job_id') is None
    assert data['execution']['next_action'] == 'wait_for_existing_repair'
    own = inspect(bind(setup, session_id=other))
    assert own['repair_history']['job_id'] == 412
    assert own['execution']['next_action'] == 'query_existing_job'
    store.put_sr_task('running', params, session_id=other, status='FAILED', job_id=412)
    store.put_sr_task('unknown', params, session_id=sid, status='new')
    data = inspect(bind(setup))
    assert data['status'] == 'needs_reconciliation' and data['repair_history']['job_status'] == 'UNKNOWN'
    assert data['repair_history']['active_job'] is None
    store.put_sr_task('unknown', params, session_id=sid, status='FAILED')
    raster(scene / 'PAN_old_2.tif')
    data = inspect(bind(setup))
    assert data['status'] == 'needs_reconciliation'
    assert data['repair_history']['backup_present'] and not data['repair_history']['receipt_verified']
    assert data['execution']['next_action'] == 'reconcile_repair_history'


def test_a_matching_receipt_is_verified_and_a_changed_output_invalidates_it(setup):
    store, sid, scene, pan, nosr = setup
    params = run_sr.repair_request({'lq_path': scene.as_posix(), 'repair': True})
    config = scene.parent / 'job.xml'
    config.write_text(run_sr.build_config_xml(params), encoding='utf-8')
    debug = scene / 'Debug'
    debug.mkdir()
    backup = debug.parent / 'PAN_old_latest.tif'
    shutil.copyfile(pan, backup)
    receipt = debug / ('_SRREPAIR_' + hashlib.sha256(config.read_bytes()).hexdigest() + '.json')
    receipt.write_text(json.dumps({
        'mode': 'pan-nosr-v1', 'output': str(pan), 'backup': str(backup), 'nosr': str(nosr),
        'output_signature': repair_sr.signature(pan), 'backup_signature': repair_sr.signature(backup),
        'nosr_signature': repair_sr.signature(nosr), 'width': 32, 'height': 24}), encoding='utf-8')
    (debug / 'PAN_SRLOG.txt').write_text('Run finished.\n', encoding='utf-8')
    verdict = verify_sr_run.check_contract(str(config), 0)
    assert verdict.ok, verdict.reasons
    verify_sr_run.write_exit_code_file(verdict, 112, 0)
    store.put_sr_task('complete', params, session_id=sid, status='COMPLETED', job_id=112,
                      config_xml=str(config))
    data = inspect(bind(setup))
    assert data['status'] == 'blocked' and data['repair_history']['receipt_verified']
    assert data['repair_history']['review_status'] is None
    raster(pan, 40, 24)
    data = inspect(bind(setup))
    assert data['status'] == 'needs_reconciliation' and not data['repair_history']['receipt_verified']


def test_read_only_inspection_does_not_reserve_scene(setup):
    store, sid, scene, _, _ = setup
    store.create_batch_goal(title='QC', request_key='qc', content_sha256='hash',
        checkpoint={'pipeline': 'inspection', 'mode': 'production'}, session_id=sid,
        items=[{'item_id': 'qc', 'ordinal': 1, 'name': scene.name, 'status': 'PENDING',
                'checkpoint': {'scene_ref': scene.as_posix()}}])
    assert inspect(bind(setup))['status'] == 'ready_for_plan'


@pytest.mark.parametrize('state,decision', [('AWAITING_REVIEW', 'pending'), ('REVIEW_REJECTED', 'rejected'),
                                             ('BLOCKED', 'pending')])
def test_scene_item_review_is_scoped_to_its_session(setup, state, decision):
    store, sid, scene, _, _ = setup
    goal = store.create_batch_goal(title='isolated', request_key='test', content_sha256='hash',
        checkpoint={'workflow': 'batch', 'mode': 'production'}, session_id=sid,
        items=[{'item_id': 'i1', 'ordinal': 1, 'name': scene.name, 'status': 'PENDING',
                'checkpoint': {'scene_ref': scene.as_posix(), 'quality_review_id': 'review1'}}])
    db = store._db()
    db.execute("UPDATE agent_goal_steps SET status=? WHERE goal_id=? AND item_id='i1'",
               (state, goal['goal_id']))
    db.execute('INSERT INTO batch_quality_reviews VALUES (?,?,?,?,?,?,?,?,?,?)',
               ('review1', goal['goal_id'], 'i1', '112', '{}', '[]', decision, 1, 1, 1))
    db.commit()
    data = inspect(bind(setup))
    assert data['status'] == 'ready_for_plan'
    assert data['repair_history']['review_status'] == decision
    other = inspect(bind(setup, session_id=store.create_session()))
    assert other['repair_history']['review_status'] is None
    assert 'goal_id' not in other['repair_history']


def test_current_session_active_batch_supplies_a_queryable_goal(setup):
    store, sid, scene, _, _ = setup
    goal = store.create_batch_goal(title='active', request_key='active', content_sha256='hash',
        checkpoint={'workflow': 'batch', 'mode': 'production'}, session_id=sid,
        items=[{'item_id': 'i1', 'ordinal': 1, 'name': scene.name, 'status': 'PENDING',
                'checkpoint': {'scene_ref': scene.as_posix()}}])
    data = inspect(bind(setup))
    assert data['execution']['next_action'] == 'query_existing_repair'
    assert data['repair_history']['goal_id'] == goal['goal_id']


def test_existing_plan_is_reported_without_mutation(setup):
    store, sid, scene, pan, _ = setup
    mask = raster(scene / 'PAN_mask.tif', dtype=np.uint8)
    plan = repair_application.prepare_repair(store, session_id=sid, current=current(pan),
        scope='current', mode='production', mask_policy='existing')
    assert plan['status'] == 'READY', plan.get('blocking')
    data = inspect(bind(setup))
    assert data['mask']['frozen_plan']
    assert data['execution']['next_action'] == 'query_existing_plan'
    assert data['repair_history']['plan']['plan_id'] == plan['plan_id']
    raster(mask, 31, 24, dtype=np.uint8)
    data = inspect(bind(setup))
    assert not data['mask']['frozen_plan']
    assert data['execution']['next_action'] == 'prepare_repair'


def test_demo_item_does_not_block_production_planning(setup):
    store, sid, scene, _, _ = setup
    store.create_batch_goal(title='isolated demo', request_key='demo', content_sha256='hash',
        checkpoint={'workflow': 'batch', 'mode': 'demo'}, session_id=sid,
        items=[{'item_id': 'i1', 'ordinal': 1, 'name': scene.name, 'status': 'PENDING',
                'checkpoint': {'scene_ref': scene.as_posix()}}])
    data = inspect(bind(setup))
    assert data['status'] == 'ready_for_plan'
    assert 'goal_id' not in data['repair_history']
