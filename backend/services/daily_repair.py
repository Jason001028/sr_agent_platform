"""Read daily QC documents without creating batch artifacts."""
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from backend.services.batch_manifest import MAX_SOURCE_BYTES, decode_bytes, _parse_issue, _parse_status


def search_daily(day, query, limit, load):
    if day in ("today", "yesterday"):
        day = datetime.now(timezone(timedelta(hours=8))).date() - timedelta(days=int(day == "yesterday"))
    else:
        day = date.fromisoformat(day)
    root = Path(os.getenv("SR_REPAIR_ROOT") or "/DiskArray/tmp/wupf/修复").resolve()
    folders = {root / str(day.year) / m / d
               for m in {str(day.month), f"{day.month:02}"}
               for d in {str(day.day), f"{day.day:02}"}}
    rows, statuses = {}, {}
    scanned = skipped = valid = 0
    directory_found = False
    for folder in sorted(folders):
        if not folder.is_dir() or folder.resolve() != folder:
            continue
        directory_found = True
        for path in sorted(folder.iterdir()):
            if path.suffix.lower() != ".txt" or path.is_symlink() or not path.is_file():
                continue
            scanned += 1
            try:
                with path.open("rb") as stream:
                    raw = stream.read(MAX_SOURCE_BYTES + 1)
                if len(raw) > MAX_SOURCE_BYTES:
                    skipped += 1
                    continue
                text, _ = decode_bytes(raw)
            except (OSError, ValueError):
                skipped += 1
                continue
            found = False
            # Some exports physically wrap the parenthesized QC description.
            text = re.sub(r"([（(][^()（）\r\n]*)\r?\n[ \t]*([^()（）\r\n]*[)）])", r"\1\2", text)
            for line in text.splitlines():
                line = re.sub(r"^([A-Za-z0-9_-]+)\s+(修复通过)\s*$", r"\1\t\2", line)
                status = _parse_status(line)
                if status:
                    statuses[status["name"]] = line.split("\t")[1].strip()
                    continue
                match = re.fullmatch(r"([\w-]+_[\w-]+)[,，]?\s+(.+?[)）])\s*(.*)", line.strip())
                if match:
                    line = "\t".join(match.groups())
                row = _parse_issue(line)
                if not row or not (row["kind"] or row["row"] is not None):
                    continue
                found = True
                if query.casefold() in line.casefold():
                    key = tuple(row[k] for k in ("name", "kind", "row", "col", "imgType"))
                    rows.setdefault(key, row)
            valid += int(found)
    if load and len(rows) > limit:
        raise ValueError("需求超过 limit，请提高 limit 或缩小范围后再导入")
    results = list(rows.values())[:limit]
    for row in results:
        row["document_status"] = statuses.get(row["name"], "")
    return dict(scope="repair", source="daily_qc", date=day.isoformat(), scanned=scanned,
                directory_found=directory_found, valid_files=valid, skipped_files=skipped, count=len(rows),
                scene_count=len({r["name"] for r in rows.values()}), results=results,
                import_cards=load, note="需求记录，未验证影像存在性。导入由在线 Viewer 执行，勿宣称已加载成功。")
