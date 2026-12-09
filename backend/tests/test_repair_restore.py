"""Restore-repair: archive the SR body, put the backup back, write a receipt."""
import json
import tempfile
import unittest
from pathlib import Path

from SR_code.variants import repair_sr
from backend.services import repair_restore


def make_scene(root: Path) -> tuple[Path, Path, Path]:
    scene = root / "JXGF07A03_TEST_20260101000000_200500001_101_0001_001_L1_PAN"
    scene.mkdir()
    (scene / (scene.name + "_meta.xml")).write_text(
        "<Meta><SolarAzimuth></SolarAzimuth></Meta>", encoding="utf-8")
    body = scene / "PAN.tif"
    body.write_bytes(b"sr-product-pixels")
    backup = scene / "PAN_old_latest.tif"
    backup.write_bytes(b"pre-repair")
    return scene, body, backup


def write_receipt(scene: Path, body: Path, backup: Path) -> Path:
    debug = scene / "Debug"
    debug.mkdir()
    receipt = debug / "_SRREPAIR_test.json"
    receipt.write_text(json.dumps({
        "mode": repair_sr.MODE,
        "output": body.as_posix(),
        "backup": backup.as_posix(),
        "output_signature": repair_sr.signature(body),
        "backup_signature": repair_sr.signature(backup),
    }), encoding="utf-8")
    return receipt


class RepairRestoreTests(unittest.TestCase):
    def test_existing_mtfc_is_not_claimed_by_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, _, _ = make_scene(Path(tmp))
            meta = scene / (scene.name + "_meta.xml")
            meta.write_text("<Meta><ProcessInfo><MtfCompensation>YES</MtfCompensation>"
                            "</ProcessInfo></Meta>", encoding="utf-8")
            self.assertIsNone(repair_sr.prepare_mtfc(scene))

    def test_metadata_changed_after_repair_blocks_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, body, backup = make_scene(Path(tmp))
            receipt = write_receipt(scene, body, backup)
            _, updated, mtfc = repair_sr.prepare_mtfc(scene)
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            receipt.write_text(json.dumps({**payload, "mtfc": mtfc}), encoding="utf-8")
            meta = scene / (scene.name + "_meta.xml")
            meta.write_bytes(updated + b"\n")
            with self.assertRaises(repair_restore.RestoreError):
                repair_restore.restore_scene(scene)
            self.assertEqual(meta.read_bytes(), updated + b"\n")
            self.assertEqual(body.read_bytes(), b"sr-product-pixels")
            self.assertTrue(backup.exists())

    def test_restore_archives_product_and_puts_backup_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, body, backup = make_scene(Path(tmp))
            write_receipt(scene, body, backup)
            state = repair_restore.inspect_scene(scene)
            self.assertTrue(state["available"])
            self.assertEqual(state["body"], "PAN.tif")
            self.assertEqual(state["backup"], "PAN_old_latest.tif")

            revision_before = state["revision"]
            result = repair_restore.restore_scene(scene, expected_revision=revision_before)

            self.assertTrue(result["archive"].startswith("PAN_rejected_"))
            self.assertEqual(body.read_bytes(), b"pre-repair")
            self.assertEqual((scene / result["archive"]).read_bytes(), b"sr-product-pixels")
            self.assertFalse(backup.exists())
            receipt = scene / "Debug" / result["receipt"]
            self.assertTrue(receipt.is_file())
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], repair_restore.RESTORE_VERSION)
            self.assertEqual(payload["archive"], result["archive"])
            self.assertEqual(payload["revision_before"], revision_before)
            self.assertNotEqual(payload["revision_after"], revision_before)
            self.assertFalse(repair_restore.inspect_scene(scene)["available"])

    def test_without_receipt_or_with_changed_backup_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, body, backup = make_scene(Path(tmp))
            self.assertFalse(repair_restore.inspect_scene(scene)["available"])
            write_receipt(scene, body, backup)
            backup.write_bytes(b"pre-repair-plus-noise")
            self.assertFalse(repair_restore.inspect_scene(scene)["available"])

    def test_stale_viewer_revision_is_rejected_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, body, backup = make_scene(Path(tmp))
            write_receipt(scene, body, backup)
            with self.assertRaises(repair_restore.RestoreError):
                repair_restore.restore_scene(scene, expected_revision="stale-revision")
            self.assertEqual(body.read_bytes(), b"sr-product-pixels")
            self.assertTrue(backup.exists())

    def test_restore_refuses_an_unowned_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, body, backup = make_scene(Path(tmp))
            debug = scene / "Debug"
            debug.mkdir()
            (debug / "_SRREPAIR_other.json").write_text(json.dumps({
                "mode": repair_sr.MODE,
                "output": (scene / "OTHER.tif").as_posix(),
                "backup": backup.as_posix(),
                "backup_signature": repair_sr.signature(backup),
            }), encoding="utf-8")
            self.assertFalse(repair_restore.inspect_scene(scene)["available"])


if __name__ == "__main__":
    unittest.main()
