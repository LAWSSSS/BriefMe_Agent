"""盛隆人工复核。全程使用临时目录、手工构造的模型响应和本机测试客户端。"""
from __future__ import annotations

import json
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from agent import artifacts, core
from agent.image_download_route import is_shenglong_image_download, is_shenglong_multilabel_pack
from agent.shenglong import review_web, screen_route
from agent.shenglong.screen.approval import Approval
from agent.shenglong.screen.batch import screen_from_disk
from agent.shenglong.screen.engine import Scores
from agent.shenglong.screen_route import parse_screen_request, run_screen_request

DAY = "2026-12-25"
NEXT = "2026-12-26"
LOCAL = "初筛保存目录下全部日期的【盛隆】检判原图并打开人工复核页"
COMBO = f"下载 {DAY} 的【盛隆】检判原图并初筛，打开人工复核页"
ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN, "X-BriefMe-Review": "confirm"}
GOOD = Scores(.9, .7, .8, .1, .05, .08, 100, 90, 100, 90, .35, .88, .9, .95, .65, .12, .9, .85, .12, .78)


def photo(root, index, day=DAY, material="medium_100"):
    file = root / day / "truck" / f"{day.replace('-', '')}_{material}_36_1_{index}.jpg"
    file.parent.mkdir(exist_ok=True, parents=True)
    Image.new("RGB", (960, 540), (index, 30, 70)).save(file)
    return file


def model():
    return SimpleNamespace(score=MagicMock(side_effect=[
        GOOD, replace(GOOD, grad=35), replace(GOOD, inspection_view=.03, clear=.05), GOOD, GOOD,
    ]))


def setup_batch(tmp_path):
    sources = [photo(tmp_path, n) for n in (1, 2, 3)]
    sources.extend([photo(tmp_path, 4, NEXT), photo(tmp_path, 5, NEXT, material="unknown_0")])
    result = screen_from_disk(tmp_path, scan_only=True, interactive=True, engine=model())
    assert result["zip_files"] == [] and not list(tmp_path.rglob("*.zip"))
    return Approval(Path(result["manifest"]), **result["approval"]), sources


def choice(review, edits=None, n=2, revision=""):
    return {"batch": review.batch, "changes": edits or {}, "confirm": True, "keep": n, "revision": revision}


def test_prompts_route_review_without_legacy_packing():
    import app
    prompts = app._quick_prompts()["盛隆钢铁"]["废钢检判原图采集"]
    selected = [p for k, p in prompts.items() if "初筛" in k]
    assert selected == [LOCAL]
    for text in [*selected, COMBO, LOCAL, f"下载 {DAY} 的【盛隆】检判原图并自动筛图，人工审核后打包",
                 f"自动筛图复核 {DAY} 的盛隆原图再打包", f"模型初筛已下载的盛隆原图 {DAY} 再人工复审"]:
        assert not is_shenglong_image_download(text) and not is_shenglong_multilabel_pack(text)
        cmd = parse_screen_request(text)
        assert cmd.interactive and cmd.scan_only and cmd.review is None
        assert cmd.download is text.startswith("下载")
    auto = parse_screen_request(f"下载 {DAY} 的【盛隆】检判原图并自动筛图打包多标签")
    assert auto.download and not auto.scan_only and not auto.interactive
    assert not parse_screen_request(f"只筛图 {DAY} 盛隆检判原图").interactive


@pytest.mark.parametrize("text", [
    "不要" + COMBO, "如何" + COMBO, COMBO + "并上传", "不初筛盛隆原图 " + DAY,
    COMBO + "并删除原图", "取消" + LOCAL, COMBO + "和镔鑫", COMBO + "？", COMBO + "不用审核",
    "下载全部日期的【盛隆】原图并初筛，人工审核后打包", LOCAL + "并覆盖",
])
def test_unsafe_or_ambiguous_review_never_enters_download_or_legacy_pack(text):
    assert not is_shenglong_image_download(text) and not is_shenglong_multilabel_pack(text)
    with pytest.raises(ValueError):
        parse_screen_request(text)


def test_final_export_applies_only_the_reviewed_snapshot_and_never_rescores(tmp_path):
    batch, photos = setup_batch(tmp_path)
    before = [file.read_bytes() for file in photos]
    photo(tmp_path, 6)  # 初筛后下载的旧日期图片不参与导出
    payload = choice(batch, {"000001": "drop", "000002": "keep"})
    result = batch.publish(payload)
    assert result["keep"] == 2 and len(result["days"]) == 2
    assert batch.publish(payload) == result
    assert len(list(tmp_path.rglob("*.zip"))) == 2
    for day, expected in [(DAY, photos[1]), (NEXT, photos[3])]:
        target, name = batch.download(result["revision"], day)
        assert name.startswith(day)
        with zipfile.ZipFile(target) as archive:
            assert archive.namelist() == ["images/" + expected.name]
            assert archive.read(archive.namelist()[0]) == expected.read_bytes()
    assert [f.read_bytes() for f in photos] == before
    assert json.loads(batch.path.read_text(encoding="utf-8"))["scan_only"]
    final = json.loads((Path(result["directory"]) / "manifest.json").read_text(encoding="utf-8"))
    assert not final["scan_only"] and final["rows"][4]["reason"] == "label"
    assert final["rows"][1]["manual"] == "keep"
    assert batch.download(result["revision"], "csv")[0].is_file()
    assert result["revision"] in batch.page()
    with pytest.raises(ValueError, match="另一页面"):
        batch.publish(choice(batch))
    updated = batch.publish(choice(batch, {"000004": "drop"}, n=1, revision=result["revision"]))
    assert updated["days"] == [{"date": DAY, "keep": 1}]
    assert updated["directory"] != result["directory"]
    assert batch.download(result["revision"], NEXT)[0].is_file()
    with pytest.raises(ValueError):
        batch.download(updated["revision"], NEXT)


@pytest.mark.parametrize("bad", [
    {"confirm": False}, {"confirm": 1}, {"batch": "stale"}, {"keep": 300}, {"root": "/tmp"},
    {"scope": []}, {"changes": {"000005": "keep"}}, {"changes": {"bad": "keep"}},
    {"changes": {"000003": "yes"}}, {"changes": None}, {"changes": {"000001": "drop", "000004": "drop"}, "keep": 0},
])
def test_rejected_edits_do_not_create_packages(tmp_path, bad):
    batch, _ = setup_batch(tmp_path)
    with pytest.raises(ValueError):
        batch.publish({**choice(batch), **bad})
    assert not batch.directory.exists()


def test_image_changed_after_preview_aborts_whole_batch(tmp_path):
    batch, photos = setup_batch(tmp_path)
    photos[3].write_bytes(b"replaced")
    with pytest.raises(ValueError, match="改变"):
        batch.image("000004", full=True)
    with pytest.raises(ValueError, match="变化"):
        batch.publish(choice(batch))
    assert not list(batch.directory.iterdir())
    batch.path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="清单"):
        batch.publish(choice(batch))


def test_same_choice_from_two_tabs_is_idempotent(tmp_path):
    batch, _ = setup_batch(tmp_path)
    barrier = threading.Barrier(2)

    def confirm(_):
        barrier.wait(timeout=10)
        return batch.publish(choice(batch))

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.map(confirm, range(2))
    assert left == right
    assert len(list(batch.directory.rglob("*.zip"))) == 2


def test_resume_download_then_only_current_scope_can_appear(tmp_path, monkeypatch):
    first = photo(tmp_path, 1)
    second = photo(tmp_path, 2)
    photo(tmp_path, 7)
    mocked = model()
    monkeypatch.setattr(screen_route, "ScreeningModel", lambda: mocked)
    monkeypatch.setattr(core.credential_store, "missing_systems", MagicMock(side_effect=[[core.SHENGLONG_SCRAP], []]))
    mock = MagicMock(return_value=iter([{"type": "done", "result": {
        "source_files": [first, second], "failed": 0, "zip_files": [], "success": 1, "skipped_existing": 1,
    }}]))
    monkeypatch.setattr(screen_route, "iter_download_images", mock)
    agent = core.SteelCoilAgent()
    try:
        _, session = agent.chat(COMBO, {}, output_dir=str(tmp_path))
        assert session["pending_auth"]["tool_args"]["dates"] == [DAY]
        mock.assert_not_called()
        reply, state = agent.resume_pending_auth(session)
    finally:
        agent.close()
    assert "弹出" in reply and "尚未生成" in reply
    mock.assert_called_once_with(output_dir=str(tmp_path), dates=[DAY], include_sources=True)
    assert not list(tmp_path.rglob("*.zip"))
    item = next(a for a in state["current_run"]["artifacts"] if a["kind"] == "html")
    batch = Approval(Path(item["path"]).with_name("manifest.json"), **item["metadata"]["approval"])
    assert len(batch.rows) == 2
    result = batch.publish(choice(batch, {"000002": "keep"}))
    assert mocked.score.call_count == 2
    saved, _ = batch.download(result["revision"], "changes")
    changes = json.loads(saved.read_text(encoding="utf-8"))
    assert len(changes["scope"]) == 2 and all(not p.endswith("_7.jpg") for p in changes["scope"])


def test_download_failure_does_not_trigger_popup(tmp_path, monkeypatch):
    photo(tmp_path, 1)
    monkeypatch.setattr(screen_route, "ScreeningModel", model)
    monkeypatch.setattr(screen_route, "iter_download_images", lambda **_: iter([{
        "type": "done", "result": {"failed": 1, "source_files": ["old.jpg"], "zip_files": []}
    }]))
    result = run_screen_request(tmp_path, parse_screen_request(COMBO), lambda _: None)
    assert "error" in result and "approval" not in result and not list(tmp_path.rglob("*.zip"))



def web_batch(monkeypatch, tmp_path):
    import app
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "tasks.json")
    batch, photos = setup_batch(tmp_path)
    run = artifacts.new_run("盛隆钢铁", "废钢检判原图采集", LOCAL)
    html = artifacts.register_artifact(
        run, batch.path.with_name("复核.html"), kind="html", source_tool="screen_shenglong_images",
        metadata={"approval": {"root": str(batch.root), "sha256": batch.sha256}},
    )
    assert html and not review_web.review_url(run.to_dict())
    app_data = FastAPI()
    review_web.mount_review_routes(app_data)
    review_web.mount_review_routes(app_data)
    assert sum(r.name == "shenglong_review_page" for r in app_data.routes) == 1
    artifacts.finalize_run(run)
    session = {}
    artifacts.commit_run(session, run)
    url = review_web.review_url(run.to_dict())
    assert url and url in app._chat_head_html(review_run=run.to_dict())
    assert url not in app._chat_head_html()
    assert url not in app._chat_head_html(running=True, review_run=run.to_dict())
    assert "待人工复核" in app._image_summary_html(run.to_dict()) or "人工确认" in app._image_summary_html(run.to_dict())
    assert "data-open-review" in app._output_view(session)[1]
    return TestClient(app_data, base_url=ORIGIN), url, batch, photos, session


def test_review_endpoints_and_task_output_after_reload(tmp_path, monkeypatch):
    import app
    client, url, batch, photos, session = web_batch(monkeypatch, tmp_path)
    # 浏览器页面从程序内模板构建，不执行磁盘上被改过的 HTML。
    batch.path.with_name("复核.html").write_text("<script>BAD_TEMPLATE</script>", encoding="utf-8")
    with client:
        page = client.get(url)
        assert page.status_code == 200 and "只导出 ZIP" in page.text and "确认打包并上传金睛" in page.text
        assert "BAD_TEMPLATE" not in page.text and "file:///" not in page.text
        assert page.headers["cache-control"] == "no-store"
        assert client.get(url + "/image/000001?full=true").content == photos[0].read_bytes()
        assert client.get(url + "/image/000001").headers["content-type"] == "image/jpeg"
        assert client.get(url + "/image/unknown").status_code == 404
        upload = client.post(url + "/export", headers=HEADERS, json=choice(batch))
        assert upload.status_code == 200 and upload.json()["recorded"]
        result = upload.json()
        key = result["revision"]
        base = url + "/files/" + key + "/"
        assert len(key) == 24 and client.get(base + DAY).content == batch.download(key, DAY)[0].read_bytes()
        assert client.get(base + "csv").status_code == 200
        assert client.get(base + "changes").json()["changes"] == {}
        assert client.get(base + "invalid").status_code == 404
        review_web._from_history.cache_clear()
        assert key in client.get(url).text  # 模拟重新启动后的任务恢复
        assert client.post(url + "/export", json=choice(batch), headers=HEADERS).json() == result
        view = app._output_view(session)
        assert "已导出分类包" in view[0] and "2 个分类包" in view[2] and "复核意见.json" in view[1]
        assert view[4].count("下载 2026-12-") == 2 and key in view[4]
        assert "人工复核已导出 2 张" in view[5]
        assert "已导出分类包" in view[6] and "打开复核页" in view[6]
        payload = choice(batch, {"000004": "drop"}, n=1, revision=key)
        second = client.post(url + "/export", json=payload, headers=HEADERS).json()
        latest = app._output_view(session)
        assert latest[4].count("下载 2026-12-") == 1 and second["revision"] in latest[4]
        assert client.get(base + NEXT).status_code == 200


def test_publication_requires_local_intent_and_bound_batch(tmp_path, monkeypatch):
    client, url, batch, _, _ = web_batch(monkeypatch, tmp_path)
    payload = choice(batch)
    with client:
        assert client.get("/briefme/shenglong-review/" + "0" * 32).status_code == 404
        assert client.get(url, headers={"Host": "elsewhere.invalid"}).status_code == 403
        assert client.get(url + "/image/000001", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post(url + "/export", json=payload).status_code == 403
        assert client.post(url + "/export", json=payload, headers={"Origin": ORIGIN}).status_code == 403
        assert client.post(url + "/export", json=payload,
                           headers={**HEADERS, "Origin": "http://127.0.0.1:8766"}).status_code == 403
        assert client.post(url + "/export", json={**payload, "path": "anything"}, headers=HEADERS).status_code == 409
        assert not batch.directory.exists()


def test_review_does_not_follow_changed_folders(tmp_path):
    batch, photos = setup_batch(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    try:
        batch.directory.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("此系统不允许创建符号链接")
    with pytest.raises(ValueError):
        batch.publish(choice(batch))
    assert not list(other.iterdir())
    before = photos[0].read_bytes()
    photos[0].rename(other / "source.jpg")
    photos[0].symlink_to(other / "source.jpg")
    with pytest.raises(ValueError):
        batch.image("000001", full=True)
    assert (other / "source.jpg").read_bytes() == before


def test_review_sync_requires_local_confirmation_and_enrollment(tmp_path, monkeypatch):
    from agent.shenglong.screen import center

    client, url, batch, _, _ = web_batch(monkeypatch, tmp_path)
    wake = MagicMock()
    monkeypatch.setattr(center, "kick", wake)
    with client:
        assert "未接入共享审核中心" in client.get(url + "/training").json()["detail"]
        assert client.post(url + "/sync", headers=HEADERS, json={"confirm": True}).status_code == 409
        monkeypatch.setenv(center.PROFILE_ENV, str(tmp_path / "fixture.bmprofile"))
        assert client.get(url + "/training").json()["review"]["delivery"] == "draft"
        assert client.get(url + "/sync").status_code == 405
        assert client.post(url + "/sync", json={"confirm": True}).status_code == 403
        assert client.post(url + "/sync", headers=HEADERS, json={"confirm": 1}).status_code == 403
        wake.assert_not_called()
        assert client.post(url + "/sync", headers=HEADERS, json={"confirm": True}).status_code == 202
        wake.assert_called_once()
        result = client.post(url + "/export", headers=HEADERS, json=choice(batch, {"000001": "drop"}, 1)).json()
        assert result["manual"] == {"keep": 0, "drop": 1}
        assert client.get(url + "/training").json()["review"] == {
            "revision": result["revision"], "delivery": "pending",
        }
