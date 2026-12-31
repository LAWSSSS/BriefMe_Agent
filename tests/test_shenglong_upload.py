from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from agent.shenglong.naming import MaterialShare
from agent.shenglong.packager import pack_day_datasets
from agent.shenglong.uploader import upload_day


def test_date_followup():
    from app import _image_date_reply, parse_shenglong_dates, _quick_prompts
    from agent.image_download_route import is_shenglong_image_download
    from datetime import date
    cmd = _quick_prompts(date(2026, 12, 25))["盛隆钢铁"]["废钢检判原图采集"]
    assert cmd["下载检判原图并上传金睛"] == "下载 2026-12-24 的【盛隆】检判原图"
    for text, days in [("2026-12-18", [18]), ("2026-12-18、2026-12-20", [18, 20]),
                       ("2026-12-18 至 2026-12-20", [18, 19, 20])]:
        session = {"pending_shenglong_dates": True}
        msg = _image_date_reply(text, session)
        assert is_shenglong_image_download(msg)
        assert parse_shenglong_dates(msg) == [f"2026-12-{d}" for d in days]
        assert not session


def test_download_two_dates_partial_upload():
    from agent.shenglong import downloader as dl
    days = ["2026-12-18", "2026-12-20"]
    with TemporaryDirectory() as tmp, patch.object(dl, "ShenglongClient") as factory, \
            patch.object(dl, "sync_date_folder", return_value=dl.SyncResult(True, False)), \
            patch.object(dl, "extract_origin_image_urls", return_value=["mock"]), \
            patch.object(dl, "download_truck_images") as download, \
            patch("agent.shenglong.uploader.upload_day") as upload:
        client = factory.return_value.__enter__.return_value
        client.query_list_by_date.return_value = [
            SimpleNamespace(create_time="", flow_code="a", car_number="b")]
        client.get_detail_by_flow.return_value = {}
        img = Path(tmp) / "sample.jpg"
        img.write_bytes(b"sample")
        download.return_value = dl.TruckDownloadResult("a", "b", "1", "sample", [img])
        upload.side_effect = [[(False, "入口忙")], [(True, "导入成功")]]
        result = dl.download_images_by_date_range(output_dir=tmp, dates=days, auto_upload=True)
        assert [call.args[0][0].parent.parent.name for call in upload.call_args_list] == days
        assert result["upload_failed"] and result["success"] == 2
        assert all(day in result["upload_summary"] for day in days)


def test_shenglong_upload_only_current_allowed_packages():
    with TemporaryDirectory() as tmp, patch("agent.shenglong.uploader.AthenaClient") as factory:
        client = factory.return_value
        client.cfg.base_url = "http://pre-athena-mv.cisdigital.cn"
        client.cfg.namespace = 1
        client.get_dataset.side_effect = lambda n: {"id": n, "namespace": 1, "name": f"盛隆-{n}"}
        client.find_running_import_job.return_value = None
        client.list_dataset_image_names.return_value = set()
        client.get_upload_signature.side_effect = lambda n: {"key": str(n)}
        seen = {}
        def put(sig, path):
            with ZipFile(path) as z:
                seen[int(sig["key"])] = {Path(p).name for p in z.namelist()}
        client.put_zip_to_minio.side_effect = put
        imported = {}
        def submit(n, key):
            imported[n] = seen[n]
            return n
        client.create_import_job.side_effect = submit
        client.list_dataset_image_names.side_effect = lambda n, day: imported.get(n, set())
        client.wait_job.side_effect = lambda n: {"info": {"success": len(seen[n]), "total": len(seen[n])}}
        root = Path(tmp) / "2026-12-18"
        root.mkdir()
        trucks = []
        for n in [1, 2, 3, 4, 5, 6, 7, 11, 12, 13, 14]:
            image = root / f"20261218_{n}.jpg"
            image.write_bytes(b"test")
            shares = [MaterialShare(n, 100, "", "")] if n != 14 else [
                MaterialShare(1, 51, "", ""), MaterialShare(2, 49, "", "")]
            trucks.append({"files": [image], "shares": shares})
        paths = pack_day_datasets(root, trucks, for_athena=True)
        paths.extend(root / "datasets" / f"{name}.zip" for name in ["废钢分类数据集", "废钢多标签分类数据集"])
        results = list(upload_day(paths))
        assert len(results) == 17 and all(ok for ok, _ in results), results
        assert len(seen[27564]) == 11
        assert seen[27792] == {f"20261218_{i}.jpg" for i in range(4, 8)}
        for target, n in [(27446,1),(27793,2),(28213,3),(27837,11),(27836,12),(27791,13),(27838,14)]:
            assert seen[target] == {f"20261218_{n}.jpg"}
        for instance, edge in [
            (27446, 28058), (27793, 28055), (28213, 28215), (27838, 28060),
            (27837, 28057), (27791, 28056), (27792, 28054), (27836, 28059),
        ]:
            assert seen[edge] == seen[instance]
        assert 26999 not in seen
        assert all("跳过" in msg for ok, msg in upload_day(paths))
        assert client.create_import_job.call_count == 17
        client.cfg.namespace = 2
        assert not list(upload_day(paths))[0][0]
        assert client.create_import_job.call_count == 17
