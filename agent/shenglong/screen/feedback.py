"""确认导出时保留人工改判原图。批次归档可独立使用，学习库只认各批次的最新版本。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .engine import REASONS, STATIONS, VERSION

FOLDER = "审核回流"
INDEX = "回流明细.csv"
CATEGORIES = {
    ("keep", "drop"): "人工改判/初筛入包_人工不入包",
    ("drop", "keep"): "人工改判/初筛不入包_人工入包",
    ("review", "keep"): "待复核定稿/人工入包",
    ("review", "drop"): "待复核定稿/人工不入包",
}
AGREEMENTS = {("keep", "keep"): "人工确认/入包", ("drop", "drop"): "人工确认/不入包"}
LABELS = {"keep": "入包", "drop": "不入包", "review": "待复核"}


def revision(payload):
    data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()[:24]


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def storage():
    path = os.environ.get("SHENGLONG_SCREEN_LEARNING_DIR", "").strip()
    if path:
        folder = Path(path).expanduser().absolute()
    else:
        here = Path(__file__).resolve().parent
        root = here.parents[2] if here.parent.name == "shenglong" else here.parent
        folder = root / ".runtime" / "盛隆筛图学习"
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("请使用真实的盛隆筛图学习目录。")
    return folder.resolve()


def safe(path):
    if path.resolve() != path:
        raise ValueError("学习库或回流目录包含符号链接。")
    return path


def atomic(path, data):
    safe(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        tmp = Path(folder) / "data"
        tmp.write_bytes(data)
        tmp.replace(path)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _samples(rows, agreements=False):
    categories = (CATEGORIES | AGREEMENTS) if agreements else CATEGORIES
    for r in rows:
        kind = r["decision"], r["manual"]
        if kind not in categories or r.get("needs_label"):
            continue
        group = hashlib.sha256(encoded([r["day"], r["truck"]])).hexdigest()
        filename = r["id"] + "_" + r["sha256"][:12] + Path(r["path"]).suffix.lower()
        yield dict(uid=r["id"], sha=r["sha256"], source=r["path"], original=r["decision"],
                   reason=r["reason"], label=r["manual"], day=r["day"], station=r["station"],
                   truck=r["truck"], group=group, file=categories[kind] + "/" + filename,
                   eligible=r["station"] in STATIONS and bool(r["scores"]))


def _csv(samples):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["日期", "点位", "车次", "编号", "原图相对路径", "初筛", "原因", "人工最终选择",
                     "图片路径", "SHA256", "可用于训练", "批次", "版本", "初筛模型", "审核时间"])
    for r in samples:
        row = [r["day"], r["station"], r["truck"], r["uid"], r["source"], LABELS[r["original"]],
               REASONS[r["reason"]], LABELS[r["label"]], r["file"], r["sha"], "是" if r["eligible"] else "否",
               r["batch"], r["revision"], r["model"], r["reviewed_at"]]
        writer.writerow("'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row)
    return out.getvalue().encode("utf-8-sig")


def records(manifest):
    model = VERSION + ("+" + manifest["head"] if manifest.get("head") else "")
    for r in _samples(manifest["rows"], manifest.get("feedback", {}).get("agreed", 0)):
        yield dict(r, batch=manifest["batch"], revision=manifest["revision"],
                   reviewed_at=manifest["reviewed_at"], model=model)


def counts(rows):
    kinds = [(r["decision"], r["manual"]) for r in rows if not r.get("needs_label")]
    from . import center
    agreed = sum(kinds.count(k) for k in AGREEMENTS) if center.enrolled() else 0
    return dict(removed=kinds.count(("keep", "drop")), rescued=kinds.count(("drop", "keep")),
                resolved=kinds.count(("review", "keep")) + kinds.count(("review", "drop")),
                **({"agreed": agreed} if agreed else {}))


def archive(stage, manifest, read, check=lambda: None):
    """和 ZIP 一起暂存。改判为不入包的原图同样核对内容，防止训练文件被换掉。"""
    samples = list(records(manifest))
    if not samples:
        return
    items = {r["id"]: r for r in manifest["rows"]}
    folder = stage / FOLDER
    for sample in samples:
        check()
        data = read(items[sample["uid"]])
        if hashlib.sha256(data).hexdigest() != sample["sha"]:
            raise ValueError("审核回流原图发生了变化，请重新初筛。")
        path = safe(folder / sample["file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)
    (folder / INDEX).write_bytes(_csv(samples))


@contextmanager
def database(*, write=False):
    directory = storage()
    path = safe(directory / "学习记录.sqlite3")
    if write:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    elif not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        if write:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS reviews(batch TEXT PRIMARY KEY, revision TEXT, samples BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS folds(truck TEXT PRIMARY KEY, part TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value BLOB)")
            db.execute("""CREATE TABLE IF NOT EXISTS runs(
                id TEXT PRIMARY KEY, status TEXT, created TEXT, started TEXT, finished TEXT,
                pid INTEGER, snapshot BLOB, weights BLOB, digest TEXT, report BLOB, note TEXT)""")
        else:
            db.execute("BEGIN")
        yield db
        db.commit()
    finally:
        db.close()


def get(db, key, default=None):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, encoded(value)))


def _rebuild(db):
    """同图同意见只算一次。跨批次意见矛盾时暂不使用，同批改选可撤销旧意见。"""
    groups = defaultdict(list)
    for entry in db.execute("SELECT samples FROM reviews ORDER BY rowid"):
        for r in json.loads(entry[0]):
            groups[r["sha"]].append(r)
    clean, conflicts = [], []
    for votes in groups.values():
        if len({(r["label"], r["station"]) for r in votes}) != 1:
            conflicts.extend(dict(r, eligible=False) for r in votes)
            continue
        # 同图由多台机器确认时，保留已有的车次归属，避免重复提交改变划分。
        vote = next((r for r in votes if r["eligible"]), None)
        if vote:
            clean.append(vote)
    # 整车固定分组，车辆首次出现的顺序与图片的人工标签无关。后续改选也不更换集合。
    folds = dict(db.execute("SELECT truck, part FROM folds"))
    for r in sorted(clean, key=lambda r: (r["day"], r["truck"])):
        key = r["group"]
        if key not in folds:
            folds[key] = "validation" if len(folds) % 4 == 1 else "train"
            db.execute("INSERT INTO folds VALUES(?,?)", (key, folds[key]))
        r["part"] = folds[key]
    put(db, "conflicts", len({r["sha"] for r in conflicts}))
    put(db, "samples", [{k: r[k] for k in ("sha", "file", "day", "station", "group", "label", "part")}
                        for r in clean])
    atomic(storage() / "有效训练样本.csv", _csv(clean))
    atomic(storage() / "标签冲突.csv", _csv(conflicts))


def source_key(manifest):
    return manifest["batch"] + "/" + manifest.get("review_id", "")


def collect(folder, manifest):
    """原图副本按内容寻址。历史目录移走后，学习库仍可独立重新提取图像特征。"""
    samples = list(records(manifest))
    directory = storage()
    if not samples and not (directory / "学习记录.sqlite3").exists():
        return
    for r in samples:
        src = safe(folder / FOLDER / r["file"])
        data = src.read_bytes()
        if hashlib.sha256(data).hexdigest() != r["sha"]:
            raise ValueError("审核回流副本与初筛指纹不符。")
        r["file"] = f"原图/{r['sha'][:2]}/{r['sha']}{src.suffix}"
        dest = safe(directory / r["file"])
        if not dest.exists() or hashlib.sha256(dest.read_bytes()).hexdigest() != r["sha"]:
            atomic(dest, data)
    source = source_key(manifest)
    with database(write=True) as db:
        old = db.execute("SELECT revision FROM reviews WHERE batch=?", (source,)).fetchone()
        if old and old[0] == manifest["revision"]:
            return
        if samples or old:
            db.execute("INSERT INTO reviews VALUES(?,?,?) "
                       "ON CONFLICT(batch) DO UPDATE SET revision=excluded.revision,samples=excluded.samples",
                       (source, manifest["revision"], encoded(samples)))
            _rebuild(db)
            from . import center
            put(db, "reviewed/" + source, manifest["reviewed_at"])
            center.changed(db, source)
