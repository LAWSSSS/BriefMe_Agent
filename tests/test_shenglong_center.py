"""共享回流的离线测试。客户端与中心使用分离的临时数据库，禁止访问真实业务。"""

import hashlib
import io
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from agent.shenglong.screen import center, classifier, feedback, hub, learning
from agent.shenglong.screen.engine import MODEL_SHA256, VERSION
from test_shenglong_review import choice, setup_batch


@pytest.fixture
def member(tmp_path, monkeypatch):
    monkeypatch.setenv(center.PROFILE_ENV, str(tmp_path / "unused.bmprofile"))
    monkeypatch.setattr(center, "kick", MagicMock())
    monkeypatch.setattr(learning, "_launch", MagicMock(side_effect=AssertionError("本地启动训练")))
    monkeypatch.setattr(center, "_read_profile", lambda path: {})
    monkeypatch.setattr(center, "_ensure_base", lambda link: None)
    return tmp_path / "unused.bmprofile"


def picture():
    stream = io.BytesIO()
    Image.new("RGB", (960, 540), (14, 30, 70)).save(stream, format="PNG")
    return stream.getvalue()


def manifest():
    row = dict(
        sha=hashlib.sha256(picture()).hexdigest(),
        group="c" * 64,
        label="keep",
        original="review",
        eligible=True,
        reason="sparse",
        day="2026-01-01",
        station="36",
    )
    return dict(
        batch="a" * 64,
        seq=1,
        revision="b" * 24,
        base=MODEL_SHA256,
        model=VERSION,
        reviewed_at=feedback.now(),
        rows=[row],
    )


def state():
    return dict(
        base=MODEL_SHA256,
        rules=VERSION,
        schema=classifier.SCHEMA,
        release=None,
        progress=learning._eligibility([], []),
        conflicts=0,
        latest=None,
    )


class MemoryLink:
    def __init__(self, callback=None):
        self.blobs = {}
        self.reviews = []
        self.callback = callback

    def request(self, path, data=None):
        if path == "state":
            return state()
        if path.startswith("photo/"):
            sha = hashlib.sha256(data).hexdigest()
            assert path == "photo/" + sha
            self.blobs[sha] = data
            return {"stored": sha}
        assert path == "review"
        doc = json.loads(data)
        missing = [row["sha"] for row in doc["rows"] if row["sha"] not in self.blobs]
        if missing:
            return dict(status="missing", images=missing)
        self.reviews.append(doc)
        if self.callback:
            self.callback()
        return dict(
            status="ok",
            batch=doc["batch"],
            revision=doc["revision"],
            seq=doc["seq"],
            digest=hashlib.sha256(data).hexdigest(),
        )

    def close(self):
        pass


def test_offline_export_then_retry_and_undo(member, tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    req = choice(job, {"000001": "drop", "000002": "keep", "000004": "keep"}, 2)
    result = job.publish(req)
    assert result["feedback"]["agreed"] == 1
    assert learning.status()["pending"] == 1
    learning._launch.assert_not_called()
    monkeypatch.setattr(center, "Link", MagicMock(side_effect=ConnectionError()))
    assert center.sync_once() is False
    assert learning.status()["sync_error"] and learning.status()["pending"] == 1
    link = MemoryLink()
    monkeypatch.setattr(center, "Link", lambda _: link)
    assert center.sync_once()
    assert len(link.blobs) == 3 and len(link.reviews) == 1
    assert all("source" not in x and "file" not in x and "truck" not in x for x in link.reviews[0]["rows"])
    assert learning.status()["pending"] == 0
    job.publish(req)
    assert center.sync_once() and len(link.reviews) == 1
    job.publish(choice(job, revision=result["revision"]))
    assert center.sync_once() and link.reviews[-1]["rows"] == []
    assert link.reviews[-1]["seq"] == 2
    assert learning.status()["pending"] == 0


def test_newer_choice_during_upload_survives_old_receipt(member, tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    first = job.publish(choice(job, {"000002": "keep"}, 3))
    new_req = choice(job, {"000002": "drop"}, 2, revision=first["revision"])
    link = MemoryLink(lambda: job.publish(new_req))
    monkeypatch.setattr(center, "Link", lambda _: link)
    assert center.sync_once()
    assert learning.status()["pending"] == 1
    link.callback = None
    assert center.sync_once()
    assert [doc["seq"] for doc in link.reviews] == [1, 2]
    assert learning.status()["pending"] == 0


def test_existing_offline_reviews_can_join_without_rescreening(tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    job.publish(choice(job, {"000002": "keep"}, 3))
    with feedback.database(write=True) as db:
        db.execute("DROP TABLE outbox")  # 旧版数据库
    monkeypatch.setenv(center.PROFILE_ENV, str(tmp_path / "example.bmprofile"))
    monkeypatch.setattr(center, "_read_profile", lambda p: {})
    monkeypatch.setattr(center, "_ensure_base", lambda link: None)
    link = MemoryLink()
    monkeypatch.setattr(center, "Link", lambda p: link)
    assert center.sync_once() and len(link.reviews) == 1


def test_acknowledgement_loss_never_drops_batch(member, tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    job.publish(choice(job, {"000002": "keep"}, 3))
    link = MemoryLink(lambda: (_ for _ in ()).throw(ConnectionResetError()))
    monkeypatch.setattr(center, "Link", lambda p: link)
    assert not center.sync_once()
    link.callback = None
    assert center.sync_once()
    assert link.reviews[0] == link.reviews[1] and len(link.blobs) == 1


def test_endpoint_auth_scoping_conflict_and_revisions(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "MIN_FREE", 0)
    path = tmp_path / "devices"
    keys = ["1" * 64, "2" * 64]
    path.write_text(json.dumps({n: hashlib.sha256(k.encode()).hexdigest() for n, k in zip(("a", "b"), keys)}))
    doc = manifest()
    sha = doc["rows"][0]["sha"]
    with TestClient(hub.create_app(path, train=False)) as c:
        assert c.get("/v1/state").status_code == 403
        assert c.get("/v1/base").status_code == 403
        assert c.post("/v1/review", json=doc).status_code == 403
        c.headers["Authorization"] = "Bearer " + keys[0]
        assert c.post("/v1/review", json=doc).json()["images"] == [sha]
        assert c.get("/v1/state").json()["progress"]["total"] == 0
        assert c.post("/v1/photo/" + sha, content=b"wrong").status_code == 422
        assert c.post("/v1/photo/" + sha, content=picture()).status_code == 200
        first = c.post("/v1/review", json=doc).json()
        assert first["status"] == "ok" and c.post("/v1/review", json=doc).json() == first
        assert c.get("/v1/photo/" + sha).status_code == 405
        c.headers["Authorization"] = "Bearer " + keys[1]
        assert c.post("/v1/review", json=doc).json()["status"] == "ok"
        assert c.get("/v1/state").json()["progress"]["total"] == 1
        other = dict(doc, seq=2, rows=[dict(doc["rows"][0], label="drop")])
        assert c.post("/v1/review", json=other).json()["status"] == "ok"
        data = c.get("/v1/state").json()
        assert data["conflicts"] == 1 and data["progress"]["total"] == 0
        assert c.post("/v1/review", json=doc).json()["status"] == "stale"
        assert c.post("/v1/review", json=dict(other, rows=[])).json()["status"] == "stale"
        assert c.post("/v1/review", json=dict(doc, seq=3, rows=[])).json()["status"] == "ok"
        assert c.get("/v1/state").json()["progress"]["keep"] == 1
        path.write_text("{}")
        assert c.get("/v1/state").status_code == 403


@pytest.mark.parametrize(
    "bad",
    [
        {"group": "../escape"},
        {"sha": "abcd"},
        {"day": "not-a-date"},
        {"eligible": "false"},
        {"label": "skip"},
        {"file": "/outside"},
    ],
)
def test_invalid_upload_never_changes_server(bad):
    doc = manifest()
    doc["rows"][0].update(bad)
    with pytest.raises(ValueError):
        hub.commit_review("client", doc)
    assert not feedback.storage().exists()


def test_only_valid_new_heads_can_be_activated(member):
    base = state()
    size = classifier.SIZE
    model = dict(
        mean=[0.0] * size,
        scale=[1.0] * size,
        weights=[0.0] * size,
        bias=0.0,
        stations=["36"],
        schema=classifier.SCHEMA,
        base=MODEL_SHA256,
        rules=VERSION,
    )
    key = "e" * 24
    base["release"] = dict(
        id=key,
        serial=3,
        digest=classifier.fingerprint(model),
        started=feedback.now(),
        finished=feedback.now(),
        model=model,
    )
    base["latest"] = dict(status="accepted", note="测试", report={})
    center._install(base)
    assert learning.select_head()[0] == key and learning.status()["state"] == "accepted"
    assert learning.status()["trained_at"]
    for bad in ({"serial": 2}, {"id": "d" * 24}, {"digest": "0" * 64}, {"model": dict(model, base="other")}):
        copy = deepcopy(base)
        copy["release"].update(bad)
        with pytest.raises(ValueError):
            center._install(copy)
        assert learning.select_head()[0] == key
    base["release"].update(serial=4, id="f" * 24)
    center._install(base)
    assert learning.select_head()[0] == "f" * 24 and learning.select_head(key)[0] == key
    assert learning.select_head("")[:2] == ("", None)


def test_private_model_install_hash_and_fallback(tmp_path, monkeypatch):
    path = tmp_path / "m.onnx"
    monkeypatch.setattr(center, "resolve_model_path", lambda: path)
    fake = MagicMock()
    fake.request.return_value = b"corrupt"
    with pytest.raises(ValueError):
        center._ensure_base(fake)
    assert not path.exists()
    fake.request.return_value = b"fixture"
    monkeypatch.setattr(center, "MODEL_SHA256", hashlib.sha256(b"fixture").hexdigest())
    center._ensure_base(fake)
    assert path.read_bytes() == b"fixture"
    with feedback.database(write=True):
        pass
    path.write_bytes(b"own-model")
    with pytest.raises(ValueError):
        center._ensure_base(fake)
    assert path.read_bytes() == b"own-model"


def test_feedback_receipt_survives_failed_model_install(member, tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    job.publish(choice(job, {"000002": "keep"}, 3))
    link = MemoryLink()
    monkeypatch.setattr(center, "Link", lambda p: link)
    monkeypatch.setattr(center, "_ensure_base", MagicMock(side_effect=ValueError()))
    assert not center.sync_once()
    assert len(link.reviews) == 1
    assert learning.status()["pending"] == 0
    assert learning.status()["sync_error"]


def test_join_waits_for_local_worker_and_protects_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    profile = tmp_path / "private.bmprofile"
    monkeypatch.setattr(
        center, "_read_profile", lambda p: {"client": "one"} if p == profile else json.loads(p.read_bytes())
    )
    with feedback.database(write=True) as db:
        db.execute("INSERT INTO runs(id,status) VALUES('test','running')")
    with pytest.raises(RuntimeError):
        center.join(profile)
    assert not center.enrolled()
    with feedback.database(write=True) as db:
        db.execute("UPDATE runs SET status='rejected'")
    center.join(profile)
    assert center.enrolled()
    different = tmp_path / "different.bmprofile"
    different.write_bytes(feedback.encoded({"client": "two"}))
    with pytest.raises(ValueError):
        center.join(different)
    assert center._read_profile(center.profile_path())["client"] == "one"


def test_review_receipt_with_separate_hub_and_current_limits(member, tmp_path, monkeypatch):
    """用独立的中心库走完实际收件、去重、条件判断和撤销，不启动训练。"""
    monkeypatch.setattr(hub, "MIN_FREE", 0)
    server = tmp_path / "server"
    with monkeypatch.context() as m:
        m.setenv("SHENGLONG_SCREEN_LEARNING_DIR", str(server))
        with feedback.database(write=True):
            pass

    class LocalHub:
        def request(self, path, data=None):
            with monkeypatch.context() as m:
                m.setenv("SHENGLONG_SCREEN_LEARNING_DIR", str(server))
                if path == "state":
                    return hub.snapshot()
                if path == "review":
                    return hub.commit_review("test", json.loads(data))
                sha = path.removeprefix("photo/")
                hub.store_photo(sha, data)
                return {"stored": sha}

        def close(self):
            pass

    monkeypatch.setattr(center, "Link", lambda _: LocalHub())
    job, _ = setup_batch(tmp_path / "review")
    assert job.training()["review"]["delivery"] == "draft"
    assert center.sync_once()
    empty = job.publish(choice(job))
    assert job.training()["review"]["delivery"] == "empty"
    result = job.publish(choice(job, {"000001": "drop", "000004": "keep"}, 1, empty["revision"]))
    assert result["manual"] == {"drop": 1, "keep": 1}
    assert job.training()["review"]["delivery"] == "pending"
    assert center.sync_once()
    info = job.training()
    receipt = info["review"]
    assert receipt["delivery"] == "received" and receipt["fresh"] and receipt["at"]
    assert receipt["revision"] == result["revision"] and len(receipt["digest"]) == 12
    assert info["progress"]["total"] == 2 and "有效图 2/80" in info["progress"]["needed"]
    assert info["state"] == "idle" and info["pending"] == 0
    other, _ = setup_batch(tmp_path / "other")
    assert other.training()["review"]["delivery"] == "draft"
    job.publish(choice(job, revision=result["revision"]))
    assert job.training()["review"] == {"delivery": "pending", "revision": empty["revision"]}
    assert center.sync_once()
    assert job.training()["progress"]["total"] == 0
    assert job.training()["review"]["digest"] != receipt["digest"]
    learning._launch.assert_not_called()


def test_old_snapshot_and_invalid_receipt_are_not_confirmation(member, tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    link = MemoryLink()
    monkeypatch.setattr(center, "Link", lambda _: link)
    assert center.sync_once()
    job.publish(choice(job, {"000002": "keep"}, 3))
    request = link.request

    def invalid(path, data=None):
        response = request(path, data)
        if response.get("status") == "ok":
            response["digest"] = "0" * 64
        return response

    monkeypatch.setattr(link, "request", invalid)
    assert not center.sync_once()
    assert job.training()["review"]["delivery"] == "pending"
    monkeypatch.setattr(link, "request", request)
    with monkeypatch.context() as m:
        m.setattr(center, "_ensure_base", MagicMock(side_effect=ValueError()))
        assert not center.sync_once()
    receipt = job.training()["review"]
    assert receipt["delivery"] == "received" and not receipt["fresh"]
    assert center.sync_once()
    assert job.training()["review"]["fresh"]
    assert len(link.reviews) == 2  # 收件已确认，后续仅更新进度。
