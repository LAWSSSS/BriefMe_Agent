from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from agent.yongfeng import downloader as dl, scrap_uploader as up


def test_yongfeng_dates_and_preserved_preview():
    import app
    from agent.image_download_route import is_yongfeng_image_download
    demo = app.build_ui()
    funcs = {f.fn.__name__: f.fn for f in demo.fns.values() if hasattr(f.fn, "__name__")}
    command = "下载检判原图并上传金睛"
    draft = "下载 2026-12-20、2026-12-23 的【永锋】检判原图并上传金睛"
    assert funcs["_fill_message"](draft, "永锋钢铁", "检判原图下载与上传", command)[0] == draft
    route = funcs["_cancelled_route_handler"]
    message = "下载 的【永锋】检判原图并上传金睛"
    frames = list(route(message, [{"role": "user", "content": message}], {}, "./downloads",
                        "永锋钢铁", "检判原图下载与上传", command))
    session = frames[-1][2]
    assert session["pending_yongfeng_dates"]
    for text, days in [("2026-12-20", [20]), ("2026-12-20、2026-12-22", [20, 22]),
                       ("2026-12-20 到 2026-12-22", [20, 21, 22])]:
        reply = app._image_date_reply(text, dict(session))
        assert is_yongfeng_image_download(reply)
        assert dl.parse_requested_dates(reply) == [f"2026-12-{day}" for day in days]


def test_yongfeng_dataset_routes():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        expected = {"废钢杂质数据集.zip": 28392, "轻薄料_实例分割数据集.zip": 28842}
        for i, stem in enumerate(["重废Ⅰ", "重废Ⅱ", "重废Ⅲ", "统料", "统料Ⅰ", "统料Ⅱ"]):
            expected[stem + "_实例分割数据集.zip"] = 28422 + i
            expected[stem + "_边缘分割数据集.zip"] = 28428 + i
        expected.update({
            "平均料型_实例分割数据集.zip": 29059,
            "平均料型_边缘分割数据集.zip": 29058,
            "轻薄料_边缘分割数据集.zip": 29057,
        })
        for name in [*expected, "废钢分类数据集.zip", "废钢实例分割数据集.zip"]:
            with ZipFile(folder / name, "w") as z:
                z.writestr("images/sample.jpg", b"test")
        actual = {p.zip_path.name: up._fixed_dataset_id(p.dataset_name)
                  for p in up.plan_day_zips(folder) if not p.skip}
        assert actual == expected
        assert up._fixed_dataset_id("永锋-统料1厚剪边缘标注") == 28432


def test_yongfeng_only_current_packages():
    days = ["2026-12-20", "2026-12-22"]
    with TemporaryDirectory() as tmp, patch.object(dl, "YongfengScrapClient") as factory, \
            patch.object(dl, "sync_date_folder", return_value=dl.SyncResult(True, True)), \
            patch.object(dl, "extract_origin_image_urls", return_value=["mock"]), \
            patch.object(dl, "download_truck_images") as download, \
            patch.object(up, "UPLOAD_LOCK_PATH", Path(tmp) / "mock.lock"), \
            patch.object(up, "AthenaClient"), patch.object(up, "upload_one_zip") as submit:
        client = factory.return_value.__enter__.return_value
        client.query_list_by_date.return_value = [
            SimpleNamespace(create_time="", flow_code="a", car_number="b", station_number=1, raw={})]
        client.get_detail_by_flow.return_value = {}
        img = Path(tmp) / "sample.jpg"
        img.write_bytes(b"sample")
        download.return_value = dl.TruckDownloadResult("a", "b", "1", "sample", [img])
        old = Path(tmp) / days[0] / "datasets" / "轻薄料.zip"
        old.parent.mkdir(parents=True)
        with ZipFile(old, "w") as z:
            z.writestr("old.jpg", b"old")
        submit.side_effect = lambda plan, client: up.UploadItem(
            zip=str(plan.zip_path), dataset_name=plan.dataset_name, status="uploaded")
        result = dl.download_images_by_date_range(output_dir=tmp, dates=days, auto_upload=True)
        assert result["success"] == 2 and not result["upload_failed"], result
        assert [c.args[0].zip_path.parent.parent.name for c in submit.call_args_list] == days
        assert all(c.args[0].dataset_name == "永锋废钢杂质分割" for c in submit.call_args_list)
