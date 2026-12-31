"""Repair orchestration tests use real TIFF bytes and a bounded fake GDAL API.

GPU inference and real GDAL behavior need intranet acceptance.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import numpy as np
import tifffile

from SR_code.variants import repair_sr as repair
from SR_code.variants import verify_sr_run as verifier
from backend.services.run_sr import build_config_xml, build_batch_script, repair_request, task_fingerprint
from backend.tests.test_scene_resolve import ResolveBase
from backend.tests.test_preview_jpg import make_strip_tif


class Raster:
    def __init__(self, path):
        self.pixels = tifffile.memmap(path)
        self.RasterYSize, self.RasterXSize = self.pixels.shape
        self.RasterCount = 1
        self.DataType = 1 if self.pixels.dtype == np.uint8 else 2

    def GetRasterBand(self, _):
        return self

    def GetMetadata(self, _):
        return {}

    def GetNoDataValue(self):
        with tifffile.TiffFile(self.pixels.filename) as tif:
            tag = tif.pages[0].tags.get(42113)
            return float(tag.value) if tag else None

    def GetMaskFlags(self):
        return 2 if Path(self.pixels.filename + '.msk').is_file() else 1

    def GetMaskBand(self):
        return Raster(self.pixels.filename + '.msk')

    def GetBlockSize(self):
        return self.RasterXSize, 1

    def ReadAsArray(self, x, y, w, h):
        return np.array(self.pixels[y:y+h, x:x+w])

    def WriteArray(self, pixels, x=0, y=0):
        h, w = pixels.shape
        self.pixels[y:y+h, x:x+w] = pixels

    def FlushCache(self):
        self.pixels.flush()


class FakeGdal:
    GA_Update = 1
    GA_ReadOnly = 0
    GDT_Byte = 1
    GDT_UInt16 = 2
    GMF_ALL_VALID = 1

    def Open(self, path, _=0):
        return Raster(path)

    def GetDriverByName(self, _):
        return self

    def Create(self, path, width, height, bands, dtype, options=None):
        tifffile.imwrite(path, np.zeros((height, width), dtype=np.uint8 if dtype == 1 else np.uint16))
        return Raster(path)

    def Translate(self, path, source, width, height, **kwargs):
        source = source if isinstance(source, Raster) else Raster(source)
        rows = np.minimum(np.arange(height) * source.RasterYSize // height, source.RasterYSize - 1)
        cols = np.minimum(np.arange(width) * source.RasterXSize // width, source.RasterXSize - 1)
        tifffile.imwrite(path, np.array(source.pixels[np.ix_(rows, cols)]))
        return Raster(path)


class TestPanRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.scene = Path(self.tmp.name) / 'A_B_20261009120519_200544503_101_0017_001_L1_PAN'
        self.scene.mkdir()
        self.pan = self.scene / 'PAN.tif'
        self.nosr = self.scene / (self.scene.name + '_NOSR.tif')
        self.mask = self.scene / 'PAN_mask.tif'
        tifffile.imwrite(self.pan, np.full((8, 8), 77, dtype=np.uint16))
        tifffile.imwrite(self.nosr, np.full((4, 4), 12, dtype=np.uint16))
        mask = np.zeros((8, 8), dtype=np.uint8)
        mask[3, 3] = 255
        tifffile.imwrite(self.mask, mask)
        self.meta = self.scene / (self.scene.name + '_meta.xml')
        self.meta.write_text('<meta><SolarAzimuth/></meta>', encoding='utf-8')
        self.opt = Path(self.tmp.name) / 'options.yml'
        self.opt.write_text('tiftype: .tif\nscale: 2\n', encoding='utf-8')
        self.config = Path(self.tmp.name) / 'config.xml'
        self.params = repair_request({'lq_path': str(self.scene), 'mask_path': str(self.mask),
                                      'suffix': '260318', 'sr_scale': 2, 'options_yml': str(self.opt)})
        self.config.write_text(build_config_xml(self.params), encoding='utf-8')
        self.gdal = FakeGdal()
        self.patch = patch.dict('sys.modules', {'verify_sr_run': verifier})
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def inference(self, argv, size=(8, 8)):
        self.assertIn('--infer', argv)
        config = ET.parse(argv[-1]).getroot()
        private = Path(config.findtext('DatarootLQ'))
        self.assertNotEqual(private, self.scene)
        np.testing.assert_array_equal(tifffile.imread(private / 'PAN.tif'), tifffile.imread(self.nosr))
        mapped = tifffile.imread(config.findtext('MaskPath'))
        self.assertEqual(mapped.shape, (4, 4))
        self.assertEqual(mapped[1, 1], 255)  # A single PAN pixel survives reduction.
        self.assertIsNone(config.find('RepairMode'))
        self.assertIsNone(config.find('RepairBrightnessDN'))
        self.assertIsNone(config.find('RepairSharpnessPct'))
        self.assertIsNone(config.find('RepairContrastPct'))
        tifffile.imwrite(private / 'PAN_260318.tif', np.full(size, 99, dtype=np.uint16))
        debug = private / 'Debug'
        debug.mkdir()
        (debug / 'PAN_SRLOG.txt').write_text('Run finished.\n')

    def run_repair(self, execute=None):
        return repair.run(self.config, 'unused-inference.py', gdal=self.gdal, execute=execute or self.inference)

    def test_compensation_config_affects_only_publication_and_is_recorded(self):
        self.config.write_text(build_config_xml({**self.params, 'repair_brightness_dn': 29,
                                                'repair_sharpness_pct': 40, 'repair_contrast_pct': -50}),
                               encoding='utf-8')
        dest = self.scene / "row"
        with patch.dict(os.environ, SR_REPAIR_ROW_DIR=str(dest)):
            receipt = self.run_repair()
        row, = dest.glob("*/*.svg")
        self.assertEqual(len(ET.parse(row).findall("{http://www.w3.org/2000/svg}image")), 6)
        self.assertIn("Changed  1 px", row.read_text(encoding="utf8"))
        expected = np.full((8, 8), 77, dtype=np.uint16)
        expected[3, 3] = 128
        np.testing.assert_array_equal(tifffile.imread(self.pan), expected)
        intermediate, = self.scene.glob('Debug/.repair-*/*/PAN_260318.tif')
        np.testing.assert_array_equal(tifffile.imread(intermediate), np.full((8, 8), 99, dtype=np.uint16))
        self.assertEqual(receipt['repair_brightness_dn'], 29)
        self.assertEqual(receipt['repair_sharpness_pct'], 40)
        self.assertEqual(receipt['repair_contrast_pct'], -50)
        self.assertEqual(json.loads(repair.receipt_path(self.config).read_text()), receipt)
        log = self.scene / 'Debug/PAN_SRLOG.txt'
        self.assertIn('RepairBrightnessDN=29 clipped_low=0 clipped_high=0', log.read_text())

    def test_legacy_config_without_brightness_has_zero_effect(self):
        tree = ET.parse(self.config)
        tree.getroot().remove(tree.getroot().find('RepairBrightnessDN'))
        tree.write(self.config)
        self.assertEqual(self.run_repair()['repair_brightness_dn'], 0)
        expected = np.full((8, 8), 77, dtype=np.uint16)
        expected[3, 3] = 99
        np.testing.assert_array_equal(tifffile.imread(self.pan), expected)

    def test_mask_only_model_background_unchanged_and_exact_file_size(self):
        old = self.pan.read_bytes()
        original = self.nosr.read_bytes()
        original_stat = self.nosr.stat()
        metadata = self.meta.read_bytes()
        receipt = self.run_repair()
        got = tifffile.imread(self.pan)
        expected = np.full((8, 8), 77, dtype=np.uint16)
        expected[3, 3] = 99
        np.testing.assert_array_equal(got, expected)
        self.assertEqual(self.pan.stat().st_size, len(old))
        self.assertEqual((self.scene / 'PAN_old_latest.tif').read_bytes(), old)
        self.assertEqual(self.nosr.read_bytes(), original)
        self.assertEqual(self.nosr.stat().st_ctime_ns, original_stat.st_ctime_ns)
        self.assertEqual(self.nosr.stat().st_nlink, original_stat.st_nlink)
        self.assertEqual(self.meta.read_bytes(), metadata)
        self.assertFalse((self.scene / 'PAN_260318.tif').exists())
        verdict = verifier.check_contract(str(self.config), 0)
        self.assertTrue(verdict.ok, verdict.reason_text)
        self.assertEqual(Path(verdict.output), self.pan)
        from backend.services.goal_worker import sr_contract
        checked = sr_contract({'params': {'repair': True}, 'config_xml': str(self.config), 'job_id': 42},
                              {'exit_code': '0'})
        self.assertTrue(checked['ok'], checked['reasons'])
        self.assertEqual(receipt['width'], 8)
        with self.pan.open('ab') as stream:
            stream.write(b'tamper')
        self.assertFalse(verifier.check_contract(str(self.config), 0).ok)

    def test_composition_reads_pan_only_at_selected_windows_and_verifies_the_whole_candidate(self):
        width = 2050
        model = self.scene / 'model.tif'
        candidate = self.scene / 'candidate.tif'
        tifffile.imwrite(self.pan, np.full((4, width), 77, dtype=np.uint16))
        tifffile.imwrite(model, np.full((4, width), 99, dtype=np.uint16))
        mask = np.zeros((4, width), dtype=np.uint8)
        mask[1, 1025] = 255
        tifffile.imwrite(self.mask, mask)
        pan_reads = []
        read = Raster.ReadAsArray

        def track_read(raster, x, y, w, h):
            if Path(raster.pixels.filename) == self.pan:
                pan_reads.append((x, y, w, h))
            return read(raster, x, y, w, h)

        with patch.object(Raster, 'ReadAsArray', track_read):
            repair.compose(self.gdal, self.pan, self.nosr, self.mask, model, candidate, self.scene)
        self.assertEqual(pan_reads, [(1024, 0, 1024, 4), (0, 0, width, 4)])
        expected = tifffile.imread(self.pan)
        expected[1, 1025] = 99
        np.testing.assert_array_equal(tifffile.imread(candidate), expected)

        write = Raster.WriteArray

        def corrupt_empty_window(raster, pixels, x=0, y=0):
            write(raster, pixels, x, y)
            raster.pixels[0, -1] = 42

        with patch.object(Raster, 'WriteArray', corrupt_empty_window):
            with self.assertRaisesRegex(ValueError, 'outside the publication mask'):
                repair.compose(self.gdal, self.pan, self.nosr, self.mask, model, candidate, self.scene)

    def test_exact_2x_reduction_batches_rows_without_losing_single_pixels(self):
        pixels = np.zeros((258, 6), dtype=np.uint8)
        for y, x in ((0, 0), (127, 1), (128, 2), (255, 3), (257, 5)):
            pixels[y, x] = 255
        tifffile.imwrite(self.mask, pixels)
        output = self.scene / 'reduced.tif'
        read = Raster.ReadAsArray
        windows = []

        def track(raster, x, y, w, h):
            windows.append((x, y, w, h))
            return read(raster, x, y, w, h)

        with patch.object(Raster, 'ReadAsArray', track):
            repair.reduce_mask(self.gdal, self.mask, output, 3, 129, constrained=True)
        self.assertEqual(windows, [(0, 0, 6, 128), (0, 128, 6, 128), (0, 256, 6, 2)])
        expected = np.any(pixels.reshape(129, 2, 3, 2), axis=(1, 3)).astype(np.uint8) * 255
        np.testing.assert_array_equal(tifffile.imread(output), expected)

        pixels[-1, -1] = 7
        tifffile.imwrite(self.mask, pixels)
        repair.reduce_mask(self.gdal, self.mask, output, 3, 129)
        np.testing.assert_array_equal(tifffile.imread(output), expected)
        with self.assertRaisesRegex(ValueError, 'binary 0/255'):
            repair.reduce_mask(self.gdal, self.mask, output, 3, 129, constrained=True)

    def test_odd_mask_size_keeps_conservative_fractional_coverage(self):
        pixels = np.zeros((5, 7), dtype=np.uint8)
        pixels[2, 2] = 255
        tifffile.imwrite(self.mask, pixels)
        output = self.scene / 'reduced.tif'
        repair.reduce_mask(self.gdal, self.mask, output, 3, 2, constrained=True)
        np.testing.assert_array_equal(tifffile.imread(output), [[255, 255, 0], [255, 255, 0]])

    def test_windowed_inference_matches_dense_crop_at_image_edges_and_tile_seam(self):
        # Two SR windows meet at x=4 after removing the left wrap.
        windows = ((slice(0, 6), slice(0, 6)), (slice(0, 6), slice(6, 12)))
        tiles = (np.arange(36).reshape(6, 6), 100 + np.arange(36).reshape(6, 6))
        selected = ((0, 0), (1, 3), (1, 4), (3, 7))
        mask = np.zeros((8, 8), dtype=np.uint8)
        for y, x in selected:
            mask[y, x] = 255
        tifffile.imwrite(self.mask, mask)
        self.config.write_text(build_config_xml(repair_request({
            'lq_path': str(self.scene), 'mask_path': str(self.mask),
            'suffix': '260318', 'sr_scale': 2, 'options_yml': str(self.opt),
        })), encoding='utf-8')

        dense = np.zeros((12, 12), dtype=np.uint16)
        for window, tile in zip(windows, tiles):
            dense[window] = tile
        dense_model = np.clip(dense[2:10, 2:10], 20, 110)
        expected = tifffile.imread(self.pan)
        expected[mask != 0] = dense_model[mask != 0]

        def infer(argv, *, complete):
            config = ET.parse(argv[-1]).getroot()
            private = Path(config.findtext('DatarootLQ'))
            self.assertEqual(argv[argv.index('--pan-size') + 1:][:2], ['8', '8'])
            writer = repair.WindowOutput(self.gdal, private / 'PAN_260318.tif', 8, 8, 2, 2, (20, 110))
            count = 2 if complete else 1
            for window, tile in list(zip(windows, tiles))[:count]:
                writer[window] = tile
            writer.finish(count)
            (private / 'Debug').mkdir()
            (private / 'Debug' / 'PAN_SRLOG.txt').write_text('Run finished.\n')

        with self.assertRaisesRegex(ValueError, 'do not cover the publication mask'):
            self.run_repair(lambda argv: infer(argv, complete=False))
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())
        receipt = self.run_repair(lambda argv: infer(argv, complete=True))
        np.testing.assert_array_equal(tifffile.imread(self.pan), expected)
        self.assertEqual(receipt['width'], 8)
        self.assertTrue(verifier.check_contract(str(self.config), 0).ok)

    def test_pre_staged_nosr_drives_inference_without_copying_or_linking_the_original(self):
        from backend.services.spatial_identity import resource_identity

        staged = Path(self.tmp.name) / 'staged-nosr.tif'
        staged.write_bytes(self.nosr.read_bytes())
        self.params['nosr_stage'] = {
            'path': staged.as_posix(), 'signature': repair.signature(staged),
            'source_signature': repair.signature(self.nosr),
            'source_ctime_ns': self.nosr.stat().st_ctime_ns,
        }
        self.assertEqual(task_fingerprint(self.params), task_fingerprint({
            k: v for k, v in self.params.items() if k != 'nosr_stage'}))
        self.config.write_text(build_config_xml(self.params), encoding='utf-8')
        identity = resource_identity(self.nosr)

        def infer(argv):
            cfg = ET.parse(argv[-1]).getroot()
            private = Path(cfg.findtext('DatarootLQ'))
            self.assertTrue((private / 'PAN.tif').samefile(staged))
            self.assertFalse((private / 'PAN.tif').samefile(self.nosr))
            self.assertIsNone(cfg.find('RepairNOSRStage'))
            self.inference(argv)

        # The only remaining copies are metadata and the existing PAN compositor.
        copyfile = repair.shutil.copyfile
        def guard_copy(source, destination, *args, **kwargs):
            self.assertNotEqual(Path(source), self.nosr)
            return copyfile(source, destination, *args, **kwargs)

        with patch.object(repair.shutil, 'copyfile', side_effect=guard_copy):
            receipt = self.run_repair(infer)
        self.assertEqual(resource_identity(self.nosr), identity)
        self.assertEqual(Path(receipt['nosr']), self.nosr)
        self.assertEqual(staged.stat().st_nlink, 1)
        self.assertTrue(verifier.check_contract(str(self.config), 0).ok)

    def test_changed_staged_nosr_blocks_before_inference(self):
        staged = Path(self.tmp.name) / 'staged-nosr.tif'
        staged.write_bytes(self.nosr.read_bytes())
        self.params['nosr_stage'] = {
            'path': staged.as_posix(), 'signature': repair.signature(staged),
            'source_signature': repair.signature(self.nosr),
            'source_ctime_ns': self.nosr.stat().st_ctime_ns,
        }
        self.config.write_text(build_config_xml(self.params), encoding='utf-8')
        with staged.open('ab') as stream:
            stream.write(b'changed')
        execute = Mock()
        with self.assertRaisesRegex(ValueError, 'Staged NOSR'):
            self.run_repair(execute)
        execute.assert_not_called()
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_quality_binding_accepts_retained_legacy_nosr_hardlinks(self):
        from backend.services import batch_manifest, batch_mask, batch_quality

        target = batch_manifest._image(self.pan)
        reference = batch_manifest._image(self.nosr)
        work = self.scene / 'Debug' / '.repair-legacy'
        private = work / self.scene.name
        private.mkdir(parents=True)
        os.link(self.nosr, private / 'PAN.tif')
        os.link(self.nosr, private / (self.scene.name + '.tif'))
        (work / 'inference.xml').write_text(
            build_config_xml({'lq_path': private.as_posix()}), encoding='utf-8')
        if reference['image_key'] == batch_manifest._image(self.nosr)['image_key'] and os.name == 'nt':
            # Windows Python 3.11 reports creation time as ctime. Model the
            # Linux hard-link side effect on the frozen key on this platform.
            reference['image_key'] += '-before-link'
        self.assertNotEqual(reference['image_key'], batch_manifest._image(self.nosr)['image_key'])
        self.run_repair()
        task = {'job_id': 34, 'fingerprint': 'repair-fingerprint',
                'params': self.params, 'config_xml': str(self.config)}
        item = {'external_job_id': 34, 'checkpoint': {
            'target_image': target, 'reference_image': reference,
            'mask': {'path': str(self.mask), 'sha256': batch_mask._sha256(self.mask)},
            'detection': {'candidates': [{'candidate_id': 'roi'}]},
            'sr_fingerprint': task['fingerprint'], 'quality_review_id': 'review',
        }}
        verdict = verifier.check_contract(str(self.config), 0)
        self.assertTrue(verdict.ok, verdict.reason_text)
        verification = {'layers': {'contract': {'status': 'passed'},
                                   'artifacts': {'status': 'passed', 'path': verdict.output}}}
        with patch.object(batch_manifest, 'artifact_root', return_value=Path(self.tmp.name)), \
                patch.object(batch_quality, 'ensure_allowed'):
            binding = batch_quality.make_binding(item, task, verification)
            self.assertEqual(binding['frozen_nosr_image_key'], reference['image_key'])
            self.assertNotEqual(binding['nosr']['image_key'], reference['image_key'])
            store = Mock()
            store.get_goal_item.return_value = item
            review = {'goal_id': 'goal', 'item_id': 'item', 'review_id': 'review', 'binding': binding}
            self.assertIs(batch_quality.validate_current(store, review, contract=False), item)

            # Replacing NOSR with equal bytes and restoring mtime still changes
            # the inode and invalidates both original and pending bindings.
            replacement = self.nosr.with_suffix('.replacement')
            replacement.write_bytes(self.nosr.read_bytes())
            stat = self.nosr.stat()
            os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            os.replace(replacement, self.nosr)
            with self.assertRaisesRegex(batch_quality.ReviewConflict, 'NOSR 源版本已改变'):
                batch_quality.make_binding(item, task, verification)
            with self.assertRaisesRegex(batch_quality.ReviewConflict, 'nosr 已替换'):
                batch_quality.validate_current(store, review, contract=False)

    def test_missing_nosr_never_reads_pan_as_input(self):
        old = self.pan.read_bytes()
        self.nosr.unlink()
        with self.assertRaisesRegex(ValueError, 'Missing repair input'):
            self.run_repair()
        self.assertEqual(self.pan.read_bytes(), old)

    def test_missing_mask_fails_preflight_without_publishing(self):
        old = self.pan.read_bytes()
        self.mask.unlink()
        with self.assertRaisesRegex(ValueError, 'Missing repair input'):
            self.run_repair(lambda _: self.fail('inference must not run'))
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_model_output_within_ten_percent_is_resampled_onto_body(self):
        # SC 场景的 NOSR 不必是整数倍：实测 30831/15730 ≈ 1.96，而 SRScale=2
        # 会给出 2 倍。2% 的偏差要重采样到本体网格，而不是直接失败。
        work = Path(self.tmp.name) / 'compose'
        work.mkdir()
        pan, nosr = work / 'pan.tif', work / 'nosr.tif'
        mask, model = work / 'mask.tif', work / 'model.tif'
        dest = work / 'dest.tif'
        before = np.arange(10000, dtype=np.uint16).reshape(100, 100)
        tifffile.imwrite(pan, before)
        tifffile.imwrite(nosr, np.zeros((50, 50), dtype=np.uint16))
        selection = np.zeros((100, 100), dtype=np.uint8)
        selection[60, 60] = 255
        tifffile.imwrite(mask, selection)
        tifffile.imwrite(model, np.full((102, 102), 99, dtype=np.uint16))
        repair.compose(self.gdal, pan, nosr, mask, model, dest, work)
        got = tifffile.imread(dest)
        self.assertEqual(got.shape, (100, 100))
        self.assertEqual(got[60, 60], 99)
        np.testing.assert_array_equal(got[selection == 0], before[selection == 0])
        self.assertEqual(os.path.getsize(dest), os.path.getsize(pan))

    def test_publication_preserves_empty_mask_and_clipped_shoreline_with_nodata(self):
        work = Path(self.tmp.name) / 'coast'
        work.mkdir()
        mask, model, dest = (work / name for name in ('mask.tif', 'model.tif', 'result.tif'))
        before = np.arange(64, dtype=np.uint16).reshape(8, 8) + 300
        before[3, 2] = 65535
        tifffile.imwrite(self.pan, before, extratags=[(42113, 's', 0, '65535', False)])
        tifffile.imwrite(model, np.full(before.shape, 999, dtype=np.uint16))
        candidate = np.zeros(before.shape, dtype=bool)
        candidate[1:7, 1:7] = True
        shore_and_water = np.indices(before.shape)[1] >= 4
        for selected in (np.zeros_like(candidate), candidate, candidate & ~shore_and_water):
            tifffile.imwrite(mask, selected.astype(np.uint8) * 255)
            repair.compose(self.gdal, self.pan, self.nosr, mask, model, dest, work)
            allowed = selected & (before != 65535)
            np.testing.assert_array_equal(tifffile.imread(dest), np.where(allowed, 999, before))
            with tifffile.TiffFile(dest) as tif:
                self.assertEqual(tif.pages[0].tags[42113].value, '65535')

    def test_model_output_grossly_off_body_grid_is_refused(self):
        work = Path(self.tmp.name) / 'compose_bad'
        work.mkdir()
        pan, nosr = work / 'pan.tif', work / 'nosr.tif'
        mask, model = work / 'mask.tif', work / 'model.tif'
        tifffile.imwrite(pan, np.zeros((100, 100), dtype=np.uint16))
        tifffile.imwrite(nosr, np.zeros((50, 50), dtype=np.uint16))
        tifffile.imwrite(mask, np.zeros((100, 100), dtype=np.uint8))
        tifffile.imwrite(model, np.full((200, 200), 99, dtype=np.uint16))
        with self.assertRaisesRegex(ValueError, 'off the body grid'):
            repair.compose(self.gdal, pan, nosr, mask, model,
                           work / 'dest.tif', work)

    def test_brightness_clips_both_ends_and_preserves_excluded_pixels(self):
        model, dest = (self.scene / name for name in ('model.tif', 'candidate.tif'))
        before = np.full((8, 8), 300, dtype=np.uint16)
        before[3, 3] = 500
        tifffile.imwrite(self.pan, before, extratags=[(42113, 's', 0, '500', False)])
        selected = np.zeros(before.shape, dtype=np.uint8)
        selected[3, :4] = 255
        tifffile.imwrite(self.mask, selected)
        generated = np.full(before.shape, 100, dtype=np.uint16)
        generated[3, :3] = (5, 100, 65531)
        tifffile.imwrite(model, generated)
        for offset, row, low, high in ((29, (34, 129, 65535), 0, 1),
                                       (-29, (0, 71, 65502), 1, 0)):
            with self.subTest(offset=offset):
                stats = repair.compose(self.gdal, self.pan, self.nosr, self.mask, model,
                                       dest, self.scene, brightness_dn=offset)
                expected = before.copy()
                expected[3, :3] = row
                np.testing.assert_array_equal(tifffile.imread(dest), expected)
                self.assertEqual((stats['brightness_clipped_low'], stats['brightness_clipped_high']),
                                 (low, high))
        np.testing.assert_array_equal(tifffile.imread(model), generated)

    def test_brightness_nodata_conflict_rejects_publication(self):
        before = np.full((8, 8), 77, dtype=np.uint16)
        tifffile.imwrite(self.pan, before, extratags=[(42113, 's', 0, '128', False)])
        self.config.write_text(build_config_xml({**self.params, 'repair_brightness_dn': 29}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'compensation produced NoData'):
            self.run_repair()
        np.testing.assert_array_equal(tifffile.imread(self.pan), before)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_compensation_uses_the_same_pivot_and_sharpening_across_blocks(self):
        model, dest = (self.scene / name for name in ('model.tif', 'candidate.tif'))
        before = np.full((8, 8), 300, dtype=np.uint16)
        selected = np.zeros(before.shape, dtype=np.uint8)
        selected[3, 1:4] = 255
        generated = np.full(before.shape, 700, dtype=np.uint16)
        generated[3, 1:4] = (20, 40, 80)
        tifffile.imwrite(self.pan, before)
        tifffile.imwrite(self.mask, selected)
        tifffile.imwrite(model, generated)
        expected = before.copy()
        expected[3, 1:4] = (17, 54, 152)
        for block_width in (2, 8):
            with self.subTest(block_width=block_width), patch.object(repair, 'COMPOSE_WIDTH', block_width):
                stats = repair.compose(self.gdal, self.pan, self.nosr, self.mask, model, dest, self.scene,
                                       brightness_dn=25, sharpness_pct=50, contrast_pct=50)
                np.testing.assert_array_equal(tifffile.imread(dest), expected)
                self.assertEqual(stats['repair_sharpness_pct'], 50)
                self.assertEqual(stats['repair_contrast_pct'], 50)

    def test_skipped_inference_is_not_a_successful_pan_repair(self):
        old = self.pan.read_bytes()

        def skipped(argv):
            root = ET.parse(argv[-1]).getroot()
            debug = Path(root.findtext('DatarootLQ')) / 'Debug'
            debug.mkdir()
            (debug / 'PAN_SRLOG.txt').write_text('Run skipped: cloud limit\n')

        with self.assertRaisesRegex(ValueError, 'no verified repair'):
            self.run_repair(skipped)
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_existing_backup_is_preserved_without_running_inference(self):
        backup = self.scene / 'PAN_old_latest.tif'
        backup.write_bytes(b'keep existing backup')
        with self.assertRaisesRegex(ValueError, 'Backup exists'):
            self.run_repair(lambda _: self.fail('inference must not run'))
        self.assertEqual(backup.read_bytes(), b'keep existing backup')

    def test_legacy_backup_also_blocks_repair(self):
        legacy = self.scene / 'PAN_old_2.tif'
        legacy.write_bytes(b'legacy backup')
        with self.assertRaisesRegex(ValueError, 'Backup exists'):
            self.run_repair(lambda _: self.fail('inference must not run'))
        self.assertEqual(legacy.read_bytes(), b'legacy backup')
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_verifier_accepts_legacy_backup_receipt(self):
        """A repair queued before the rename writes PAN_old_2; verification after
        the upgrade must still accept the receipt's declared legacy path."""
        import json
        self.run_repair()
        canonical = self.scene / 'PAN_old_latest.tif'
        legacy = self.scene / 'PAN_old_2.tif'
        canonical.rename(legacy)
        receipt = repair.receipt_path(self.config)
        doc = json.loads(receipt.read_text(encoding='utf-8'))
        doc['backup'] = str(legacy)
        receipt.write_text(json.dumps(doc), encoding='utf-8')
        verdict = verifier.check_contract(str(self.config), 0)
        self.assertTrue(verdict.ok, verdict.reason_text)

    def test_wrong_model_dimensions_does_not_publish(self):
        old = self.pan.read_bytes()
        with self.assertRaisesRegex(ValueError, 'off the body grid'):
            self.run_repair(lambda argv: self.inference(argv, size=(16, 16)))
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_silent_inference_exit_is_not_success(self):
        old = self.pan.read_bytes()
        with self.assertRaisesRegex(ValueError, 'no verified repair'):
            self.run_repair(lambda _: None)
        self.assertEqual(self.pan.read_bytes(), old)

    def test_publish_failure_keeps_current_pan(self):
        old = self.pan.read_bytes()
        with patch.object(repair.os, 'replace', side_effect=OSError('publish denied')):
            with self.assertRaises(OSError):
                self.run_repair()
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_repair_plan_and_script_and_mask_revision(self):
        tree = ET.fromstring(build_config_xml(self.params))
        self.assertEqual(tree.findtext('RepairNOSR'), self.nosr.as_posix())
        script = build_batch_script(str(self.config), self.tmp.name, repair=True)
        self.assertIn('repair_sr.py', script)
        self.assertIn('--sr-script', script)
        before = task_fingerprint(self.params)
        os.utime(self.mask, ns=(self.mask.stat().st_atime_ns, self.mask.stat().st_mtime_ns + 10000000))
        after = repair_request({k: v for k, v in self.params.items() if k != 'repair_revision'})
        self.assertNotEqual(before, task_fingerprint(after))

    def test_queued_mask_change_is_rejected_before_inference(self):
        os.utime(self.mask, ns=(self.mask.stat().st_atime_ns, self.mask.stat().st_mtime_ns + 10000000))
        with self.assertRaisesRegex(ValueError, 'Queued repair input changed'):
            self.run_repair(lambda _: self.fail('must not run'))

    def _constrain(self):
        mss = Path(self.tmp.name) / 'mss.tif'
        mss.write_bytes(b'MSS')
        sources = {}
        for role, path in (('pan', self.pan), ('nosr', self.nosr), ('mss', mss), ('xml', self.meta)):
            stat = path.stat()
            sources[role] = {'path': str(path), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
        proof = {'version': 'land-constraint.v1', 'sources': sources,
                 'mask_sha256': hashlib.sha256(self.mask.read_bytes()).hexdigest()}
        tree = ET.parse(self.config)
        ET.SubElement(tree.getroot(), 'LandConstraint').text = json.dumps(proof)
        tree.write(self.config, encoding='utf-8')
        return proof

    def test_land_constraint_protects_pan_validity_and_is_bound_in_receipt(self):
        valid = np.full((8, 8), 255, dtype=np.uint8)
        valid[3, 3] = 0
        tifffile.imwrite(str(self.pan) + '.msk', valid)
        selection = tifffile.imread(self.mask)
        selection[2, 2] = 255
        tifffile.imwrite(self.mask, selection)
        self.config.write_text(build_config_xml(repair_request(
            {k: v for k, v in self.params.items() if k != 'repair_revision'})), encoding='utf-8')
        proof = self._constrain()
        receipt = self.run_repair()
        expected = np.full((8, 8), 77, dtype=np.uint16)
        expected[2, 2] = 99
        np.testing.assert_array_equal(tifffile.imread(self.pan), expected)
        self.assertEqual(receipt['land_constraint'], proof)

    def test_land_constraint_rechecks_mss_before_publishing(self):
        proof = self._constrain()
        old = self.pan.read_bytes()

        def changed(argv):
            self.inference(argv)
            Path(proof['sources']['mss']['path']).write_bytes(b'Replaced MSS')

        with self.assertRaisesRegex(ValueError, 'Land constraint source changed: mss'):
            self.run_repair(changed)
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_land_constraint_requires_exact_mask_bytes(self):
        self._constrain()
        stat = self.mask.stat()
        pixels = tifffile.memmap(self.mask)
        pixels[2, 2] = 255
        pixels.flush()
        del pixels
        os.utime(self.mask, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'Land constraint mask hash changed'):
            self.run_repair(lambda _: self.fail('must not run'))

    def test_model_process_cannot_publish_after_source_changes(self):
        old = self.pan.read_bytes()
        def changed(argv):
            self.inference(argv)
            os.utime(self.nosr, ns=(self.nosr.stat().st_atime_ns, self.nosr.stat().st_mtime_ns + 10000000))
        with self.assertRaisesRegex(ValueError, 'input changed during inference'):
            self.run_repair(changed)
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_empty_mask_is_rejected(self):
        tifffile.imwrite(self.mask, np.zeros((8, 8), dtype=np.uint8))
        self.params = repair_request({k: v for k, v in self.params.items() if k != 'repair_revision'})
        self.config.write_text(build_config_xml(self.params), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'mask is empty'):
            self.run_repair(lambda _: self.fail('must not run'))

    def test_swallowed_oom_in_inference_log_blocks_publication(self):
        # The bundle's test() keeps the previous tile's fake_H on RuntimeError,
        # so an OOM still exits 0 with a complete output file.
        old = self.pan.read_bytes()

        def oom(argv):
            config = ET.parse(argv[-1]).getroot()
            private = Path(config.findtext('DatarootLQ'))
            tifffile.imwrite(private / 'PAN_260318.tif', np.full((8, 8), 99, dtype=np.uint16))
            debug = private / 'Debug'
            debug.mkdir()
            (debug / 'PAN_SRLOG.txt').write_text(
                'RuntimeError: CUDA out of memory. Tried to allocate 1.15 GiB\n')

        with self.assertRaisesRegex(ValueError, 'reported errors'):
            self.run_repair(oom)
        self.assertEqual(self.pan.read_bytes(), old)
        self.assertFalse((self.scene / 'PAN_old_latest.tif').exists())

    def test_existing_pan_without_matching_receipt_never_passes_verifier(self):
        verdict = verifier.check_contract(str(self.config), 0)
        self.assertFalse(verdict.ok)


class TestPanRepairSceneApi(ResolveBase):
    def test_current_pan_nosr_and_backup_identity(self):
        d = self.make_scene(tif=False)
        make_strip_tif(d, 'PAN.tif', 80, 40)
        make_strip_tif(d, d.name + '_NOSR.tif', 40, 20)
        make_strip_tif(d, 'PAN_old_latest.tif', 80, 40)
        c = self.client()
        response = c.post('/api/scenes/resolve', json={'path': self.win_path(d)})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['resolved']['input_name'], 'PAN.tif')
        self.assertEqual((body['row']['W'], body['row']['H']), (80, 40))
        self.assertTrue(body['resolved']['mask_path'].endswith('/PAN_mask.tif'))
        siblings = c.get('/api/scenes/' + body['row']['id'] + '/siblings', params={'suffix': 'old'}).json()
        old = next(i for i in siblings['items'] if i['kind'] == 'product')
        nosr = next(i for i in siblings['items'] if i['kind'] == 'nosr')
        self.assertEqual(old['name'], 'PAN_old_latest.tif')
        self.assertEqual(nosr['name'], d.name + '_NOSR.tif')
        self.assertNotEqual(old['id'], body['row']['id'])

    def test_legacy_backup_still_surfaces_as_old(self):
        d = self.make_scene(tif=False)
        make_strip_tif(d, 'PAN.tif', 80, 40)
        make_strip_tif(d, d.name + '_NOSR.tif', 40, 20)
        make_strip_tif(d, 'PAN_old_2.tif', 80, 40)
        c = self.client()
        row = c.post('/api/scenes/resolve', json={'path': self.win_path(d)}).json()['row']
        old = next(i for i in c.get('/api/scenes/' + row['id'] + '/siblings',
                                    params={'suffix': 'old'}).json()['items']
                   if i['kind'] == 'product')
        self.assertEqual(old['name'], 'PAN_old_2.tif')

    def test_canonical_backup_preferred_over_legacy(self):
        d = self.make_scene(tif=False)
        make_strip_tif(d, 'PAN.tif', 80, 40)
        make_strip_tif(d, d.name + '_NOSR.tif', 40, 20)
        make_strip_tif(d, 'PAN_old_latest.tif', 80, 40)
        make_strip_tif(d, 'PAN_old_2.tif', 40, 20)
        c = self.client()
        row = c.post('/api/scenes/resolve', json={'path': self.win_path(d)}).json()['row']
        old = next(i for i in c.get('/api/scenes/' + row['id'] + '/siblings',
                                    params={'suffix': 'old'}).json()['items']
                   if i['kind'] == 'product')
        self.assertEqual(old['name'], 'PAN_old_latest.tif')
        self.assertEqual((old['W'], old['H']), (80, 40))


class TestScRepair(unittest.TestCase):
    """SC scenes carry the body under the scene name, not PAN.tif.

    Field case 2026-11-02: mask matched the SC body (30831x30948), while a
    stale PAN.tif of another size (18688x15800) sat next to it. The adapter
    compared the mask with PAN.tif and refused the repair.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.gdal = FakeGdal()
        self.patch = patch.dict('sys.modules', {'verify_sr_run': verifier})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.write_scene('A_B_20261009120519_200544503_101_0017_001_L1_PAN')

    def write_scene(self, name, nosr_name=None):
        self.scene = Path(self.tmp.name) / name
        self.scene.mkdir()
        self.body = self.scene / (self.scene.name + '.tif')
        self.nosr = self.scene / (nosr_name or self.scene.name + '_NOSR.tif')
        self.mask = self.scene / (self.scene.name + '_mask.tif')
        self.decoy = self.scene / 'PAN.tif'
        tifffile.imwrite(self.body, np.full((8, 8), 77, dtype=np.uint16))
        tifffile.imwrite(self.nosr, np.full((4, 4), 12, dtype=np.uint16))
        mask = np.zeros((8, 8), dtype=np.uint8)
        mask[3, 3] = 255
        tifffile.imwrite(self.mask, mask)
        tifffile.imwrite(self.decoy, np.full((6, 7), 5, dtype=np.uint16))
        self.meta = self.scene / (self.scene.name + '_meta.xml')
        # Production meta.xml nests the tag under ProductInfo; minidom
        # getElementsByTagName searches descendants, ElementTree findall does
        # not. Keep the nesting here so a regression fails this test.
        self.meta.write_text(
            '<meta><ProductInfo><SolarAzimuth>137.8424</SolarAzimuth>'
            '</ProductInfo></meta>', encoding='utf-8')
        self.opt = Path(self.tmp.name) / 'options.yml'
        self.opt.write_text('tiftype: .tif\nscale: 2\n', encoding='utf-8')
        self.config = Path(self.tmp.name) / 'config.xml'
        self.params = repair_request({'lq_path': str(self.scene), 'mask_path': str(self.mask),
                                      'suffix': '260318', 'sr_scale': 2,
                                      'options_yml': str(self.opt)})
        self.config.write_text(build_config_xml(self.params), encoding='utf-8')

    def inference(self, argv):
        self.assertIn('--infer', argv)
        config = ET.parse(argv[-1]).getroot()
        private = Path(config.findtext('DatarootLQ'))
        self.assertNotEqual(private, self.scene)
        np.testing.assert_array_equal(
            tifffile.imread(private / (self.scene.name + '.tif')),
            tifffile.imread(self.nosr))
        mapped = tifffile.imread(config.findtext('MaskPath'))
        self.assertEqual(mapped.shape, (4, 4))
        self.assertEqual(mapped[1, 1], 255)
        tifffile.imwrite(private / (self.scene.name + '_260318.tif'),
                         np.full((8, 8), 99, dtype=np.uint16))
        debug = private / 'Debug'
        debug.mkdir()
        (debug / (self.scene.name + '_SRLOG.txt')).write_text('Run finished.\n')

    def test_sc_body_is_repaired_and_decoy_pan_untouched(self):
        self.assert_repair_result()

    def test_kf_repair_adds_mtfc_in_process_info_and_restore_recovers_metadata(self):
        from backend.services import repair_restore
        self.write_scene('JL1KF02B03_PMS02_20260910124710_L1_PAN')
        original = (
            b'<Meta><ProductInfo><SolarAzimuth>137.8424</SolarAzimuth></ProductInfo>'
            b'<ProcessInfo>\r\n  <AbsCalibrationBias>0.75</AbsCalibrationBias>\r\n'
            b'  <GeometricCalibrationInfo />\r\n</ProcessInfo></Meta>'
        )
        self.meta.write_bytes(original)
        self.assert_repair_result()
        process = ET.parse(self.meta).getroot().find('ProcessInfo')
        self.assertEqual([child.tag for child in process],
                         ['AbsCalibrationBias', 'MtfCompensation', 'GeometricCalibrationInfo'])
        self.assertEqual(process.findtext('MtfCompensation'), 'NO')
        self.assertTrue(repair_restore.inspect_scene(self.scene)['mtfc_added'])
        self.assertTrue(repair_restore.restore_scene(self.scene)['mtfc_reverted'])
        self.assertEqual(self.meta.read_bytes(), original)
        self.assertFalse(repair_restore.inspect_scene(self.scene)['available'])

    def test_gf07_uses_pan_ori_from_submit_through_contract(self):
        self.write_scene('JXGF07B04_PMS_20261120110901_L1_PAN', 'PAN_ori.tif')
        # The SC-named raster is a different grid; repair must only touch PAN.tif.
        self.body, self.decoy = self.decoy, self.body
        tifffile.imwrite(self.body, np.full((8, 8), 77, dtype=np.uint16))
        tifffile.imwrite(self.decoy, np.full((6, 7), 5, dtype=np.uint16))
        root = ET.parse(self.config)
        self.assertEqual(root.findtext('RepairBody'), 'PAN.tif')
        self.assertEqual(root.findtext('RepairNOSR'), self.nosr.as_posix())
        self.assertEqual(self.params['repair_revision']['nosr'], repair.signature(self.nosr))
        tifffile.imwrite(self.mask, np.full((6, 7), 255, dtype=np.uint8))
        self.config.write_text(build_config_xml(repair_request(self.params)), encoding='utf-8')
        execute = Mock()
        with patch.object(repair.shutil, 'copyfile') as copy:
            with self.assertRaisesRegex(ValueError, 'Mask dimensions match neither body nor NOSR'):
                repair.run(self.config, 'unused-inference.py', gdal=self.gdal, execute=execute)
        copy.assert_not_called()
        execute.assert_not_called()
        mask = np.zeros((8, 8), dtype=np.uint8)
        mask[3, 3] = 255
        tifffile.imwrite(self.mask, mask)
        self.config.write_text(build_config_xml(repair_request(self.params)), encoding='utf-8')
        original = self.nosr.read_bytes()
        self.assert_repair_result()
        self.assertEqual(self.nosr.read_bytes(), original)
        self.assertEqual(ET.parse(self.meta).getroot().findtext('ProcessInfo/MtfCompensation'), 'NO')

    def test_pan_ori_alias_is_gf07_only_and_standard_name_has_priority(self):
        self.write_scene('GF07A03_PMS_20261120110901_L1_PAN', 'PAN_ori.tif')
        standard = self.scene / (self.scene.name + '_NOSR.tif')
        standard.write_bytes(self.nosr.read_bytes())
        self.assertEqual(ET.fromstring(build_config_xml(repair_request(self.params))).findtext('RepairNOSR'),
                         standard.as_posix())

        self.write_scene('GF06A03_PMS_20261120110901_L1_PAN', 'PAN_ori.tif')
        root = ET.parse(self.config)
        self.assertTrue(root.findtext('RepairNOSR').endswith('_NOSR.tif'))
        root.getroot().find('RepairNOSR').text = self.nosr.as_posix()
        root.write(self.config)
        with self.assertRaisesRegex(ValueError, 'same-scene _NOSR'):
            repair.run(self.config, 'unused-inference.py', gdal=self.gdal, execute=self.inference)

    def assert_repair_result(self):
        old = self.body.read_bytes()
        decoy = self.decoy.read_bytes()
        receipt = repair.run(self.config, 'unused-inference.py', gdal=self.gdal,
                             execute=self.inference)
        got = tifffile.imread(self.body)
        expected = np.full((8, 8), 77, dtype=np.uint16)
        expected[3, 3] = 99
        np.testing.assert_array_equal(got, expected)
        self.assertEqual(self.body.stat().st_size, len(old))
        backup = self.scene / (self.body.stem + '_old_latest.tif')
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(self.decoy.read_bytes(), decoy)
        verdict = verifier.check_contract(str(self.config), 0)
        self.assertTrue(verdict.ok, verdict.reason_text)
        self.assertEqual(Path(verdict.output), self.body)
        self.assertEqual(receipt['width'], 8)
