"""人工定稿的分类包只进入指定金睛数据集。下载链路不引用此模块。"""

from __future__ import annotations

import json
from contextlib import closing

from agent.credentials import CredentialAuthError
from agent.task_control import TaskCancelled
from agent.yongfeng.scrap_uploader import (
    AthenaClient,
    EntryBusyError,
    PENDING_FILE_NAME,
    RECORD_FILE_NAME,
    ZipPlan,
    _load_pending,
    _reconcile_pending,
    _upload_lock,
    upload_one_zip,
)
from .screen.feedback import atomic, encoded, now, safe

TARGET = 26999
TARGETS = {"shenglong": TARGET, "yongfeng": 28434, "binxin": 27053}
REPORT = "金睛分类上传结果.json"


def _send(packages, days, target):
    with _upload_lock(), closing(AthenaClient()) as client:
        if (
            client.cfg.base_url.rstrip("/")
            not in {"https://pre-athena-mv.cisdigital.cn", "http://pre-athena-mv.cisdigital.cn"}
            or str(client.cfg.namespace) != "1"
        ):
            return "金睛地址或命名空间不符，未上传。"
        if not client.cfg.username or not client.cfg.password:
            return "请在 BriefMe 顶部「账号密码」中配置金睛登录，再从本页上传。"
        client.login()
        info = client.get_dataset(target) or {}
        name = str(info.get("name") or "").strip()
        if str(info.get("id")) != str(target) or str(info.get("namespace")) != "1" or not name:
            return f"金睛分类库 {target} 校验未通过，未上传。"
        for path, count in packages:
            day = path.parent.parent.name
            for file in (PENDING_FILE_NAME, RECORD_FILE_NAME):
                safe(path.parent / file)
            pending = _load_pending(path.parent)
            if any(k != path.name or row["dataset_id"] != target for k, row in pending.items()):
                return f"{day} 有其他入口的记录，请先核对，未继续提交。"
            if pending and _reconcile_pending(client, path.parent):
                return f"{day} 上次导入仍待确认，未重复提交。"
            item = upload_one_zip(ZipPlan(path, name), client, verified_dataset_id=target)
            if item.status not in {"uploaded", "skipped"}:
                return f"{day} 尚未确认全部入库。请检查金睛任务，再核对并补传。"
            days.append(
                {
                    "date": day,
                    "count": count,
                    "status": item.status,
                    "job": item.job_id,
                    "note": item.message if item.status == "uploaded" else "平台已齐，跳过",
                }
            )
    return ""


def submit(review, payload):
    target = TARGETS[review.site]
    if (
        set(payload) != {"batch", "revision", "keep", "confirm", "target"}
        or payload["confirm"] is not True
        or payload["target"] != target
    ):
        raise ValueError(f"请在复核页确认上传到金睛分类库 {target}。")
    revision = payload["revision"]
    with review.approved_packages(payload["batch"], revision, payload["keep"]) as packages:
        days = []
        try:
            error = _send(packages, days, target)
        except CredentialAuthError:
            error = "金睛登录失效，请在 BriefMe 顶部「账号密码」中更新登录。"
        except EntryBusyError:
            error = "金睛分类库有导入任务正在运行，请稍后核对并补传。"
        except TaskCancelled:
            error = "上传已停止，请先核对金睛任务。"
        except Exception:
            # 认证及对象存储异常可能含敏感地址或凭据，不回显原始错误。
            error = "上传未完成。请检查网络、登录和其他上传任务，稍后核对并补传。"
        verified = sum(d["count"] for d in days)
        summary = f"金睛 {target} 已核对 {verified}/{payload['keep']} 张（含已有图片），{len(days)}/{len(packages)} 个日期。"
        result = dict(
            revision=revision,
            target=target,
            time=now(),
            ok=not error,
            summary=summary,
            days=days,
            error=error,
        )
        try:
            atomic(review.directory / revision / REPORT, encoded(result))
        except (OSError, ValueError):
            result["warning"] = "上传记录写入失败，请保留本页结果。"
        return result


def last_report(review, revision):
    """记录仅供展示，不作为跳过入库核对的依据。"""
    if not revision or revision != review._current():
        return None
    try:
        path = safe(review.directory / revision / REPORT)
        if path.stat().st_size <= 1024 * 1024:
            result = json.loads(path.read_bytes())
            if (
                isinstance(result, dict)
                and result.get("target") == TARGETS[review.site]
                and result.get("revision") == revision
                and isinstance(result.get("days"), list)
            ):
                return result
    except (OSError, ValueError):
        pass
    return None
