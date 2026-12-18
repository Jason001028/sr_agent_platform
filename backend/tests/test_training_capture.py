import hashlib
import base64
import io
import json

import numpy as np
import pytest
from PIL import Image

from backend.agent.loop import run_loop
from backend.services import training_capture as capture
from backend.services.store import Store
from backend.tests.test_agent_loop import cfg


def test_offline_after_cleanup(tmp_path, monkeypatch):
    root = tmp_path / 'archive'
    monkeypatch.setenv('SR_TRAINING_DIR', str(root))
    source = tmp_path / 'source.jpg'
    Image.new('RGB', (8, 8), 'red').save(source)
    raw = source.read_bytes()
    monkeypatch.setattr('backend.services.chat_images.image_path', lambda *_: source)
    url = '/api/chat/sessions/s/images/' + 'a' * 32 + '.jpg'
    seen = []

    async def request(config, wire, tools, **kwargs):
        seen.append((wire, tools))
        if len(seen) == 1:
            return dict(content=None, finish_reason='tool_calls',
                        tool_calls=[dict(id='c1', name='fix_bad_lines', arguments='{}')])
        return dict(content='ok', finish_reason='stop', tool_calls=[], reasoning_content='private')

    monkeypatch.setattr('backend.agent.async_transport.request', request)
    store = Store(str(tmp_path / 'chat.db'))
    try:
        result = run_loop(cfg(), [dict(type='image_url', image_url=dict(url=url))], store=store)
    finally:
        store.close()
    source.unlink()
    episode = capture.load_episode(root, result['run_id'])
    assert episode['tool_results'][0]['tool_call_id'] == 'c1'
    steps = episode['steps']
    assert len(steps) == 2
    assert [(s['messages'], s['tools']) for s in steps] == seen
    assert steps[0]['assistant']['tool_calls'][0]['id'] == 'c1'
    assert steps[1]['assistant'] == dict(role='assistant', content='ok')
    assert base64.b64encode(raw).decode() in json.dumps(steps)
    asset = root / 'assets' / hashlib.sha256(raw).hexdigest()
    asset.write_bytes(b'corrupt')
    with pytest.raises(ValueError, match='checksum'):
        capture.load_episode(root, result['run_id'])


def test_sensitive_or_missing_input(tmp_path):
    episode = capture.Episode(tmp_path, 'run', 'sid', 'model')
    episode.record(1, 'agent', [dict(role='tool', content='{"token":"sensitive"}')],
                   [], dict(content='ok'), None)
    episode.finish('succeeded')
    assert all(b'sensitive' not in f.read_bytes() for f in tmp_path.rglob('*') if f.is_file())
    with pytest.raises(ValueError, match='redacted'):
        capture.load_episode(tmp_path, 'run')


def test_failed_archive_does_not_break_chat(tmp_path, monkeypatch):
    blocked = tmp_path / 'file'
    blocked.touch()
    monkeypatch.setenv('SR_TRAINING_DIR', str(blocked))
    store = Store(str(tmp_path / 'chat.db'))
    try:
        result = run_loop(cfg(), 'test', store=store, chat=lambda *_: dict(content='ok', finish_reason='stop', tool_calls=[]))
        assert result['answer'] == 'ok'
    finally:
        store.close()


def test_repair_windows(tmp_path, monkeypatch):
    monkeypatch.setenv('SR_TRAINING_DIR', str(tmp_path))
    before = np.arange(12, dtype=np.uint16).reshape(3, 4)
    flags = np.ones_like(before, dtype=np.uint8)
    capture.capture_repair(dict(id='v1', task_id='task', action='apply'),
                           lambda: [([0, 0, 4, 3], before, before + 1)], flags)
    record = json.loads((tmp_path / 'repairs/v1.json').read_bytes())
    for key, expected in [('before', before), ('after', before + 1), ('flags', flags)]:
        data = capture.read_asset(tmp_path, record['windows'][0][key])
        assert np.array_equal(np.load(io.BytesIO(data), allow_pickle=False), expected)


def test_long_context_and_missing_image(tmp_path):
    episode = capture.Episode(tmp_path, 'long', 'sid', 'model')
    messages = [dict(role='tool', content='x' * 64000)]
    out = dict(content='ok', finish_reason='stop')
    episode.record(1, 'agent', messages, [], out, None)
    episode.finish('succeeded')
    assert capture.load_episode(tmp_path, 'long')['steps'][0]['messages'] == messages
    episode = capture.Episode(tmp_path, 'missing', 'sid', 'model')
    episode.record(1, 'agent', [dict(role='user', content='[截图不可用：文件已丢失]')], [], out, None)
    episode.finish('succeeded')
    with pytest.raises(ValueError, match='missing_image'):
        capture.load_episode(tmp_path, 'missing')


def test_batch_serials(tmp_path, monkeypatch):
    root = tmp_path / 'trajectory'
    monkeypatch.setenv('SR_TRAINING_DIR', str(root))
    root = root / 'batches'
    a = 'JXGF07D03_PMS_20260622052600_200516571_101_0006_001_L1'
    b = 'GF06A03_PMS_20260622052600_200516572_101_0007_001_L1_PAN'
    cp = dict(scene_ref=f'/data/{a}_PAN', target_image=dict(path=f'/data/{a}_PAN/PAN.tif'),
              land_constraint=dict(sources=dict(mss=dict(path=f'/data/{a}_MSS/MSS.tif'))))
    items = [dict(status='PENDING', checkpoint=cp),
             dict(status='MASK_READY', checkpoint=dict(scene_ref='/data/' + b)),
             dict(status='SKIPPED', checkpoint=dict(scene_ref='/data/GF01_ignored_PAN'))]
    capture.capture_batch('goal1', items)
    capture.capture_batch('goal1', items)
    assert (root / 'goal1.txt').read_text(encoding='utf8') == (
        f'[GF06A03]\n{b}\n\n[JXGF07D03]\n{a}_MSS\n{a}_PAN\n')


def test_batch_disabled(monkeypatch):
    monkeypatch.delenv('SR_TRAINING_DIR', raising=False)
    monkeypatch.setattr(capture, '_write', lambda *_: pytest.fail('unexpected write'))
    capture.capture_batch('g', [dict(status='PENDING', checkpoint=dict(scene_ref='/GF01_scene_PAN'))])


def archived(root, result):
    episode = capture.Episode(root, 'run', 's', 'm')
    episode.record(1, 'agent', [dict(role='user', content='test')], [], dict(content='ok', finish_reason='stop'), None)
    episode.tool_result(1, 'id', 'tool', result)
    episode.finish('succeeded')
    return episode.folder


@pytest.mark.parametrize('key', ['token', 'accessToken', 'refreshToken', 'x-api-key'])
def test_last_tool_redacted(tmp_path, key):
    folder = archived(tmp_path, {key: 'private'})
    assert b'private' not in (folder / 'tool-1.json').read_bytes()
    with pytest.raises(ValueError, match='redacted'):
        capture.load_episode(tmp_path, 'run')


@pytest.mark.parametrize('name', ['1.json', 'tool-1.json', 'episode.json'])
def test_valid_json_modified(tmp_path, name):
    path = archived(tmp_path, {}) / name
    path.write_bytes(json.dumps(dict(json.loads(path.read_bytes()), extra=True)).encode())
    with pytest.raises(ValueError, match='checksum'):
        capture.load_episode(tmp_path, 'run')


@pytest.mark.parametrize('key,value', [('calls', -1), ('calls', True), ('tool_count', -1),
                                       ('tool_count', False), ('schema_version', 3)])
def test_invalid_manifest(tmp_path, key, value):
    folder = archived(tmp_path, {})
    path = folder / 'episode.json'
    meta = json.loads(path.read_bytes())
    meta[key] = value
    path.write_bytes(json.dumps(meta).encode())
    (folder / 'episode.sha256').write_bytes(hashlib.sha256(path.read_bytes()).hexdigest().encode())
    with pytest.raises(ValueError):
        capture.load_episode(tmp_path, 'run')


def test_multi_window_archive_and_undo(tmp_path, monkeypatch):
    monkeypatch.setenv('SR_TRAINING_DIR', str(tmp_path))
    before = np.arange(8, dtype=np.uint16).reshape(2, 4)
    for action in ('apply', 'undo'):
        def windows():
            for x in (0, 2):
                pixels = before[:, x:x+2]
                yield [x, 0, 2, 2], pixels + int(action == 'undo'), pixels + int(action == 'apply')
        capture.capture_repair(dict(id=action, action=action), windows)
    apply, undo = [json.loads((tmp_path / 'repairs' / name).read_bytes())['windows']
                   for name in ('apply.json', 'undo.json')]
    assert len(apply) == len(undo) == 2
    for a, b in zip(apply, undo):
        assert a['box'] == b['box']
        assert a['before'] == b['after'] and a['after'] == b['before']


def test_legacy_requires_opt_in(tmp_path):
    folder = capture.Episode(tmp_path, 'run', 's', 'm').folder
    folder.mkdir(parents=True)
    (folder / 'episode.json').write_bytes(json.dumps(dict(schema_version=1, calls=1, tool_count=0,
                                                         failed=False, run_id='run')).encode())
    (folder / '1.json').write_bytes(b'{"issues":[],"messages":[],"tools":[]}')
    with pytest.raises(ValueError, match='legacy'):
        capture.load_episode(tmp_path, 'run')
    assert capture.load_episode(tmp_path, 'run', allow_legacy=True)['schema_version'] == 1


def test_reuse_history(tmp_path):
    episode = capture.Episode(tmp_path, 'run', 's', 'm')
    messages = [dict(role='user', content='test')]
    for turn in (1, 2):
        episode.record(turn, 'agent', messages, [], dict(content='ok', finish_reason='stop'), None)
    episode.finish('succeeded')
    assert len(list((tmp_path / 'assets').iterdir())) == 2
    assert len(capture.load_episode(tmp_path, 'run')['steps']) == 2
