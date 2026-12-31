"""分类入库沿用实际 ZIP 比对、任务记录和回查逻辑。仅替换金睛网络层。"""

import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.shenglong import review_upload, uploader
from agent.shenglong.screen.batch import DATASET
from agent.yongfeng import scrap_uploader
from test_shenglong_review import DAY, NEXT, HEADERS, choice, setup_batch, web_batch


@pytest.fixture
def platform(tmp_path, monkeypatch, request):
    target_id = getattr(request, "param", 26999)
    monkeypatch.setattr(scrap_uploader, "UPLOAD_LOCK_PATH", tmp_path / "upload.lock")
    client = MagicMock()
    monkeypatch.setattr(review_upload, "AthenaClient", lambda: client)
    client.cfg = SimpleNamespace(
        base_url="https://pre-athena-mv.cisdigital.cn", namespace=1, username="mock", password="mock"
    )
    client.get_dataset.return_value = {"name": "模拟分类", "id": target_id, "namespace": 1}
    client.find_running_import_job.return_value = None
    visible, jobs, sent = set(), {}, []

    def names(target, date):
        assert target == target_id
        return {name for name in visible if date in name}

    def put(signature, path):
        assert path.name == (DATASET if target_id in (26999, 27053) else "废钢分类数据集.zip")
        with zipfile.ZipFile(path) as z:
            assert all(Path(x).parent.as_posix() == "images" for x in z.namelist())
            sent.append({Path(x).name for x in z.namelist()})

    def create(target, key):
        assert target == target_id
        jobs[len(sent)] = sent[-1]
        return len(sent)

    def finish(job):
        visible.update(jobs[job])
        return {"status": 3, "info": {"success": len(jobs[job]), "total": len(jobs[job])}}

    client.list_dataset_image_names.side_effect = names
    client.get_upload_signature.return_value = {"key": "mock"}
    client.put_zip_to_minio.side_effect = put
    client.create_import_job.side_effect = create
    client.wait_job.side_effect = finish
    return SimpleNamespace(client=client, visible=visible, sent=sent, finish=finish)


def request_for(batch, result):
    return dict(
        batch=batch.batch, revision=result["revision"], confirm=True, keep=result["keep"], target=26999
    )


def test_two_days_restricted_to_reviewed_classification_and_verified_by_name(tmp_path, monkeypatch, platform):
    client, url, batch, photos, _ = web_batch(monkeypatch, tmp_path)
    with client:
        result = client.post(
            url + "/export", headers=HEADERS, json=choice(batch, {"000001": "drop", "000002": "keep"})
        ).json()
        assert 26999 not in uploader.TARGETS.values()
        platform.client.login.assert_not_called()
        data = request_for(batch, result)
        assert client.post(url + "/upload", json=data).status_code == 403
        for bad in (
            {"path": "other.zip"},
            {"target": 27564},
            {"batch": "x"},
            {"revision": "a" * 24},
            {"keep": 99},
            {"confirm": False},
        ):
            assert client.post(url + "/upload", headers=HEADERS, json=data | bad).status_code == 409
        platform.client.login.assert_not_called()
        response = client.post(url + "/upload", headers=HEADERS, json=data).json()
        assert response["ok"] and "2/2 张" in response["summary"]
        assert platform.sent == [{photos[1].name}, {photos[3].name}]
        assert [r["date"] for r in response["days"]] == [DAY, NEXT]
        assert "2/2 张" in client.get(url).text
        import app
        from agent import artifacts

        assert app._output_status(artifacts.load_artifact_history()[0]) == "分类图已核对入库"
        assert (Path(result["directory"]) / review_upload.REPORT).is_file()
        again = client.post(url + "/upload", headers=HEADERS, json=data).json()
        assert [r["status"] for r in again["days"]] == ["skipped", "skipped"]
        assert platform.client.create_import_job.call_count == 2


def test_lost_receipt_reconciled_before_later_dates(tmp_path, platform):
    batch, _ = setup_batch(tmp_path)
    data = request_for(batch, batch.publish(choice(batch)))
    platform.client.wait_job.side_effect = TimeoutError("secret")
    failed = review_upload.submit(batch, data)
    assert not failed["ok"] and "secret" not in str(failed)
    assert len(platform.sent) == 1
    platform.client.get_job_status.return_value = {"status": 1}
    assert not review_upload.submit(batch, data)["ok"]
    assert len(platform.sent) == 1
    platform.client.get_job_status.side_effect = platform.finish
    platform.client.wait_job.side_effect = platform.finish
    result = review_upload.submit(batch, data)
    assert result["ok"] and len(platform.sent) == 2
    assert [d["status"] for d in result["days"]] == ["skipped", "uploaded"]


def test_old_empty_changed_and_busy_exports_never_submitted(tmp_path, platform):
    batch, photos = setup_batch(tmp_path)
    data = request_for(batch, batch.publish(choice(batch)))
    with batch.approved_packages(batch.batch, data["revision"], data["keep"]):
        with pytest.raises(ValueError):
            review_upload.submit(batch, data)
        with pytest.raises(ValueError):
            batch.publish(choice(batch))
    next_choice = choice(batch, {"000001": "drop", "000004": "drop"}, n=0, revision=data["revision"])
    next_choice["feedback_only"] = True
    blank = batch.publish(next_choice)
    for invalid in (data, request_for(batch, blank)):
        with pytest.raises(ValueError):
            review_upload.submit(batch, invalid)
    current = batch.publish(choice(batch, revision=blank["revision"]))
    photos[3].write_bytes(b"changed")
    with pytest.raises(ValueError):
        review_upload.submit(batch, request_for(batch, current))
    platform.client.login.assert_not_called()


def test_one_corrupt_member_stops_all_days_before_login(tmp_path, platform):
    batch, _ = setup_batch(tmp_path)
    data = request_for(batch, batch.publish(choice(batch)))
    last, _ = batch.download(data["revision"], NEXT)
    with zipfile.ZipFile(last, "a") as z:
        z.writestr("images/extra.jpg", b"extra")
    with pytest.raises(ValueError):
        review_upload.submit(batch, data)
    platform.client.login.assert_not_called()


def test_destination_and_credentials_checked_before_upload(tmp_path, platform):
    batch, _ = setup_batch(tmp_path)
    data = request_for(batch, batch.publish(choice(batch)))
    platform.client.cfg.namespace = 2
    assert not review_upload.submit(batch, data)["ok"]
    platform.client.cfg.namespace = 1
    platform.client.cfg.password = ""
    assert "账号密码" in review_upload.submit(batch, data)["error"]
    platform.client.login.assert_not_called()
    platform.client.cfg.password = "fixture"
    platform.client.get_dataset.return_value["id"] = 27564
    assert not review_upload.submit(batch, data)["ok"]
    platform.client.put_zip_to_minio.assert_not_called()


def test_same_day_existing_names_only_upload_delta(tmp_path, platform):
    batch, photos = setup_batch(tmp_path)
    platform.visible.add(photos[0].name)
    result = batch.publish(choice(batch, {"000002": "keep", "000004": "drop"}))
    report = review_upload.submit(batch, request_for(batch, result))
    assert report["ok"] and "2/2 张" in report["summary"]
    assert platform.sent == [{photos[1].name}]


def test_transition_instructions_only_after_download_and_other_uploads_succeed():
    from agent.shenglong.screen_route import REVIEW_COMMAND, next_step

    for result in ({"success": 1}, {"skipped_existing": 3}):
        assert REVIEW_COMMAND in next_step(result)
        assert REVIEW_COMMAND not in next_step(result | {"failed": 1})
        assert REVIEW_COMMAND not in next_step(result | {"upload_failed": True})
    assert REVIEW_COMMAND not in next_step({})


@pytest.mark.parametrize("platform", [28434], indirect=True)
def test_yongfeng_review_isolation_and_retry(tmp_path, monkeypatch, platform):
    from PIL import Image
    import app
    from agent.image_download_route import is_yongfeng_image_download
    from agent.shenglong import screen_route
    from agent.shenglong.screen import learning
    from agent.shenglong.screen.approval import Approval
    from test_shenglong_review import model

    message = app._quick_prompts()["永锋钢铁"]["废钢检判原图采集"][screen_route.REVIEW_COMMAND]
    assert not is_yongfeng_image_download(message)
    req = screen_route.parse_screen_request(message)
    assert req.yongfeng and not req.download and req.interactive
    assert screen_route.parse_screen_request(message.replace("全部日期", DAY)).dates == [DAY]
    monkeypatch.setattr(screen_route, "ScreeningModel", model)
    for name in ("select_head", "after_screen", "status"):
        monkeypatch.setattr(learning, name, lambda *a, **kw: pytest.fail("不应访问盛隆学习库"))
    for day, zh, code in [(DAY, "统料", "tongliao"), (NEXT, "轻薄料", "qingboliao")]:
        folder = tmp_path / day / f"{day}_TEST_{zh}"
        folder.mkdir(parents=True)
        Image.new("RGB", (960, 540)).save(folder / f"{day.replace('-', '')}_{code}_1_1_1.jpg")
    result = screen_route.run_screen_request(str(tmp_path), req, lambda _: None)
    assert not result["zip_files"] and result["keep"] == result["review"] == 1
    batch = Approval(Path(result["manifest"]), **result["approval"])
    assert "28434" in batch.page() and "26999" not in batch.page()
    final = batch.publish(choice(batch, {"000002": "keep"}))
    assert not platform.client.login.called
    request = request_for(batch, final)
    with pytest.raises(ValueError):
        review_upload.submit(batch, request)
    request["target"] = 28434
    report = review_upload.submit(batch, request)
    assert report["ok"] and report["target"] == 28434 and len(report["days"]) == 2
    assert review_upload.submit(batch, request)["ok"]
    assert len(platform.sent) == 2


@pytest.mark.parametrize("platform", [27053], indirect=True)
def test_binxin_multilabel_screen(tmp_path, monkeypatch, platform):
    import json
    import app
    from PIL import Image
    from agent.shenglong import screen_route
    from agent.shenglong.screen.approval import Approval
    from agent.image_download_route import is_binxin_image_download
    from agent.bxsteel.downloader import _write_truck_meta
    from test_shenglong_review import model

    msg = app._quick_prompts()["镔鑫钢铁"]["废钢检判原图采集"][screen_route.REVIEW_COMMAND]
    assert not is_binxin_image_download(msg)
    request = screen_route.parse_screen_request(msg)
    assert request.site == "binxin" and request.interactive and not request.download
    assert screen_route.parse_screen_request(msg.replace("全部日期", DAY+"、"+NEXT)).dates == [DAY, NEXT]
    monkeypatch.setattr(screen_route, "ScreeningModel", model)
    root = tmp_path / "镔鑫球机原图"
    for day in (DAY, NEXT):
        folder = root / day / f"{day}_TEST_重废1(80)、中废(20)"
        folder.mkdir(parents=True)
        (folder / ".briefme_flow").write_text("123")
        _write_truck_meta(folder, SimpleNamespace(flow_code="123", car_number="TEST",
                                                  materials=[("zhongfei1", 80), ("medium", 20)]))
        if day == DAY:
            path = folder / ".briefme_meta.json"
            data = json.loads(path.read_bytes())
            data.pop("site")
            path.write_text(json.dumps(data))
        for label in ("zhongfei1_80_medium_20", "medium_100", "tongliao"):
            Image.new("RGB", (960, 540)).save(folder / f"{day.replace('-', '')}_{label}_2_1_1.jpg")
    result = screen_route.run_screen_request(str(tmp_path), request, lambda _: None)
    assert result["total"] == 2 and "跳过 4 张" in result["summary_text"]
    review = Approval(Path(result["manifest"]), **result["approval"])
    assert "27053" in review.page() and "26999" not in review.page()
    final = review.publish(choice(review, {"000002": "keep"}))
    payload = request_for(review, final)
    for wrong in (26999, 28434, 22510):
        with pytest.raises(ValueError):
            review_upload.submit(review, dict(payload, target=wrong))
    assert not platform.client.login.called
    for _ in range(2):
        assert review_upload.submit(review, dict(payload, target=27053))["ok"]
    assert len(platform.sent) == 2
    assert all("zhongfei1_80_medium_20" in name for batch in platform.sent for name in batch)
