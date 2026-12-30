"""生成单文件复核页。缩略图内嵌，改选只导出 JSON，不在浏览器里写原图。"""
import base64
import json
from pathlib import Path

from .engine import BLOCKED, REASONS


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")


def write_review(dest, root, temp, manifest, check):
    head, tail = Path(__file__).with_name("review.html").read_text(encoding="utf-8").split("<!--DATA-->")
    meta = {k: manifest[k] for k in ("version", "batch", "days", "created", "scan_only", "scoped")}
    for field in ("head", "review_id"):
        if field in manifest:
            meta[field] = manifest[field]
    if manifest.get("interactive"):
        meta["offline_copy"] = True
    from . import center
    meta["central"] = center.enrolled()
    meta["reasons"] = REASONS
    with dest.open("w", encoding="utf-8") as out:
        out.write(head)
        out.write('{"meta":' + _json(meta) + ',"items":[')
        for i, row in enumerate(manifest["rows"]):
            check()
            thumb = temp / (row["id"] + ".jpg")
            obj = {k: v for k, v in row.items() if k != "scores"}
            obj["locked"] = row["reason"] in BLOCKED or bool(row.get("needs_label"))
            obj["original"] = (root / row["path"]).as_uri() if row["reason"] != "symlink" else ""
            obj["thumb"] = base64.b64encode(thumb.read_bytes()).decode("ascii") if thumb.exists() else ""
            if i:
                out.write(",")
            out.write(_json(obj))
        out.write("]}")
        out.write(tail)
