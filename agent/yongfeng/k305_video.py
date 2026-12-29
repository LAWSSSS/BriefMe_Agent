"""永锋 K305 一次性视频采集：建任务、等待结束、按识别系统核对运动后再下载上传。

只处理 K305物料识别 的视频采集，不走图片采集，也不改废钢/烧结矿/打包带流程。
任务名称和视频名称由用户给一次；多段采集时按次数追加 -1、-2。
采集起止时间由用户写在聊天里，再用 DeepSeek 拆成具体时段。
当前阶段只建一次性任务。
下载前用块矿返矿粉识别系统的开始检测时间和持续时间交叉校验：
整段没动就不下载；一半动一半不动时只保留有料运动的部分。
"""
from __future__ import annotations

import json
import logging
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import quote, urlsplit, urlunsplit

import requests

from agent.llm_client import OpenAICompatClient
from agent.yongfeng.ore_fines import (
    MotionCheck,
    OreFinesClient,
    OreFinesError,
    TimeRange,
    clip_offsets,
    trim_video,
)
from agent.yongfeng.scrap_uploader import AthenaClient, YongfengUploadError
from config.settings import settings

logger = logging.getLogger(__name__)

CAMERA_NAME = "K305物料识别"
DONE_TASK_STATUSES = {"FIXED", "ENDED"}
DONE_RESULT_STATUSES = {"FINISH", "FINISHED", "SUCCESS"}
FAILED_TASK_STATUSES = {"ABNORMAL_END", "ABNORMAL_END_ALGO", "FAILED"}
# 块矿默认数据仓，仅作提示；每次采集仍须用户给出路径并验证。
K305_DATASET_HINT = (
    "http://pre-athena-mv.cisdigital.cn/#/dataset/28345?tab=content&namespace=1"
)
_DATASET_URL_RE = re.compile(
    r"dataset/(?P<id>\d+)(?:\?[^\s]*namespace=(?P<ns>\d+))?",
    re.IGNORECASE,
)
_DATASET_ID_RE = re.compile(r"(?:数据仓|数据集)\s*(?:id|ID|编号)?\s*[:：]?\s*(?P<id>\d+)")


class K305CollectError(RuntimeError):
    """K305 视频采集失败。"""


@dataclass
class CollectSegment:
    start_time: Optional[str]
    end_time: str
    duration_sec: int
    immediate: bool = False


@dataclass
class CollectPlan:
    task_name: str
    video_name: str
    segments: List[CollectSegment] = field(default_factory=list)


def is_k305_video_collect(message: str) -> bool:
    """K305 / 块矿返矿粉 的视频采集指令。不抢废钢、烧结矿、打包带。"""
    text = message or ""
    if any(word in text for word in ("盛隆", "镔鑫", "检判原图", "打包带", "烧结", "人工检判", "颗粒度")):
        return False
    mentions_device = any(word in text for word in ("K305", "块矿", "返矿粉"))
    mentions_video = "视频" in text or "采集" in text
    return mentions_device and mentions_video


def parse_dataset_ref(message: str) -> Optional[Dict[str, Any]]:
    """从用户消息里解析金睛数据仓路径或编号。"""
    text = (message or "").strip()
    if not text:
        return None
    match = _DATASET_URL_RE.search(text)
    if match:
        namespace = int(match.group("ns") or settings.yongfeng_upload.namespace or 1)
        return {
            "dataset_id": int(match.group("id")),
            "namespace": namespace,
            "url": (
                f"{settings.yongfeng_upload.base_url.rstrip('/')}"
                f"/#/dataset/{int(match.group('id'))}?tab=content&namespace={namespace}"
            ),
        }
    match = _DATASET_ID_RE.search(text)
    if match:
        dataset_id = int(match.group("id"))
        namespace = int(settings.yongfeng_upload.namespace or 1)
        return {
            "dataset_id": dataset_id,
            "namespace": namespace,
            "url": (
                f"{settings.yongfeng_upload.base_url.rstrip('/')}"
                f"/#/dataset/{dataset_id}?tab=content&namespace={namespace}"
            ),
        }
    if text.isdigit():
        dataset_id = int(text)
        namespace = int(settings.yongfeng_upload.namespace or 1)
        return {
            "dataset_id": dataset_id,
            "namespace": namespace,
            "url": (
                f"{settings.yongfeng_upload.base_url.rstrip('/')}"
                f"/#/dataset/{dataset_id}?tab=content&namespace={namespace}"
            ),
        }
    return None


def is_k305_dataset_reply(message: str, pending_collect: Optional[str]) -> bool:
    """上一句已收下采集指令后，用户补发数据仓路径。"""
    return bool(pending_collect) and parse_dataset_ref(message) is not None


def ask_dataset_path_message(collect_message: str = "") -> str:
    lines = []
    received = (collect_message or "").strip()
    if received:
        lines.append(f"已收到采集指令：{received}")
    lines.extend(
        [
            "开始采集前，请先给出上传数据仓路径，我会先验证是否可用。",
            f"请在输入框发送上传链接：{K305_DATASET_HINT}",
            "也可以直接发送数据仓编号：28345。",
            "验证失败时不会创建采集任务。",
            "采集结束后会对照识别系统：整段没动就不下载；只有部分在动时只保留有料运动的部分。",
        ]
    )
    return "\n".join(lines)


def verify_dataset_warehouse(message_or_ref: Any) -> Dict[str, Any]:
    """登录金睛并确认数据仓可读、可申请上传签名。失败则抛错。"""
    ref = message_or_ref if isinstance(message_or_ref, dict) else parse_dataset_ref(str(message_or_ref or ""))
    if not ref:
        raise K305CollectError("没有识别到数据仓路径。请发送完整数据仓链接或编号。")
    dataset_id = int(ref["dataset_id"])
    namespace = int(ref.get("namespace") or settings.yongfeng_upload.namespace or 1)
    client = AthenaClient()
    try:
        client.login()
        body = client._get(  # noqa: SLF001
            f"devel/datasets/{dataset_id}/",
            params={"namespace": namespace},
        )
    except Exception as exc:  # noqa: BLE001
        raise K305CollectError(
            f"数据仓 {dataset_id} 验证失败，已拒绝执行采集：{exc}"
        ) from exc
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    if not isinstance(data, dict) or int(data.get("id") or 0) != dataset_id:
        raise K305CollectError(f"数据仓 {dataset_id} 不存在或返回异常，已拒绝执行采集。")
    try:
        client.get_upload_signature(dataset_id)
    except Exception as exc:  # noqa: BLE001
        raise K305CollectError(
            f"数据仓「{data.get('name') or dataset_id}」无法申请上传，已拒绝执行采集：{exc}"
        ) from exc
    return {
        "dataset_id": dataset_id,
        "namespace": namespace,
        "name": str(data.get("name") or dataset_id),
        "url": ref["url"],
        "client": client,
    }


def with_count_suffix(base: str, index: int, total: int) -> str:
    name = (base or "").strip()
    if total <= 1:
        return name
    return f"{name}-{index}"


def _parse_dt(value: str) -> datetime:
    text = (value or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise K305CollectError(f"无法识别时间：{value}")


def normalize_plan(raw: Dict[str, Any], now: Optional[datetime] = None) -> CollectPlan:
    """把模型或调用方给出的计划收成可执行时段。"""
    now = now or datetime.now()
    task_name = str(raw.get("task_name") or "").strip()
    video_name = str(raw.get("video_name") or "").strip()
    if not task_name or not video_name:
        raise K305CollectError("请先给出任务名称和视频名称，各写一次即可。")
    segments_raw = raw.get("segments") or []
    if not isinstance(segments_raw, list) or not segments_raw:
        raise K305CollectError("请在消息里写明采集日期和时长，或起止时间。")

    segments: List[CollectSegment] = []
    for item in segments_raw:
        if not isinstance(item, dict):
            raise K305CollectError("采集时段格式不正确。")
        immediate = bool(item.get("immediate"))
        start_text = str(item.get("start") or item.get("start_time") or "").strip()
        end_text = str(item.get("end") or item.get("end_time") or "").strip()
        duration_sec = item.get("duration_sec")
        if duration_sec is None and item.get("duration_min") is not None:
            duration_sec = int(float(item["duration_min"]) * 60)
        if immediate or not start_text:
            start_dt = now
            immediate = True
            start_text = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        else:
            start_dt = _parse_dt(start_text)
            start_text = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        if end_text:
            end_dt = _parse_dt(end_text)
        elif duration_sec:
            end_dt = start_dt + timedelta(seconds=int(duration_sec))
        else:
            raise K305CollectError("每一段都需要结束时间，或开始时间加时长。")
        seconds = int((end_dt - start_dt).total_seconds())
        # DeepSeek 常把「1分钟」拆成 59 秒；页面按整分钟提交，这里对齐。
        if 50 <= seconds <= 70:
            seconds = 60
        elif seconds % 60 in {59, 1} and seconds >= 60:
            seconds = int(round(seconds / 60.0) * 60)
        if seconds < 10:
            raise K305CollectError("单段视频采集时长至少 10 秒。")
        if seconds > 120 * 60:
            raise K305CollectError("单段视频采集时长不能超过 120 分钟。")
        end_dt = start_dt + timedelta(seconds=seconds)
        segments.append(
            CollectSegment(
                start_time=None if immediate else start_text,
                end_time=end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                duration_sec=seconds,
                immediate=immediate,
            )
        )
    return CollectPlan(task_name=task_name, video_name=video_name, segments=segments)


def parse_collect_request(message: str, now: Optional[datetime] = None) -> CollectPlan:
    """用 DeepSeek 从聊天内容里抽出名称和采集时段。"""
    now = now or datetime.now()
    client = OpenAICompatClient(
        api_key=settings.llm.api_key,
        base_url=settings.llm.base_url,
        timeout=60.0,
    )
    prompt = (
        "你在整理永锋 K305 视频采集参数。只返回 JSON，不要解释。\n"
        f"当前时间：{now.strftime('%Y-%m-%d %H:%M:%S')}\n"
        "字段：\n"
        '- task_name: 用户给的任务名称\n'
        '- video_name: 用户给的视频名称\n'
        "- segments: 数组，每段包含 start、end、duration_sec、immediate\n"
        "规则：\n"
        "1. 用户可能一次写出多段时间，全部拆出来。\n"
        "2. 时间写成 YYYY-MM-DD HH:MM:SS。没写日期就用当前日期。\n"
        "3. 如果用户说立即、现在开始，immediate=true，start 用当前时间。\n"
        "4. duration_sec 用结束减开始，单位秒。\n"
        "5. 没写任务名称或视频名称时，对应字段返回空字符串。\n"
        f"用户消息：{message}"
    )
    completion = client.chat.completions.create(
        model=settings.llm.model,
        messages=[
            {"role": "system", "content": "只输出合法 JSON 对象。"},
            {"role": "user", "content": prompt},
        ],
    )
    content = (completion.choices[0].message.content or "").strip()
    match = re.search(r"\{.*\}", content, flags=re.S)
    if not match:
        raise K305CollectError("没有从消息里分析出采集名称和时间。")
    try:
        raw = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise K305CollectError("采集参数分析结果不是合法 JSON。") from exc
    return normalize_plan(raw, now=now)


class OpsClient:
    """永锋临港 AI 运维平台客户端。"""

    def __init__(self) -> None:
        self.cfg = settings.yongfeng_ops
        self.base_url = self.cfg.base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "Mozilla/5.0",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        self._logged_in = False

    def login(self) -> None:
        if not self.cfg.username or not self.cfg.password:
            raise K305CollectError("未配置运维平台账号，请在 .env 填写 YONGFENG_OPS_USERNAME / YONGFENG_OPS_PASSWORD。")
        self.session.get(f"{self.base_url}/", timeout=self.cfg.login_timeout)
        url = f"{self.base_url}/api/record/doLogin"
        payload = {"account": self.cfg.username, "password": self.cfg.password}
        last_error = ""
        for method in ("get", "post"):
            try:
                if method == "get":
                    resp = self.session.get(url, params=payload, timeout=self.cfg.login_timeout)
                else:
                    resp = self.session.post(url, json=payload, timeout=self.cfg.login_timeout)
                body = resp.json()
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                continue
            if resp.ok and (body.get("success") is True or str(body.get("code")) == "0"):
                self._logged_in = True
                logger.info("运维平台登录成功")
                return
            last_error = str(body.get("message") or resp.status_code)
        raise K305CollectError(f"运维平台登录失败：{last_error}")

    def _ensure_login(self) -> None:
        if not self._logged_in:
            self.login()

    def _request(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        self._ensure_login()
        url = f"{self.base_url}/api/{path.lstrip('/')}"
        resp = self.session.request(method, url, timeout=self.cfg.request_timeout, **kwargs)
        resp.raise_for_status()
        body = resp.json()
        if body.get("success") is False or (
            body.get("code") not in (None, 0, "0") and body.get("success") is not True
        ):
            raise K305CollectError(f"运维平台接口失败：{body.get('message') or path}")
        return body

    def server_now(self) -> datetime:
        body = self._request("get", "record/server-time")
        raw = body.get("data")
        if isinstance(raw, (int, float)):
            # 平台返回毫秒时间戳
            ts = float(raw)
            if ts > 10_000_000_000:
                ts /= 1000.0
            return datetime.fromtimestamp(ts)
        if isinstance(raw, str) and raw:
            return _parse_dt(raw[:19])
        return datetime.now()

    def find_camera(self, name: Optional[str] = None) -> Dict[str, Any]:
        camera_name = name or self.cfg.camera_name or CAMERA_NAME
        body = self._request(
            "post",
            "camera/condition-query",
            json={"current": 1, "size": 20, "name": camera_name},
        )
        records = ((body.get("data") or {}).get("records")) or []
        for row in records:
            if isinstance(row, dict) and row.get("name") == camera_name:
                return row
        raise K305CollectError(f"运维平台没有找到相机「{camera_name}」。")

    def pull_stream(self, camera_id: str) -> None:
        """触发页面上的「重新拉流」，并等到相机重新在线。"""
        try:
            self._request("get", f"camera/rePullZlm/{camera_id}")
            logger.info("已触发相机重新拉流：%s", camera_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("重新拉流失败，继续建任务：%s", exc)
            return
        # 重新拉流后相机会短暂离线；离线时建任务容易一直停在未开始。
        for _ in range(24):
            try:
                camera = self.find_camera()
            except Exception:  # noqa: BLE001
                time.sleep(5)
                continue
            if str(camera.get("id")) == str(camera_id) and camera.get("cameraStatus") == "ONLINE":
                logger.info("重新拉流后相机已在线")
                return
            time.sleep(5)
        logger.warning("重新拉流后相机仍未恢复在线")

    def list_tasks(self, camera_id: str) -> List[Dict[str, Any]]:
        body = self._request(
            "post",
            "data-acquisition/condition-query",
            json={"current": 1, "size": 50, "cameraId": camera_id},
        )
        return list(((body.get("data") or {}).get("records")) or [])

    def create_video_task(
        self,
        camera: Dict[str, Any],
        task_name: str,
        video_name: str,
        segment: CollectSegment,
    ) -> Dict[str, Any]:
        start_dt = self.server_now() if segment.immediate else _parse_dt(segment.start_time or "")
        # 页面点“立即”时，开始时间就是服务器当前时间。往后推会让任务一直停在未开始。
        start_dt = start_dt.replace(microsecond=0)
        end_dt = start_dt + timedelta(seconds=segment.duration_sec)
        # 相机接口返回的通道号保持原样，页面上也是这个值。
        channel_id = str(camera.get("channelId") or "1")
        payload = {
            "cameraId": camera["id"],
            "channelId": channel_id,
            "taskName": task_name,
            "videoName": video_name,
            "startTime": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "endTime": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "taskEndTime": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "isRepeat": False,
            "repeatCycle": "1h",
            "taskType": "VIDEO",
            "cleanTime": "1d",
        }
        if camera.get("embedId"):
            payload["embedId"] = camera.get("embedId")
        self._request("post", "data-acquisition/save", json=payload)
        # 保存接口不一定回任务 id，按名称和开始时间回查
        for _ in range(10):
            for row in self.list_tasks(str(camera["id"])):
                if row.get("taskName") == task_name and str(row.get("startTime") or "").startswith(
                    start_dt.strftime("%Y-%m-%d %H:%M")
                ):
                    return row
            time.sleep(1)
        raise K305CollectError(f"已提交任务「{task_name}」，但列表里还没查到。")

    def get_task(self, camera_id: str, task_id: str) -> Optional[Dict[str, Any]]:
        for row in self.list_tasks(camera_id):
            if row.get("id") == task_id:
                return row
        return None

    def get_result(self, task_id: str) -> Optional[Dict[str, Any]]:
        body = self._request(
            "post",
            "data-acquisition/task-result",
            json={"current": 1, "size": 20, "taskId": task_id},
        )
        records = ((body.get("data") or {}).get("records")) or []
        return records[0] if records else None

    def iter_wait_until_done(
        self,
        camera_id: str,
        task: Dict[str, Any],
        duration_sec: int,
    ) -> Iterator[Dict[str, Any]]:
        """轮询任务直到出结果；中间持续产出进度，避免聊天界面一直转圈。"""
        deadline = time.time() + duration_sec + self.cfg.poll_extra_sec
        task_id = str(task["id"])
        last_status = ""
        last_progress = 0.0
        started = time.time()
        while time.time() < deadline:
            current = self.get_task(camera_id, task_id) or task
            status = str(current.get("taskStatus") or "")
            result = self.get_result(task_id)
            result_status = str((result or {}).get("status") or "")
            if status != last_status:
                logger.info("任务 %s 状态 %s / 结果 %s", current.get("taskName"), status, result_status)
                last_status = status
                yield {
                    "type": "status",
                    "message": _task_progress_text(
                        str(current.get("taskName") or ""),
                        status,
                        result_status,
                    ),
                }
            if status in FAILED_TASK_STATUSES:
                raise K305CollectError(f"任务「{current.get('taskName')}」异常结束：{status}")
            # 昨天 K305 任务会先停在未开始，稍后才出结果；过了结束时间不要立刻判失败。
            if result and result.get("url") and (
                result_status in DONE_RESULT_STATUSES or status in DONE_TASK_STATUSES
            ):
                yield {"type": "result", "result": result}
                return
            if status in DONE_TASK_STATUSES and result and result.get("url"):
                yield {"type": "result", "result": result}
                return
            now = time.time()
            if now - last_progress >= 60:
                elapsed = int(now - started)
                yield {
                    "type": "status",
                    "message": _wait_text(
                        str(task.get("taskName") or ""),
                        elapsed,
                        status,
                    ),
                }
                last_progress = now
            time.sleep(self.cfg.poll_interval)
        # 超时前再查一次：页面上常已显示已完成，只是轮询窗口刚好错过。
        current = self.get_task(camera_id, task_id) or task
        status = str(current.get("taskStatus") or "")
        result = self.get_result(task_id)
        result_status = str((result or {}).get("status") or "")
        if result and result.get("url") and (
            result_status in DONE_RESULT_STATUSES or status in DONE_TASK_STATUSES
        ):
            yield {"type": "result", "result": result}
            return
        raise K305CollectError(f"等待任务「{task.get('taskName')}」结束超时。")

    def wait_until_done(self, camera_id: str, task: Dict[str, Any], duration_sec: int) -> Dict[str, Any]:
        result: Optional[Dict[str, Any]] = None
        for event in self.iter_wait_until_done(camera_id, task, duration_sec):
            if event.get("type") == "result":
                result = event.get("result")
        if not result:
            raise K305CollectError(f"等待任务「{task.get('taskName')}」结束超时。")
        return result

    def download_video(self, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        parts = urlsplit(url)
        safe_url = urlunsplit(
            (parts.scheme, parts.netloc, quote(parts.path), parts.query, parts.fragment)
        )
        with self.session.get(safe_url, stream=True, timeout=self.cfg.download_timeout) as resp:
            resp.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        fh.write(chunk)
        if dest.stat().st_size <= 0:
            raise K305CollectError(f"下载结果为空：{dest.name}")
        return dest


def _zip_file(src: Path, zip_path: Path) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.write(src, arcname=src.name)
    return zip_path


def _dataset_name(task_name: str, start_time: str) -> str:
    stamp = start_time.replace("-", "").replace(":", "").replace(" ", "_")
    return f"K305-{task_name}-{stamp}"


def ensure_dataset(client: AthenaClient, dataset_name: str) -> int:
    existing = client.search_dataset_id(dataset_name)
    if existing is not None:
        return existing
    body = client._post(  # noqa: SLF001  复用已登录会话创建新数据集
        "devel/datasets/",
        {
            "name": dataset_name,
            "namespace": client.cfg.namespace,
            "description": "K305 视频采集",
        },
    )
    data = body.get("data") or {}
    dataset_id = data.get("id") if isinstance(data, dict) else None
    if not dataset_id:
        # 有的返回只给成功标记，再按名称搜一次
        dataset_id = client.search_dataset_id(dataset_name)
    if not dataset_id:
        raise K305CollectError(f"金睛平台创建数据集失败：{dataset_name}")
    return int(dataset_id)


def upload_video_to_dataset(client: AthenaClient, video_path: Path, dataset_id: int) -> int:
    """按金睛视频仓真实导入方式上传 MP4，并确认仓内出现对应视频。"""
    existing = client.find_dataset_video(dataset_id, video_path.name)
    if existing:
        logger.info("数据仓已有视频 %s，跳过重复上传", video_path.name)
        return int(existing.get("id") or 0)
    signature = client.get_upload_signature(dataset_id, bulk=1)
    object_key = client.object_key_for_upload(signature, video_path.name)
    put_signature = dict(signature)
    put_signature["key"] = object_key
    client.put_zip_to_minio(put_signature, video_path)
    job_id = client.create_import_job(dataset_id, object_key)
    client.wait_job(job_id)
    confirmed = client.find_dataset_video(dataset_id, video_path.name)
    if not confirmed:
        raise YongfengUploadError(
            f"导入任务 {job_id} 已结束，但数据仓中还没有视频 {video_path.name}"
        )
    return job_id


def upload_existing_k305_video(video_path: Path, dataset: str) -> str:
    """补传已经下载但尚未确认入库的视频，不重新采集。"""
    if not video_path.is_file():
        raise K305CollectError(f"本地视频不存在：{video_path}")
    verified = verify_dataset_warehouse(dataset)
    client = verified["client"]
    dataset_id = int(verified["dataset_id"])
    existing = client.find_dataset_video(dataset_id, video_path.name)
    if existing:
        return (
            f"数据仓「{verified['name']}」已有视频 {video_path.name}，未重复上传。"
            f"本地文件仍保留：{video_path}"
        )
    job_id = upload_video_to_dataset(client, video_path, dataset_id)
    return (
        f"视频 {video_path.name} 已导入数据仓「{verified['name']}」，"
        f"导入任务 {job_id}。本地文件仍保留，确认无误后再清理。"
    )


def _safe_dt(value: Any) -> Optional[datetime]:
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    try:
        return _parse_dt(text[:19])
    except K305CollectError:
        return None


def _format_ranges(ranges: List[TimeRange]) -> str:
    if not ranges:
        return "无"
    return "；".join(item.label() for item in ranges)


def motion_result_message(index: int, check: MotionCheck) -> str:
    """把识别系统的运动判断写成给用户看的一句话。"""
    prefix = f"第 {index} 段" if index else "这段"
    if check.kind == "none":
        return f"{prefix}识别结果：{check.window.label()} 料没有运动。"
    if check.kind == "full":
        return f"{prefix}识别结果：{check.window.label()} 料在运动。"
    return (
        f"{prefix}识别结果：{check.window.label()} 只有部分时间料在运动。"
        f"有运动：{_format_ranges(check.moving)}。"
        f"没动：{_format_ranges(check.still)}。"
    )


def _task_progress_text(task_name: str, status: str, result_status: str) -> str:
    message = f"任务「{task_name}」状态 {status or '未知'}"
    if result_status:
        message += f"，结果 {result_status}"
    return message + "。"


def _wait_text(task_name: str, elapsed_sec: int, status: str) -> str:
    return (
        f"仍在等待任务「{task_name}」出结果"
        f"（已等 {elapsed_sec} 秒，当前 {status or '未知'}）。"
        "平台可能长时间显示未开始，属正常现象。"
    )


def _duration_text(seconds: int) -> str:
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _size_text(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} 字节"


def _finish_message(summaries: List[str]) -> str:
    if not summaries:
        return "本次任务已完成。没有可执行的采集时段。"
    return "本次任务已完成。"


def _task_window(
    task: Dict[str, Any],
    result: Dict[str, Any],
    segment: CollectSegment,
) -> TimeRange:
    start = _safe_dt(task.get("startTime") or result.get("beginTime") or segment.start_time)
    end = _safe_dt(task.get("endTime") or task.get("taskEndTime") or result.get("endTime"))
    if start is None:
        raise K305CollectError("采集任务没有可用的开始时间，无法和识别系统交叉校验。")
    if end is None:
        end = start + timedelta(seconds=int(segment.duration_sec))
    if end <= start:
        raise K305CollectError("采集任务的结束时间无效，无法和识别系统交叉校验。")
    return TimeRange(start, end)


def _segment_already_ended(segment: CollectSegment, now: datetime) -> bool:
    if segment.immediate or not segment.start_time:
        return False
    end = _safe_dt(segment.end_time)
    return bool(end and end <= now)


def _delete_local(paths: List[Path]) -> None:
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logger.warning("删除本地文件失败 %s: %s", path, exc)


def iter_run_k305_video(
    message: str,
    output_dir: Optional[str] = None,
    plan: Optional[CollectPlan] = None,
    dataset_id: Optional[int] = None,
    dataset_name: Optional[str] = None,
    athena: Optional[AthenaClient] = None,
) -> Iterator[Dict[str, Any]]:
    """执行 K305 视频采集全流程，逐步产出状态。"""
    if not dataset_id:
        raise K305CollectError("未指定可用数据仓，已拒绝执行采集。")
    root = Path(output_dir).expanduser() if output_dir else Path("downloads") / "yongfeng" / "k305"
    root.mkdir(parents=True, exist_ok=True)
    yield {"type": "status", "message": "正在读取任务名称、视频名称和采集时间。"}
    plan = plan or parse_collect_request(message)
    total = len(plan.segments)
    yield {
        "type": "status",
        "message": (
            f"已确认采集 {total} 段视频。"
            f"任务名称「{plan.task_name}」，视频名称「{plan.video_name}」。"
        ),
    }

    ops = OpsClient()
    ops.login()
    camera = ops.find_camera()
    camera_id = str(camera["id"])
    yield {
        "type": "status",
        "message": (
            f"已登录运维平台，相机 {camera.get('name')}，"
            f"状态 {camera.get('cameraStatus')}。"
        ),
    }

    motion = OreFinesClient()
    try:
        motion.login()
    except Exception as exc:  # noqa: BLE001
        raise K305CollectError(f"识别系统登录失败，无法判断画面里有没有料在运动：{exc}") from exc
    yield {
        "type": "status",
        "message": "已连接识别系统。接下来会核对这些时段里料有没有在动。",
    }

    now = ops.server_now()
    skip_reasons: Dict[int, str] = {}
    for index, segment in enumerate(plan.segments, start=1):
        if not _segment_already_ended(segment, now):
            continue
        start = _safe_dt(segment.start_time)
        end = _safe_dt(segment.end_time)
        if start is None or end is None:
            continue
        try:
            preview = motion.check_window(start, end, camera_id=camera_id, now=now)
        except Exception as exc:  # noqa: BLE001
            raise K305CollectError(f"识别系统交叉校验失败，已停止采集：{exc}") from exc
        if preview.kind == "none":
            skip_reasons[index] = (
                f"第 {index} 段 {start.strftime('%Y-%m-%d %H:%M:%S')} 到 "
                f"{end.strftime('%Y-%m-%d %H:%M:%S')} 识别结果：料没有运动。"
                "这段不采集，也不下载。"
            )

    summaries: List[str] = []
    if len(skip_reasons) == total:
        for index in range(1, total + 1):
            summaries.append(skip_reasons[index])
            yield {"type": "status", "message": skip_reasons[index]}
        yield {"type": "status", "message": _finish_message(summaries)}
        yield {"type": "done", "message": "\n".join(summaries)}
        return

    ops.pull_stream(camera_id)
    yield {"type": "status", "message": "已通知相机重新取流，准备开始采集。"}

    if athena is None:
        athena = AthenaClient()
        athena.login()
    yield {
        "type": "status",
        "message": f"上传目标已确认：数据仓「{dataset_name or dataset_id}」，编号 {dataset_id}。",
    }
    collected = 0
    for index, segment in enumerate(plan.segments, start=1):
        if index in skip_reasons:
            summaries.append(skip_reasons[index])
            yield {"type": "status", "message": skip_reasons[index]}
            continue
        task_name = with_count_suffix(plan.task_name, index, total)
        video_name = with_count_suffix(plan.video_name, index, total)
        yield {
            "type": "status",
            "message": (
                f"开始采集第 {index}/{total} 段「{task_name}」："
                f"{'现在开始' if segment.immediate else segment.start_time}"
                f"，时长 {_duration_text(segment.duration_sec)}。"
            ),
        }
        if collected > 0:
            ops.pull_stream(camera_id)
        collected += 1
        task = ops.create_video_task(camera, task_name, video_name, segment)
        yield {
            "type": "status",
            "message": (
                f"已创建任务「{task_name}」，状态 {task.get('taskStatus')}，"
                "等待采集结束。"
            ),
        }
        result: Optional[Dict[str, Any]] = None
        for event in ops.iter_wait_until_done(camera_id, task, segment.duration_sec):
            if event.get("type") == "result":
                result = event.get("result")
            else:
                yield event
        if not result:
            raise K305CollectError(f"任务「{task_name}」没有拿到结果。")

        window = _task_window(task, result, segment)
        yield {
            "type": "status",
            "message": f"视频已生成。正在核对 {window.label()} 料有没有在动。",
        }
        check: Optional[MotionCheck] = None
        last_error = ""
        for attempt in range(1, 5):
            now = ops.server_now()
            try:
                check = motion.check_window(
                    window.start,
                    window.end,
                    camera_id=camera_id,
                    now=now,
                )
                last_error = ""
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                check = None
            recent = (now - window.end).total_seconds() <= 180
            if check is not None and not (check.kind == "none" and recent and attempt < 4):
                break
            if attempt < 4:
                time.sleep(5)
        if check is None:
            raise K305CollectError(f"识别系统交叉校验失败，未下载视频：{last_error}")
        yield {"type": "status", "message": motion_result_message(index, check)}
        if check.kind == "none":
            line = f"第 {index} 段料没有运动，这段视频不下载。"
            summaries.append(line)
            yield {"type": "status", "message": line}
            continue

        start_time = window.start.strftime("%Y-%m-%d %H:%M:%S")
        video_path = root / f"{task_name}_{start_time.replace(':', '').replace(' ', '_')}.mp4"
        yield {
            "type": "status",
            "message": (
                "开始下载这段有料运动的视频。"
                if check.kind == "full"
                else "开始下载整段视频，随后只保留有料运动的部分。"
            ),
        }
        ops.download_video(str(result["url"]), video_path)
        yield {
            "type": "status",
            "message": f"视频已下载：{video_path.name}，大小 {_size_text(video_path.stat().st_size)}。",
        }

        upload_paths = [video_path]
        local_paths = [video_path]
        if check.kind == "partial":
            yield {
                "type": "status",
                "message": (
                    f"第 {index} 段只保留有料运动的部分，静止部分不保留。"
                ),
            }
            upload_paths = []
            try:
                for clip_index, moving in enumerate(check.moving, start=1):
                    offset, duration = clip_offsets(window, moving)
                    clip_stamp = moving.start.strftime("%Y%m%d_%H%M%S")
                    clip_path = root / f"{task_name}_{clip_stamp}_motion{clip_index}.mp4"
                    trim_video(video_path, clip_path, offset, duration)
                    upload_paths.append(clip_path)
                    local_paths.append(clip_path)
                    yield {
                        "type": "status",
                        "message": (
                            f"已裁出有料运动片段：{clip_path.name}，"
                            f"{moving.label()}。"
                        ),
                    }
            except OreFinesError as exc:
                raise K305CollectError(f"裁剪运动片段失败，本地文件已保留：{exc}") from exc

        uploaded_names: List[str] = []
        job_ids: List[str] = []
        try:
            athena.login()
            for path in upload_paths:
                yield {
                    "type": "status",
                    "message": f"正在上传到数据仓「{dataset_name or dataset_id}」：{path.name}。",
                }
                job_id = upload_video_to_dataset(athena, path, int(dataset_id))
                uploaded_names.append(path.name)
                job_ids.append(str(job_id))
        except YongfengUploadError as exc:
            raise K305CollectError(f"上传金睛失败，本地文件已保留：{exc}") from exc
        _delete_local(local_paths)
        motion_note = "识别结果：料在运动。"
        if check.kind == "partial":
            motion_note = (
                f"识别结果：只有部分时间料在运动。"
                f"静止部分未保留：{_format_ranges(check.still)}。"
            )
        line = (
            f"第 {index} 段已上传完成。数据仓「{dataset_name or dataset_id}」"
            f"（编号 {dataset_id}）里已有视频 {', '.join(uploaded_names)}。"
            f"{motion_note}"
        )
        summaries.append(line)
        yield {"type": "status", "message": line}

    yield {"type": "status", "message": _finish_message(summaries)}
    yield {"type": "done", "message": "\n".join(summaries) or "没有可执行的采集时段。"}


def run_k305_video(
    message: str,
    output_dir: Optional[str] = None,
    dataset: str = "",
) -> str:
    verified = verify_dataset_warehouse(dataset or message)
    last = ""
    for event in iter_run_k305_video(
        message,
        output_dir=output_dir,
        dataset_id=int(verified["dataset_id"]),
        dataset_name=str(verified["name"]),
        athena=verified.get("client"),
    ):
        if event.get("type") == "done":
            last = str(event.get("message") or last)
            continue
        last = str(event.get("message") or last)
        print(last, flush=True)
    return last


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="K305 一次性视频采集")
    parser.add_argument("--message", default="", help="包含任务名称、视频名称和采集时间的说明")
    parser.add_argument("--dataset", required=True, help="上传数据仓路径或编号，执行前会验证")
    parser.add_argument("--output", default="", help="本地下载目录")
    parser.add_argument("--upload-file", default="", help="只补传已下载视频，不重新采集")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if args.upload_file:
        print(upload_existing_k305_video(Path(args.upload_file), args.dataset), flush=True)
    elif args.message:
        run_k305_video(args.message, output_dir=args.output or None, dataset=args.dataset)
    else:
        parser.error("请提供 --message 进行采集，或提供 --upload-file 补传已下载视频")
