"""盛隆金睛固定入口。只处理本轮打包返回的文件，绝不扫描历史压缩包。"""
from contextlib import closing
from pathlib import Path

from agent.task_control import TaskCancelled, check_cancelled
from agent.yongfeng.scrap_uploader import (
    AthenaClient, EntryBusyError, ZipPlan, _reconcile_pending, upload_one_zip,
)

TARGETS = {
    "废钢杂质数据集.zip": 27564,
    "重废2_实例分割数据集.zip": 27793,
    "中废_实例分割数据集.zip": 27837,
    "重废1_实例分割数据集.zip": 27446,
    "平均料型_实例分割数据集.zip": 27838,
    "厚剪_实例分割数据集.zip": 27791,
    "重废3_实例分割数据集.zip": 28213,
    "剪料_实例分割数据集.zip": 27792,
    "生铁_实例分割数据集.zip": 27836,
    "重废1_边缘分割数据集.zip": 28058,
    "重废2_边缘分割数据集.zip": 28055,
    "重废3_边缘分割数据集.zip": 28215,
    "平均料型_边缘分割数据集.zip": 28060,
    "中废_边缘分割数据集.zip": 28057,
    "厚剪_边缘分割数据集.zip": 28056,
    "剪料_边缘分割数据集.zip": 28054,
    "生铁_边缘分割数据集.zip": 28059,
}


def upload_day(paths: list[Path]):
    yield from upload_fixed_targets(paths, TARGETS, "盛隆")


def upload_fixed_targets(paths: list[Path], targets: dict[str, int], site: str):
    selected = [p for p in paths if p.name in targets]
    if not selected:
        return
    try:
        with closing(AthenaClient()) as client:
            if (client.cfg.base_url.rstrip("/") not in {
                "http://pre-athena-mv.cisdigital.cn", "https://pre-athena-mv.cisdigital.cn"
            } or str(client.cfg.namespace) != "1"):
                yield False, f"金睛地址或命名空间与{site}配置不符，未上传。"
                return
            client.login()
            pending = _reconcile_pending(client, selected[0].parent)
            for path in selected:
                check_cancelled()
                target = targets[path.name]
                label = f"{path.stem} → {target}"
                if path.name in pending:
                    yield False, f"{label}：上次任务待确认，本次未重复提交"
                    continue
                try:
                    detail = client.get_dataset(target) or {}
                    name = str(detail.get("name") or "").strip()
                    if (str(detail.get("id")) != str(target)
                            or str(detail.get("namespace")) != "1" or not name):
                        yield False, f"{label}：目标校验未通过，未上传"
                        continue
                    item = upload_one_zip(ZipPlan(path, name), client, verified_dataset_id=target)
                    if item.status == "uploaded":
                        yield True, f"{label}：{item.message}"
                    elif item.status == "skipped":
                        yield True, f"{label}：图片已齐，跳过"
                    else:
                        yield False, f"{label}：未确认入库，请核对平台任务"
                except TaskCancelled:
                    raise
                except EntryBusyError:
                    yield False, f"{label}：入口忙，未提交"
                except Exception as exc:
                    yield False, f"{label}：上传未完成（{type(exc).__name__}）"
    except TaskCancelled:
        raise
    except Exception as exc:
        yield False, f"金睛未完成上传（{type(exc).__name__}），请检查金睛登录和网络。"
