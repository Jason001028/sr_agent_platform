from contextlib import nullcontext
import json
from types import SimpleNamespace

import pytest

from backend.api.platform import _project_message
from backend.services.viewer_context import bind_registry, validate_snapshot
from backend.tools import build_builtin_registry, fine_tune


def snapshot(revision='rev'):
    return validate_snapshot({'version': 1, 'current': {'scene_id': 'pan', 'source_revision': revision},
                              'fine_tune_region': {'center': [32, 33], 'viewport': [0, 0, 64, 64]}})


def test_tool_invocations_require_bound_viewer_context_and_reject_path():
    registry = bind_registry(build_builtin_registry(), None, store=object())
    for name in fine_tune.BOUND_NAMES:
        assert not registry.invoke(name, {})['ok']
        assert not registry.invoke(name, {'path': '/elsewhere/PAN.tif'})['ok']
    assert 'fine_tune_region' not in validate_snapshot({'version': 1, 'fine_tune_region': {
        'center': [True, 2], 'viewport': [0, 0, 10, 10]}})


@pytest.fixture
def bound(monkeypatch):
    read_order = []
    binding = SimpleNamespace(body='verified-pan')
    monkeypatch.setattr(fine_tune.paths, 'scene_id_to_abs', lambda scene_id, root: scene_id)
    monkeypatch.setattr(fine_tune.tune, 'published_body', lambda source: binding.body)
    monkeypatch.setattr(fine_tune, 'source_revision', lambda _: 'rev')
    monkeypatch.setattr(fine_tune.tune, 'read_state', lambda _: {})
    monkeypatch.setattr(fine_tune.tune, 'bind', lambda *_: binding)

    def region(actual, center, polygon, viewport):
        assert actual is binding
        assert (center, polygon, viewport) == ((32, 33), None, (0, 0, 64, 64))
        return True

    def writer(*_args, **_kwargs):
        pytest.fail('An Agent draft must not publish TIFF')

    monkeypatch.setattr(fine_tune.tune, 'region_eligible', region)
    monkeypatch.setattr(fine_tune.tune, 'transact', writer)
    monkeypatch.setattr(fine_tune.tune, 'raster', lambda _: nullcontext('pan'))
    monkeypatch.setattr(fine_tune.tune, 'properties', lambda _: {'bits': 12})
    monkeypatch.setattr(fine_tune.tune, 'assert_binding', lambda _: None)
    monkeypatch.setattr(fine_tune.repair_auto_tune, 'load_samples', lambda *_: ([], {}, 'nosr', 'signature', 0))
    monkeypatch.setattr(fine_tune.repair_auto_tune, 'score_samples', lambda samples, params, checkpoint: {
        'recommended': {'brightness': 18, 'contrast': -6, 'sharpness': 3}, 'improved': True, 'windows': 5})
    monkeypatch.setattr(fine_tune.repair_auto_tune, 'verify_samples', lambda *_: None)

    def raster(fn):
        read_order.append('raster')
        return fn()

    def score(fn):
        read_order.append('score')
        return fn()

    def registry(revision='rev'):
        return bind_registry(build_builtin_registry(), snapshot(revision), store=object(), raster_runner=raster,
                             score_runner=score)

    return registry, read_order


def test_manual_draft_checks_bit_depth_and_sends_bound_region(bound):
    registry, _ = bound
    assert not registry('old').invoke('prepare_sr_fine_tune', {'brightness': 20})['ok']
    assert not registry().invoke('prepare_sr_fine_tune', {'brightness': 4096})['ok']
    result = registry().invoke('prepare_sr_fine_tune', {'brightness': 17, 'sharpness': -20})
    assert result['ok']
    assert result['data']['params'] == {'brightness': 17, 'contrast': 0, 'sharpness': -20}
    assert result['data']['region']['center'] == (32, 33)
    assert 'token' not in result['data']


def test_auto_tune_scores_off_the_raster_worker_then_checks_revisions(bound):
    registry, order = bound
    result = registry().invoke('auto_tune_sr_result', {})
    assert result['ok']
    assert result['data']['params'] == {'brightness': 18, 'contrast': -6, 'sharpness': 3}
    assert result['data']['kind'] == 'sr_fine_tune_draft.v1'
    assert order == ['raster', 'score', 'raster']


def test_auto_tune_rejects_pan_replaced_during_scoring(bound, monkeypatch):
    registry, _ = bound
    revisions = iter(('rev', 'rev', 'replaced'))
    monkeypatch.setattr(fine_tune, 'source_revision', lambda _: next(revisions))
    result = registry().invoke('auto_tune_sr_result', {})
    assert not result['ok']
    assert '版本已变化' in result['error']


@pytest.mark.parametrize('name', sorted(fine_tune.BOUND_NAMES))
def test_chat_history_recovers_actionable_fine_tune_result(name, bound):
    registry, _ = bound
    result = registry().invoke(name, {})
    wire = {'role': 'tool', 'tool_call_id': 'tc', 'content': json.dumps(result)}
    message = _project_message(1, wire, {'tc': name})
    assert message['ok']
    assert message['data']['region']['viewport'] == [0, 0, 64, 64]
    assert message['data']['revision'] == 'rev'
