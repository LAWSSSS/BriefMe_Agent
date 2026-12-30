"""内网盛隆审核服务。只在中心机运行；原图按内容寻址，批次提交才生效。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path

from PIL import Image, ImageOps
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import classifier, feedback, learning
from .engine import BLOCKED, MODEL_SHA256, REASONS, STATIONS, VERSION, resolve_model_path
from .feedback import atomic, database, encoded, get, now, put, safe, storage

LOG = logging.getLogger(__name__)
MAX_BLOB = 32 * 1024**2
MAX_META = 16 * 1024**2
MIN_FREE = 10 * 1024**3
FIELDS = {"sha", "group", "day", "station", "label", "original", "reason", "eligible"}


def _require(ok):
    if not ok:
        raise ValueError("invalid review")


def _check_sha(value):
    _require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value))
    return value


def _blob(sha):
    return safe(storage() / "原图" / sha[:2] / (_check_sha(sha) + ".img"))


def store_photo(sha, raw):
    if shutil.disk_usage(storage()).free < MIN_FREE:
        raise OSError("low space")
    _require(len(raw) <= MAX_BLOB and hashlib.sha256(raw).hexdigest() == _check_sha(sha))
    with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP", "BMP")) as im:
        _require(im.width * im.height <= 36_000_000 and not getattr(im, "is_animated", False))
        im.draft("RGB", (960, 540))
        im.load()
        view = ImageOps.exif_transpose(im)
        valid = view.width >= 640 and abs(view.width / view.height - 16 / 9) <= 0.10
    # 元数据是最后写入的就绪标记。断电重传同一内容不会改变标签。
    path = _blob(sha)
    atomic(path, raw)
    atomic(path.with_suffix(".json"), encoded({"shape": valid, "size": len(raw)}))


def _review_rows(doc):
    _require(
        isinstance(doc, dict)
        and set(doc) == {"batch", "revision", "seq", "reviewed_at", "model", "rows", "base"}
    )
    _check_sha(doc["batch"])
    _require(type(doc["seq"]) is int and 0 < doc["seq"] < 2**62)
    _require(isinstance(doc["revision"], str) and learning.JOB_ID.fullmatch(doc["revision"]))
    _require(
        doc["base"] == MODEL_SHA256
        and isinstance(doc["model"], str)
        and re.fullmatch(re.escape(VERSION) + r"(?:\+[a-f0-9]{24})?", doc["model"])
    )
    _require(isinstance(doc["reviewed_at"], str) and len(doc["reviewed_at"]) <= 40)
    reviewed = datetime.fromisoformat(doc["reviewed_at"])
    _require(reviewed.tzinfo is not None)
    _require(type(doc["rows"]) is list and len(doc["rows"]) <= 40000)
    missing, rows = set(), []
    for i, item in enumerate(doc["rows"], 1):
        _require(type(item) is dict and set(item) == FIELDS)
        _require(all(isinstance(item[k], str) for k in FIELDS - {"eligible"}))
        _require(isinstance(item["eligible"], bool))
        sha = _check_sha(item["sha"])
        _check_sha(item["group"])
        _require(date.fromisoformat(item["day"]).isoformat() == item["day"])
        _require(re.fullmatch("[0-9]{1,12}", item["station"]))
        _require(item["label"] in {"keep", "drop"} and item["original"] in feedback.LABELS)
        _require(item["reason"] in REASONS and item["reason"] not in BLOCKED | {"label"})
        path = _blob(sha)
        sidecar = path.with_suffix(".json")
        if not path.is_file() or not sidecar.is_file():
            missing.add(sha)
            continue
        meta = json.loads(sidecar.read_bytes())
        if path.stat().st_size != meta["size"]:
            missing.add(sha)
            continue
        row = dict(
            item,
            batch=doc["batch"],
            revision=doc["revision"],
            reviewed_at=reviewed.isoformat(),
            model=doc["model"],
            uid=str(i),
            source=sha,
            truck=item["group"],
            file=path.relative_to(storage()).as_posix(),
        )
        row["eligible"] = (
            item["eligible"]
            and item["station"] in STATIONS
            and meta["shape"]
            and item["reason"] not in {"station", "shape"}
        )
        rows.append(row)
    return rows, sorted(missing)


def commit_review(client, doc):
    rows, missing = _review_rows(doc)
    batch = client + "/" + doc["batch"]
    signature = hashlib.sha256(encoded(doc)).hexdigest()
    receipt = dict(batch=doc["batch"], revision=doc["revision"], seq=doc["seq"], digest=signature)
    with database(write=True) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS receipts(
            batch TEXT PRIMARY KEY, seq INTEGER, digest TEXT, received TEXT)"""
        )
        old = db.execute("SELECT seq,digest FROM receipts WHERE batch=?", (batch,)).fetchone()
        if old and old["seq"] >= doc["seq"]:
            if old["digest"] != signature:
                return {"status": "stale"}
            if not missing:
                return dict(receipt, status="ok")
        if missing:
            return dict(status="missing", images=missing)
        if shutil.disk_usage(storage()).free < MIN_FREE:
            raise OSError("low space")
        db.execute(
            "INSERT INTO reviews VALUES(?,?,?) "
            "ON CONFLICT(batch) DO UPDATE SET revision=excluded.revision,samples=excluded.samples",
            (batch, doc["revision"], encoded(rows)),
        )
        db.execute("INSERT OR REPLACE INTO receipts VALUES(?,?,?,?)", (batch, doc["seq"], signature, now()))
        feedback._rebuild(db)
        last = db.execute(
            "SELECT snapshot FROM runs WHERE status IN ('accepted','rejected') " "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        put(
            db, "progress", learning._eligibility(get(db, "samples", []), json.loads(last[0]) if last else [])
        )
        put(db, "dirty", True)
    return dict(receipt, status="ok")


def snapshot():
    with database() as db:
        key = get(db, "active", "")
        release = None
        if key:
            model = learning._read_head(db, key)
            row = db.execute(
                "SELECT rowid AS serial,id,started,finished,digest FROM runs WHERE id=?", (key,)
            ).fetchone()
            release = dict(row, model=model)
        latest = db.execute(
            "SELECT id,status,started,finished,note,report FROM runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        job = dict(latest) if latest else None
        if job:
            job["report"] = json.loads(job["report"]) if job["report"] else {}
        progress = get(db, "progress", learning._eligibility([], []))
        return dict(
            base=MODEL_SHA256,
            rules=VERSION,
            schema=classifier.SCHEMA,
            release=release,
            progress=progress,
            latest=job,
            conflicts=get(db, "conflicts", 0),
        )


def supervise(stop, wake):
    # worker 持有独立文件锁。崩溃后重新核实锁，正常拒绝不触发同一批的无限重训。
    while not stop.is_set():
        try:
            with database(write=True) as db:
                dirty = get(db, "dirty", False)
                last = db.execute("SELECT status,finished FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            retry = last and last["status"] == "failed"
            if retry:
                finished = datetime.fromisoformat(last["finished"])
                retry = (datetime.now(finished.tzinfo) - finished).total_seconds() >= 1800
            if dirty or retry or (last and last["status"] in ("running", "queued", "stale")):
                learning.schedule()
        except Exception:
            LOG.exception("检查训练任务失败")
        wake.wait(30)
        wake.clear()


def create_app(access_file, *, train=True):
    wake, stop = threading.Event(), threading.Event()

    @asynccontextmanager
    async def lifespan(app):
        with database(write=True) as db:
            if not db.execute("SELECT 1 FROM runs LIMIT 1").fetchone():
                put(db, "dirty", True)
        if train:
            thread = threading.Thread(target=supervise, args=(stop, wake), daemon=True)
            thread.start()
        yield
        stop.set()
        wake.set()
        if train:
            thread.join(timeout=3)

    def authenticate(header):
        if not re.fullmatch(r"Bearer [a-f0-9]{64}", header):
            return None
        digest = hashlib.sha256(header[7:].encode()).hexdigest()
        for name, expected in json.loads(Path(access_file).read_bytes()).items():
            if secrets.compare_digest(digest, expected) and re.fullmatch("[a-z0-9_-]{1,48}", name):
                return name
        return None

    async def serve(request):
        client = authenticate(request.headers.get("authorization", ""))
        if not client:
            return Response(status_code=403)
        path = request.url.path
        try:
            if path == "/v1/state":
                return JSONResponse(await run_in_threadpool(snapshot))
            if path == "/v1/base":
                return FileResponse(resolve_model_path(), media_type="application/octet-stream")
            limit = MAX_META if path == "/v1/review" else MAX_BLOB
            length = int(request.headers.get("content-length", "0"))
            if not 0 < length <= limit:
                return Response(status_code=413)
            data = bytearray()
            async with asyncio.timeout(60):
                async for chunk in request.stream():
                    data.extend(chunk)
                    _require(len(data) <= length)
            _require(len(data) == length)
            if path == "/v1/review":
                result = await run_in_threadpool(commit_review, client, json.loads(data))
                if result["status"] == "ok":
                    wake.set()
                return JSONResponse(result)
            await run_in_threadpool(store_photo, request.path_params["sha"], bytes(data))
            return JSONResponse({"stored": request.path_params["sha"]})
        except (
            ValueError,
            KeyError,
            TypeError,
            SyntaxError,
            OverflowError,
            RecursionError,
            Image.DecompressionBombError,
        ):
            return Response(status_code=422)
        except (OSError, TimeoutError):
            return Response(status_code=503)

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route("/v1/state", serve),
            Route("/v1/base", serve),
            Route("/v1/review", serve, methods=["POST"]),
            Route("/v1/photo/{sha}", serve, methods=["POST"]),
        ],
    )


def main():
    import uvicorn

    root = Path(os.environ["BRIEFME_HUB_ROOT"]).resolve()
    host = os.environ["BRIEFME_HUB_IP"]
    keydir = root / "private"
    os.environ["SHENGLONG_SCREEN_LEARNING_DIR"] = str(root / "data")
    os.environ["SHENGLONG_SCREEN_MODEL"] = str(keydir / "shenglong-screen-v5.onnx")
    with resolve_model_path().open("rb") as f:
        _require(hashlib.file_digest(f, "sha256").hexdigest() == MODEL_SHA256)
    uvicorn.run(
        create_app(keydir / "clients.json"),
        host=host,
        port=int(os.environ["BRIEFME_HUB_PORT"]),
        access_log=False,
        server_header=False,
        proxy_headers=False,
        limit_concurrency=12,
        ssl_keyfile=str(keydir / "server.key"),
        ssl_certfile=str(keydir / "server.pem"),
    )


if __name__ == "__main__":
    main()
