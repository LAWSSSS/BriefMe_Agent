"""用浏览器检查盛隆筛图的页内勾选、批量改选和导出。只使用临时创建的图片。"""
import json
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.shenglong.screen import center, feedback, learning
from agent.shenglong.screen.approval import Approval
from agent.shenglong.screen.batch import screen_from_disk
from test_shenglong_review import DAY, GOOD, NEXT, ORIGIN, photo, setup_batch


@pytest.fixture(scope="module")
def browser():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as runner:
        chromium = runner.chromium
        try:
            browser = chromium.launch(channel=None if Path(chromium.executable_path).exists() else "chrome")
        except api.Error as exc:
            if "not found" in str(exc) or "Executable doesn't exist" in str(exc):
                pytest.skip("浏览器测试需要本机 Chromium 或 Chrome")
            raise
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    with browser.new_context() as context:
        tab = context.new_page()
        tab.set_default_timeout(5000)
        errors = []
        tab.on("pageerror", lambda exc: errors.append(str(exc)))
        yield tab
        assert not errors


@pytest.fixture
def batch(tmp_path):
    for n in range(1, 12):
        photo(tmp_path, n, DAY if n <= 9 else NEXT)
    photo(tmp_path, 12, NEXT, "unknown_0")
    photo(tmp_path, 13, NEXT).write_bytes(b"broken")
    engine = SimpleNamespace(score=lambda _: replace(GOOD, grad=35))
    result = screen_from_disk(tmp_path, scan_only=True, interactive=True, engine=engine)
    return Approval(Path(result["manifest"]), **result["approval"])


def open_live(page, batch, upload=None, sync=None):
    """拦截页面请求，不连接外网。调用实际的图片读取和打包逻辑。"""
    url = ORIGIN + "/review"

    def respond(route):
        request = route.request
        if request.url == url:
            return route.fulfill(content_type="text/html; charset=utf-8", body=batch.page())
        if request.url.startswith(url + "/image/"):
            uid = request.url.split("/")[-1].split("?")[0]
            data, mime = batch.image(uid)
            return route.fulfill(content_type=mime, body=data)
        if request.url == url + "/sync" and sync:
            assert request.method == "POST" and request.post_data_json == {"confirm": True}
            assert request.headers["x-briefme-review"] == "confirm"
            sync()
            return route.fulfill(status=202, json={"scheduled": True})
        if request.url == url + "/training":
            return route.fulfill(json=batch.training())
        if request.url == url + "/export" and request.method == "POST":
            return route.fulfill(json=batch.publish(request.post_data_json))
        if request.url == url + "/upload" and request.method == "POST" and upload:
            return route.fulfill(json=upload(request.post_data_json))
        return route.abort()

    page.route("**/*", respond)
    page.goto(url)
    page.select_option("#pageSize", "8")


def test_batch_applies_to_checked_ids_before_the_grid_refills(page, batch):
    open_live(page, batch)
    page.click("#compact")
    page.check("#selectPage")
    assert page.locator("#grid article.marked").count() == 8
    page.locator(".pick input").nth(1).uncheck()
    assert page.locator("#selectPage").evaluate("el => el.indeterminate")
    assert page.locator("#export").is_disabled()
    page.click("#batchDrop")
    assert page.inner_text('[data-mode=drop] strong') == "7"
    assert page.inner_text('[data-mode=changed] strong') == "7"
    assert page.locator(".pick input:checked").count() == 0
    assert page.locator("#batchDrop").is_disabled()
    assert page.locator(".pick input").first.input_value() == "000002"
    page.click("#undoEdit")
    assert page.inner_text('[data-mode=changed] strong') == "0"
    assert page.inner_text("#draft") == "等待人工确认"
    assert not batch.directory.exists()


def test_range_exceptions_and_reset_on_pagination_and_filters(page, batch):
    open_live(page, batch)
    boxes = page.locator(".pick input")
    boxes.nth(1).click()
    boxes.nth(4).click(modifiers=["Shift"])
    assert page.locator(".pick input:checked").count() == 4
    page.keyboard.press("Escape")
    assert page.locator(".pick input:checked").count() == 0
    page.check("#selectPage")
    page.click("#nextTop")
    assert page.inner_text("#picked") == "0 / 3"  # 损坏图不能选
    page.check("#selectPage")
    page.select_option("#day", NEXT)
    assert page.inner_text("#picked") == "0 / 2"
    page.check("#selectPage")
    page.keyboard.press("d")
    assert page.inner_text('[data-mode=drop] strong') == "2"
    assert page.locator("#selectPage").is_disabled()
    page.click('[data-mode=all]')
    assert page.locator("article").count() == 4
    assert boxes.count() == 2  # 缺料型和损坏图均锁定
    page.check("#selectPage")
    page.keyboard.press("k")
    assert page.inner_text('[data-mode=keep] strong') == "2"
    page.keyboard.press("Control+z")
    assert page.inner_text('[data-mode=drop] strong') == "2"
    page.click("#undoEdit")
    assert page.inner_text('[data-mode=changed] strong') == "0"


def test_batch_draft_and_confirmed_zip_use_only_final_choices(page, batch):
    open_live(page, batch)
    page.check("#selectPage")
    page.click("#batchDrop")
    page.check("#selectPage")
    page.click("#batchKeep")
    page.reload()
    assert page.inner_text('[data-mode=drop] strong') == "8"
    assert page.inner_text('[data-mode=keep] strong') == "3"
    page.select_option("#day", DAY)
    page.click("#export")
    assert len(page.locator(".day-row").all()) == 2
    assert not batch.directory.exists()
    page.click("#confirmPublish")
    page.get_by_role("heading", name="已导出 3 张 · 2 个分类包").wait_for()
    assert page.locator("#undoEdit").is_disabled()
    revision = batch._current()
    saved = json.loads(batch.download(revision, "changes")[0].read_bytes())
    assert len(saved["changes"]) == 11
    page.get_by_text("人工改判 0 张 · 待复核定稿 11 张", exact=True).wait_for()
    assert page.get_by_text("回流明细 CSV").is_visible()
    for day, indices in ((DAY, [9]), (NEXT, [10, 11])):
        with zipfile.ZipFile(batch.download(revision, day)[0]) as archive:
            assert sorted(archive.namelist()) == [
                f"images/{day.replace('-', '')}_medium_100_36_1_{n}.jpg" for n in indices
            ]


def test_mixed_model_decisions_restore_prior_edits_and_preserve_exceptions(page, tmp_path):
    batch, _ = setup_batch(tmp_path)
    open_live(page, batch)
    page.click('[data-mode=all]')
    page.locator(".actions .keep").nth(1).click()
    page.check("#selectPage")
    page.locator(".pick input").nth(3).uncheck()
    page.click("#batchDrop")
    assert page.inner_text('[data-mode=keep] strong') == "1"
    assert page.inner_text('[data-mode=drop] strong') == "3"
    assert page.inner_text('[data-mode=changed] strong') == "2"
    page.click("#undoEdit")
    assert page.inner_text('[data-mode=keep] strong') == "3"
    assert page.inner_text('[data-mode=changed] strong') == "1"
    page.check("#selectPage")
    page.fill("#search", "000003")
    assert page.inner_text("#picked") == "0 / 1"
    page.check("#selectPage")
    page.click("#clearPicks")
    assert page.locator("#batchKeep").is_disabled()
    page.click("#undoEdit")
    assert page.inner_text('[data-mode=changed] strong') == "0"


@pytest.mark.parametrize(("key", "single", "bulk"), [("k", "keep", "drop"), ("d", "drop", "keep")])
def test_offline_page_exports_checked_changes_and_keeps_zoom_separate(page, batch, key, single, bulk):
    page.goto(batch.path.with_name("复核.html").as_uri())
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#compact")
    page.select_option("#pageSize", "8")
    page.check("#selectPage")
    page.locator(".photo").first.click()
    # 翻到下一张后，之前聚焦的按钮会从 DOM 中移除。
    page.locator(f"#zoomActions .{single}").focus()
    page.keyboard.press(key)
    assert page.inner_text(f'[data-mode={single}] strong') == "1"
    page.keyboard.press("Escape")
    assert page.inner_text("#picked") == "7 / 8"
    page.click("#batch" + bulk.title())
    with page.expect_download() as download:
        page.click("#export")
    data = json.loads(download.value.path().read_bytes())
    assert data["batch"] == batch.batch
    assert data["changes"] == {f"{n:06d}": single if n == 1 else bulk for n in range(1, 9)}
    assert not batch.directory.exists()


def test_feedback_only_mobile_confirmation_and_resume(page, batch):
    page.set_viewport_size({"width": 390, "height": 844})
    open_live(page, batch)
    assert "基础权重定版" in page.inner_text("#learningTitle")
    assert "单机模式 · 未接入审核中心" in page.inner_text("#reviewStatus")
    assert ".bmprofile" in page.inner_text("#reviewStatus")
    assert not page.locator("#reviewStatus button").count()
    page.click("#learningPanel summary")
    assert "首次需要 80 张" in page.inner_text("#learningPanel")
    assert page.locator("#export").is_disabled()
    page.check("#selectPage")
    page.click("#batchDrop")
    assert not feedback.storage().exists()
    page.click("#export")
    assert "只保存审核结果" in page.inner_text("#publishTitle")
    assert page.locator("#sendClass").is_hidden()
    assert "待复核定稿 8 张" in page.inner_text("#publishBody")
    page.click("#cancelPublish")
    assert not feedback.storage().exists()
    page.click("#export")
    page.click("#confirmPublish")
    page.get_by_role("heading", name="已保存审核结果 · 未生成 ZIP").wait_for()
    page.wait_for_function('document.querySelector("#exportLearning")?.textContent.includes("样本积累中")')
    assert not list(batch.directory.rglob("*.zip"))
    assert "入包 0 张 · 不入包 8 张" in page.inner_text("#exportStatus")
    assert "本机训练" in page.inner_text("#exportStatus")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#publish").evaluate("x=>x.scrollWidth<=x.clientWidth")
    page.reload()
    assert page.inner_text("#learningBadge").startswith("有效样本")
    page.click("#last")
    assert "待复核定稿 8 张" in page.inner_text("#publishBody")


def test_both_directions_are_counted_without_unreviewed_frames(page, tmp_path):
    batch, _ = setup_batch(tmp_path)
    open_live(page, batch)
    page.click("[data-mode=all]")
    page.locator(".actions .drop").nth(0).click()
    page.locator(".actions .keep").nth(2).click()
    page.click("#export")
    assert "人工改判 2 张 · 待复核定稿 0 张" in page.inner_text("#publishBody")
    page.click("#confirmPublish")
    page.get_by_role("heading", name="已导出 2 张 · 2 个分类包").wait_for()
    assert "移除 1 张，补回 1 张" in page.inner_text("#publishBody")
    page.wait_for_function('document.querySelector("#learningBadge").textContent.includes("2 张")')
    assert learning.status()["progress"]["total"] == 2


def test_center_explicit_agreement_and_offline_queue(page, tmp_path, monkeypatch):
    monkeypatch.setenv(center.PROFILE_ENV, str(tmp_path / "fixture.bmprofile"))
    monkeypatch.setattr(center, "kick", lambda: None)
    job, _ = setup_batch(tmp_path)
    open_live(page, job)
    page.click('[data-mode=all]')
    page.locator(".actions .keep").first.click()
    assert page.inner_text('[data-mode=changed] strong') == "1"
    page.click("#export")
    page.get_by_text("另有 1 张与初筛一致", exact=False).wait_for()
    page.click("#confirmPublish")
    page.get_by_text("确认原判 1 张", exact=False).wait_for()
    page.locator("#exportLearning").filter(has_text="本机待补传 1 批").wait_for()
    assert learning.status()["pending"] == 1
    assert "待补传 · 未获回执" in page.inner_text("#exportStatus")
    assert "等待训练进度" in page.inner_text("#exportStatus")
    assert "已评估" not in page.inner_text("#exportStatus")
    assert "入包 1 张 · 不入包 0 张" in page.inner_text("#reviewStatus")
    assert job.download(job._current(), "feedback")[0].is_file()

@pytest.mark.parametrize("local_first", [False, True])
def test_confirm_classification_or_export_then_retry(page, tmp_path, local_first):
    job, _ = setup_batch(tmp_path)
    calls = []

    def upload(payload):
        calls.append(payload)
        assert job._current() and payload == {
            "batch": job.batch, "revision": job._current(), "keep": 2, "confirm": True, "target": 26999,
        }
        return {"target": 26999, "ok": len(calls) > 1, "revision": job._current(),
                "error": "" if len(calls) > 1 else "暂时离线", "days": []}

    page.set_viewport_size({"width": 390 if local_first else 1280, "height": 844})
    open_live(page, job, upload)
    page.click("#export")
    assert page.inner_text("#sendClass") == "确认打包并上传金睛"
    assert "金睛分类库 26999" in page.inner_text("#publishBody")
    assert not calls and not job.directory.exists()
    if local_first:
        page.click("#confirmPublish")
        page.get_by_text("金睛 26999 · 本次仅导出到本机").wait_for()
        assert not calls and len(list(job.directory.rglob("*.zip"))) == 2
        page.click("#cancelPublish")
        page.click("#last")
        assert page.inner_text("#sendClass") == "确认上传到金睛"
    page.click("#sendClass")
    page.get_by_text("暂时离线").wait_for()
    assert len(calls) == 1 and page.inner_text("#sendClass") == "核对并补传到金睛"
    assert page.locator("#publish").evaluate("x=>x.scrollWidth<=x.clientWidth")
    page.click("#sendClass")
    page.get_by_text("金睛 26999 · 已核对入库").wait_for()
    assert len(calls) == 2 and calls[0] == calls[1]
    assert page.locator("#sendClass").is_hidden()
    assert len(list(job.directory.rglob("*.zip"))) == 2
    page.click("#cancelPublish")
    page.click('[data-mode=all]')
    page.locator(".actions .drop").first.click()
    page.click("#last")
    assert page.locator("#sendClass").is_hidden()
    assert "不包含此后改选" in page.inner_text("#publishBody")


def test_classification_receipt_is_separate_from_review_and_drafts(page, tmp_path, monkeypatch):
    from test_shenglong_center import MemoryLink, state

    monkeypatch.setenv(center.PROFILE_ENV, str(tmp_path / "fixture.bmprofile"))
    monkeypatch.setattr(center, "kick", lambda: None)
    monkeypatch.setattr(center, "_ensure_base", lambda link: None)
    monkeypatch.setattr(center, "_read_profile", lambda path: {})
    job, _ = setup_batch(tmp_path)
    calls = []

    def upload(payload):
        calls.append(payload)
        return {"target": 26999, "ok": True, "revision": job._current(), "days": []}

    class Link(MemoryLink):
        def request(self, path, data=None):
            if path == "state" and self.reviews:
                rows = [dict(row, part="train") for row in self.reviews[-1]["rows"]]
                return dict(state(), progress=learning._eligibility(rows, []))
            return super().request(path, data)

    link = Link()
    monkeypatch.setattr(center, "Link", lambda _: link)
    assert center.sync_once()
    page.set_viewport_size({"width": 375, "height": 850})
    open_live(page, job, upload, center.sync_once)
    page.click("[data-mode=all]")
    page.locator(".actions .drop").first.click()
    page.locator(".actions .keep").nth(3).click()
    assert "草稿未提交" in page.inner_text("#reviewStatus")
    page.click("#export")
    page.click("#sendClass")
    page.get_by_text("金睛 26999 · 已核对入库").wait_for()
    card = page.locator("#exportStatus")
    card.filter(has_text="待补传 · 未获回执").wait_for()
    assert "已评估" not in card.inner_text()
    card.get_by_role("button", name="立即同步").click()
    card.filter(has_text="服务器已签收").wait_for()
    assert "入包 1 张 · 不入包 1 张" in card.inner_text()
    assert "已评估 · 未启动训练" in card.inner_text() and "有效图 2/80" in card.inner_text()
    assert job.training()["review"]["digest"] in card.inner_text()
    assert len(calls) == 1 and len(link.reviews) == 1
    assert page.locator("#publish").evaluate("el=>el.scrollWidth<=el.clientWidth")
    page.reload()
    assert "服务器已签收" in page.inner_text("#reviewStatus")
    page.click("[data-mode=all]")
    page.locator(".actions .keep").first.click()
    assert "服务器已签收" not in page.inner_text("#reviewStatus")
    page.click("#last")
    assert "服务器已签收" in card.inner_text() and "入包 1 张 · 不入包 1 张" in card.inner_text()
    page.click("#cancelPublish")
    page.click("#export")
    page.click("#confirmPublish")
    card.filter(has_text="待补传").wait_for()
    assert "服务器已签收" not in card.inner_text()
    assert "入包 2 张 · 不入包 0 张" in card.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
