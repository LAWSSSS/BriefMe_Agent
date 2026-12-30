"""审核同步客户端。网络只在后台使用，导出事务只接触本机磁盘。"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import threading
import uuid
from datetime import datetime
from pathlib import Path

from . import classifier, learning
from .engine import MODEL_SHA256, VERSION, resolve_model_path
from .feedback import atomic, database, encoded, get, now, put, safe, storage

PROFILE_ENV = "SHENGLONG_SCREEN_HUB_PROFILE"
SAMPLE_FIELDS = ("sha", "group", "day", "station", "label", "original", "reason", "eligible")
_WAKE = threading.Event()
_LOCK = threading.Lock()
_THREAD = None


def profile_path():
    override = os.environ.get(PROFILE_ENV, "").strip()
    if override:
        return Path(override).expanduser().absolute()
    # 接入文件不放进模型目录、学习库、下载目录或 Git 工作树。
    name = hashlib.sha256(str(storage()).encode()).hexdigest()[:24]
    return Path.home() / ".briefme" / (name + ".bmprofile")


def enrolled():
    return bool(os.environ.get(PROFILE_ENV, "").strip()) or profile_path().is_file()


def _read_profile(path):
    data = json.loads(path.read_bytes())
    ip = ipaddress.ip_address(data["host"])
    if not (
        ip.version == 4
        and ip.is_private
        and not ip.is_unspecified
        and not ip.is_link_local
        and type(data["port"]) is int
        and 1 <= data["port"] <= 65535
        and re.fullmatch("[a-z0-9_-]{1,48}", data["client"])
        and re.fullmatch("[a-f0-9]{64}", data["token"])
    ):
        raise ValueError("接入文件格式不符")
    ssl.PEM_cert_to_DER_cert(data["cert"])
    return data


def join(path):
    data = _read_profile(path)
    dest = profile_path()
    if dest.exists() and _read_profile(dest)["client"] != data["client"]:
        raise ValueError("本机已绑定其他设备，请核对接入文件")
    with database(write=True) as db:
        if db.execute("SELECT 1 FROM runs WHERE status IN ('running','queued')").fetchone():
            raise RuntimeError("本机已有训练任务，请等待训练结束后再接入。")
        _prepare(db)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic(dest, encoded(data))
        if os.name != "nt":
            dest.chmod(0o600)


class Link:
    def __init__(self, profile):
        self.profile = profile
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_verify_locations(cadata=profile["cert"])
        self.pin = ssl.PEM_cert_to_DER_cert(profile["cert"])
        self.conn = None

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None

    def request(self, path, payload=None):
        # 直连指定内网 IP。先核实服务器身份，再发送接入令牌。不读系统代理、不跟随重定向。
        if not self.conn or not self.conn.sock:
            self.conn = http.client.HTTPSConnection(
                self.profile["host"], self.profile["port"], timeout=5, context=self.context
            )
            self.conn.connect()
            if self.conn.sock.getpeercert(binary_form=True) != self.pin:
                self.close()
                raise ssl.SSLError("服务证书不匹配")
            self.conn.sock.settimeout(45)
        self.conn.request(
            "POST" if payload is not None else "GET",
            "/v1/" + path,
            body=payload,
            headers={"Authorization": "Bearer " + self.profile["token"]},
        )
        response = self.conn.getresponse()
        if response.status != 200:
            self.close()
            if response.status in (401, 403):
                raise PermissionError("设备未授权")
            if response.status in (413, 422):
                raise ValueError("中心拒绝本批数据")
            raise ConnectionError("中心暂不可用")
        limit = 128 * 1024**2 if path == "base" else 4 * 1024**2
        data = response.read(limit + 1)
        if len(data) > limit:
            self.close()
            raise ValueError("响应过大")
        return data if path == "base" else json.loads(data)


def _prepare(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS outbox(
        batch TEXT PRIMARY KEY, seq INTEGER NOT NULL, sent INTEGER NOT NULL)"""
    )
    db.execute("INSERT OR IGNORE INTO outbox SELECT batch,1,0 FROM reviews")
    if not get(db, "device"):
        put(db, "device", uuid.uuid4().hex)


def changed(db, source):
    # 与 reviews 的替换在同一事务中。即使新版本撤销了所有标签也要保留一条空快照。
    db.execute(
        """CREATE TABLE IF NOT EXISTS outbox(
        batch TEXT PRIMARY KEY, seq INTEGER NOT NULL, sent INTEGER NOT NULL)"""
    )
    db.execute(
        """INSERT INTO outbox VALUES(?,1,0)
        ON CONFLICT(batch) DO UPDATE SET seq=seq+1""",
        (source,),
    )


def _push(link, source):
    with database() as db:
        r = db.execute(
            """SELECT r.revision,r.samples,o.seq FROM reviews r JOIN outbox o USING(batch)
                        WHERE batch=? AND o.seq>o.sent""",
            (source,),
        ).fetchone()
        if not r:
            return
        samples = json.loads(r["samples"])
        device = get(db, "device")
        stamp = get(db, "reviewed/" + source, "1970-01-01T00:00:00+00:00")
    doc = dict(
        batch=hashlib.sha256(encoded([device, source])).hexdigest(),
        revision=r["revision"],
        seq=r["seq"],
        base=MODEL_SHA256,
        reviewed_at=samples[0]["reviewed_at"] if samples else stamp,
        model=samples[0]["model"] if samples else VERSION,
        rows=[{k: row[k] for k in SAMPLE_FIELDS} for row in samples],
    )
    body = encoded(doc)
    receipt = link.request("review", body)
    if receipt["status"] == "missing":
        paths = {row["sha"]: row["file"] for row in samples}
        for sha in set(receipt["images"]):
            path = safe(storage() / paths[sha])
            if not path.is_relative_to(storage() / "原图"):
                raise ValueError("原图路径不符")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("原图校验不符")
            if link.request("photo/" + sha, data).get("stored") != sha:
                raise ValueError("原图未确认")
        receipt = link.request("review", body)
    expected = dict(
        status="ok",
        batch=doc["batch"],
        revision=doc["revision"],
        seq=doc["seq"],
        digest=hashlib.sha256(body).hexdigest(),
    )
    if receipt != expected:
        raise ValueError("中心回执不符")
    with database(write=True) as db:
        ack = db.execute("UPDATE outbox SET sent=? WHERE batch=? AND seq=?", (doc["seq"], source, doc["seq"]))
        if ack.rowcount:
            # 记录本机核验回执的时间。训练进度须等签收后再向中心读取。
            put(db, "receipt/" + source, dict(
                revision=doc["revision"], seq=doc["seq"], digest=expected["digest"][:12],
                at=now(), generation=get(db, "remote_generation", 0),
            ))


def _compatible(state):
    if (state["base"], state["rules"], state["schema"]) != (MODEL_SHA256, VERSION, classifier.SCHEMA):
        raise ValueError("基础模型或规则版本不匹配")


def _install(state):
    _compatible(state)
    release = state["release"]
    if release:
        if (
            not learning.JOB_ID.fullmatch(release["id"])
            or type(release["serial"]) is not int
            or release["serial"] < 1
        ):
            raise ValueError("版本号不符")
        for k in ("started", "finished"):
            if not datetime.fromisoformat(release[k]).tzinfo:
                raise ValueError("训练时间不符")
        classifier.validate(release["model"], release["digest"])
    progress = state["progress"]
    if not all(
        type(progress[k]) is int and progress[k] >= 0
        for k in ("total", "keep", "drop", "days", "trucks", "new")
    ):
        raise ValueError("进度不符")
    with database(write=True) as db:
        _prepare(db)
        prior = get(db, "release", {})
        if prior and (
            not release
            or release["serial"] < prior["serial"]
            or (
                release["serial"] == prior["serial"]
                and (release["id"], release["digest"]) != (prior["id"], prior["digest"])
            )
        ):
            raise ValueError("不接受旧版或冲突的中心模型")
        if release:
            key = release["id"]
            old = db.execute("SELECT status,digest FROM runs WHERE id=?", (key,)).fetchone()
            if old and (old["status"] != "published" or old["digest"] != release["digest"]):
                raise ValueError("本地版本号冲突")
            # 与本机 accepted 分开，避免把中心训练当成本机上次训练快照。
            if not old or db.execute("SELECT weights FROM runs WHERE id=?", (key,)).fetchone()[0] != encoded(
                release["model"]
            ):
                db.execute(
                    """INSERT OR REPLACE INTO runs(id,status,created,started,finished,weights,digest,note)
                             VALUES(?,'published',?,?,?,?,?,?)""",
                    (
                        key,
                        release["started"],
                        release["started"],
                        release["finished"],
                        encoded(release["model"]),
                        release["digest"],
                        "来自审核中心",
                    ),
                )
            put(db, "release", {k: release[k] for k in ("serial", "id", "digest")})
            put(db, "active", key)
        put(db, "remote", {k: state[k] for k in ("latest", "progress", "conflicts")})
        put(db, "last_sync", now())
        put(db, "remote_generation", get(db, "remote_generation", 0) + 1)


def _ensure_base(link):
    path = resolve_model_path()
    if path.is_file():
        stat = path.stat()
        marker = [str(path), stat.st_size, stat.st_mtime_ns]
        with database() as db:
            if get(db, "base_ok") == marker:
                return
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == MODEL_SHA256:
                with database(write=True) as db:
                    put(db, "base_ok", marker)
                return
        # 不覆盖用户另配的文件，也不替换不明来源的本地版本。
        raise ValueError("本机基础模型不匹配")
    data = link.request("base")
    if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise ValueError("中心基础模型校验失败")
    if not path.exists():
        atomic(path, data)


def sync_once():
    """不阻塞业务线程。一个客户端同一时刻仅有一个进程消费最新快照。"""
    if not enrolled():
        return False
    storage().mkdir(parents=True, exist_ok=True, mode=0o700)
    with learning.lease("center-sync") as acquired:
        if not acquired:
            return False
        error = ""
        link = None
        try:
            with database(write=True) as db:
                _prepare(db)
                batches = [r[0] for r in db.execute("SELECT batch FROM outbox WHERE sent<seq ORDER BY rowid")]
            link = Link(_read_profile(profile_path()))
            state = link.request("state")
            _compatible(state)
            for source in batches:
                try:
                    _push(link, source)
                except (ValueError, KeyError, FileNotFoundError):
                    error = "有批次未获确认，请检查原图、标签和版本。"
                    link.close()
            # 已有反馈的回执独立于模型下载，更新失败不会让已确认的批次反复重传。
            _ensure_base(link)
            _install(link.request("state") if batches else state)
        except PermissionError:
            error = "请检查设备授权或本地目录权限。"
        except ssl.SSLError:
            error = "中心证书校验失败，已停止发送。"
        except (ConnectionError, TimeoutError, http.client.HTTPException, OSError):
            error = "暂时无法连接审核中心。"
        except Exception:
            error = "接入配置、数据或模型校验未通过，保留原版本。"
        finally:
            if link:
                link.close()
        with database(write=True) as db:
            put(db, "sync_error", error)
            put(db, "last_attempt", now())
        return not error


def _loop():
    interval = 15
    while True:
        _WAKE.clear()
        try:
            ok = sync_once()
        except Exception:
            ok = False
        if not ok:
            interval = min(300, interval * 2)
        else:
            interval = 15
        _WAKE.wait(60 if ok else interval)


def kick():
    global _THREAD
    with _LOCK:
        if _THREAD is None or not _THREAD.is_alive():
            _THREAD = threading.Thread(target=_loop, daemon=True, name="screen-center")
            _THREAD.start()
        else:
            _WAKE.set()


def _delivery(db, source, revision, has_queue):
    row = db.execute("SELECT revision FROM reviews WHERE batch=?", (source,)).fetchone()
    if not row:
        return dict(delivery="empty")
    if row["revision"] != revision:
        return dict(delivery="unconfirmed")
    entry = db.execute("SELECT seq,sent FROM outbox WHERE batch=?", (source,)).fetchone() if has_queue else None
    if not entry or entry["sent"] < entry["seq"]:
        return dict(delivery="pending")
    receipt = get(db, "receipt/" + source)
    if not receipt:  # 旧版也先校验回执再更新 sent，但没有保存核验时间和摘要。
        return dict(delivery="received", fresh=bool(get(db, "remote_generation")))
    if receipt["revision"] != revision or receipt["seq"] != entry["seq"]:
        return dict(delivery="unconfirmed")
    return dict(delivery="received", at=receipt["at"], digest=receipt["digest"],
                fresh=get(db, "remote_generation", 0) > receipt["generation"])


def augment(info, batch=None):
    info["central"] = enrolled()
    if batch:
        info["review"] = dict(revision=batch[1], delivery="draft" if not batch[1] else "empty")
    if not info["central"]:
        info["note"] = "单机模式 · 未接入共享审核中心。人工意见保存在本机。" + info["note"]
        return
    info.update(state="idle", latest=None, conflicts=0, note="共享审核中心 · 等待首次连接。")
    try:
        with database() as db:
            meta = get(db, "remote", {})
            error = get(db, "sync_error", "")
            stamp = get(db, "last_sync")
            has_queue = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbox'").fetchone()
            sql = "SELECT count(*) FROM outbox WHERE sent<seq" if has_queue else "SELECT count(*) FROM reviews"
            pending = db.execute(sql).fetchone()[0]
            info.update(pending=pending, last_sync=stamp, sync_error=error)
            if batch and batch[1]:
                info["review"].update(_delivery(db, *batch, has_queue))
            if meta:
                job = meta["latest"]
                info.update(meta, state=job["status"] if job else "idle")
            else:
                job = None
            tip = "共享审核中心" + (" · 上次同步 " + learning._time(stamp) if stamp else " · 等待首次连接")
            tip += f" · 本机待补传 {pending} 批。"
            if error:
                tip += error + " 保留本地结果，联网后自动重试。"
            if job:
                tip += " 最近训练" + learning.STATES.get(job["status"], "") + "。" + job["note"]
            info["note"] = tip
    except FileNotFoundError:
        pass
    except Exception:
        info.update(state="error", note="无法读取本机同步记录，请检查学习库。")
        info.pop("review", None)
