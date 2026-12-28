import json
import pytest
from backend.services.viewer_context import validate_snapshot, bind_registry, project_messages
from backend.tools.contract import ToolRegistry
from backend.agent.loop import run_loop
from backend.config import Config
from backend.services.store import Store


def snap(name='A.tif'):
    return validate_snapshot({'version': 1, 'current': {'id': 1, 'name': name, 'width': 100, 'height': 200},
                              'displayed': [], 'selected_ids': []}, 0)


def test_baseline_missing_state():
    # Reproduce the architectural cause: old user text contains no image identity.
    old = [{'role': 'user', 'content': '请给出本图像信息'}]
    assert 'A.tif' not in json.dumps(old)
    assert not bind_registry(ToolRegistry(), None).invoke('get_current_image_info')['ok']


def test_smart_summary_is_message_frozen_and_contains_no_raster():
    value=validate_snapshot({'version':1,'current':{'id':1,'name':'PAN'},'differences':{
        'method':'smart','source':'source-roi','completed':True,'algorithm_version':'experimental',
        'mask_availability':{'cloud':'unverified','water':'unverified','shadow':'unverified'},
        'regions':[{'id':'candidate-1','bbox':[10,20,30,40],'refined':True,
                    'evidence':{'classification':'blur_candidate','review_status':'pending-human-review'}}]}})
    first=bind_registry(ToolRegistry(),value)
    value['differences']['regions'].clear()
    data=first.invoke('get_current_image_info')['data']
    assert len(data['differences']['regions'])==1
    assert 'differenceMap' not in json.dumps(data)
    assert not bind_registry(ToolRegistry(),None).invoke('get_current_image_info')['ok']


def test_regions_roi_masks_and_session_bound_batch_are_observed_without_file_authority():
    from unittest.mock import Mock
    value = validate_snapshot({'version': 1, 'current': {'id': 1, 'name': 'PAN', 'image_key': 'known'},
        'roi': {'coordinate_space': 'source_pixels', 'bbox': [1, 2, 5, 6]},
        'masks': {'image_id': 1, 'count': 4, 'editing': True},
        'differences': {'selected_ids': ['r1', 'r2', 'r3'], 'regions': [
            {'id': f'r{i}', 'bbox': [i, 2, 3, 4], 'mean_diff': .4} for i in range(1, 4)]},
        'batch_goal': {'goal_id': 'b1', 'status': 'FAKE_SUCCESS'}})
    store = Mock()
    store.get_goal.return_value = {'kind':'batch','session_id':'s1'}
    store.list_goal_items.return_value = []
    store.batch_snapshot.return_value = {'goal': {'goal_id': 'b1', 'session_id': 's1', 'status': 'RUNNING', 'phase': 'VERIFYING'},
                                        'counts': {'submitted': 3, 'verified': 1}}
    registry = bind_registry(ToolRegistry(), value, store=store, session_id='s1')
    value['differences']['selected_ids'].clear()
    data = registry.invoke('get_current_image_info')['data']
    assert len(data['differences']['selected_ids']) == 3
    assert data['masks']['count'] == 4 and data['roi']['bbox'] == [1, 2, 5, 6]
    assert 'batch_goal' not in data
    workspace = registry.invoke('get_repair_workspace')['data']
    assert workspace['batch']['status'] == 'RUNNING'
    assert workspace['batch']['counts']['verified'] == 1
    assert not registry.invoke('get_current_image_info', {'path': '/production'})['ok']
    other = bind_registry(ToolRegistry(), value, store=store, session_id='another')
    assert other.invoke('get_repair_workspace')['data']['batch']['available'] is False


def test_observation_limits_and_batch_progress_cannot_be_forged():
    value = validate_snapshot({'version': 1, 'batch_goal': {'goal_id': 'b', 'counts': {'verified': 999}}})
    assert value['batch_goal'] == {'goal_id': 'b'}
    for v in ({'points': [0] * 129}, {'score': float('nan')}, {'raw': 'x' * 65000}):
        with pytest.raises(ValueError):
            validate_snapshot({'version': 1, 'differences': v})


def test_frozen_binding_and_read_only_schema():
    value = snap()
    registry = bind_registry(ToolRegistry(), value)
    value['current']['name'] = 'B.tif'
    assert registry.invoke('get_current_image_info')['data']['image']['name'] == 'A.tif'
    assert not registry.invoke('get_current_image_info', {'path': '/etc/passwd'})['ok']
    assert bind_registry(ToolRegistry(), snap('B.tif')).invoke('get_current_image_info')['data']['image']['name'] == 'B.tif'


@pytest.mark.parametrize('value', [[], {'version': 2}, {'version': 1, 'current': []},
                                  {'version': 1, 'displayed': {}}, {'version': 1, 'current': {'name': []}}])
def test_bad_snapshot(value):
    with pytest.raises(ValueError):
        validate_snapshot(value)


def test_attachment_count_is_server_owned_and_projection_is_pure():
    value = snap()
    value['attachment_count'] = 99
    assert validate_snapshot(value, 0)['attachment_count'] == 0
    messages = [{'role': 'system', 'content': 'base'}, {'role': 'user', 'content': '本图', 'viewer_snapshot': value}]
    wire = project_messages(messages)
    assert 'viewer_snapshot' not in wire[1]
    assert messages[1]['content'] == '本图'
    assert 'A.tif' in wire[1]['content'][-1]['text']


def test_nosr_guidance_uses_latest_message_and_needs_no_attachment():
    value = validate_snapshot({'version': 1, 'current': {'id': 1, 'name': 'GF07_NOSR.tif', 'stage': 'nosr'},
                               'agent_repair_settings': {'inspection_only': True}}, 0)
    messages = [{'role': 'system', 'content': 'base'},
                {'role': 'user', 'content': '请质检并修复', 'viewer_snapshot': value}]
    wire = project_messages(messages)
    policy = wire[0]['content']
    observed = json.loads(wire[1]['content'][-1]['text'].split('\n', 1)[1])
    assert observed['repair_context']['current']['stage'] == 'nosr'
    assert 'NOSR 参考影像' in policy and '视觉证据不足' not in policy
    assert 'prepare_repair' not in policy and 'auto_tune_sr_result' not in policy
    messages.append({'role': 'user', 'content': '微调', 'viewer_snapshot': snap('PAN.tif')})
    assert 'auto_tune_sr_result' in project_messages(messages)[0]['content']


def test_loop_persistence_switch_and_resume(tmp_path):
    store = Store(tmp_path / 'test.db')
    sid = store.create_session()
    cfg = Config(llm_base_url='http://localhost/v1', llm_api_key='test', llm_model='fake', llm_max_tokens=64, llm_temperature=0, llm_timeout=5)
    for name in ['A.tif', 'B.tif']:
        calls = []
        def chat(messages, tools):
            calls.append(1)
            assert 'viewer_snapshot' not in messages[-1]
            if len(calls) == 1:
                assert name in messages[-1]['content'][-1]['text']
                return {'finish_reason': 'tool_calls', 'content': '', 'tool_calls': [{'id': 'c', 'name': 'get_current_image_info', 'arguments': '{}'}]}
            data = json.loads(messages[-1]['content'])
            assert 'image' in data.get('data', data), data
            assert data.get('data', data)['image']['name'] == name
            assert data.get('data', data)['attachment_count'] == 0
            return {'finish_reason': 'stop', 'content': name, 'tool_calls': []}
        result = run_loop(cfg, '请给出本图像信息', chat=chat, store=store, session_id=sid, resume=True, viewer_snapshot=snap(name))
        assert result['ok'] and result['answer'] == name, result
    users = [m for m in store.get_messages(sid) if m['role'] == 'user']
    assert [m['viewer_snapshot']['current']['name'] for m in users] == ['A.tif', 'B.tif']
    # Crash continuation must bind the latest durable user, with no fresh UI read.
    result = run_loop(cfg, None, chat=lambda messages, tools: {'finish_reason': 'stop', 'content': 'continued', 'tool_calls': []},
                      store=store, session_id=sid, resume=True)
    assert result['ok']


def workspace(*items, **extra):
    return {'version': 1, 'workspace': {
        'version': extra.pop('version', 0),
        'items': [{'scene_id': i, 'name': n} for i, n in items],
        **extra}}


def test_workspace_validation_normalizes_and_bounds():
    value = validate_snapshot(workspace(
        ('a', 'A'), ('a', '重复'), ('', '空 id'), (None, '没有 id'),
        total=6, local_only=2), 0)
    w = value['workspace']
    assert w['items'] == [{'scene_id': 'a', 'name': 'A'}]
    assert w['total'] == 6
    assert w['local_only'] == 2
    assert w['truncated'] is True      # total 6 > 实际留下 1 条


def test_resource_budget_trim_is_not_reported_as_scene_truncation(monkeypatch):
    """本地资源身份被预算裁掉 ≠ 场景候选被丢；只有后者才拦修复计划。"""
    # Exercise trimming explicitly, independent of deployment budget changes.
    monkeypatch.setattr('backend.services.viewer_context.WORKSPACE_MAX_BYTES', 24000)
    items = [(f'~scene-{n}', f'S{n}') for n in range(20)]
    resources = [{'id': n, 'name': 'L' * 300, 'image_key': 'k' * 140,
                  'source_revision': 'r' * 64, 'width': 100, 'height': 100}
                 for n in range(200)]
    w = validate_snapshot(workspace(*items, resources=resources,
                                    total=20, local_only=200), 0)['workspace']
    assert len(w['items']) == 20
    assert w['truncated'] is False
    assert w['resources_truncated'] is True


def test_workspace_rejects_bad_container_but_skips_bad_items():
    for bad in ['x', {'version': -1, 'items': []}, {'items': []},
                {'version': True, 'items': []}, {'version': 1, 'items': {}}]:
        with pytest.raises(ValueError):
            validate_snapshot({'version': 1, 'workspace': bad})
    # 单条坏项是不可信 UI 数据，跳过即可，不该把整条消息打成 400
    value = validate_snapshot({'version': 1, 'workspace': {
        'version': 0, 'items': ['nope', {'name': '没有 id'}, {'scene_id': 'ok', 'name': 3}]}}, 0)
    assert value['workspace']['items'] == [{'scene_id': 'ok', 'name': ''}]


def test_workspace_is_a_tool_scope_not_model_observation():
    """工作区几百条 opaque id 不透传给模型；它是工具的执行范围。"""
    value = validate_snapshot({**workspace(('SECRET-ID', 's'))}, 0)
    wire = project_messages([{'role': 'system', 'content': 'base'},
                             {'role': 'user', 'content': 'hi', 'viewer_snapshot': value}])
    assert 'SECRET-ID' not in json.dumps(wire, ensure_ascii=False)
    observed = json.loads(wire[1]['content'][-1]['text'].split('\n',1)[1])
    assert 'workspace' not in observed
    assert observed['repair_context']['workspace_empty'] is False


def test_binding_scopes_search_scenes_to_the_workspace(monkeypatch, tmp_path):
    from backend.tools import build_builtin_registry
    monkeypatch.delenv('SR_SCENES_ROOT', raising=False)
    # 指向不存在的库：不去读开发机上真实的隐藏集合
    monkeypatch.setenv('SR_AGENT_DB', str(tmp_path / 'no-such.db'))
    registry = bind_registry(build_builtin_registry(),
                            validate_snapshot(workspace(('bad-id', '坏图')), 0))
    data = registry.invoke('search_scenes')['data']
    assert data['scope'] == 'workspace'
    assert data['scope_reason'] is None
    assert data['count'] == 0
    assert data['unresolved_count'] == 1


def test_bound_hidden_set_is_read_live_not_frozen(monkeypatch, tmp_path):
    """工作区随消息冻结，隐藏集合不冻结：对话进行中隐藏/恢复要立刻生效。"""
    from backend.api.paths import scene_id_abs
    from backend.services import scene_search as svc
    from backend.tests import allowed_roots_env
    from backend.tests.test_search_scenes import write_scene
    from backend.tools import build_builtin_registry

    root = tmp_path / 'scenes'
    root.mkdir()
    a = write_scene(root, 'GF07A03_PMS01_20260722125045')
    for key, value in allowed_roots_env(root).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('SR_SCENES_ROOT', str(root))
    store = Store(str(tmp_path / 'db.sqlite'))
    try:
        registry = bind_registry(
            build_builtin_registry(),
            validate_snapshot(workspace((scene_id_abs(a), 'A')), 0), store=store)
        assert registry.invoke('search_scenes')['data']['count'] == 1
        store.hide_scenes([{'scene_dir': svc.dir_key(a.parent), 'name': a.parent.name}])
        assert registry.invoke('search_scenes')['data']['count'] == 0
        store.restore_hidden_scenes()
        assert registry.invoke('search_scenes')['data']['count'] == 1
    finally:
        store.close()


def test_binding_leaves_foreign_tools_named_search_scenes_alone():
    """测试/插件注册的同名工具不认识工作区参数，绑定不该把它换成内置那份。"""
    from backend.tools.contract import Tool, ok
    calls = []

    def fake(**params):
        calls.append(params)
        return ok({'source': 'fake', 'count': 0, 'results': []})

    registry = ToolRegistry()
    registry.register(Tool('search_scenes', '假检索', {}, fake))
    bound = bind_registry(registry, snap())
    assert bound.invoke('search_scenes')['ok']
    assert calls == [{}]
