from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from agent.bxsteel.downloader import download_images_by_date_range
from agent.bxsteel.uploader import upload_day


class Camera:
    def iter_judgments_by_date(self, start, end, page_size=50):
        for i in range(7):
            day = str(start)[:10]
            yield dict(flowCode=f"{day}/{i}", carNumber=f"A{i}", stationNumber=1,
                       checkStartTime=f"{day} 08:00:00")

    def get_check_detail(self, flow_code):
        day, i = flow_code.split("/")
        grade = ["精炉料1", "精炉料2", "精炉料3", "中废", "重废1", "重废2", "重废3"][int(i)]
        return dict(carNumber=f"A{i}", stationNumber=1,
                    manualCheck={"manualResults": f"{grade} 100%"},
                    oneCheckSummaryDTOList=[dict(accTimestamp=f"{day} 08:00:01",
                                                 originImageUrl=f"http://img/{i}.jpg")])

    def download_image(self, url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\xff\xd8\xff\xe0demo")
        return 8


def test_binxin_daily_upload_and_retry(tmp_path):
    days = ["2026-12-10", "2026-12-12"]
    args = dict(output_dir=tmp_path, dates=days, client=Camera(), auto_upload=True)
    with patch("agent.shenglong.uploader.AthenaClient") as factory:
        client = factory.return_value
        client.cfg.base_url = "http://pre-athena-mv.cisdigital.cn"
        client.cfg.namespace = 1
        client.get_dataset.side_effect = lambda n: dict(id=n, namespace=1, name=f"镔鑫-{n}")
        client.find_running_import_job.return_value = None
        client.get_upload_signature.side_effect = lambda n: {"key": str(n)}
        seen = {}

        def put(sig, path):
            with ZipFile(path) as z:
                images = {Path(p).name for p in z.namelist()}
            seen.setdefault(int(sig["key"]), []).append(images)

        client.put_zip_to_minio.side_effect = put
        imported = {}

        def submit(n, key):
            imported.setdefault(n, set()).update(seen[n][-1])
            return n

        client.create_import_job.side_effect = submit
        client.list_dataset_image_names.side_effect = lambda n, day: imported.get(n, set())
        client.wait_job.side_effect = lambda n: {"info": {"success": len(seen[n][-1]), "total": len(seen[n][-1])}}
        result = download_images_by_date_range(**args)
        assert not result["upload_failed"], result["upload_summary"]
        assert result["dates"] == days
        assert len(seen) == 11
        for n, day in enumerate(days):
            originals = seen[22510][n]
            assert len(originals) == 7 and all(p.startswith(day.replace("-", "")) for p in originals)
            for instance, edge, kind in [(28897, 28898, "jingluliao1"), (28903, 28899, "jingluliao2"),
                                         (28904, 28900, "jingluliao3"), (28906, 28907, "medium"),
                                         (28905, 28901, "zhongfei")]:
                assert seen[instance][n] == seen[edge][n] == {p for p in originals if kind in p}
        assert not download_images_by_date_range(**args)["upload_failed"]
        assert client.create_import_job.call_count == 22
        assert "仅保存在本地" in next(upload_day([tmp_path / "废钢多标签分类数据集.zip"]))[1]
        client.cfg.namespace = 2
        assert not next(upload_day([Path(result["zip_files"][0])]))[0]
        assert client.create_import_job.call_count == 22
