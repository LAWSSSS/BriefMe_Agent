"""把下载产物 datasets/ 里的 zip 上传到赛信金睛视觉AI开发平台。

按固定 ID、名称和 namespace=1 校验金睛目标。实例和边缘包分开上传，分类仅保留本地。
导入只用无标注模式（options 不带 annotation_format）；先传 zip 再由
程序显式建导入任务（手动导入）。单条失败不中断，全部进总结。

防重与监督：
- 平台不去重：每包查询目标入口的图片名，仅导入新增图片
- 提交导入前登记对象存储 key；响应不明时按 key 核对原任务
- 平台报告的导入数与本次提交数量一致，且能查到全部提交图片，才写 uploaded.txt
- MinIO 直传卡死：超过 upload_timeout（默认 5 分钟）终止该条并统一重试
- 等待或运行中的任务保留并重查，避免取消后部分导入造成叠图
- 空 / 损坏 zip、分类包在计划阶段跳过
- 登录与 API 对 5xx/网络抖动有限次退避重试
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional

import requests

from agent.credentials import YONGFENG_UPLOAD, CredentialAuthError, credential_store
from agent.task_control import TaskCancelled, check_cancelled, current_cancel_event
from config.settings import YongfengDatasetUploadConfig, settings

logger = logging.getLogger(__name__)

def _sleep_cancelable(seconds: float) -> None:
    """可响应取消信号的分段等待，避免长时间阻塞在退避/轮询 sleep 上。"""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        check_cancelled()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        cancel_ev = current_cancel_event()
        step = min(0.25, remaining)
        if cancel_ev is not None:
            if cancel_ev.wait(timeout=step):
                check_cancelled()
        else:
            time.sleep(step)

# 本地打包命名（见 scrap_packager.py）
CLASSIFICATION_ZIP_NAME = "废钢分类数据集.zip"
IMPURITY_ZIP_NAME = "废钢杂质数据集.zip"
AVERAGE_PREFIX = "平均料型"
# 有编号的统料必须先于不带编号的统料匹配。
MATERIAL_PREFIXES = ("重废1", "重废2", "重废3", "统料1", "统料2", "统料", "轻薄料", AVERAGE_PREFIX)
# 平台导入页限制：单文件最大 10GB
MAX_ZIP_BYTES = 10 * 1024**3
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
# 每个 <日期>/datasets/ 各自一份，供用户核对任务。
RECORD_FILE_NAME = "uploaded.txt"
# 已建导入任务、尚未确认成功的本地登记（防超时后重跑叠图）
PENDING_FILE_NAME = "upload_pending.txt"
UPLOAD_LOG_NAME = "upload_progress.log"
ACTIVE_JOB_STATUSES = {1, 2}  # 平台状态 1 为等待中，不是失败
FAILED_JOB_STATUSES = {4, 5, 6, 7}
UPLOAD_LOCK_PATH = Path.home() / ".cache" / "briefme" / "yongfeng-upload.lock"


# 平台已确认的固定入口（避免按名称搜索时遇到改名或空结果）。
_DEFAULT_FIXED_DATASET_IDS: Dict[str, int] = {
    "永锋废钢杂质分割": 28392,
    "永锋-重废1": 28422, "永锋-重废2": 28423, "永锋-重废3": 28424,
    "永锋-统料": 28425, "永锋-统料1": 28426, "永锋-统料2": 28427,
    "永锋-轻薄料": 28842, "永锋-轻薄料边缘标注": 29057,
    "永锋-平均料型": 29059, "永锋-平均料型边缘标注": 29058,
    "永锋-重废1边缘标注": 28428, "永锋-重废2边缘标注": 28429, "永锋-重废3边缘标注": 28430,
    "永锋-统料边缘标注": 28431, "永锋-统料1厚剪边缘标注": 28432, "永锋-统料2边缘标注": 28433,
}


def _fixed_dataset_id(dataset_name: str) -> Optional[int]:
    cfg = settings.yongfeng_upload
    if dataset_name == cfg.light_dataset_name:
        if cfg.light_dataset_id == 27942 or "分类" in dataset_name:
            return None
        return cfg.light_dataset_id
    return _DEFAULT_FIXED_DATASET_IDS.get(dataset_name)


def _append_upload_log(root: Path, message: str) -> None:
    """保留上传过程，聊天页面关闭后仍可检查最终结果。"""
    try:
        with (root / UPLOAD_LOG_NAME).open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError as exc:
        logger.warning("写入上传日志失败: %s", exc)


def _read_records(record: Path) -> list[str]:
    try:
        return [line for line in record.read_text(encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise YongfengRecordError(f"无法读取 {record}，已停止自动上传") from exc


def _load_uploaded_names(datasets_dir: Path) -> set[str]:
    record = datasets_dir / RECORD_FILE_NAME
    names = set()
    for line in _read_records(record):
        # 兼容旧版只记录 zip 名称的行。
        parts = line.split("\t")
        name = parts[0].strip()
        if (
            not name.lower().endswith(".zip")
            or len(parts) not in (1, 4)
            or (len(parts) == 4 and not all(field.strip() for field in parts))
        ):
            raise YongfengRecordError(f"上传记录格式错误：{record}，请核对后再上传")
        names.add(name)
    return names


def _record_success(zip_path: Path, dataset_name: str, job_id: Optional[int]) -> None:
    """把一次成功导入追加进 zip 所在 datasets/ 的 uploaded.txt。"""
    record = zip_path.parent / RECORD_FILE_NAME
    line = "\t".join(
        [
            zip_path.name,
            dataset_name,
            f"任务 {job_id if job_id is not None else '-'}",
            time.strftime("%Y-%m-%d %H:%M:%S"),
        ]
    )
    try:
        with record.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        raise YongfengRecordError(f"写入上传记录 {record} 失败，保留待确认任务: {exc}") from exc
    _clear_pending_zip(zip_path)


def _load_pending(datasets_dir: Path) -> Dict[str, Dict[str, Any]]:
    """兼容旧版任务号、UNKNOWN 占位行，以及携带对象键和图片清单的记录。"""
    record = datasets_dir / PENDING_FILE_NAME
    out: Dict[str, Dict[str, Any]] = {}
    for line in _read_records(record):
        parts = [p.strip() for p in line.split("\t")]
        try:
            if not 3 <= len(parts) <= 8 or not parts[0].lower().endswith(".zip") or not parts[1]:
                raise ValueError
            if Path(parts[0]).name != parts[0]:
                raise ValueError
            job = parts[2].removeprefix("任务").strip()
            job_id = 0 if job == "UNKNOWN" else int(job)
            dataset_id = int(parts[3]) if len(parts) >= 4 and parts[3] else None
            key = parts[5] if len(parts) >= 6 else ""
            count = int(parts[6]) if len(parts) >= 7 and parts[6] else None
            names = json.loads(parts[7]) if len(parts) >= 8 and parts[7] else None
            if job_id < 0 or (dataset_id is not None and dataset_id <= 0):
                raise ValueError
            if count is not None and count <= 0:
                raise ValueError
            if names is not None and (
                not isinstance(names, list) or not all(isinstance(name, str) and name for name in names)
                or (count is not None and len(names) != count)
            ):
                raise ValueError
            # 主干旧版本会先追加占位行，再为同一对象追加任务号。
            previous = out.get(parts[0])
            if previous and (
                previous["job_id"] or not job_id or not key or key != previous["object_key"]
                or dataset_id != previous["dataset_id"] or parts[1] != previous["dataset_name"]
            ):
                raise ValueError
        except ValueError as exc:
            raise YongfengRecordError(f"待确认记录 {record} 格式无效，无法安全重传") from exc
        out[parts[0]] = {
            "dataset_name": parts[1], "job_id": job_id, "dataset_id": dataset_id,
            "object_key": key, "image_count": count, "image_names": names,
        }
    return out


def _update_pending(zip_path: Path, line: Optional[str]) -> None:
    """在同目录原子替换，写失败时保留旧记录（尤其是 UNKNOWN）。"""
    record = zip_path.parent / PENDING_FILE_NAME
    lines = _read_records(record)
    kept = [ln for ln in lines if ln.split("\t", 1)[0].strip() != zip_path.name]
    if line is not None:
        kept.append(line)
    elif kept == lines:
        return
    temp = None
    try:
        if not kept:
            record.unlink(missing_ok=True)
            return
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=record.parent, delete=False
        ) as f:
            temp = Path(f.name)
            f.write("\n".join(kept) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, record)
    except OSError as exc:
        raise YongfengRecordError(f"无法更新 {record}，已停止自动上传") from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _record_pending(
    zip_path: Path,
    dataset_name: str,
    job_id: int,
    dataset_id: Optional[int],
    object_key: str = "",
    image_count: Optional[int] = None,
    image_names: Optional[List[str]] = None,
) -> None:
    """提交前先登记 key，收到任务号后原子更新，写入失败时仍可按 key 核对。"""
    record = zip_path.parent / PENDING_FILE_NAME
    line = "\t".join(
        [
            zip_path.name,
            dataset_name,
            str(job_id),
            str(dataset_id if dataset_id is not None else ""),
            time.strftime("%Y-%m-%d %H:%M:%S"),
            object_key,
            "" if image_count is None else str(image_count),
            "" if image_names is None else json.dumps(image_names, ensure_ascii=False),
        ]
    )
    try:
        _update_pending(zip_path, line)
    except YongfengRecordError as exc:
        stage = f"平台任务 {job_id} 已创建" if job_id else "尚未提交导入任务"
        raise YongfengRecordError(
            f"{stage}，无法写入待确认记录 {record}: {exc}"
        ) from exc


def _clear_pending_zip(zip_path: Path) -> None:
    _update_pending(zip_path, None)


def _incomplete_import(result: Dict[str, Any], expected: Optional[int]) -> str:
    """返回无法确认全量导入的原因。"""
    info = result.get("info")
    if not isinstance(info, dict):
        return "平台未返回导入数量，无法确认全部图片"
    success, total = info.get("success"), info.get("total")
    if type(success) is not int or type(total) is not int or success < 0 or total < 0:
        return "平台未返回有效的导入数量，无法确认全部图片"
    planned = total if expected is None else expected
    if success < max(total, planned):
        return f"部分导入，成功 {success}/{max(total, planned)} 张"
    if not (success == total == planned and success > 0):
        return f"导入数量不一致，平台报告 {success}/{total} 张，提交 {planned} 张"
    return ""


def _already_imported_images(result: Dict[str, Any]) -> Optional[int]:
    info = result.get("info")
    success = info.get("success") if isinstance(info, dict) else None
    return success if type(success) is int and success >= 0 else None


def _platform_image_names(
    client: AthenaClient, dataset_id: int, zip_path: Path, names: List[str],
) -> set[str]:
    date = zip_path.parent.parent.name.replace("-", "")
    # 非标准图片名用完整列表核对，避免日期筛选把已上传的图过滤掉。
    if not (len(date) == 8 and date.isdigit() and all(date in name for name in names)):
        date = ""
    return client.list_dataset_image_names(dataset_id, date)


def _settle_pending(
    client: AthenaClient, zip_path: Path, info: Dict[str, Any], result: Dict[str, Any],
) -> str:
    job_id = info["job_id"]
    status = result.get("status")
    if status != 3 and status not in FAILED_JOB_STATUSES:
        return f"平台任务 {job_id} 仍在运行或状态暂时无法确认，本轮未重复上传"

    expected = info["image_count"]
    problem = _incomplete_import(result, expected) if status == 3 else "导入失败"
    imported = _already_imported_images(result)
    if imported is None or (expected is not None and imported > expected):
        return f"平台任务 {job_id} {problem}，导入张数无法确认"

    if imported:
        names = info["image_names"]
        if names is None:
            # 旧记录没有已提交的图片清单，只能恢复可核对的全量导入。
            if problem or not zip_path.is_file():
                return f"平台任务 {job_id} {problem or '已完成'}，旧记录缺少提交图片清单"
            with zipfile.ZipFile(zip_path) as archive:
                names = list(_image_members(archive))
        dataset_id = info["dataset_id"] or _dataset_id_for_name(client, info["dataset_name"])
        if not dataset_id or len(set(names) & _platform_image_names(client, dataset_id, zip_path, names)) < imported:
            return f"平台任务 {job_id} {problem or '已完成'}，已导入的图片尚未全部查到"

    if problem:
        _clear_pending_zip(zip_path)
    else:
        _record_success(zip_path, info["dataset_name"], job_id)
    return ""


def _reconcile_pending(
    client: AthenaClient,
    datasets_dir: Path,
) -> Dict[str, str]:
    """对照平台重查上一轮未确认的任务。

    完成后补记成功，返回各未完成包的原因。
    """
    pending = _load_pending(datasets_dir)
    unresolved: Dict[str, str] = {}
    for zip_name, info in pending.items():
        check_cancelled()
        job_id = info["job_id"]
        zip_path = datasets_dir / zip_name
        try:
            if not job_id:
                if not info["object_key"] or not info["dataset_id"]:
                    unresolved[zip_name] = "原任务号 UNKNOWN，缺少可核对的对象键，请先核对平台，未重传"
                    continue
                job_id = client.find_import_job_by_key(info["dataset_id"], info["object_key"])
                if not job_id:
                    unresolved[zip_name] = "创建导入任务的结果仍待确认，本轮未重新创建任务"
                    continue
                _record_pending(
                    zip_path, info["dataset_name"], job_id, info["dataset_id"],
                    info["object_key"], info["image_count"], info["image_names"],
                )
                info["job_id"] = job_id
            result = client.get_job_status(job_id)
            reason = _settle_pending(client, zip_path, info, result)
            if reason:
                unresolved[zip_name] = reason
        except YongfengRecordError:
            raise
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 查不到就留着下次再问
            logger.warning("重查待确认任务 %s 失败: %s", job_id, exc)
            unresolved[zip_name] = f"任务状态暂时无法确认，本轮未重新上传：{exc}"
    return unresolved


class YongfengUploadError(Exception):
    """永锋数据集上传链路错误。"""


class YongfengRecordError(YongfengUploadError):
    """无法可靠保存上传记录，不得自动重传。"""


class _ImportAuthRejected(CredentialAuthError):
    """创建请求明确被拒绝。只有这种鉴权失败才可撤回提交前的占位记录。"""


class ImportCreationUnconfirmed(YongfengUploadError):
    """平台可能已经接收创建请求。"""


class EntryBusyError(YongfengUploadError):
    """平台该数据集入口还有导入任务在跑（可能是别的会话留下的）。

    同一入口并发上传/导入会中断之前的，先暂存到最后统一重试。
    """

    def __init__(self, job_id: int):
        super().__init__(f"平台任务 {job_id} 仍在运行，不抢入口")
        self.job_id = int(job_id)


@contextmanager
def _upload_lock():
    """在同一账户下串行化上传，覆盖不同保存目录和 BriefMe 进程。"""
    UPLOAD_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with UPLOAD_LOCK_PATH.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise YongfengUploadError("另一批永锋上传正在运行，请完成后再发起上传") from exc
        yield


def _run_with_deadline(
    fn,
    timeout: float,
    label: str,
    abort: Optional[threading.Event] = None,
) -> None:
    """在守护线程里执行 fn，主线程最多等 timeout 秒（超时监督）。

    超时后置位 abort，让直传 Callback / 短 read_timeout 尽快结束工作线程，
    避免主流程已放弃后后台仍长时间占着带宽。
    """
    done = threading.Event()
    errors: List[BaseException] = []

    def _worker() -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 线程内异常转抛主线程
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_worker, daemon=True, name=label)
    worker.start()
    # +1 秒余量：让 fn 内部的墙钟回调先有机会触发；同时监听外层取消事件
    deadline = time.monotonic() + timeout + 1.0
    outer_cancel = current_cancel_event()
    while not done.is_set():
        if outer_cancel is not None and outer_cancel.is_set():
            if abort is not None:
                abort.set()
            done.wait(1.0)
            check_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        done.wait(min(0.25, remaining))
    if not done.is_set():
        if abort is not None:
            abort.set()
        # 再等一小会，让 Callback / socket 超时把工作线程收掉
        done.wait(3.0)
        raise YongfengUploadError(
            f"{label} 超过 {timeout:.0f} 秒无结果，终止该上传（先传其他，最后统一重试）"
        )
    if errors:
        raise errors[0]


@dataclass
class ZipPlan:
    """一个 zip 的上传计划。"""

    zip_path: Path
    dataset_name: str = ""  # 目标数据集名，如「永锋-重废1」
    skip: bool = False
    reason: str = ""


@dataclass
class UploadItem:
    """单个 zip 的上传结果。"""

    zip: str
    dataset_name: str = ""
    dataset_id: Optional[int] = None
    job_id: Optional[int] = None
    status: str = "pending"  # uploaded / skipped / failed
    message: str = ""
    recheck_job: bool = False


@dataclass
class UploadReport:
    """一次上传（单日或多日）的汇总。"""

    items: List[UploadItem] = field(default_factory=list)
    days: List[str] = field(default_factory=list)

    @property
    def uploaded(self) -> int:
        return sum(1 for it in self.items if it.status == "uploaded")

    @property
    def skipped(self) -> int:
        return sum(1 for it in self.items if it.status == "skipped")

    @property
    def failed(self) -> int:
        return sum(1 for it in self.items if it.status == "failed")

    @property
    def retry_pending(self) -> int:
        return sum(1 for it in self.items if it.status == "retry_pending")

    def to_lines(self) -> List[str]:
        lines: List[str] = []
        for it in self.items:
            name = Path(it.zip).name
            if it.status == "uploaded":
                lines.append(f"- {name} → {it.dataset_name}（任务 {it.job_id}，{it.message}）")
            elif it.status == "skipped":
                lines.append(f"- {name} → ⏭️ {it.message}")
            elif it.status == "retry_pending":
                lines.append(f"- {name} → ⏳ {it.message}")
            else:
                lines.append(f"- {name} → ❌ {it.message}")
        return lines


@dataclass
class PendingRetry:
    """首轮没传上去、留到最后统一重试的 zip。

    blocking_job_id：占用该入口的未完成任务 id（任务超时未确认完成时，
    平台上可能还在跑；重试前先重查它的状态，仍在跑就不抢入口）。
    own_job：该任务是否就是本 zip 自己的（是的话重查成功即导入成功，
    不必重传）。
    """

    plan: ZipPlan
    reason: str = ""
    blocking_job_id: Optional[int] = None
    own_job: bool = False


def _normalize_prefix(prefix: str) -> str:
    """全角罗马数字归一化：本地打包用 Ⅰ/Ⅱ/Ⅲ，平台数据集名用 1/2/3。"""
    return (
        prefix.replace("Ⅰ", "1")
        .replace("Ⅱ", "2")
        .replace("Ⅲ", "3")
        .replace("Ⅳ", "4")
        .replace("Ⅴ", "5")
    )


def parse_zip_prefix(zip_name: str) -> Optional[str]:
    """按 ZIP 开头的料型选择数据集，忽略其余文件名。"""
    name = zip_name.strip()
    if name == CLASSIFICATION_ZIP_NAME:
        return "废钢分类"
    if not name.endswith(".zip"):
        return None
    stem = _normalize_prefix(name[:-4])
    return next((prefix for prefix in MATERIAL_PREFIXES if stem.startswith(prefix)), None)


def _image_members(archive: zipfile.ZipFile) -> Dict[str, zipfile.ZipInfo]:
    images = {}
    for member in archive.infolist():
        name = PurePosixPath(member.filename)
        if member.is_dir() or not member.file_size or name.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if name.name in images:
            raise YongfengUploadError(f"压缩包含有同名图片 {name.name}，无法安全导入")
        images[name.name] = member
    return images


def _zip_skip_reason(zip_path: Path) -> Optional[str]:
    """空文件或损坏/非 zip → 跳过原因；可用则返回 None。"""
    try:
        size = zip_path.stat().st_size
    except OSError:
        return "无法读取文件，跳过"
    if size <= 0:
        return "空 zip（0 字节），跳过"
    try:
        with zipfile.ZipFile(zip_path) as archive:
            if not _image_members(archive):
                return "压缩包没有可导入的图片，跳过"
            # 能读取目录不代表图像数据完整；验证 CRC 后再占用料型名额。
            if archive.testzip() is not None:
                return "压缩包内容损坏（CRC 校验失败），跳过"
    except (OSError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error):
        return "不是合法 zip（损坏或无法读取），跳过"
    except YongfengUploadError as exc:
        return str(exc)
    return None


def plan_day_zips(datasets_dir: Path, allowed_paths=None) -> List[ZipPlan]:
    """自动任务限定本轮产物；手动补传也只允许指定的永锋目标。"""
    if not datasets_dir.is_dir():
        return []
    plans: List[ZipPlan] = []
    selected_names = set()
    for zip_path in sorted(datasets_dir.glob("*.zip")):
        if allowed_paths is not None and zip_path not in allowed_paths:
            continue
        name = zip_path.name
        if "分类" in name or zip_path.is_symlink():
            plans.append(ZipPlan(zip_path, skip=True, reason="分类包或链接仅保留本地"))
            continue
        if name == IMPURITY_ZIP_NAME:
            dataset_name = "永锋废钢杂质分割"
        else:
            prefix = parse_zip_prefix(name)
            if not prefix:
                plans.append(ZipPlan(zip_path, skip=True, reason="无对应入口，未上传"))
                continue
            if "边缘" in name:
                material = "统料1厚剪" if prefix == "统料1" else prefix
                dataset_name = f"永锋-{material}边缘标注"
            else:
                dataset_name = settings.yongfeng_upload.light_dataset_name if prefix == "轻薄料" else f"永锋-{prefix}"
            if not _fixed_dataset_id(dataset_name):
                plans.append(ZipPlan(zip_path, skip=True, reason="无对应金睛入口，未上传"))
                continue
        reason = "同料型已选另一份压缩包" if dataset_name in selected_names else _zip_skip_reason(zip_path)
        plans.append(ZipPlan(zip_path, dataset_name, skip=bool(reason), reason=reason or ""))
        if not reason:
            selected_names.add(dataset_name)
    return plans


class AthenaClient:
    """赛信金睛视觉AI开发平台 API 客户端（含 MinIO 直传与导入任务）。"""

    def __init__(self, cfg: Optional[YongfengDatasetUploadConfig] = None):
        cfg = cfg or settings.yongfeng_upload
        rec = credential_store.get_effective(YONGFENG_UPLOAD)
        if rec is not None:
            cfg = replace(cfg, username=rec.username, password=rec.password)
        self.cfg = cfg
        self._session = requests.Session()
        self._session.trust_env = False
        self._token: str = ""
        self._refresh_token: str = ""
        self._token_obtained_at: float = 0.0

    def sync_credentials(self, username: str, password: str) -> None:
        if self.cfg.username != username or self.cfg.password != password:
            self.cfg = replace(self.cfg, username=username, password=password)
            self._token = ""

    def close(self) -> None:
        sess = getattr(self, "_session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    # ---------- 基础请求 ----------

    @staticmethod
    def _jwt_claims(token: str) -> Dict[str, Any]:
        parts = (token or "").split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _token_needs_refresh(self) -> bool:
        if not self._token:
            return True
        exp = self._jwt_claims(self._token).get("exp")
        try:
            return exp is not None and time.time() >= float(exp) - 120
        except (TypeError, ValueError):
            return False

    def _token_is_fresh(self) -> bool:
        """新凭证刚签发时，数据仓服务可能还没认这张凭证。"""
        if not self._token or not self._token_obtained_at:
            return False
        return (time.monotonic() - self._token_obtained_at) < 20

    def _remember_token(self, token: str, refresh: str = "") -> None:
        self._token = token
        if refresh:
            self._refresh_token = refresh
        self._token_obtained_at = time.monotonic()

    def login(self) -> str:
        if self._token and not self._token_needs_refresh():
            return self._token
        if self._token and self._refresh_token and self._refresh_access_token():
            return self._token
        url = f"{self.cfg.base_url}/api/auth/login/"
        last_exc: Optional[BaseException] = None
        login_timeout = (min(5.0, float(self.cfg.login_timeout)), float(self.cfg.login_timeout))
        for attempt in range(1, 7):
            check_cancelled()
            try:
                resp = self._session.post(
                    url,
                    json={"username": self.cfg.username, "password": self.cfg.password},
                    timeout=login_timeout,
                )
                if resp.status_code in (401, 403):
                    raise CredentialAuthError(
                        YONGFENG_UPLOAD,
                        f"登录被拒绝 (HTTP {resp.status_code})，请检查账号和密码",
                    )
                if resp.status_code in (502, 503, 504):
                    raise requests.HTTPError(
                        f"{resp.status_code} Server Error", response=resp
                    )
                resp.raise_for_status()
                body = resp.json()
                if body.get("code") != 0:
                    raise CredentialAuthError(
                        YONGFENG_UPLOAD,
                        f"平台登录失败: {body.get('message')}",
                    )
                data = body.get("data") or {}
                token = data.get("access") or ""
                if not token:
                    raise YongfengUploadError("平台登录响应缺少 access token")
                self._remember_token(token, data.get("refresh") or "")
                logger.info("金睛平台登录成功（%s）", self.cfg.username)
                return token
            except (CredentialAuthError, TaskCancelled):
                raise
            except (requests.HTTPError, requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status not in (502, 503, 504) and not isinstance(
                    exc, (requests.ConnectionError, requests.Timeout)
                ):
                    raise
                wait = min(60.0, 2.0 ** attempt)
                logger.warning(
                    "平台登录暂不可用（%s），%.0fs 后重试 %d/6", exc, wait, attempt
                )
                _sleep_cancelable(wait)
        raise YongfengUploadError(f"平台登录多次重试仍失败: {last_exc}")

    def _headers(self) -> Dict[str, str]:
        if not self._token or self._token_needs_refresh():
            self.login()
        # 与金睛页面请求头保持一致。
        return {
            "Authorization": f"Bearer {self._token}",
            "aics-fronted": "true",
            "x-qbee-token": "",
            "Accept": "application/json, text/plain, */*",
        }

    def _refresh_access_token(self) -> bool:
        """用 refresh token 换新的 access token。失败返回 False，由调用方重新登录。"""
        if not self._refresh_token:
            return False
        url = f"{self.cfg.base_url.rstrip('/')}/api/auth/token/refresh/"
        try:
            resp = self._session.post(
                url,
                json={"refresh": self._refresh_token},
                headers={
                    "aics-fronted": "true",
                    "Accept": "application/json, text/plain, */*",
                },
                timeout=self.cfg.login_timeout,
            )
            if resp.status_code != 200:
                return False
            body = resp.json()
            payload = body.get("data") if isinstance(body.get("data"), dict) else body
            if not isinstance(payload, dict):
                return False
            token = payload.get("access") or ""
            if not token:
                return False
            self._remember_token(token, payload.get("refresh") or "")
            logger.info("金睛平台 token 已刷新")
            return True
        except (requests.RequestException, ValueError) as exc:
            logger.warning("金睛平台 token 刷新失败: %s", exc)
            return False

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._request("get", path, params=params)

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        *,
        retry_network: bool = True,
    ) -> Dict[str, Any]:
        """复用有效凭证；新凭证暂未生效时先重试同一张，确认失效后再刷新或重登。"""
        url = f"{self.cfg.base_url}/api/{path.lstrip('/')}"
        auth_retried = False
        activation_tries = 0
        last_exc: Optional[BaseException] = None
        req_timeout = (min(5.0, float(self.cfg.request_timeout)), float(self.cfg.request_timeout))
        for attempt in range(1, 28):
            check_cancelled()
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    json=payload,
                    headers=self._headers(),
                    timeout=req_timeout,
                    allow_redirects=retry_network,
                )
                if resp.status_code in (401, 403):
                    detail = ""
                    try:
                        body_401 = resp.json()
                        if isinstance(body_401, dict):
                            detail = str(body_401.get("detail") or body_401.get("message") or "")
                    except Exception:
                        detail = resp.text or ""
                    token_not_ready = (
                        resp.status_code == 401 and "Given token not valid" in detail
                    )
                    if token_not_ready and self._token_is_fresh() and activation_tries < 20:
                        activation_tries += 1
                        logger.info(
                            "平台暂未接受刚签发的凭证，%.0f 秒后用同一张凭证重试 %d/20",
                            1.0,
                            activation_tries,
                        )
                        time.sleep(1.0)
                        continue
                    if resp.status_code == 401 and retry_network and not auth_retried:
                        logger.info("平台 token 过期，先刷新再重试")
                        auth_retried = True
                        activation_tries = 0
                        if not self._refresh_access_token():
                            self._token = ""
                            self._refresh_token = ""
                            self._token_obtained_at = 0.0
                        continue
                    error = CredentialAuthError if retry_network else _ImportAuthRejected
                    raise error(
                        YONGFENG_UPLOAD,
                        f"金睛平台请求被拒绝 (HTTP {resp.status_code})，登录凭证已失效",
                    )
                if not retry_network and 300 <= resp.status_code < 400:
                    raise ImportCreationUnconfirmed("创建任务收到重定向，未重复提交")
                if resp.status_code in (502, 503, 504):
                    raise requests.HTTPError(
                        f"{resp.status_code} Server Error for url: {resp.url}",
                        response=resp,
                    )
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict) or body.get("code") is None:
                    raise ValueError(f"平台接口 {path} 返回格式错误")
                if body.get("code") != 0:
                    raise YongfengUploadError(
                        f"平台接口 {path} 返回异常: {body.get('message')}"
                    )
                return body
            except requests.RequestException as exc:
                last_exc = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if not retry_network and (status is None or status == 408 or status >= 500):
                    raise ImportCreationUnconfirmed(str(exc)) from exc
                retryable = status in (502, 503, 504) or isinstance(
                    exc, (requests.ConnectionError, requests.Timeout)
                )
                if not retryable:
                    raise
                wait = min(60.0, 2.0 ** min(attempt, 6))
                logger.warning(
                    "平台接口 %s 暂不可用（%s），%.0fs 后重试 %d/7",
                    path,
                    exc,
                    wait,
                    attempt,
                )
                _sleep_cancelable(wait)
        raise YongfengUploadError(f"平台接口 {path} 多次重试仍失败: {last_exc}")

    # ---------- 业务步骤 ----------

    def _iter_list_items(self, path: str, params: Dict[str, Any]):
        page_size = 100
        seen_ids = set()
        for page in range(1, 1001):
            body = self._get(
                path, params={**params, "namespace": self.cfg.namespace, "page": page, "page_size": page_size}
            )
            rows = body.get("data")
            if not isinstance(rows, list):
                raise YongfengUploadError(f"平台接口 {path} 的列表格式有误")
            for row in rows:
                row_id = row.get("id") if isinstance(row, dict) else None
                if not row_id or row_id in seen_ids:
                    raise YongfengUploadError(f"平台接口 {path} 分页数据不完整或重复")
                seen_ids.add(row_id)
                yield row
            if len(rows) < page_size:
                return
        raise YongfengUploadError(f"平台接口 {path} 列表过长，无法确认完整结果")

    def list_dataset_image_names(self, dataset_id: int, date: str) -> set[str]:
        """用平台已有的日期片段搜索，返回该数据集中的实际文件名。"""
        names = set()
        params = {"search": date.replace("-", "")} if date else {}
        for row in self._iter_list_items(
            f"devel/datasets/{dataset_id}/images/", params
        ):
            name = row.get("name")
            if not isinstance(name, str) or not name:
                raise YongfengUploadError("平台图片记录缺少文件名，无法安全补传")
            names.add(name)
        return names

    def find_import_job_by_key(self, dataset_id: int, key: str) -> Optional[int]:
        """按本次 MinIO 上传的唯一 key 找任务，避免选中同数据集里的其他任务。"""
        if not dataset_id or not key:
            return None
        for row in self._iter_list_items(
            "devel/dataset-jobs/", {"dataset": dataset_id, "type": 1}
        ):
            source = (row.get("config") or {}).get("source") or {}
            if any(f.get("key") == key for f in source.get("files") or []):
                return int(row["id"])
        return None

    def search_dataset_id(self, dataset_name: str) -> Optional[int]:
        """按名称搜索数据集并精确匹配，返回 id；没有精确匹配返回 None。"""
        body = self._get(
            "devel/datasets/",
            params={
                "namespace": self.cfg.namespace,
                "page": 1,
                "name": dataset_name,
                "group": 0,
                "recursive": 1,
                "order": "-utc_modify",
                "page_size": 20,
                "annotation_category": "",
            },
        )
        items = body.get("data") or []
        for it in items:
            if isinstance(it, dict) and it.get("name") == dataset_name:
                return int(it["id"])
        return None

    def get_dataset(self, dataset_id: int) -> Optional[Dict[str, Any]]:
        """按 id 取数据集详情；id 在平台上不存在（404）时返回 None。

        用于固定 id 入口上传前的名称校验。
        """
        try:
            body = self._get(f"devel/datasets/{dataset_id}/")
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 404:
                return None
            raise
        data = body.get("data")
        return data if isinstance(data, dict) else None

    def find_running_import_job(self, dataset_id: int) -> Optional[int]:
        """查该数据集入口有没有仍在运行的导入任务（跨指令防护）。

        返回在跑任务 id；没有则 None。别的会话/上一轮超时留下的任务
        也会被查到，避免新一轮把平台上还在跑的任务顶掉。
        """
        for status in sorted(ACTIVE_JOB_STATUSES):
            body = self._get(
                "devel/dataset-jobs/",
                params={
                    "namespace": self.cfg.namespace,
                    "page": 1,
                    "page_size": 20,
                    "dataset": dataset_id,
                    "type": 1,
                    "status": status,
                },
            )
            items = body.get("data") or []
            for it in items:
                if isinstance(it, dict) and it.get("status") == status and it.get("id"):
                    return int(it["id"])
        return None

    def get_upload_signature(self, dataset_id: int, bulk: Optional[int] = None) -> Dict[str, str]:
        """取 MinIO 直传签名。视频导入页会带 bulk=1，废钢上传保持原来的单文件请求。"""
        params = {"bulk": bulk} if bulk is not None else None
        body = self._get(f"devel/datasets/{dataset_id}/upload/", params=params)
        data = body.get("data") or {}
        if not data.get("key") and not data.get("prefix"):
            raise YongfengUploadError(f"数据集 {dataset_id} 上传签名缺少 key")
        return data

    @staticmethod
    def object_key_for_upload(signature: Dict[str, Any], filename: str) -> str:
        """按金睛导入页规则生成对象名：有 prefix 时拼文件名，否则用 key。"""
        prefix = str(signature.get("prefix") or "")
        if prefix:
            return prefix + filename
        key = str(signature.get("key") or "")
        if not key:
            raise YongfengUploadError("上传签名缺少可用的对象路径")
        return key

    def find_dataset_video(self, dataset_id: int, filename: str) -> Optional[Dict[str, Any]]:
        """按视频文件名精确查找数据仓记录。找不到返回 None。"""
        body = self._get(
            f"devel/datasets/{dataset_id}/videos/",
            params={
                "namespace": self.cfg.namespace,
                "page": 1,
                "page_size": 20,
                "search": filename,
            },
        )
        items = body.get("data") or []
        if not isinstance(items, list):
            return None
        for item in items:
            if isinstance(item, dict) and str(item.get("name") or "") == filename:
                return item
        return None

    def put_zip_to_minio(self, signature: Dict[str, str], zip_path: Path) -> None:
        """用 STS 临时密钥把 zip 直传 MinIO（AWS SigV4），带超时监督。

        直传有概率卡死：超过 cfg.upload_timeout（默认 5 分钟）就终止该
        上传（先传其他 zip，最后统一重试）。abort 事件 + 短 read_timeout +
        Callback 墙钟，尽量让工作线程在主流程放弃后尽快停下来。
        """
        import boto3
        from botocore.client import Config

        timeout = float(self.cfg.upload_timeout)
        deadline = time.monotonic() + timeout
        abort = threading.Event()
        outer_cancel = current_cancel_event()
        # HTTP 读超时压到监督上限附近，避免主线程已超时后台还卡 30 分钟
        read_timeout = max(30.0, min(float(self.cfg.minio_timeout), timeout + 30.0))

        def _upload() -> None:
            def _guard(_bytes_sent: int) -> None:
                if outer_cancel is not None and outer_cancel.is_set():
                    raise TaskCancelled("任务已由用户停止")
                if abort.is_set() or time.monotonic() > deadline:
                    raise YongfengUploadError(
                        f"zip 直传超过 {timeout:.0f} 秒，终止该上传（先传其他，最后统一重试）"
                    )

            s3 = boto3.client(
                "s3",
                endpoint_url=signature["endpoint"],
                aws_access_key_id=signature["access_key"],
                aws_secret_access_key=signature["secret_key"],
                aws_session_token=signature.get("session_token") or None,
                region_name=signature.get("region") or "us-east-1",
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    connect_timeout=30,
                    read_timeout=read_timeout,
                    retries={"max_attempts": 2},
                ),
            )
            s3.upload_file(
                str(zip_path),
                signature["bucket"],
                signature["key"],
                Callback=_guard,
            )

        _run_with_deadline(
            _upload, timeout, f"minio-put:{zip_path.name}", abort=abort
        )
        logger.info("zip 已直传 MinIO: %s/%s/%s", signature["bucket"], signature["key"], zip_path.name)

    def create_import_job(self, dataset_id: int, key: str) -> int:
        """建数据集导入任务（无标注模式：options 只有 mode=1）。"""
        payload = {
            "dataset": dataset_id,
            "type": 1,
            "namespace": self.cfg.namespace,
            "config": {
                "source": {"files": [{"key": key}]},
                "options": {"mode": 1},
            },
        }
        try:
            body = self._request("post", "devel/dataset-jobs/", payload=payload, retry_network=False)
            data = body.get("data")
            job_id = int(data.get("id") or 0) if isinstance(data, dict) else 0
            if job_id <= 0:
                raise ImportCreationUnconfirmed("平台响应缺少有效任务号")
            return job_id
        except (ImportCreationUnconfirmed, ValueError, TypeError) as exc:
            logger.warning("创建导入任务的结果待确认（%s），按 ZIP 的 key 查原任务", exc)
            for attempt in range(3):
                try:
                    job_id = self.find_import_job_by_key(dataset_id, key)
                except (CredentialAuthError, TaskCancelled):
                    raise
                except Exception as lookup_error:
                    logger.warning("查询原导入任务失败: %s", lookup_error)
                    break
                if job_id:
                    logger.info("已找回导入任务 %s，本次沿用原任务", job_id)
                    return job_id
                if attempt < 2:
                    _sleep_cancelable(min(1, self.cfg.job_poll_interval))
            raise ImportCreationUnconfirmed(
                f"创建导入任务的结果待确认（{exc}），已保留记录，本轮未重复提交"
            ) from exc

    def get_job_status(self, job_id: int) -> Dict[str, Any]:
        body = self._get(f"devel/dataset-jobs/{job_id}/")
        data = body.get("data") or {}
        return {
            "status": data.get("status"),
            "duration": data.get("duration"),
            "info": data.get("info"),
        }

    def wait_job(self, job_id: int) -> Dict[str, Any]:
        """轮询导入任务直到结束：1 等待，2 运行，3 成功。"""
        last: Dict[str, Any] = {}
        for _ in range(self.cfg.job_poll_max_attempts):
            check_cancelled()
            last = self.get_job_status(job_id)
            status = last.get("status")
            if status == 3:
                return last
            if status in FAILED_JOB_STATUSES:
                raise YongfengUploadError(
                    f"导入任务 {job_id} 失败（status={status}，info={last.get('info')}）"
                )
            _sleep_cancelable(self.cfg.job_poll_interval)
        raise YongfengUploadError(f"导入任务 {job_id} 等待超时（>{self.cfg.job_poll_max_attempts} 次轮询）")


def _dataset_id_for_name(client: AthenaClient, dataset_name: str) -> Optional[int]:
    dataset_id = _fixed_dataset_id(dataset_name)
    if dataset_id is None:
        raise YongfengUploadError("目标不在永锋上传清单内")
    if str(client.cfg.namespace) != "1":
        raise YongfengUploadError("永锋数据集必须使用 namespace=1")
    detail = client.get_dataset(dataset_id)
    if detail is None:
        raise YongfengUploadError(f"固定数据集 id={dataset_id} 在平台上不存在，未上传")
    actual_name = str(detail.get("name") or "").strip()
    actual_ns = detail.get("namespace")
    if actual_name != dataset_name or str(actual_ns) != str(client.cfg.namespace):
        raise YongfengUploadError(
            f"固定数据集 id={dataset_id} 实际名称为「{actual_name}」，namespace={actual_ns}，"
            f"与目标「{dataset_name}」、namespace={client.cfg.namespace} 不一致，未上传"
        )
    return dataset_id


def upload_one_zip(
    plan: ZipPlan, client: AthenaClient, *, verified_dataset_id: Optional[int] = None
) -> UploadItem:
    """核对目标入口，只提交尚未存在的图片，等待导入完成。"""
    check_cancelled()
    item = UploadItem(zip=str(plan.zip_path), dataset_name=plan.dataset_name)
    zip_path = plan.zip_path
    try:
        dataset_id = verified_dataset_id
        if dataset_id is None:
            dataset_id = _dataset_id_for_name(client, plan.dataset_name)
    except (YongfengUploadError, requests.RequestException) as exc:
        item.status = "failed"
        item.message = f"数据集校验失败，未上传：{exc}"
        return item
    if dataset_id is None:
        item.status = "failed"
        item.message = f"平台上没有数据集「{plan.dataset_name}」（按名称搜索无精确匹配），未上传"
        return item
    item.dataset_id = dataset_id
    running_job = client.find_running_import_job(dataset_id)
    if running_job:
        # 平台同入口一次只能导入一个包：别的会话/上一轮留下的任务
        # 还在跑时先不抢入口，交给统一重试轮处理。
        raise EntryBusyError(running_job)

    with zipfile.ZipFile(zip_path) as archive, ExitStack() as work:
        images = _image_members(archive)
        if not images:
            item.status = "failed"
            item.message = "压缩包没有可导入的图片"
            return item
        existing = _platform_image_names(client, dataset_id, zip_path, list(images))
        missing = {name: entry for name, entry in images.items() if name not in existing}
        if not missing:
            item.status = "skipped"
            item.message = "已成功导入过，平台已有包内全部图片"
            return item

        upload_path = zip_path
        if len(missing) < len(archive.infolist()):
            folder = work.enter_context(tempfile.TemporaryDirectory(dir=zip_path.parent, prefix=".upload-"))
            upload_path = Path(folder) / zip_path.name
            with zipfile.ZipFile(upload_path, "w", compression=zipfile.ZIP_DEFLATED) as delta:
                for member in missing.values():
                    check_cancelled()
                    with archive.open(member) as src, delta.open(member.filename, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(src, dst)
            logger.info("%s 已有 %s 张，仅补传 %s 张", zip_path.name, len(images) - len(missing), len(missing))

        size = upload_path.stat().st_size
        if size > MAX_ZIP_BYTES:
            item.status = "failed"
            item.message = f"zip {size / 1024**3:.1f}GB 超过平台 10GB 上限"
            return item
        signature = client.get_upload_signature(dataset_id)
        key = signature["key"]
        client.put_zip_to_minio(signature, upload_path)

    count = len(missing)
    names = list(missing)
    # ZIP 直传可能耗时数分钟，再查一次平台，防止期间有其他导入。
    if missing.keys() & _platform_image_names(client, dataset_id, zip_path, names):
        raise YongfengUploadError("直传期间目标入口新增了包内图片，重新核对后补传")
    running_job = client.find_running_import_job(dataset_id)
    if running_job:
        raise EntryBusyError(running_job)
    # 请求结果可能丢失。先记下对象 key，即使进程中断也能查同一个任务。
    check_cancelled()
    _record_pending(zip_path, plan.dataset_name, 0, dataset_id, key, count, names)
    try:
        job_id = client.create_import_job(dataset_id, key)
    except ImportCreationUnconfirmed as exc:
        item.status = "failed"
        item.message = str(exc)
        return item
    except (requests.HTTPError, YongfengUploadError, _ImportAuthRejected):
        _clear_pending_zip(zip_path)
        raise
    except (CredentialAuthError, TaskCancelled):
        raise
    except Exception as exc:  # 响应未知时保留 key，并且不重新提交
        item.status = "failed"
        item.message = f"创建导入任务的结果待确认，本轮未重复提交：{exc}"
        return item
    item.job_id = job_id
    _record_pending(zip_path, plan.dataset_name, job_id, dataset_id, key, count, names)
    try:
        result = client.wait_job(job_id)
    except (CredentialAuthError, TaskCancelled):
        raise
    except Exception as exc:  # noqa: BLE001 导入未确认完成，保留 pending + job_id
        item.status = "failed"
        item.message = str(exc)
        item.recheck_job = True
        return item

    problem = _incomplete_import(result, count)
    if problem:
        item.status = "failed"
        item.message = f"平台任务 {job_id} {problem}，保留待确认记录"
        return item
    try:
        visible = _platform_image_names(client, dataset_id, zip_path, names)
    except (CredentialAuthError, TaskCancelled):
        raise
    except Exception as exc:  # 查询失败不能清除已提交任务的记录。
        item.status = "failed"
        item.message = f"任务 {job_id} 已结束，图片核对失败，保留待确认记录：{exc}"
        return item
    if not missing.keys() <= visible:
        item.status = "failed"
        item.message = f"任务 {job_id} 已结束，平台尚未查到全部提交图片，保留待确认记录"
        return item
    item.status = "uploaded"
    item.message = f"导入成功，本次 {count} 张"
    _record_success(zip_path, plan.dataset_name, job_id)
    return item


def upload_day_zips(
    day_dir: Path,
    client: Optional[AthenaClient] = None,
    blocked_datasets: Optional[Dict[str, int]] = None,
    deferred: Optional[List[PendingRetry]] = None,
    allowed_paths=None,
) -> Dict[str, Any]:
    """上传一个日期目录 datasets/ 里的 zip（第一轮）。失败不中断，逐条汇总。

    平台约束：同一数据集入口一次只能上传/导入一个压缩包，同时多个会
    中断之前的；不同入口互不影响。首轮传不上的（网络失败 / 导入任务
    超时 / 入口被未完成任务占用）不立刻下结论，先记入 deferred 暂存，
    等全部日期传完后由 upload_zips_for_dates 统一重试一次。

    blocked_datasets：入口名 → 未完成任务 id（跨日期共享）。
    """
    check_cancelled()
    if client is None:
        with closing(AthenaClient()) as owned:
            return upload_day_zips(day_dir, owned, blocked_datasets, deferred, allowed_paths)
    blocked = blocked_datasets if blocked_datasets is not None else {}
    deferred = deferred if deferred is not None else []
    datasets_dir = day_dir / "datasets"
    # 成功记录只做完整性检查。即使 ZIP 同名，也必须去平台核对实际图片。
    _load_uploaded_names(datasets_dir)
    plans = plan_day_zips(datasets_dir, allowed_paths)
    # 上一轮超时未确认的任务：先问平台，成功则补记 uploaded.txt
    unresolved = _reconcile_pending(client, datasets_dir)
    pending = _load_pending(datasets_dir) if unresolved else {}
    pending_by_dataset = {
        row["dataset_name"]: name for name, row in pending.items() if name in unresolved
    }
    for dataset_name in pending_by_dataset:
        blocked.setdefault(dataset_name, 0)
    items: List[UploadItem] = []
    for plan in plans:
        check_cancelled()
        if plan.skip:
            items.append(
                UploadItem(
                    zip=str(plan.zip_path),
                    dataset_name=plan.dataset_name,
                    status="skipped",
                    message=plan.reason,
                )
            )
            continue
        pending_name = plan.zip_path.name
        if pending_name not in unresolved:
            pending_name = pending_by_dataset.get(plan.dataset_name)
        if pending_name in unresolved:
            pending_info = pending.get(pending_name) or {}
            job_id = pending_info.get("job_id")
            items.append(
                UploadItem(
                    zip=str(plan.zip_path),
                    dataset_name=plan.dataset_name,
                    job_id=job_id or None,
                    status="failed",
                    message=unresolved[pending_name],
                )
            )
            continue
        if blocked.get(plan.dataset_name) == 0:
            items.append(UploadItem(
                zip=str(plan.zip_path), dataset_name=plan.dataset_name, status="failed",
                message="同入口的导入结果仍待确认，本轮未重新提交",
            ))
            continue
        if plan.dataset_name in blocked:
            reason = f"入口被未完成任务 {blocked[plan.dataset_name]} 占用"
            items.append(
                UploadItem(
                    zip=str(plan.zip_path),
                    dataset_name=plan.dataset_name,
                    status="retry_pending",
                    message=f"{reason}，暂时跳过，最后统一重试",
                )
            )
            deferred.append(
                PendingRetry(
                    plan,
                    reason=reason,
                    blocking_job_id=blocked[plan.dataset_name],
                )
            )
            continue
        try:
            item = upload_one_zip(plan, client)
        except EntryBusyError as exc:
            logger.warning("上传 %s 首轮入口被占: %s", plan.zip_path.name, exc)
            # 与「自己超时」一样锁入口，避免同日/跨日再次撞上
            blocked[plan.dataset_name] = exc.job_id
            items.append(
                UploadItem(
                    zip=str(plan.zip_path),
                    dataset_name=plan.dataset_name,
                    status="retry_pending",
                    message=f"首轮入口被占（{exc}），最后统一重试",
                )
            )
            deferred.append(PendingRetry(plan, reason=str(exc), blocking_job_id=exc.job_id))
            continue
        except YongfengRecordError as exc:
            blocked[plan.dataset_name] = 0
            items.append(UploadItem(zip=str(plan.zip_path), dataset_name=plan.dataset_name,
                                    status="failed", message=str(exc)))
            continue
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 首轮失败先暂存，最后统一重试
            logger.warning("上传 %s 首轮失败: %s", plan.zip_path.name, exc)
            items.append(
                UploadItem(
                    zip=str(plan.zip_path),
                    dataset_name=plan.dataset_name,
                    status="retry_pending",
                    message=f"首轮失败（{exc}），最后统一重试",
                )
            )
            deferred.append(PendingRetry(plan, reason=str(exc)))
            continue
        if item.status == "failed":
            if item.recheck_job and item.job_id:
                # 导入任务未确认完成（超时等）：平台上可能还在跑，锁入口并暂存重试
                blocked[item.dataset_name] = item.job_id
                deferred.append(
                    PendingRetry(
                        plan,
                        reason=item.message,
                        blocking_job_id=item.job_id,
                        own_job=True,
                    )
                )
                item.status = "retry_pending"
                item.message = f"首轮失败（{item.message}），最后统一重试"
            elif plan.zip_path.name in _load_pending(datasets_dir):
                blocked[plan.dataset_name] = 0
            # 无 job_id 的失败（如超 10GB）重试无意义，保持 failed
        items.append(item)
    report = UploadReport(items=items, days=[day_dir.name])
    return {
        "day": day_dir.name,
        "datasets_dir": str(datasets_dir),
        "items": [
            {
                "zip": it.zip,
                "dataset_name": it.dataset_name,
                "dataset_id": it.dataset_id,
                "job_id": it.job_id,
                "status": it.status,
                "message": it.message,
            }
            for it in items
        ],
        "uploaded": report.uploaded,
        "skipped": report.skipped,
        "retry_pending": report.retry_pending,
        "failed": report.failed,
        "lines": report.to_lines(),
    }


def _discover_dataset_dates(output_dir: Path) -> List[str]:
    """目录下所有含 datasets/ 子目录的日期文件夹名。"""
    if not output_dir.is_dir():
        return []
    dates = []
    for child in sorted(output_dir.iterdir()):
        if child.is_dir() and (child / "datasets").is_dir():
            dates.append(child.name)
    return dates


def _retry_deferred(
    deferred: List[PendingRetry],
    client: AthenaClient,
    uncertain_targets: set[str],
) -> List[UploadItem]:
    """最后统一重试首轮没传上的 zip（每条只重试一次）。

    - 自己的任务已成功 → 补记成功，不重传
    - 任务仍在等待或运行 → 不取消、不重传，请用户稍后重查
    """
    retry_items: List[UploadItem] = []
    for pend in deferred:
        check_cancelled()
        folder = pend.plan.zip_path.parent
        _load_uploaded_names(folder)
        current = _load_pending(folder)
        item = UploadItem(zip=str(pend.plan.zip_path), dataset_name=pend.plan.dataset_name)
        try:
            if any(
                (name == pend.plan.zip_path.name or row["dataset_name"] == item.dataset_name)
                and not (pend.own_job and name == pend.plan.zip_path.name
                         and row["job_id"] == pend.blocking_job_id)
                for name, row in current.items()
            ):
                uncertain_targets.add(item.dataset_name)
            if item.dataset_name in uncertain_targets:
                item.status = "failed"
                item.message = "同入口的导入结果仍待确认，本轮未重新提交"
                retry_items.append(item)
                continue
            if pend.blocking_job_id:
                result = client.get_job_status(pend.blocking_job_id)
                status = result.get("status")
                if status == 3 and pend.own_job:
                    item.job_id = pend.blocking_job_id
                    pending = current.get(pend.plan.zip_path.name) or {}
                    problem = _incomplete_import(result, pending.get("image_count"))
                    if not problem:
                        problem = (
                            _settle_pending(client, pend.plan.zip_path, pending, result)
                            if pending else "本地待确认记录缺失"
                        )
                    if problem:
                        item.status = "failed"
                        item.message = f"平台任务 {item.job_id} {problem}，保留待确认记录"
                        uncertain_targets.add(item.dataset_name)
                    else:
                        item.status = "uploaded"
                        item.message = "首轮超时的任务重查确认已导入成功"
                    retry_items.append(item)
                    continue
                if status in ACTIVE_JOB_STATUSES:
                    item.status = "failed"
                    item.job_id = pend.blocking_job_id
                    item.message = (
                        f"重试时平台上任务 {pend.blocking_job_id} 仍在运行或等待，"
                        "本轮不抢入口（未终止他人任务或本任务），请稍后重发指令核对"
                    )
                    retry_items.append(item)
                    continue
                elif status != 3 and status not in FAILED_JOB_STATUSES:
                    item.status = "failed"
                    item.job_id = pend.blocking_job_id
                    item.message = f"平台任务 {pend.blocking_job_id} 状态 {status} 无法确认，未重传"
                    retry_items.append(item)
                    continue
                if pend.own_job and status in FAILED_JOB_STATUSES:
                    imported = _already_imported_images(result)
                    if imported != 0:
                        item.status = "failed"
                        item.job_id = pend.blocking_job_id
                        detail = f"已部分导入 {imported} 张" if imported else "导入张数无法确认"
                        item.message = f"平台任务 {item.job_id} 失败，{detail}，本轮未重传"
                        uncertain_targets.add(item.dataset_name)
                        retry_items.append(item)
                        continue
                    _clear_pending_zip(pend.plan.zip_path)
            retry_item = upload_one_zip(pend.plan, client)
            if retry_item.status == "uploaded":
                retry_item.message = "重试导入成功"
            elif retry_item.status != "skipped":
                retry_item.message = f"重试仍失败：{retry_item.message}"
            retry_items.append(retry_item)
            if pend.plan.zip_path.name in _load_pending(pend.plan.zip_path.parent):
                uncertain_targets.add(item.dataset_name)
        except EntryBusyError as exc:
            # 他人任务占入口：绝不 stop
            item.status = "failed"
            item.message = f"重试仍失败：{exc}（未终止他人任务）"
            retry_items.append(item)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:  # noqa: BLE001 重试失败即最终失败
            logger.warning("重试上传 %s 失败: %s", pend.plan.zip_path.name, exc)
            item.status = "failed"
            item.message = f"重试仍失败：{exc}"
            uncertain_targets.add(item.dataset_name)
            retry_items.append(item)
    return retry_items


def _format_item_line(it: UploadItem) -> str:
    name = Path(it.zip).name
    if it.status == "uploaded":
        return f"- {name} → {it.dataset_name}（任务 {it.job_id}，{it.message or '导入成功'}）"
    if it.status == "skipped":
        return f"- {name} → ⏭️ {it.message}"
    if it.status == "retry_pending":
        return f"- {name} → ⏳ {it.message}"
    return f"- {name} → ❌ {it.message}"


def _merge_final_items(
    main_items: List[UploadItem],
    retry_items: List[UploadItem],
) -> List[UploadItem]:
    """用重试结果覆盖首轮 retry_pending，得到最终状态列表（去重总结）。"""
    by_zip: Dict[str, UploadItem] = {}
    for it in main_items:
        by_zip[it.zip] = it
    for it in retry_items:
        by_zip[it.zip] = it
    return list(by_zip.values())


def _build_upload_result(
    root: Path,
    dates: List[str],
    main_items: List[UploadItem],
    retry_items: List[UploadItem],
    missing_dates: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """汇总最终态：按日 lines + 与旧版 Gradio 一致的总结措辞。"""
    missing_dates = missing_dates or {}
    final_items = _merge_final_items(main_items, retry_items)
    uploaded = sum(1 for it in final_items if it.status == "uploaded")
    skipped = sum(1 for it in final_items if it.status == "skipped")
    failed = sum(1 for it in final_items if it.status == "failed") + len(missing_dates)

    by_day: Dict[str, List[UploadItem]] = {}
    for it in final_items:
        path = Path(it.zip)
        day = path.parent.parent.name if path.parent.name == "datasets" else path.parent.name
        by_day.setdefault(day, []).append(it)

    final_day_reports: List[Dict[str, Any]] = []
    lines: List[str] = []
    for date in dates:
        if date in missing_dates:
            day_lines = [f"- ❌ 目录 {date}/datasets {missing_dates[date]}，未上传"]
            day_items: List[UploadItem] = []
        else:
            day_items = by_day.get(date) or []
            day_lines = (
                [_format_item_line(it) for it in day_items]
                if day_items
                else [f"- ❌ 目录 {date}/datasets 没有可处理的压缩包"]
            )
        final_day_reports.append(
            {
                "day": date,
                "items": [
                    {
                        "zip": it.zip,
                        "dataset_name": it.dataset_name,
                        "dataset_id": it.dataset_id,
                        "job_id": it.job_id,
                        "status": it.status,
                        "message": it.message,
                    }
                    for it in day_items
                ],
                "lines": day_lines,
            }
        )
        lines.append(f"【{date}】")
        lines.extend(day_lines)
    for day, day_items in by_day.items():
        if day in dates:
            continue
        day_lines = [_format_item_line(it) for it in day_items]
        final_day_reports.append(
            {
                "day": day,
                "items": [
                    {
                        "zip": it.zip,
                        "dataset_name": it.dataset_name,
                        "dataset_id": it.dataset_id,
                        "job_id": it.job_id,
                        "status": it.status,
                        "message": it.message,
                    }
                    for it in day_items
                ],
                "lines": day_lines,
            }
        )
        lines.append(f"【{day}】")
        lines.extend(day_lines)

    # 与旧版 Gradio 收尾句一致（工具路径的 summary_text 也用这句）
    lines.append(
        f"全部日期处理完成：成功 {uploaded} 个，跳过 {skipped} 个，失败 {failed} 个。"
    )
    return {
        "output_dir": str(root),
        "dates": dates,
        "days": final_day_reports,
        "uploaded": uploaded,
        "skipped": skipped,
        "failed": failed,
        "retry_items": [
            {
                "zip": it.zip,
                "dataset_name": it.dataset_name,
                "dataset_id": it.dataset_id,
                "job_id": it.job_id,
                "status": it.status,
                "message": it.message,
            }
            for it in retry_items
        ],
        "lines": lines,
        "summary_text": "\n".join(lines),
    }


def iter_upload_zips_for_dates(
    output_dir: str,
    dates: Optional[List[str]] = None,
    client: Optional[AthenaClient] = None,
    *, allowed_paths=None,
):
    """上传编排生成器：每完成一天首轮 yield day 事件，最后 yield done。

    跨日共用入口锁 + 统一重试；供 Gradio 逐日刷聊天，工具路径用
    upload_zips_for_dates 取最终结果即可。
    """
    check_cancelled()
    with _upload_lock(), ExitStack() as stack:
        if client is None:
            client = AthenaClient()
            stack.callback(client.close)
        yield from _iter_upload_zips_for_dates(output_dir, dates, client, allowed_paths)


def _iter_upload_zips_for_dates(
    output_dir: str, dates: Optional[List[str]], client: AthenaClient, allowed_paths=None,
):
    root = Path(output_dir).expanduser()
    if not dates:
        dates = _discover_dataset_dates(root)
    if not dates:
        raise YongfengUploadError(
            f"{output_dir} 下没有找到含 datasets/ 的日期目录"
        )
    _append_upload_log(root, f"开始上传：{', '.join(dates)}")
    main_items: List[UploadItem] = []
    missing_dates: Dict[str, str] = {}
    blocked_datasets: Dict[str, int] = {}
    deferred: List[PendingRetry] = []
    for date in dates:
        check_cancelled()
        day_dir = root / date
        datasets_dir = day_dir / "datasets"
        if not datasets_dir.is_dir() or not any(datasets_dir.glob("*.zip")):
            reason = "不存在" if not datasets_dir.is_dir() else "没有压缩包"
            missing_dates[date] = reason
            day_report = {
                "day": date,
                "items": [],
                "lines": [f"- ❌ 目录 {date}/datasets {reason}，未上传"],
            }
            _append_upload_log(root, f"【{date}】\n" + "\n".join(day_report["lines"]))
            yield {"type": "day", "day_report": day_report}
            continue
        day_report = upload_day_zips(
            day_dir, client=client, blocked_datasets=blocked_datasets, deferred=deferred, allowed_paths=allowed_paths
        )
        _append_upload_log(root, f"【{date}】首轮\n" + "\n".join(day_report["lines"]))
        for it in day_report["items"]:
            main_items.append(
                UploadItem(
                    zip=it["zip"],
                    dataset_name=it["dataset_name"],
                    dataset_id=it["dataset_id"],
                    job_id=it["job_id"],
                    status=it["status"],
                    message=it["message"],
                )
            )
        yield {"type": "day", "day_report": day_report}

    check_cancelled()
    uncertain_targets = {name for name, job_id in blocked_datasets.items() if not job_id}
    retry_items = _retry_deferred(deferred, client, uncertain_targets) if deferred else []
    result = _build_upload_result(
        root, dates, main_items, retry_items, missing_dates=missing_dates
    )
    _append_upload_log(root, "最终结果\n" + result["summary_text"])
    yield {"type": "done", "result": result}


def upload_zips_for_dates(
    output_dir: str,
    dates: Optional[List[str]] = None,
    client: Optional[AthenaClient] = None,
) -> Dict[str, Any]:
    """上传多个日期的 datasets/ zip。dates 缺省时扫目录下全部日期。

    两轮制（平台约束：同一数据集入口一次只能上传/导入一个包）：
    第一轮按日期逐个传，传不上的先暂存（入口被占 / 网络失败 / 任务
    超时），不打断其他入口；全部日期传完后，统一重试暂存的每一条；
    重试仍失败才计为失败写进总结。
    """
    result: Optional[Dict[str, Any]] = None
    for event in iter_upload_zips_for_dates(output_dir, dates=dates, client=client):
        if event.get("type") == "done":
            result = event["result"]
    if result is None:
        raise YongfengUploadError("上传未返回结果")
    return result


def format_upload_summary(result: Dict[str, Any]) -> str:
    """把 upload_zips_for_dates 的结果整理成给用户看的文本。"""
    text = result.get("summary_text") or ""
    return text or "（上传结果为空）"
