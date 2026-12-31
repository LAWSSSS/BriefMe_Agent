"""生成单文件复核页。缩略图内嵌，改选只导出 JSON，不在浏览器里写原图。"""
import base64
import json
from pathlib import Path

from .engine import BLOCKED, REASONS


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")


def review_template(site):
    source = Path(__file__).with_name("review.html").read_text(encoding="utf-8")
    if site in ("binxin", "yongfeng"):
        from ..review_upload import TARGETS
        target = str(TARGETS[site])
        source = source.replace("盛隆", "镔鑫" if site == "binxin" else "永锋").replace("26999", target)
        if site == "yongfeng":
            source = source.replace("多标签分类", "分类")
        start = source.index('<p id="how">')
        end = source.index('</p>', start)
        source = (source[:start] + '<p id="how">请从 BriefMe 输出中心打开本批复核页，核对后按天导出或上传金睛 ' + target + '。'
                  + source[end:])
    return source


def write_review(dest, root, temp, manifest, check):
    head, tail = review_template(manifest.get("site")).split("<!--DATA-->")
    meta = {k: manifest[k] for k in ("version", "batch", "days", "created", "scan_only", "scoped")}
    for field in ("head", "review_id", "site"):
        if field in manifest:
            meta[field] = manifest[field]
    if manifest.get("interactive"):
        meta["offline_copy"] = True
    from . import center
    meta["central"] = meta.get("site", "shenglong") == "shenglong" and center.enrolled()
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
