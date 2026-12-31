"""盛隆筛图的确定性入口。仅显式要求下载时访问原业务系统。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from agent.image_download_route import (
    SHENGLONG_REVIEW,
    is_help_or_capability_query,
    mentions_both_plants,
    mentions_shenglong_screen, mentions_yongfeng_screen, mentions_binxin_screen,
)
from agent.intent_policy import action_guard
from agent.shenglong.downloader import iter_download_images, parse_requested_dates
from agent.shenglong.screen import learning
from agent.shenglong.screen.batch import iter_screen
from agent.shenglong.screen.engine import ScreeningModel
from agent.task_control import check_cancelled

REVIEW_COMMAND = "本地初筛、复核并上传分类图"
REVIEW_PROMPT = "初筛保存目录下全部日期的【盛隆】检判原图并打开人工复核页"


def next_step(result):
    if result.get("upload_failed") or result.get("failed"):
        return "第 1 步尚未完成。请先核对失败项，用相同日期和路径重试。"
    if not (result.get("success") or result.get("skipped_existing")):
        return "本次没有取得原图，请核对下载日期和保存路径。"
    return (f"第 1 步完成。保持保存路径不变，选择「{REVIEW_COMMAND}」。"
            "将初筛全部日期的原图，人工确认后再上传分类图到金睛 26999。")


GUIDE = (
    "在左侧选择盛隆原图下载目录，再发送「初筛 2026-12-25 的【盛隆】检判原图并打开人工复核页」。"
    "可把日期改成「全部日期」。仅筛图时发「只筛图 2026-12-25 的【盛隆】检判原图」。"
    "原图和旧包都会保留。"
)


@dataclass(frozen=True)
class ScreenRequest:
    dates: list[str] | None
    download: bool
    scan_only: bool
    review: Path | None = None
    interactive: bool = False
    site: str = "shenglong"

    @property
    def yongfeng(self):
        return self.site == "yongfeng"


def parse_screen_request(message: str) -> ScreenRequest:
    if mentions_yongfeng_screen(message) or mentions_binxin_screen(message):
        bx = mentions_binxin_screen(message)
        plant = "镔鑫" if bx else "永锋"
        if mentions_both_plants(message):
            raise ValueError("请只指定一家钢厂。")
        match = re.fullmatch(rf"初筛(?:保存目录下)?(.+?)的(?:【{plant}】|{plant})检判原图(?:并打开人工复核页)?", message.strip())
        if not match:
            raise ValueError(f"请发送「初筛保存目录下全部日期的【{plant}】检判原图并打开人工复核页」。")
        if bx:
            from agent.bxsteel.downloader import parse_requested_dates as local_dates
        else:
            from agent.yongfeng.downloader import parse_requested_dates as local_dates
        period = match[1].strip().replace("～", "到").replace("~", "到")
        dates = local_dates(period)
        if period != "全部日期" and (not dates or re.search(r"[^0-9年月日昨天近周上至到、，, .~～/-]", period)):
            raise ValueError("请填写全部日期、YYYY-MM-DD 或起止日期。")
        return ScreenRequest(dates or None, False, True, interactive=True, site="binxin" if bx else "yongfeng")
    if not mentions_shenglong_screen(message) or mentions_both_plants(message):
        raise ValueError("请单独指定【盛隆】原图。")
    if "复核意见" in message or re.match(r"^应用(?:【盛隆】|盛隆)筛图复核", message.strip()):
        match = SHENGLONG_REVIEW.fullmatch(message.strip())
        if match:
            file = Path(match[1]).expanduser()
            if file.is_absolute():
                return ScreenRequest(None, False, False, file)
        raise ValueError("请发送「应用【盛隆】筛图复核并打包 /完整路径/复核意见.json」。")
    text = re.sub(r"\s+", "", message)
    if is_help_or_capability_query(message) or re.search(
        r"如何|怎么|能否|可以吗|是否|支持|哪些|讲解|介绍|进度|状态|结果如何|取消|停止|不要|暂不|禁止|[?？]|吗$"
        r"|方案|举例|示例|教程|规划|先别|无需|不用|不必|不需要|等我|如果|假如|不(?:自动|智能|离线)?(?:初筛|筛|过滤)"
        r"|(?:不|别|跳过|免)(?:弹出|打开|人工|手动)?(?:初筛|审核|复核|复审)"
        r"|排除日期|先确认|之后再|待确认|已有结果|仅说明|只解释|想知道|有没有|了没|[呢么]$", text
    ):
        raise ValueError(GUIDE)
    denied = action_guard(re.sub(r"(?:自动|智能|离线|仅|只)(?:筛(?:图|选|查|除|掉)|过滤)|初筛|人工(?:复核|审核|复审)", "打包", text))
    if denied:
        raise ValueError(denied)
    if re.search(r"上传|导入|推送|删除|清空|覆盖|替换|重打分割|金睛|合并|合为|合成一个|打成一个|打包成一个|同步|传输", text):
        raise ValueError("筛图只生成本地结果，未执行其他操作。" + GUIDE)
    # 「已下载的图」「下载目录」均是本地输入。仅接受明确的下载动作。
    actions = re.sub(
        r"(?:已经?|刚刚?|上次|之前|此前|先前|早先)下载(?:完|好)?|下载(?:目录|路径|文件夹|的|完的|完成的|好的|过的|回来的|下来的)",
        "", text,
    )
    download = "下载" in actions
    interactive = bool(re.search(r"复核|审核|复审|初筛|人工确认", text))
    if download and not re.match(
        r"^(?:请|帮我|麻烦你?|先|重新|继续|帮忙|直接|再|【?盛隆】?)*下载"
        r".*(?:检判原图|智能判级照片|原图|照片|图片).*(?:(?:自动|智能|离线)筛|初筛|人工(?:复核|审核|复审))", actions
    ):
        raise ValueError("如需联网下载并筛图，请使用「下载 2026-12-25 的【盛隆】检判原图并初筛，打开人工复核页」。" + GUIDE)
    if download and ("本地" in text or "已下载" in text or "下载目录" in text or "离线" in text):
        raise ValueError("下载和使用本地图的指令不明确。" + GUIDE)
    if download and ("只筛图" in text or "仅筛图" in text):
        raise ValueError("只筛图会读取本地文件，请单独指定操作。" + GUIDE)
    dates = parse_requested_dates(message)
    all_days = any(s in text for s in ("全部日期", "所有日期", "全部天数", "所有天数"))
    if all_days and (dates or download):
        raise ValueError("请明确指定下载日期，或仅对本地全部日期筛图。")
    if not dates and not all_days:
        raise ValueError(GUIDE)
    for day in dates:
        date.fromisoformat(day)
    # 即使指令里有「人工复核后打包」，这里也只做初筛。只有页面确认才能生成分类包。
    scan_only = interactive or not ("打包" in text or "压缩包" in text)
    if not scan_only and ("只筛" in text or "仅筛" in text):
        raise ValueError("请分别选择只筛图或筛图后打包。")
    return ScreenRequest(dates or None, download, scan_only, interactive=interactive)


def run_screen_request(dest, request, emit):
    """先校验离线环境。联动下载时只使用本次下载和续传命中的文件。"""
    check_cancelled()
    if request.site != "shenglong":
        if request.site == "binxin":
            from agent.bxsteel.screen import source_root
            dest = source_root(dest)
        emit("本地初筛，使用共享 v5 基础模型，请人工核对结果。")
    else:
        info = learning.status()
        emit(info["title"] + "。" + info["detail"])
    engine = ScreeningModel()
    sources = None
    download = None
    if request.download:
        emit("正在下载盛隆原图，按原有流程整理分割包")
        for event in iter_download_images(
            output_dir=dest, dates=request.dates, include_sources=True,
        ):
            if event.get("type") == "done":
                download = event["result"]
            elif event.get("message"):
                emit(event["message"])
        if not download:
            raise RuntimeError("下载未完成，未生成分类包。")
        sources = download["source_files"]
        if download["failed"] or not sources:
            failed = download["failed"]
            reason = f"有 {failed} 张或车次下载失败，请先续传" if failed else "本次没有取得原图"
            return {
                "error": f"{reason}，未生成新的分类包。已下载的原图和分割包仍在 {dest}。",
                "zip_files": download["zip_files"], "output_dir": dest,
            }
    emit("正在本地筛图，原图保留")
    for event in iter_screen(
        dest, dates=request.dates, scan_only=request.scan_only, check=check_cancelled,
        engine=engine, sources=sources, review=request.review, interactive=request.interactive, site_id=request.site,
    ):
        if event["type"] == "progress":
            emit(event["message"])
            continue
        if download:
            event["zip_files"] = download["zip_files"] + event["zip_files"]
            event["summary_text"] = (
                f"新下载 {download['success']} 张，复用 {download['skipped_existing']} 张。"
                f"分割包 {len(download['zip_files'])} 个。\n{download.get('scp_report', '')}\n"
                + event["summary_text"]
            )
        return event
    raise RuntimeError("筛图任务未结束。")
