"""只在隔离学习库中生成模拟标签。无需业务系统、原图或私有 ONNX。"""
from __future__ import annotations

import csv
import hashlib
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.shenglong.screen import classifier, feedback, learning, worker
from agent.shenglong.screen.batch import screen_from_disk
from test_shenglong_review import GOOD, HEADERS, choice, setup_batch, web_batch
from test_shenglong_screen import BAD, BORDER, _engine, _export, _photo


def _records():
    with feedback.database() as db:
        return feedback.get(db, "samples", [])


def test_export_archives_only_manual_differences_as_original_bytes(tmp_path):
    job, photos = setup_batch(tmp_path)
    request = choice(job, {"000001": "drop", "000002": "keep", "000003": "keep", "000004": "keep"}, 3)
    result = job.publish(request)
    assert result["feedback"] == {"removed": 1, "rescued": 1, "resolved": 1}
    folder = Path(result["directory"]) / feedback.FOLDER
    index = job.download(result["revision"], "feedback")[0]
    records = list(csv.DictReader(index.open(encoding="utf-8-sig")))
    assert len(records) == 3
    for i, entry in enumerate(records):
        assert (folder / entry["图片路径"]).read_bytes() == photos[i].read_bytes()
        assert entry["SHA256"] == hashlib.sha256(photos[i].read_bytes()).hexdigest()
        assert ("待复核定稿" in entry["图片路径"]) == (i == 1)
    assert len(_records()) == 2  # 测试图 2 和 3 的 JPEG 内容相同
    assert job.publish(request) == result and len(_records()) == 2
    assert not learning.status()["latest"]
    for day in result["days"]:
        with zipfile.ZipFile(job.download(result["revision"], day["date"])[0]) as archive:
            assert all(s.startswith("images/") for s in archive.namelist())
            assert "images/" + photos[0].name not in archive.namelist()
    undo = job.publish(choice(job, revision=result["revision"]))
    assert not _records() and folder.exists()
    assert not (Path(undo["directory"]) / feedback.FOLDER).exists()


def test_auto_and_draft_are_not_human_feedback_but_offline_apply_is(tmp_path):
    a = _photo(tmp_path)
    _photo(tmp_path, 10)
    _photo(tmp_path, 20)
    initial = screen_from_disk(tmp_path, engine=_engine(GOOD, BORDER, BAD))
    saved = _export(tmp_path, initial, {"000001": "drop", "000003": "keep"})
    assert not feedback.storage().exists()
    a_raw = a.read_bytes()
    for _ in range(2):
        result = screen_from_disk(tmp_path, review=saved, engine=_engine(GOOD, BORDER, BAD))
        assert result["feedback"] == dict(removed=1, rescued=1, resolved=0)
        folder = Path(result["output_dir"]) / feedback.FOLDER
        assert len(_records()) == 2 and (folder / feedback.INDEX).exists()
        assert next((folder / "人工改判/初筛入包_人工不入包").iterdir()).read_bytes() == a_raw
    a.unlink()
    assert any((feedback.storage() / r["file"]).read_bytes() == a_raw for r in _records())


def test_new_drop_is_validated_before_publication(tmp_path):
    job, photos = setup_batch(tmp_path)
    photos[0].write_bytes(b"changed since approval")
    with pytest.raises(ValueError, match="改变"):
        job.publish(choice(job, {"000001": "drop"}, 1))
    assert not job._current() and not feedback.storage().exists()
    assert not list(job.directory.iterdir())


def test_no_label_or_bad_shape_cannot_teach_model(tmp_path):
    _photo(tmp_path, station="71")
    _photo(tmp_path, 2, label="unknown_0")
    result = screen_from_disk(tmp_path, engine=_engine(), scan_only=True)
    index = json.loads(Path(result["manifest"]).read_text())["rows"]
    changes = {r["id"]: "keep" for r in index if r["reason"] == "station"}
    final = screen_from_disk(tmp_path, review=_export(tmp_path, result, changes), engine=_engine())
    assert final["feedback"]["resolved"] == 1
    assert _records() == []


def test_conflicting_votes_quarantined_until_corrected(tmp_path):
    job, photos = setup_batch(tmp_path)
    first = job.publish(choice(job, {"000002": "keep"}, 3))
    second = screen_from_disk(tmp_path, sources=[photos[1]], engine=_engine(BORDER), scan_only=True)
    save = _export(tmp_path, second, {"000001": "drop"})
    screen_from_disk(tmp_path, review=save, engine=_engine(BORDER))
    assert len(_records()) == 0 and learning.status()["conflicts"] == 1
    with (feedback.storage() / "标签冲突.csv").open(encoding="utf-8-sig") as f:
        assert len(list(csv.DictReader(f))) == 2
    job.publish(choice(job, {"000002": "drop"}, 2, revision=first["revision"]))
    assert _records()[0]["label"] == "drop" and learning.status()["conflicts"] == 0


def test_feedback_only_requires_explicit_intent_and_correct_display(tmp_path, monkeypatch):
    import app

    client, url, job, photos, session = web_batch(monkeypatch, tmp_path)
    payload = choice(job, {"000001": "drop", "000004": "drop"}, 0)
    with client:
        assert client.get(url + "/training").json()["state"] == "idle"
        assert client.get(url + "/training", headers={"Host": "untrusted.invalid"}).status_code == 403
        assert client.post(url + "/export", json=payload, headers=HEADERS).status_code == 409
        payload["feedback_only"] = True
        result = client.post(url + "/export", json=payload, headers=HEADERS).json()
        assert not result["days"] and not list(job.directory.rglob("*.zip"))
        assert result["feedback"]["removed"] == 2
        assert client.get(url + "/training").json()["progress"]["drop"] == 2
        assert client.get(url + "/files/" + result["revision"] + "/feedback").status_code == 200
        view = app._output_view(session)
        assert "已保存审核结果" in view[0] and "无入包图" in view[2]
        assert "回流明细.csv" in view[1] and "已导出分类包" not in view[0]


def test_failed_registration_keeps_recoverable_export(tmp_path, monkeypatch):
    job, _ = setup_batch(tmp_path)
    req = choice(job, {"000001": "drop"}, 1)
    with monkeypatch.context() as m:
        m.setattr(learning, "collect", MagicMock(side_effect=OSError("no space")))
        result = job.publish(req)
    assert result["warning"] and (Path(result["directory"]) / feedback.FOLDER).is_dir()
    assert not feedback.storage().exists()
    retry = job.publish(req)
    assert "warning" not in retry and retry["revision"] == result["revision"]
    assert len(_records()) == 1


def _set(n=80):
    return [dict(sha=f"{i:064x}", group=str(i // 10), label="keep" if i % 2 else "drop",
                 station="36", day=f"2026-10-{1 + i // 40:02d}",
                 part="validation" if (i // 10) % 4 == 1 else "train") for i in range(n)]


def _install(rows):
    with feedback.database(write=True) as db:
        feedback.put(db, "samples", rows)


def _jobs():
    with feedback.database() as db:
        return [dict(row) for row in db.execute("SELECT id, status, pid FROM runs ORDER BY rowid")]


def test_need_balance_trucks_and_new_labels_before_training():
    rows = _set()
    assert not learning._eligibility(rows, [])["needed"]
    for invalid in [rows[:-1], [dict(r, label="drop") for r in rows],
                    [dict(r, group="one") for r in rows], [dict(r, day="one") for r in rows],
                    [dict(r, part="train") for r in rows]]:
        assert learning._eligibility(invalid, [])["needed"]
    assert learning._eligibility(_set(119), rows)["needed"]
    assert not learning._eligibility(_set(120), rows)["needed"]
    assert learning._eligibility(rows, rows)["new"] == 0


def test_parallel_recheck_only_one_queued_and_restart_recovers_crash(monkeypatch):
    _install(_set())
    launch = MagicMock(return_value=42)
    monkeypatch.setattr(learning, "_launch", launch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: learning.schedule(), range(8)))
    launch.assert_called_once()
    key = _jobs()[0]["id"]
    with feedback.database(write=True) as db:
        db.execute("UPDATE runs SET status='running' WHERE id=?", (key,))
    with learning.lease(key) as locked:
        assert locked
        learning.resume()
        launch.assert_called_once()
    learning.resume()
    assert launch.call_count == 2
    assert [j["status"] for j in _jobs()] == ["interrupted", "queued"]


def _fixture(row, model):
    value = float(row["label"] == "keep")
    return dict(row, features=[value] * classifier.SIZE, base="review", reason="sparse")


def _train(monkeypatch):
    pytest.importorskip("numpy")
    _install(_set())
    monkeypatch.setattr(learning, "_launch", lambda *a: 42)
    monkeypatch.setattr(worker, "ScreeningModel", MagicMock())
    monkeypatch.setattr(worker, "_extract", _fixture)
    learning.schedule()
    key = _jobs()[0]["id"]
    worker.work(key, None)
    return key


def test_real_fit_selects_validated_head_but_new_failure_keeps_previous(monkeypatch):
    key = _train(monkeypatch)
    info = learning.status()
    assert info["active"] == key and info["state"] == "accepted"
    assert info["trained_at"] and "训练完成于" in info["title"] and "用时" in info["title"]
    import app
    hint = app._quick_prompt_hint_html("检查本机原图", "初筛保存目录下全部日期的【盛隆】检判原图并打开人工复核页")
    assert key[:8] in hint and "训练完成于" in hint
    assert "训练完成于" not in app._quick_prompt_hint_html("其他业务", "下载报表")
    report = info["latest"]["report"]
    assert (report["train"], report["validation"], report["validation_trucks"]) == (60, 20, 2)
    model = learning.select_head()[1]
    for i, expected in enumerate(("drop", "keep")):
        x = [float(i)] * classifier.SIZE
        assert classifier.decide(model, "36", "review", "sparse", x)[0] == expected
        for reason in ("novel", "view", "side", "soft", "crop", "background"):
            assert classifier.decide(model, "36", "review", reason, x)[:2] == ("review", reason)
        assert classifier.decide(model, "53", "review", "sparse", x)[0] == "review"
        opposite = "keep" if expected == "drop" else "drop"
        assert classifier.decide(model, "36", opposite, "ok", x)[0] == "review"
    learning.schedule()
    assert len(_jobs()) == 1
    _install(_set(120))
    learning.schedule()
    bad = _jobs()[-1]["id"]
    assert key != bad
    monkeypatch.setattr(worker, "_extract", lambda r, m: dict(_fixture(r, m), features=[.5] * classifier.SIZE))
    worker.work(bad, None)
    assert learning.status()["state"] == "rejected" and learning.select_head()[0] == key
    with feedback.database(write=True) as db:
        db.execute("UPDATE runs SET digest='bad' WHERE id=?", (key,))
    assert learning.select_head()[0] == "" and learning.select_head()[2]
    with pytest.raises(ValueError, match="不可用"):
        learning.select_head(key)


def test_old_offline_replay_pins_head_and_legacy_baseline(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    _photo(tmp_path)
    legacy = screen_from_disk(tmp_path, engine=_engine(BORDER), scan_only=True)
    old = _export(tmp_path, legacy, {})
    key = _train(monkeypatch)
    engine = SimpleNamespace(measure=lambda _: (BORDER, np.zeros((10, 10, 4)), np.zeros((20, 20, 3))))
    live = screen_from_disk(tmp_path, engine=engine, scan_only=True)
    doc = json.loads(Path(live["manifest"]).read_text())
    assert doc["head"] == key and doc["batch"] != json.loads(Path(legacy["manifest"]).read_text())["batch"]
    replay = screen_from_disk(tmp_path, review=old, engine=_engine(BORDER))
    assert replay["screen_model"] == "sl-v5.1"
    current = _export(tmp_path, live, {}, head=key)
    with feedback.database(write=True) as db:
        feedback.put(db, "active", "")
    assert key[:8] in screen_from_disk(tmp_path, review=current, engine=engine)["screen_model"]
    with pytest.raises(ValueError, match="不可用"):
        screen_from_disk(tmp_path, review=_export(tmp_path, live, {}, head="abcdef" * 4), engine=engine)


def test_interrupted_or_stale_training_never_replaces_valid_head(monkeypatch):
    key = _train(monkeypatch)
    rows = _set(120)
    _install(rows)
    learning.schedule()
    pending = _jobs()[-1]["id"]
    _install(rows[1:])
    worker.work(pending, None)
    assert _jobs()[1]["status"] == "stale" and learning.select_head()[0] == key
    assert _jobs()[-1]["status"] == "queued"
    monkeypatch.setattr(worker, "_extract", MagicMock(side_effect=ValueError("hash mismatch")))
    with pytest.raises(ValueError):
        worker.work(_jobs()[-1]["id"], None)
    assert learning.status()["state"] == "failed" and learning.select_head()[0] == key


def test_independent_rescan_cannot_erase_another_batches_manual_choices(tmp_path):
    first, _ = setup_batch(tmp_path)
    second, _ = setup_batch(tmp_path)
    result = first.publish(choice(first, {"000001": "drop"}, 1))
    assert second.batch == first.batch and second.meta["review_id"] != first.meta["review_id"]
    second.publish(choice(second))
    assert len(_records()) == 1
    first.publish(choice(first, revision=result["revision"]))
    assert not _records()


def test_learning_status_command_reads_without_scheduling(monkeypatch, capsys):
    from agent.shenglong.screen.__main__ import main

    _install(_set())
    launch = MagicMock()
    monkeypatch.setattr(learning, "_launch", launch)
    assert main(["--learning-status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "idle"
    launch.assert_not_called()


def test_only_mistakes_or_a_single_new_wrong_release_blocks_activation():
    pytest.importorskip("numpy")
    rows = [_fixture(r, None) for r in _set()]
    model = classifier.fit([r for r in rows if r["part"] == "train"], {"36"})
    validation = [r for r in rows if r["part"] == "validation"]
    inverted = [dict(r, base="drop" if r["label"] == "keep" else "keep") for r in validation]
    assert "临界图片" in classifier.evaluate(inverted, model, None)[1]
    validation[0]["label"] = "keep"
    assert "临界图" in classifier.evaluate(validation, model, None)[1]


def test_pending_job_never_blocks_new_feedback_or_double_starts(monkeypatch):
    _install(_set())
    launch = MagicMock(return_value=11)
    monkeypatch.setattr(learning, "_launch", launch)
    learning.schedule()
    _install(_set(120))
    learning.schedule()
    assert learning.status()["progress"]["total"] == 120
    launch.assert_called_once()


def test_launch_failure_is_recorded_and_retry_is_safe(monkeypatch):
    _install(_set())
    monkeypatch.setattr(learning, "_launch", MagicMock(side_effect=OSError("spawn failure")))
    learning.schedule()
    assert learning.status()["state"] == "failed"
    monkeypatch.setattr(learning, "_launch", MagicMock(return_value=43))
    learning.schedule()
    assert [r["status"] for r in _jobs()] == ["failed", "queued"]
