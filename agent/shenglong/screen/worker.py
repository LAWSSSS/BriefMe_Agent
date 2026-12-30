"""只运行一次盛隆学习任务。由 learning.schedule 独立启动，不加载 Gradio 或业务凭据。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import traceback
from collections import Counter
from pathlib import Path

if __name__ == "__main__" and not __package__:
    # 同时支持仓库的 Python 虚拟环境和带 vendor 的离线程序。
    parent = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(parent))
    if parent.name != "shenglong":
        sys.path.insert(1, str(parent / "vendor"))
    __package__ = "screen"

from PIL import Image, ImageOps

from . import classifier
from .engine import MODEL_SHA256, ScreeningModel, choose
from .feedback import atomic, database, encoded, get, now, put, safe, storage
from .learning import JOB_ID, _eligibility, _identity, _read_head, lease, schedule


def _extract(row, model):
    path = safe(storage() / row["file"])
    if not path.is_relative_to(storage() / "原图"):
        raise ValueError("学习原图路径异常")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != row["sha"]:
        raise ValueError("学习原图校验失败")
    cache = safe(storage() / "特征" / classifier.SCHEMA / MODEL_SHA256 / row["station"] / (row["sha"] + ".json"))
    if cache.is_file():
        try:
            item = json.loads(cache.read_bytes())
            if item["sha"] == row["sha"] and item["digest"] == classifier.fingerprint(item["data"]):
                return dict(row, **item["data"])
        except (KeyError, TypeError, ValueError):
            pass  # 缓存损坏可以从校验过的原图重新提取。
    with Image.open(io.BytesIO(raw)) as original:
        original.draft("RGB", (960, 540))
        im = ImageOps.exif_transpose(original).convert("RGB")
    scores, patches, rails = model.measure(im)
    base, reason = choose(scores, row["station"])
    data = dict(features=classifier.features(scores, patches, rails, row["station"]), base=base, reason=reason)
    atomic(cache, encoded(dict(sha=row["sha"], data=data, digest=classifier.fingerprint(data))))
    return dict(row, **data)


def _finish(key, rows, model, report, problem):
    digest = classifier.fingerprint(model)
    dest = safe(storage() / "训练记录" / key)
    atomic(dest / "候选模型.json", encoded(model))
    atomic(dest / "验证结果.json", encoded(report))
    with database(write=True) as db:
        current = get(db, "samples", [])
        active = _identity(current)
        if any(active.get(k) != vote for k, vote in _identity(rows).items()):
            status, note = "stale", "训练期间旧标签有变动，保留当前模型。"
        elif problem:
            status, note = "rejected", problem + "，保留当前模型。"
        else:
            status, note = "accepted", "已通过整车验证，用于新批次。"
        cur = db.execute("UPDATE runs SET status=?,finished=?,weights=?,digest=?,report=?,note=? "
                         "WHERE id=? AND status='running'",
                         (status, now(), encoded(model), digest, encoded(report), note, key))
        if not cur.rowcount:
            raise RuntimeError("训练任务状态已改变")
        if status == "accepted":
            put(db, "active", key)
        if status != "stale":
            put(db, "progress", _eligibility(current, rows))
    print(now(), key, status, note, flush=True)


def _train(key, model_path):
    with database(write=True) as db:
        run = db.execute("SELECT snapshot FROM runs WHERE id=? AND status='queued'", (key,)).fetchone()
        if not run:
            return
        rows = json.loads(run["snapshot"])
        db.execute("UPDATE runs SET status='running',started=?,pid=?,note=? WHERE id=?",
                   (now(), os.getpid(), f"正在提取 {len(rows)} 张图的特征。", key))
        previous = get(db, "active", "")
        active = _read_head(db, previous)
    print(now(), key, os.getpid(), "开始训练", len(rows), flush=True)
    atomic(storage() / "训练记录" / key / "样本.json", encoded(rows))
    extractor = ScreeningModel(model_path, threads=2)
    train, valid = [], []
    for index, row in enumerate(rows, 1):
        target = train if row["part"] == "train" else valid
        target.append(_extract(row, extractor))
        if index % 25 == 0 or index == len(rows):
            with database(write=True) as db:
                db.execute("UPDATE runs SET note=? WHERE id=?", (f"特征提取 {index}/{len(rows)} 张。", key))
    if ({r["group"] for r in train} & {r["group"] for r in valid}
            or len(set(r["sha"] for r in rows)) != len(rows)):
        raise ValueError("训练和验证车次有重复，已停止")
    # 仅在训练与留出两边都有足够正反例的点位启用。不向新机位直接外推。
    a = Counter((r["station"], r["label"]) for r in train)
    b = Counter((r["station"], r["label"]) for r in valid)
    stations = {s for s in {r["station"] for r in rows}
                if all(a[s, k] >= 10 and b[s, k] >= 5 for k in ("keep", "drop"))
                and len({r["group"] for r in valid if r["station"] == s}) >= 2}
    trained = classifier.fit(train, stations or {r["station"] for r in train})
    metrics, problem = classifier.evaluate(valid, trained, active)
    if not stations:
        problem = "单个点位的训练或验证样本不足"
    report = dict(previous=previous, train=len(train), validation=len(valid), metrics=metrics,
                  train_trucks=len({r["group"] for r in train}), validation_trucks=len({r["group"] for r in valid}))
    _finish(key, rows, trained, report, problem)


def work(key, model_path):
    if not JOB_ID.fullmatch(key):
        raise ValueError("训练任务编号无效")
    with lease(key) as locked:
        if not locked:
            return
        try:
            _train(key, model_path)
        except Exception as exc:
            traceback.print_exc()
            with database(write=True) as db:
                db.execute("UPDATE runs SET status='failed',finished=?,note=? "
                           "WHERE id=? AND status IN ('running','queued')",
                           (now(), f"{type(exc).__name__}。请检查训练日志，已保留原模型。", key))
            raise
    # 一轮训练中可能又有多批导出。只在积累量达标时补起下一轮。
    schedule(model_path)


if __name__ == "__main__":
    os.environ["SHENGLONG_SCREEN_LEARNING_DIR"] = sys.argv[1]
    work(sys.argv[2], Path(sys.argv[3]))
