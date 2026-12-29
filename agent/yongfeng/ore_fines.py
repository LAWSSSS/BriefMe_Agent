"""块矿返矿粉识别系统：读取检测周期，判断采集时段里有没有料在运动。

页面说明：以画面中持续有料直到无料为一次检测周期。
有开始检测时间和持续时间的区间，视为有料在运动。
"""
from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

from config.settings import settings

logger = logging.getLogger(__name__)


class OreFinesError(RuntimeError):
    """识别系统查询失败。"""


@dataclass
class TimeRange:
    start: datetime
    end: datetime

    @property
    def seconds(self) -> int:
        return max(0, int((self.end - self.start).total_seconds()))

    def label(self) -> str:
        return (
            f"{self.start.strftime('%Y-%m-%d %H:%M:%S')} 到 "
            f"{self.end.strftime('%Y-%m-%d %H:%M:%S')}"
        )


@dataclass
class MotionCheck:
    window: TimeRange
    moving: List[TimeRange] = field(default_factory=list)
    still: List[TimeRange] = field(default_factory=list)

    @property
    def kind(self) -> str:
        if not self.moving:
            return "none"
        if not self.still:
            return "full"
        return "partial"


def _parse_dt(value: Any) -> Optional[datetime]:
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def detection_range(record: Dict[str, Any], now: Optional[datetime] = None) -> Optional[TimeRange]:
    """把一条识别记录收成运动区间。检测中的记录算到当前时间。"""
    start = _parse_dt(record.get("startTime"))
    if start is None:
        return None
    end = _parse_dt(record.get("endTime"))
    if end is None:
        duration = record.get("durationSeconds")
        try:
            seconds = int(duration) if duration is not None else 0
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:
            end = start + timedelta(seconds=seconds)
        elif str(record.get("detectionStatus") or "") == "DETECTING":
            end = now or datetime.now()
        else:
            return None
    if end <= start:
        return None
    return TimeRange(start=start, end=end)


def _merge_ranges(ranges: Sequence[TimeRange]) -> List[TimeRange]:
    ordered = sorted(ranges, key=lambda item: item.start)
    merged: List[TimeRange] = []
    for item in ordered:
        if not merged or item.start > merged[-1].end:
            merged.append(TimeRange(item.start, item.end))
        elif item.end > merged[-1].end:
            merged[-1] = TimeRange(merged[-1].start, item.end)
    return merged


def _subtract(window: TimeRange, moving: Sequence[TimeRange]) -> List[TimeRange]:
    still: List[TimeRange] = []
    cursor = window.start
    for item in moving:
        if item.start > cursor:
            still.append(TimeRange(cursor, min(item.start, window.end)))
        cursor = max(cursor, item.end)
        if cursor >= window.end:
            break
    if cursor < window.end:
        still.append(TimeRange(cursor, window.end))
    return [item for item in still if item.seconds > 0]


def check_motion(
    window_start: datetime,
    window_end: datetime,
    records: Iterable[Dict[str, Any]],
    now: Optional[datetime] = None,
    camera_id: str = "",
) -> MotionCheck:
    """计算采集时段与识别运动区间的交集。"""
    if window_end <= window_start:
        raise OreFinesError("采集结束时间必须晚于开始时间。")
    window = TimeRange(window_start, window_end)
    overlaps: List[TimeRange] = []
    for record in records:
        if camera_id and str(record.get("cameraId") or "") not in ("", camera_id):
            continue
        detected = detection_range(record, now=now)
        if detected is None:
            continue
        start = max(window.start, detected.start)
        end = min(window.end, detected.end)
        if (end - start).total_seconds() >= 1:
            overlaps.append(TimeRange(start, end))
    moving = _merge_ranges(overlaps)
    # 两端各留 1 秒误差时，仍视为整段都在运动。
    if (
        len(moving) == 1
        and moving[0].start <= window.start + timedelta(seconds=1)
        and moving[0].end >= window.end - timedelta(seconds=1)
    ):
        moving = [TimeRange(window.start, window.end)]
    return MotionCheck(window=window, moving=moving, still=_subtract(window, moving))


class OreFinesClient:
    """块矿返矿粉识别系统客户端。"""

    def __init__(self) -> None:
        self.cfg = settings.yongfeng_ore_fines
        self.base_url = self.cfg.base_url.rstrip("/")
        self.session = requests.Session()
        self.session.trust_env = False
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
            raise OreFinesError(
                "未配置识别系统账号，请在 .env 填写 YONGFENG_ORE_FINES_USERNAME / YONGFENG_ORE_FINES_PASSWORD。"
            )
        self.session.get(f"{self.base_url}/", timeout=self.cfg.login_timeout)
        resp = self.session.get(
            f"{self.base_url}/api/record/doLogin",
            params={"account": self.cfg.username, "password": self.cfg.password},
            timeout=self.cfg.login_timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        if not (body.get("success") is True or str(body.get("code")) == "0"):
            raise OreFinesError(f"识别系统登录失败：{body.get('message') or resp.status_code}")
        self._logged_in = True
        logger.info("块矿返矿粉识别系统登录成功")

    def _ensure_login(self) -> None:
        if not self._logged_in:
            self.login()

    def list_records(
        self,
        window_start: datetime,
        window_end: datetime,
    ) -> List[Dict[str, Any]]:
        """查询可能覆盖采集时段的检测记录。"""
        self._ensure_login()
        query_start = window_start - timedelta(seconds=int(self.cfg.lookback_sec))
        payload = {
            "currPage": 1,
            "pageSize": 100,
            "startTime": query_start.strftime("%Y-%m-%d %H:%M:%S"),
            "endTime": window_end.strftime("%Y-%m-%d %H:%M:%S"),
        }
        records: List[Dict[str, Any]] = []
        while True:
            resp = self.session.post(
                f"{self.base_url}/api/api/v1/screen-return-fines/records/page",
                json=payload,
                timeout=self.cfg.request_timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            if body.get("success") is False or (
                body.get("code") not in (None, 0, "0") and body.get("success") is not True
            ):
                raise OreFinesError(f"识别系统查询失败：{body.get('message') or 'records/page'}")
            data = body.get("data") or {}
            page_rows = data.get("records") or []
            records.extend(row for row in page_rows if isinstance(row, dict))
            pages = int(data.get("pages") or 1)
            if payload["currPage"] >= pages or not page_rows:
                break
            payload["currPage"] += 1
        return records

    def check_window(
        self,
        window_start: datetime,
        window_end: datetime,
        camera_id: str = "",
        now: Optional[datetime] = None,
    ) -> MotionCheck:
        records = self.list_records(window_start, window_end)
        return check_motion(
            window_start,
            window_end,
            records,
            now=now or datetime.now(),
            camera_id=camera_id,
        )


def _ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
    except ImportError as exc:
        raise OreFinesError(
            "需要 imageio-ffmpeg 才能裁出有料运动的视频。请先安装：pip install imageio-ffmpeg"
        ) from exc
    return imageio_ffmpeg.get_ffmpeg_exe()


def trim_video(
    source: Path,
    dest: Path,
    offset_sec: float,
    duration_sec: float,
) -> Path:
    """从整段采集视频里裁出一段有料运动的部分。"""
    if duration_sec <= 0:
        raise OreFinesError("裁剪时长必须大于 0。")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _ffmpeg_exe(),
        "-y",
        "-ss",
        f"{max(0.0, offset_sec):.3f}",
        "-i",
        str(source),
        "-t",
        f"{duration_sec:.3f}",
        "-c:v",
        "libx265",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-tag:v",
        "hvc1",
        "-an",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=1800,
    )
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 0:
        raw = proc.stderr or proc.stdout or b"ffmpeg failed"
        detail = raw.decode("utf-8", errors="replace").strip().splitlines()
        raise OreFinesError(f"裁剪视频失败：{detail[-1] if detail else '未知错误'}")
    return dest


def clip_offsets(window: TimeRange, moving: TimeRange) -> Tuple[float, float]:
    offset = max(0.0, (moving.start - window.start).total_seconds())
    duration = max(0.0, (moving.end - moving.start).total_seconds())
    return offset, duration
