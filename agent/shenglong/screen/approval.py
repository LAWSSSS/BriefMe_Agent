"""从受信的初筛快照导出人工复核结果。只接受图片编号和改选，不再次推理。"""
from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import threading
import zipfile
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageOps

from . import feedback, learning
from .batch import DATASET, EXTS, _nothing, _pack, _raw, _review_decisions, _write_csv
from .engine import BLOCKED, MODEL_SHA256, REASONS, VERSION
from .review import _json

_PUBLISH = threading.Lock()
_UPLOADING = set()
_REVISION = re.compile(r"[a-f0-9]{24}")
_SUMMARY = "复核意见.json"
_CSV = "筛图明细.csv"


def _read_checked(root, row):
    data = _raw(root, root / row["path"])
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise ValueError("原图已改变，请重新初筛。")
    return data


def _plain_file(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError("文件已移动或路径发生变化，请重新初筛。")
    return path


class Approval:
    """一个批次对应一个原图根目录、初筛快照和输出目录。"""

    def __init__(self, manifest: Path, root: str, sha256: str):
        self.path = manifest
        self.root = Path(root)
        self.sha256 = sha256
        self.directory = manifest.parent / "复核导出"
        raw = self._snapshot()
        data = json.loads(raw)
        if not data["scan_only"] or data["version"] != VERSION or data["model_sha256"] != MODEL_SHA256:
            raise ValueError("这份清单不属于当前版本的未打包初筛任务。")
        self.meta = {k: data[k] for k in ("version", "batch", "days", "created", "scan_only", "scoped")}
        if "review_id" in data:
            self.meta["review_id"] = data["review_id"]
        self.site = data.get("site", "shenglong")
        if self.site not in ("shenglong", "yongfeng", "binxin"):
            raise ValueError("未知钢厂")
        self.yongfeng = self.site == "yongfeng"
        self.dataset = "废钢分类数据集.zip" if self.yongfeng else DATASET
        self.meta["site"] = self.site
        self.head = data.get("head", "")
        if self.head:
            self.meta["head"] = self.head
        self.dates = [d["date"] for d in self.meta["days"]]
        self.rows = data["rows"]
        self.by_id = {r["id"]: r for r in self.rows}
        self.batch = data["batch"]
        if len(self.rows) != len(self.by_id) or not self.rows:
            raise ValueError("初筛记录为空或编号重复。")
        for row in self.rows:
            p = Path(row["path"])
            if (p.is_absolute() or ".." in p.parts or len(p.parts) != 3 or p.parts[0] != row["day"]
                    or row["day"] not in self.dates or p.suffix.lower() not in EXTS):
                raise ValueError("初筛记录中的图片路径无效。")

    def _snapshot(self):
        if not self.root.is_dir() or self.root.resolve() != self.root:
            raise ValueError("原图目录不可用，请检查保存路径。")
        raw = _plain_file(self.path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.sha256:
            raise ValueError("初筛清单被修改，请重新初筛。")
        return raw

    def image(self, uid, full=False):
        row = self.by_id.get(uid)
        if not row or not row["sha256"] or row["reason"] in {"decode", "unreadable", "symlink"}:
            raise ValueError("没有可读取的原图。")
        data = _read_checked(self.root, row)
        with Image.open(io.BytesIO(data)) as picture:
            if full and picture.format in {"JPEG", "PNG", "BMP", "WEBP"}:
                return data, picture.get_format_mimetype()
            picture.draft("RGB", (960, 540))
            preview = ImageOps.exif_transpose(picture).convert("RGB")
        preview.thumbnail((560, 315), Image.Resampling.BILINEAR)
        result = io.BytesIO()
        preview.save(result, "JPEG", quality=83)
        return result.getvalue(), "image/jpeg"

    def _payload(self, changes):
        return {
            "version": VERSION, "batch": self.batch, "dates": self.dates, "changes": changes,
            **({"head": self.head} if self.head else {}),
            **({"review_id": self.meta["review_id"]} if "review_id" in self.meta else {}),
            "scope": [r["path"] for r in self.rows] if self.meta["scoped"] else None,
        }

    def _apply(self, changes):
        rows = [r.copy() for r in self.rows]
        payload = self._payload(changes)
        _review_decisions(rows, payload, self.dates, self.meta["scoped"], self.head)
        return payload, rows

    def _current(self):
        path = self.directory / "当前版本.txt"
        if not path.exists():
            return ""
        revision = _plain_file(path).read_text(encoding="ascii").strip()
        if not _REVISION.fullmatch(revision):
            raise ValueError("复核导出版本无效，请检查本批结果。")
        return revision

    def _published(self, revision):
        if not _REVISION.fullmatch(revision):
            raise ValueError("没有此版本。")
        folder = self.directory / revision
        doc = json.loads(_plain_file(folder / _SUMMARY).read_bytes())
        payload, rows = self._apply(doc.get("changes"))
        if doc != payload or feedback.revision(payload) != revision:
            raise ValueError("复核意见与导出记录不匹配。")
        return folder, rows

    def _result(self, folder, rows):
        days = []
        for day in self.dates:
            n = sum(row["day"] == day and row["final"] == "keep" for row in rows)
            if n:
                days.append({"date": day, "keep": n})
        return {
            "revision": folder.name, "days": days, "keep": sum(day["keep"] for day in days),
            "directory": str(folder), "feedback": feedback.counts(rows),
            "manual": {label: sum(row["manual"] == label for row in rows) for label in ("keep", "drop")},
        }

    def training(self):
        if self.site != "shenglong":
            return None
        return learning.status(batch=(feedback.source_key(self.meta), self._current()))

    def page(self, *, upload_report=None):
        self._snapshot()
        revision = self._current()
        rows, previous = self.rows, None
        if revision:
            folder, rows = self._published(revision)
            previous = self._result(folder, rows)
            if upload_report and upload_report.get("revision") == revision:
                previous["upload"] = upload_report
            if sum(previous["feedback"].values()) and not (folder / feedback.FOLDER / feedback.INDEX).exists():
                previous.pop("feedback")  # 兼容尚未补登记的历史导出
        meta = dict(self.meta, live=True, reasons=REASONS, previous=previous, learning=self.training())
        items = []
        for r in rows:
            item = {k: v for k, v in r.items() if k not in {"scores", "sha256"}}
            item["locked"] = r["reason"] in BLOCKED or bool(r.get("needs_label"))
            item["thumb"] = bool(r["sha256"] and r["reason"] not in {"decode", "unreadable", "symlink"})
            items.append(item)
        from .review import review_template
        template = review_template(self.site)
        return template.replace("<!--DATA-->", _json({"items": items, "meta": meta}))

    def download(self, revision, key):
        folder, rows = self._published(revision)
        if key == "feedback" and sum(feedback.counts(rows).values()):
            return _plain_file(folder / feedback.FOLDER / feedback.INDEX), feedback.INDEX
        if key in {"csv", "changes"}:
            name = _CSV if key == "csv" else _SUMMARY
            return _plain_file(folder / name), name
        if key not in self.dates or not any(r["day"] == key and r["final"] == "keep" for r in rows):
            raise ValueError("本批没有这一天的分类包。")
        return _plain_file(folder / key / "datasets" / self.dataset), f"{key}-{self.dataset}"

    def _check_existing(self, folder, rows):
        # 网络重试或重复点击时复用同版输出，先核对原图和已有压缩包。
        _plain_file(folder / _CSV)
        _plain_file(folder / "manifest.json")
        for d in self._result(folder, rows)["days"]:
            day = d["date"]
            keep = [r for r in rows if r["day"] == day and r["final"] == "keep"]
            with zipfile.ZipFile(_plain_file(folder / day / "datasets" / self.dataset)) as z:
                if z.namelist() != ["images/" + Path(r["path"]).name for r in keep]:
                    raise ValueError("已有分类包的内容与复核结果不符。")
                for name, r in zip(z.namelist(), keep):
                    if z.read(name) != _read_checked(self.root, r):
                        raise ValueError("已有分类包的图片内容不符。")

    @contextmanager
    def approved_packages(self, batch, revision, keep):
        """仅允许提交当前人工定稿。核对所有日包后才开始联网，其他批次仍可导出。"""
        with _PUBLISH:
            self._snapshot()
            if (batch != self.batch or not isinstance(revision, str) or not revision
                    or revision != self._current() or type(keep) is not int or keep <= 0):
                raise ValueError("复核版本已改变或没有入包图，请刷新后重新核对。")
            if self.path in _UPLOADING:
                raise ValueError("本批正在上传，请等待结果。")
            folder, rows = self._published(revision)
            result = self._result(folder, rows)
            if result["keep"] != keep:
                raise ValueError("本次入包数量与定稿不一致。")
            _UPLOADING.add(self.path)
        try:
            self._check_existing(folder, rows)
            yield [(folder / d["date"] / "datasets" / self.dataset, d["keep"]) for d in result["days"]]
        finally:
            with _PUBLISH:
                _UPLOADING.discard(self.path)

    def publish(self, request):
        expected = {"batch", "changes", "revision", "confirm", "keep"}
        only = isinstance(request, dict) and request.get("feedback_only") is True
        if only:
            expected.add("feedback_only")
        if (not isinstance(request, dict) or set(request) != expected or request["confirm"] is not True
                or request["batch"] != self.batch or type(request["keep"]) is not int):
            raise ValueError("请在本批复核页核对后确认导出。")
        self._snapshot()
        payload, rows = self._apply(request["changes"])
        revision = feedback.revision(payload)
        target = self.directory / revision
        result = self._result(target, rows)
        if (only != (result["keep"] == 0) or result["keep"] != request["keep"]
                or (only and not sum(result["feedback"].values()) and not request["revision"])):
            raise ValueError("请核对入包数量。全部排除时，请单独确认保存审核结果。")
        with _PUBLISH:
            if self.path in _UPLOADING:
                raise ValueError("本批正在上传金睛，请在完成后再导出改选。")
            if self.directory.resolve() != self.directory or target.is_symlink():
                raise ValueError("导出目录不可用。")
            latest = self._current()
            if request["revision"] != latest and revision != latest:
                raise ValueError("此批已在另一页面导出。请先备份意见，刷新页面核对最新选择。")
            self.directory.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".review-", dir=self.directory) as temp:
                tmp = Path(temp)
                manifest = dict(self.meta, model_sha256=MODEL_SHA256, rows=rows, scan_only=False,
                                reviewed_at=feedback.now(), revision=revision, feedback=result["feedback"])
                if target.exists():
                    folder, _ = self._published(revision)
                    self._check_existing(folder, rows)
                    # 兼容升级前已经导出的批次。只补回流目录，保留原清单和 ZIP。
                    if sum(result["feedback"].values()) and not (folder / feedback.FOLDER).exists():
                        feedback.archive(tmp, manifest, lambda r: _read_checked(self.root, r))
                        (tmp / feedback.FOLDER).rename(folder / feedback.FOLDER)
                else:
                    stage = tmp / "result"
                    stage.mkdir()
                    days = _pack(stage, self.root, self.dates, rows, False, _nothing, self.dataset)
                    manifest["days"] = days
                    feedback.archive(stage, manifest, lambda r: _read_checked(self.root, r))
                    _write_csv(stage, rows)
                    for name, data in ((_SUMMARY, payload), ("manifest.json", manifest)):
                        (stage / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    stage.rename(target)
                marker = tmp / "current"
                marker.write_text(revision, encoding="ascii")
                marker.replace(self.directory / "当前版本.txt")
            warning = "" if self.site != "shenglong" else learning.after_screen(folder=target, manifest=manifest)
            if warning:
                result["warning"] = warning
        return result
