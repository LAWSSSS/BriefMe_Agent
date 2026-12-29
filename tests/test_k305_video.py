import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from agent.yongfeng.k305_video import (
    ask_dataset_path_message,
    is_k305_dataset_reply,
    is_k305_video_collect,
    motion_result_message,
    normalize_plan,
    parse_dataset_ref,
    upload_video_to_dataset,
    with_count_suffix,
)
from agent.yongfeng.ore_fines import MotionCheck, TimeRange
from agent.yongfeng.scrap_uploader import AthenaClient


def test_k305_route_only_matches_video_collect():
    assert is_k305_video_collect("K305视频采集。任务名称：试采。视频名称：试采视频。现在开始采集1分钟")
    assert is_k305_video_collect("块矿返矿粉 K305 视频采集，今天 16:50 到 16:51")
    assert not is_k305_video_collect("下载 2026-09-01 的【永锋】检判原图")
    assert not is_k305_video_collect("发昨天的打包带情况")
    assert not is_k305_video_collect("对齐【永锋】废钢视觉质检实绩和人工检判结果")


def test_suffix_only_when_multiple_segments():
    assert with_count_suffix("试采", 1, 1) == "试采"
    assert with_count_suffix("试采", 2, 3) == "试采-2"


def test_normalize_plan_reads_start_and_duration():
    plan = normalize_plan(
        {
            "task_name": "试采",
            "video_name": "试采视频",
            "segments": [
                {
                    "start": "2026-12-21 16:50:00",
                    "duration_sec": 60,
                    "immediate": False,
                }
            ],
        },
        now=datetime(2026, 12, 21, 16, 40, 0),
    )
    assert plan.segments[0].duration_sec == 60
    assert plan.segments[0].end_time == "2026-12-21 16:51:00"
    assert plan.segments[0].immediate is False


def test_normalize_plan_rounds_near_minute_duration():
    plan = normalize_plan(
        {
            "task_name": "试采",
            "video_name": "试采视频",
            "segments": [{"immediate": True, "duration_sec": 59}],
        },
        now=datetime(2026, 12, 22, 9, 0, 0),
    )
    assert plan.segments[0].duration_sec == 60
    assert plan.segments[0].end_time == "2026-12-22 09:01:00"


def test_parse_dataset_ref_from_url_and_id():
    ref = parse_dataset_ref(
        "http://pre-athena-mv.cisdigital.cn/#/dataset/28345?tab=content&namespace=1"
    )
    assert ref is not None
    assert ref["dataset_id"] == 28345
    assert ref["namespace"] == 1
    assert parse_dataset_ref("28345")["dataset_id"] == 28345
    assert parse_dataset_ref("数据仓：28345")["dataset_id"] == 28345
    assert parse_dataset_ref("现在开始采集1分钟") is None


def test_dataset_prompt_keeps_collect_command_and_upload_target():
    text = ask_dataset_path_message(
        "K305视频采集。任务名称：K305视频采集。视频名称：K305视频。现在开始采集1分钟。"
    )
    assert "已收到采集指令" in text
    assert "现在开始采集1分钟" in text
    assert "http://pre-athena-mv.cisdigital.cn/#/dataset/28345?tab=content&namespace=1" in text
    assert "28345" in text
    assert "整段没动就不下载" in text
    assert "只保留有料运动的部分" in text


def test_dataset_reply_only_when_collect_is_pending():
    url = "http://pre-athena-mv.cisdigital.cn/#/dataset/28345?tab=content&namespace=1"
    assert is_k305_dataset_reply(url, "K305视频采集。现在开始采集1分钟")
    assert not is_k305_dataset_reply(url, "")


def test_object_key_prefers_prefix_plus_filename():
    assert AthenaClient.object_key_for_upload(
        {"prefix": "tmp/uploads/datasets/abc/"},
        "demo.mp4",
    ) == "tmp/uploads/datasets/abc/demo.mp4"
    assert AthenaClient.object_key_for_upload({"key": "tmp/only-key"}, "demo.mp4") == "tmp/only-key"


class _VideoClient:
    def __init__(self, existing=None, confirm=True):
        self.existing = existing
        self.confirm = confirm
        self.calls = []

    def find_dataset_video(self, dataset_id, filename):
        self.calls.append(("find", filename))
        if self.existing and self.calls.count(("find", filename)) == 1:
            return self.existing
        if self.confirm and any(call[0] == "job" for call in self.calls):
            return {"id": 9, "name": filename}
        return None

    def get_upload_signature(self, dataset_id, bulk=None):
        self.calls.append(("signature", bulk))
        return {"prefix": "tmp/uploads/", "key": ""}

    def object_key_for_upload(self, signature, filename):
        return AthenaClient.object_key_for_upload(signature, filename)

    def put_zip_to_minio(self, signature, path):
        self.calls.append(("put", signature["key"], path.name))

    def create_import_job(self, dataset_id, key):
        self.calls.append(("job", key))
        return 77

    def wait_job(self, job_id):
        self.calls.append(("wait", job_id))
        return {"status": 3}


def test_upload_video_skips_when_already_in_dataset():
    with TemporaryDirectory() as td:
        video = Path(td) / "already.mp4"
        video.write_bytes(b"mp4")
        client = _VideoClient(existing={"id": 5, "name": "already.mp4"})
        assert upload_video_to_dataset(client, video, 28345) == 5
        assert ("signature", 1) not in client.calls


def test_upload_video_confirms_record_after_import():
    with TemporaryDirectory() as td:
        video = Path(td) / "new.mp4"
        video.write_bytes(b"mp4")
        client = _VideoClient(existing=None, confirm=True)
        assert upload_video_to_dataset(client, video, 28345) == 77
        assert ("put", "tmp/uploads/new.mp4", "new.mp4") in client.calls
        assert ("job", "tmp/uploads/new.mp4") in client.calls


class _FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected status {self.status_code}")


def test_fresh_token_401_retries_same_token_without_refresh():
    client = AthenaClient()
    client._token = "same-token"
    client._refresh_token = "refresh-token"
    client._token_obtained_at = time.monotonic()
    calls = {"n": 0, "refresh": 0}

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None, **_kwargs):
        calls["n"] += 1
        assert headers["Authorization"] == "Bearer same-token"
        if calls["n"] == 1:
            return _FakeResp(401, {"detail": "Given token not valid for any token type"})
        return _FakeResp(200, {"code": 0, "data": {"id": 28345, "name": "块矿返粉识别视频"}})

    def fake_refresh():
        calls["refresh"] += 1
        return False

    client._session.request = fake_request
    client._refresh_access_token = fake_refresh
    body = client._get("devel/datasets/28345/", params={"namespace": 1})
    assert body["data"]["id"] == 28345
    assert calls["n"] == 2
    assert calls["refresh"] == 0
    assert client._token == "same-token"


def test_motion_result_message_tells_user_whether_material_moved():
    window = TimeRange(datetime(2026, 12, 22, 16, 3, 19), datetime(2026, 12, 22, 16, 13, 19))
    full = MotionCheck(window=window, moving=[window], still=[])
    none = MotionCheck(window=window, moving=[], still=[window])
    partial = MotionCheck(
        window=window,
        moving=[TimeRange(datetime(2026, 12, 22, 16, 3, 19), datetime(2026, 12, 22, 16, 8, 0))],
        still=[TimeRange(datetime(2026, 12, 22, 16, 8, 0), datetime(2026, 12, 22, 16, 13, 19))],
    )
    assert "料在运动" in motion_result_message(1, full)
    assert "料没有运动" in motion_result_message(1, none)
    partial_text = motion_result_message(1, partial)
    assert "只有部分时间料在运动" in partial_text
    assert "16:08:00" in partial_text
