"""Restore a repaired scene body from its pre-repair backup.

The repair adapter publishes into the scene's current body (``PAN.tif`` for RC /
GF07, ``<scene>.tif`` for SC) only after a validated candidate exists, and it
keeps the pre-repair body as ``<body stem>_old_latest.tif``.  This module owns
the reverse operation:

    inspect  → body + backup + repair receipt all agree
    restore  → archive the current SR body, put the backup back, write a receipt

The current SR body is first linked to ``<body stem>_rejected_<time>.tif`` so it
is never silently discarded.  The swap is two atomic filesystem operations on
the same directory; the body path is never missing in between.  A restore
receipt under ``Debug/`` records both identities.

A restore is a production write.  Callers must obtain a real user confirmation
(the Viewer's 「恢复现场」 dialog); the Agent tool only inspects.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Optional

import base64
import binascii
import hashlib
import json
import os
import secrets
import time
from pathlib import Path

from SR_code.variants import repair_sr
from backend.services import scene_search
from backend.services.preview_jpg import source_revision

RESTORE_VERSION = "pan-restore-v1"
REJECTED_MARK = "_rejected_"
_RECEIPT_GLOB = "_SRREPAIR_*.json"


class RestoreError(ValueError):
    """The scene cannot be restored, or the restore precondition changed."""


def _safe_name(value, scene: Path) -> Optional[str]:
    """Receipt paths are absolute; accept only this scene directory."""
    try:
        path = Path(value).resolve(strict=True)
    except (OSError, TypeError, ValueError):
        return None
    return path if path.parent == scene.resolve() else None


def _backup_paths(body: Path) -> tuple[Path, ...]:
    """Pre-repair bodies, newest name first; legacy ``_old_2`` is read-only."""
    return (body.parent / (body.stem + "_old_latest.tif"),
            body.parent / (body.stem + "_old_2.tif"))


def _receipt_match(scene: Path, body: Path, backup: Path):
    """Newest repair receipt that owns this exact body+backup pair."""
    debug = scene / "Debug"
    if not debug.is_dir():
        return None
    backup_sig = repair_sr.signature(backup)
    matches = []
    for path in debug.glob(_RECEIPT_GLOB):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            output = _safe_name(data.get("output"), scene)
            recorded = _safe_name(data.get("backup"), scene)
            if (data.get("mode") != repair_sr.MODE or output != body or recorded != backup
                    or data.get("backup_signature") != backup_sig):
                continue
            matches.append((path.stat().st_mtime_ns, path, data))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return max(matches, key=lambda row: row[0])[1:] if matches else None


def _archive_path(body: Path) -> Path:
    stem = body.stem + REJECTED_MARK + time.strftime("%Y%m%d%H%M%S")
    for attempt in range(100):
        suffix = "" if attempt == 0 else "_" + str(attempt)
        candidate = body.with_name(stem + suffix + body.suffix)
        if not candidate.exists():
            return candidate
    raise RestoreError("无法分配归档文件名，请稍后重试")


def _mtfc_rollback(scene: Path, receipt: dict):
    record = receipt.get("mtfc")
    if record is None:
        return None
    path = scene / (scene.name + "_meta.xml")
    try:
        if path.is_symlink():
            raise ValueError("symlinked metadata")
        current = path.read_bytes()
        original = base64.b64decode(record["original"], validate=True)
        if hashlib.sha256(current).hexdigest() == record["updated_sha256"]:
            return path, original, current
        if current == original:
            return None
    except (OSError, KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise RestoreError("无法核对 MTFC 元数据备份") from exc
    raise RestoreError("MTFC 元数据在修复后已变化，请核对后恢复")


def inspect_scene(scene) -> dict:
    """Read-only: can this scene's current body be restored?"""
    scene = Path(scene)
    try:
        body = scene_search.body_path(scene)
    except (OSError, ValueError):
        body = None
    if body is None:
        return {"available": False, "reason": "无法从场景 meta 判定当前本体"}
    if not body.is_file() or body.is_symlink():
        return {"available": False, "reason": "当前本体不存在或不是普通文件"}
    backup = next((path for path in _backup_paths(body) if path.is_file()), None)
    if backup is None:
        return {"available": False, "reason": "没有修复前备份，无需恢复"}
    if backup.is_symlink() or os.path.samefile(body, backup):
        return {"available": False, "reason": "备份指向当前本体，不能恢复"}
    match = _receipt_match(scene, body, backup)
    if match is None:
        return {"available": False, "reason": "修复回执缺失或与备份签名不一致"}
    receipt, data = match
    if (scene / "Debug" / "_SRREPAIR.lock").exists():
        return {"available": False, "reason": "场景仍有未完成的修复记录，请先核对"}
    try:
        mtfc_added = _mtfc_rollback(scene, data) is not None
    except RestoreError as exc:
        return {"available": False, "reason": str(exc)}
    return {"available": True, "body": body.name, "backup": backup.name,
            "receipt": receipt.name, "archive": _archive_path(body).name,
            "revision": source_revision(body), "mtfc_added": mtfc_added}


@contextmanager
def _scene_guard(scene: Path):
    """Exclusive with a running repair (same flock the adapter holds)."""
    debug = scene / "Debug"
    if os.name != "posix":
        yield
        return
    import fcntl

    guard = debug / ".sr-repair-guard"
    with guard.open("ab") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RestoreError("场景正在执行修复，请稍后重试") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _write_receipt(debug: Path, payload: dict) -> Path:
    name = "_SRRESTORE_" + time.strftime("%Y%m%dT%H%M%S") + "_" + secrets.token_hex(3) + ".json"
    target = debug / name
    temporary = debug / ("." + name + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    os.replace(str(temporary), str(target))
    return target


def restore_scene(scene, *, expected_revision: Optional[str] = None,
                  expected_receipt=None, frozen_signature=None, expected_archive=None) -> dict:
    """Archive the current body, restore the backup, and write a receipt."""
    scene = Path(scene)
    initial = inspect_scene(scene)
    if not initial.get("available"):
        raise RestoreError(initial.get("reason") or "当前影像不可恢复")
    body = scene_search.body_path(scene)
    backup = next((path for path in _backup_paths(body) if path.is_file()), None)
    if body is None or backup is None:
        raise RestoreError("当前影像不可恢复")

    with _scene_guard(scene):
        state = inspect_scene(scene)
        if not state.get("available"):
            raise RestoreError(state.get("reason") or "当前影像不可恢复")
        if expected_revision and state.get("revision") != expected_revision:
            raise RestoreError("Viewer 中的影像已过期，请刷新后重试")
        body = scene_search.body_path(scene)
        backup = next((path for path in _backup_paths(body) if path.is_file()), None)
        if body is None or backup is None:
            raise RestoreError("当前影像不可恢复")
        receipt, data = _receipt_match(scene, body, backup) or (None, None)
        if receipt is None or data is None:
            raise RestoreError("修复回执缺失或与备份签名不一致")

        backup_sig = repair_sr.signature(backup)
        body_sig = repair_sr.signature(body)
        if expected_receipt is not None and (
                receipt != expected_receipt or backup_sig != frozen_signature
                or body_sig != data.get("output_signature")):
            raise RestoreError("正式版本或备份不属于本次修复，已停止恢复")
        revision_before = source_revision(body)
        mtfc = _mtfc_rollback(scene, data)
        archive = expected_archive if expected_archive is not None else _archive_path(body)
        if archive.exists() and (archive.is_symlink() or not os.path.samefile(body, archive)):
            raise RestoreError("待恢复产物的归档位置已被其他版本占用")
        linked = False
        try:
            if not archive.exists():
                os.link(str(body), str(archive))
                linked = True
        except OSError as exc:
            raise RestoreError("当前超分产物无法归档：" + str(exc)) from exc
        meta_restored = False
        try:
            if mtfc is not None:
                meta_path, original_meta, updated_meta = mtfc
                if meta_path.read_bytes() != updated_meta:
                    raise RestoreError("MTFC 元数据在恢复前已变化")
                repair_sr.replace_scene_meta(meta_path, original_meta)
                meta_restored = True
            os.replace(str(backup), str(body))
        except BaseException:
            if meta_restored:
                repair_sr.replace_scene_meta(meta_path, updated_meta)
            try:
                if linked:
                    archive.unlink()
            except OSError:
                pass
            raise
        if repair_sr.signature(body) != backup_sig:
            raise RestoreError("恢复后本体签名与备份不一致，请人工核对")

        revision_after = source_revision(body)
        debug = scene / "Debug"
        target = _write_receipt(debug, {
            "version": RESTORE_VERSION,
            "restored_at": time.time(),
            "scene": scene.as_posix(),
            "body": body.name,
            "backup": backup.name,
            "archive": archive.name,
            "body_signature_before": body_sig,
            "body_signature_after": repair_sr.signature(body),
            "archive_signature": repair_sr.signature(archive),
            "backup_signature": backup_sig,
            "repair_receipt": receipt.name,
            "revision_before": revision_before,
            "revision_after": revision_after,
            "mtfc_reverted": mtfc is not None,
        })
        return {"body": body.name, "backup": backup.name, "archive": archive.name,
                "receipt": target.name, "revision": revision_after,
                "mtfc_reverted": "mtfc" in data}
