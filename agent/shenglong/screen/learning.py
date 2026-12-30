"""盛隆本地学习任务。SQLite 串行决定是否启动，独立进程拥有训练，不依赖 Web 会话。"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import classifier
from .engine import VERSION, resolve_model_path
from .feedback import collect, database, encoded, get, now, put, safe, storage

LOG = logging.getLogger(__name__)
BASE_DATE = "2026-12-29T02:51:52+00:00"  # sl-v5 权重定版记录，不是安装日期或最近筛图日期。
MINIMUM, PER_CLASS, TRUCKS, DAYS, INCREMENT = 80, 20, 8, 2, 40
JOB_ID = re.compile(r"[0-9a-f]{24}")
UNAVAILABLE = "学习库暂不可用，请检查目录权限和剩余空间。"
STATES = {"published": "已同步中心模型", "queued": "等待启动", "running": "后台训练中", "accepted": "已启用", "rejected": "未通过验证",
          "failed": "训练失败", "interrupted": "训练中断", "stale": "标签已变更，未启用"}


def _identity(rows):
    return {r["sha"]: (r["label"], r["part"], r["station"], r["group"]) for r in rows}


def _eligibility(rows, last):
    counts = Counter(r["label"] for r in rows)
    trucks = len({r["group"] for r in rows})
    days = len({r["day"] for r in rows})
    before = _identity(last)
    delta = sum(before.get(key) != value for key, value in _identity(rows).items())
    balance = Counter((r["part"], r["label"]) for r in rows)
    needed = []
    for n, goal, label in (
        (len(rows), MINIMUM, "有效图"), (counts["keep"], PER_CLASS, "人工入包"),
        (counts["drop"], PER_CLASS, "人工不入包"), (trucks, TRUCKS, "车次"), (days, DAYS, "日期"),
    ):
        if n < goal:
            needed.append(f"{label} {n}/{goal}")
    if not needed:
        for part, target, title in (("train", 10, "训练"), ("validation", 5, "验证")):
            for label, kind in (("keep", "入包"), ("drop", "不入包")):
                n = balance[part, label]
                if n < target:
                    needed.append(f"{title}车次{kind} {n}/{target}")
    if before and delta < INCREMENT:
        needed.append(f"新增或改标 {delta}/{INCREMENT}")
    return dict(total=len(rows), keep=counts["keep"], drop=counts["drop"], trucks=trucks,
                days=days, new=delta, needed=needed)


def _read_head(db, key):
    if not key:
        return None
    if not isinstance(key, str) or not JOB_ID.fullmatch(key):
        raise ValueError("初筛模型编号无效。")
    record = db.execute("SELECT weights, digest FROM runs WHERE id=? AND status IN ('accepted','published')", (key,)).fetchone()
    if not record:
        raise ValueError("找不到原批次的筛图模型，请在原电脑上应用复核意见。")
    model = json.loads(record["weights"])
    classifier.validate(model, record["digest"])
    return model


def select_head(key=None):
    """每批固定一次模型。None 取当前版，空字符串明确指向基础版。"""
    if key == "":
        return "", None, ""
    try:
        with database() as db:
            chosen = get(db, "active", "") if key is None else key
            return chosen, _read_head(db, chosen), ""
    except FileNotFoundError:
        if key is None:
            return "", None, ""
    except Exception:
        LOG.exception("读取筛图分类头失败")
        if key is None:
            return "", None, "回流模型未通过读取校验，本批使用已核验的基础模型。"
    raise ValueError("原批次的回流模型不可用，未重算或套用复核意见。")


@contextmanager
def lease(key):
    """系统在工作进程退出时释放锁。避免只凭 PID 把旧任务误判为仍在运行。"""
    path = safe(storage() / (key + ".lock"))
    with path.open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            if not f.tell():
                f.write(b"0")
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True  # 文件句柄关闭时释放。


def _launch(key, model_path):
    path = Path(__file__).with_name("worker.py").resolve()
    flags = {"start_new_session": True}
    if os.name == "nt":
        flags = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TMPDIR", "TEMP", "TMP", "LOCALAPPDATA",
        "APPDATA", "LANG", "LC_ALL", "SYSTEMDRIVE", "HOMEDRIVE", "HOMEPATH", "VIRTUAL_ENV",
    }}
    env.update(ORT_DISABLE_TELEMETRY="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
               VECLIB_MAXIMUM_THREADS="1", MKL_NUM_THREADS="1")
    with safe(storage() / "训练日志.txt").open("ab") as log:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-u", "-X", "utf8", str(path), str(storage()), key,
             str(resolve_model_path(model_path))],
            cwd=path.parent, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, **flags,
        )
    # 只回收退出码，BriefMe 结束时无需等待或向训练进程发送信号。
    threading.Thread(target=proc.wait, daemon=True, name="sl-train-reaper").start()
    return proc.pid


def schedule(model_path=None, *, recover_only=False):
    """每次成功筛图、确认导出后调用。任务入队和占位同一事务，避免多窗口重启训练。"""
    if not (storage() / "学习记录.sqlite3").exists():
        return
    with database(write=True) as db:
        task = db.execute("SELECT id, status, created FROM runs WHERE status IN ('running','queued')").fetchone()
        if recover_only and not task:
            return
        if get(db, "dirty", False):
            put(db, "dirty", False)
        rows = get(db, "samples", [])
        last = db.execute("SELECT snapshot FROM runs WHERE status IN ('accepted','rejected') "
                          "ORDER BY rowid DESC LIMIT 1").fetchone()
        check = _eligibility(rows, json.loads(last[0]) if last else [])
        put(db, "progress", check)
        if task:
            elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(task["created"])
            if task["status"] == "queued" and elapsed.total_seconds() < 60:
                return
            with lease(task["id"]) as free:
                if not free:
                    return
            db.execute("UPDATE runs SET status='interrupted',finished=?,note=? WHERE id=?",
                       (now(), "原进程已退出，将从已保存的样本重新训练。", task["id"]))
        if check["needed"]:
            return
        key = uuid.uuid4().hex[:24]
        db.execute("INSERT INTO runs(id,status,created,snapshot,note) VALUES(?,'queued',?,?,?)",
                   (key, now(), encoded(rows), "正在启动独立训练进程。"))
        try:
            pid = _launch(key, model_path)
            db.execute("UPDATE runs SET pid=? WHERE id=?", (pid, key))
        except OSError:
            LOG.exception("独立训练进程启动失败")
            db.execute("UPDATE runs SET status='failed',finished=?,note=? WHERE id=?",
                       (now(), "训练进程未能启动，下次筛图或导出时重试。", key))


def _time(iso):
    dt = datetime.fromisoformat(iso).astimezone()
    seconds = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if seconds < 60:
        age = "刚刚"
    elif seconds < 3600:
        age = f"{seconds // 60} 分钟前"
    elif seconds < 86400:
        age = f"{seconds // 3600} 小时前"
    else:
        age = f"{seconds // 86400} 天前"
    return f"{dt:%Y-%m-%d %H:%M:%S}（{age}）"


def name(key):
    return f"{VERSION} + {key[:8]}" if key else VERSION


def _duration(started, finished):
    span = max(0, int((datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds()))
    return (f"{span // 60} 分 {span % 60} 秒" if span >= 60 else f"{span} 秒" if span else "不足 1 秒")


def status(*, batch=None):
    """只读状态；页面刷新、打开历史记录不能自行启动训练。"""
    info = dict(active="", trained_at=None, title=f"当前 {VERSION} · 基础权重定版于 {_time(BASE_DATE)}",
                progress=_eligibility([], []), conflicts=0, state="idle", latest=None, note="")
    try:
        with database() as db:
            key = get(db, "active", "")
            info.update(progress=get(db, "progress", info["progress"]), conflicts=get(db, "conflicts", 0))
            if key:
                _read_head(db, key)
                start, date = db.execute("SELECT started, finished FROM runs WHERE id=?", (key,)).fetchone()
                info.update(active=key, trained_at=date,
                            title=f"当前 {name(key)} · 训练完成于 {_time(date)}，用时 {_duration(start, date)}")
            latest = db.execute("SELECT id,status,started,finished,note,report FROM runs "
                                "ORDER BY rowid DESC LIMIT 1").fetchone()
            if latest:
                job = dict(latest)
                job["report"] = json.loads(job["report"]) if job["report"] else {}
                state = job["status"]
                stamp = job["finished"] or job["started"]
                desc = STATES[state] + (" · " + _time(stamp) if stamp else "")
                if job["started"] and job["finished"]:
                    desc += "，用时 " + _duration(job["started"], job["finished"])
                if state == "accepted" and key == job["id"]:
                    desc = "新版本已启用"
                info.update(latest=job, state=state, note=desc + "。" + job["note"])
    except FileNotFoundError:
        pass
    except Exception:
        LOG.exception("回流模型或学习库读取失败")
        info.update(state="error", note=UNAVAILABLE + "已保留基础模型。")
    from . import center
    if info["state"] == "error":
        info.update(central=center.enrolled(), detail=info["note"])
        return info
    center.augment(info, batch)
    if info["central"] and not info.get("last_sync"):
        info["detail"] = info["note"]
        return info
    p = info["progress"]
    if info["state"] in ("queued", "running"):
        line = "关闭 BriefMe 后训练会继续。"
    elif info["state"] == "idle":
        line = "尚未训练回流模型。"
    else:
        line = ""
    if info["state"] not in ("queued", "running", "error") and p["needed"]:
        line += "样本积累中 · " + "、".join(p["needed"]) + "。"
    if info["conflicts"]:
        line += f"另有 {info['conflicts']} 张标签冲突，暂不训练。"
    info["detail"] = info["note"] + line
    return info


def after_screen(model_path=None, *, folder=None, manifest=None):
    """已落盘的导出不因学习库故障而丢失。再次确认相同版本可补登记。"""
    try:
        if manifest is not None:
            collect(folder, manifest)
        from . import center
        if center.enrolled():
            center.kick()
        else:
            schedule(model_path)
    except Exception:
        LOG.exception("回流登记或后台训练检查失败")
        return "回流登记或训练检查未完成。已保留本次文件，检查学习目录后可重新导出。"
    return ""


def resume():
    try:
        from . import center
        if center.enrolled():
            center.kick()
        else:
            schedule(recover_only=True)
    except Exception:
        LOG.exception("无法检查上次盛隆筛图训练任务")
