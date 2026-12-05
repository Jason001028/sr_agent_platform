"""Message-bound proposals for the existing SR fine-tune dialog."""
from dataclasses import replace

from backend.api import paths
from backend.pathguard import PathDeniedError
from backend.services import fine_tune as tune, repair_auto_tune
from backend.services.goal_lease import LeaseLost, current_lease
from backend.services.heavy_work import WorkCapacityError
from backend.services.preview_jpg import source_revision
from backend.services.raster_window import RasterUnavailable
from .contract import err, ok, tool

BOUND_NAMES = {'prepare_sr_fine_tune', 'auto_tune_sr_result'}
PARAMS = {
    'brightness': {'type': 'integer', 'minimum': -65535, 'maximum': 65535, 'default': 0,
                   'description': '本次亮度偏移，单位 DN。'},
    'sharpness': {'type': 'integer', 'minimum': -100, 'maximum': 100, 'default': 0,
                  'description': '细节调整百分比。负值柔化，正值锐化，0 保持原样。'},
    'contrast': {'type': 'integer', 'minimum': -100, 'maximum': 100, 'default': 0,
                 'description': '本次对比度调整，单位百分比。'},
}


@tool('prepare_sr_fine_tune',
      '为本条消息冻结的正式局部超分 PAN 准备微调，要求当前视野内有有效修复像元。'
      '已选 ROI 时以该 ROI 为范围，否则以原修复掩码为范围，超出单次上限时取靠近视野中心的掩码窗口。'
      '用户明确指定参数时填入三项整数，省略值为 0。返回微调草稿供用户在工作台预览、确认和应用，不写入影像。',
      {'type': 'object', 'properties': PARAMS, 'additionalProperties': False})
def prepare_sr_fine_tune(brightness=0, sharpness=0, contrast=0):
    return err('请从影像工作台对话发送请求，以绑定当前 PAN 和修复区域。')


@tool('auto_tune_sr_result',
      '按本条消息冻结的正式局部超分 PAN、视野与选区执行一键智能调参。'
      '已选 ROI 时以该 ROI 为范围，否则以原修复掩码为范围，超出单次上限时取靠近视野中心的掩码窗口。'
      '用已核验 NOSR 和原生 DN 样窗计算本次建议，返回可预览的微调草稿。没有稳定改善时保留零值。'
      '用户必须在 Viewer 点「应用本次微调」才能写入正式 PAN，参数仅用于本次微调。',
      {'type': 'object', 'properties': {}, 'additionalProperties': False})
def auto_tune_sr_result():
    return err('请从影像工作台对话发送请求，以绑定当前 PAN 和修复区域。')


def normalize_region(value):
    """Freeze only integer pixel coordinates from the Viewer observation."""
    def coordinates(values, length):
        return (tuple(values) if isinstance(values, (tuple, list)) and len(values) == length
                and all(type(v) is int and 0 <= v <= 2**31 - 1 for v in values) else None)

    if not isinstance(value, dict):
        return None
    center, viewport = coordinates(value.get('center'), 2), coordinates(value.get('viewport'), 4)
    if center is None or viewport is None:
        return None
    result = {'center': center, 'viewport': viewport}
    polygon = value.get('polygon')
    if polygon is not None:
        if not isinstance(polygon, (tuple, list)) or not 3 <= len(polygon) <= 512:
            return None
        points = [coordinates(point, 2) for point in polygon]
        if any(point is None for point in points):
            return None
        result['polygon'] = points
    return result


def bound_tool(item, *, snapshot, store, raster_runner=None, score_runner=None):
    auto = item.name == 'auto_tune_sr_result'
    image = (snapshot or {}).get('current') or {}
    region = normalize_region((snapshot or {}).get('fine_tune_region'))
    scene_id, revision = image.get('scene_id'), image.get('source_revision')

    def run(brightness=0, sharpness=0, contrast=0):
        if store is None or not isinstance(scene_id, str) or not scene_id or not isinstance(revision, str) or not revision or not region:
            return err('本条消息没有绑定有效 PAN 和当前视野，请在工作台打开局部超分成果后重试。')
        lease = current_lease.get()

        def checkpoint():
            if lease is not None and lease.stopped.is_set():
                raise LeaseLost('goal worker stopped')

        def assert_revision(body):
            if source_revision(body) != revision:
                raise tune.FineTuneConflict('当前 PAN 版本已变化，请刷新影像后重试')

        def resolve_binding():
            checkpoint()
            body = tune.published_body(paths.scene_id_to_abs(scene_id, paths.scenes_root()))
            assert_revision(body)
            state = tune.read_state(body)
            if state.get('pending'):
                raise tune.FineTuneConflict('当前 PAN 有待完成的微调事务，请稍后通过工作台核对状态')
            binding = tune.bind(store, body, state)
            assert_revision(binding.body)
            return binding

        def prepare(binding):
            checkpoint()
            center, polygon = region['center'], region.get('polygon')
            if not tune.region_eligible(binding, center, polygon, region['viewport']):
                raise tune.FineTuneConflict('当前视野没有可微调的修复像元，请移动视野或选择有效 ROI')
            if auto:
                return repair_auto_tune.load_samples(binding, center, polygon, checkpoint)
            with tune.raster(binding.body) as pan:
                upper = (1 << tune.properties(pan)['bits']) - 1
            if not -upper <= brightness <= upper:
                raise tune.FineTuneConflict(f'亮度超过当前影像的 DN 范围 ±{upper}')
            tune.assert_binding(binding)
            return None

        def read(fn):
            return raster_runner(fn) if raster_runner else fn()

        try:
            binding = resolve_binding()
            samples = read(lambda: prepare(binding))
            params = dict(brightness=brightness, sharpness=sharpness, contrast=contrast)
            result = {'kind': 'sr_fine_tune_draft.v1', 'scene_id': scene_id, 'revision': revision,
                      'region': region, 'params': params, 'mode': 'auto' if auto else 'manual'}
            if samples is not None:
                def score():
                    return repair_auto_tune.score_samples(samples, repair_auto_tune.NEUTRAL, checkpoint)

                feedback = score_runner(score) if score_runner else score()
                _, _, reference, reference_revision, _ = samples
                read(lambda: repair_auto_tune.verify_samples(binding, reference, reference_revision))
                result.update(params=feedback['recommended'], improved=feedback['improved'], windows=feedback['windows'])
            assert_revision(binding.body)
            checkpoint()
            return ok(result)
        except tune.FineTuneConflict as exc:
            return err(str(exc))
        except RasterUnavailable:
            return err('服务端原生 TIFF 读取不可用')
        except WorkCapacityError as exc:
            return err(str(exc.detail))
        except (PathDeniedError, OSError, ValueError):
            return err('无法核对当前 PAN、修复掩码或参考影像，请重新打开该景后重试')

    return replace(item, run=run, permissions=('scene:read',))
