"""Agent 核心 —— LLM 意图解析 + VPN 状态管理 + 工具调度

支持三个项目的统一入口：
  1. 废钢检判（镔鑫钢铁）：走 ScrapClient，工具带 scrap_ 前缀
  2. 废钢检判（盛隆钢铁）：走 ShenglongClient，工具带 shenglong_ 前缀
  3. 烧结矿颗粒度准确率（永锋）：走 yongfeng_ 前缀或专用报表入口

三个项目的 VPN 是相互独立的：
  - 废钢 VPN（镔鑫）：由用户自行保证（代码不触碰）
  - 废钢 VPN（盛隆）：由用户自行保证（代码不触碰）
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import replace
import json
import logging
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from agent.artifacts import (
    RunRecord,
    append_step,
    new_run,
    register_artifact,
    register_artifacts_from_result,
    run_from_dict,
    sync_current_run,
)
from agent.credentials import (
    CredentialAuthError,
    SAIDI_BINXIN,
    SHENGLONG_SCRAP,
    YONGFENG_SCRAP,
    YONGFENG_SINTER_ANALYSIS,
    YONGFENG_SINTER_VISUAL,
    YONGFENG_UPLOAD,
    YONGYOU_BINXIN,
    credential_store,
    get_spec,
)
from agent.image_download_route import mentions_shenglong_screen
from agent.intent_policy import (
    action_guard,
    requested_binxin_scrap_upload,
    requested_yongfeng_sinter_upload,
)
from agent.task_control import TaskCancelled, cancellation_scope, check_cancelled
from agent.llm_client import OpenAICompatClient
from agent.scrap.client import ScrapAuthError
from agent.bxsteel.downloader import (
    parse_requested_dates,
    download_images_by_date_range as download_binxin_images_by_date_range,
    resolve_bxsteel_download_dir,
)
from agent.bxsteel.packager import (
    pack_merged_from_disk as pack_binxin_merged_from_disk,
    pack_multilabel_from_disk as pack_binxin_multilabel_from_disk,
    resolve_bxsteel_pack_dir,
)
from agent.shenglong.downloader import download_images_by_date_range
from agent.shenglong.packager import pack_multilabel_from_disk
from agent.shenglong.screen_route import next_step as shenglong_next_step, parse_screen_request, run_screen_request
from agent.yongfeng.downloader import (
    download_images_by_date_range as download_yongfeng_images_by_date_range,
)
from agent.yongfeng.scrap_uploader import (
    upload_zips_for_dates as upload_yongfeng_zips_for_dates,
)
from agent.tools import TOOLS
from config.settings import settings
from agent.yongfeng.main import run_report as run_yongfeng_report

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str], None]

TOOL_ACTIVITY_LABELS = {
    "scrap_inlet_outlet": "生成镔鑫废钢检判统计表+周报",
    "shenglong_get_range_summary": "查询盛隆废钢区间数据",
    "shenglong_export_report": "导出盛隆废钢报表",
    "yongfeng_export_accuracy_report": "生成永锋烧结矿准确率报表",
    "download_shenglong_images": "下载盛隆检判原图",
    "pack_shenglong_multilabel": "打包盛隆多标签数据集",
    "download_yongfeng_images": "下载永锋检判原图",
    "upload_yongfeng_datasets": "上传永锋数据集",
    "bxsteel_download_images": "下载镔鑫球机图像",
    "pack_bxsteel_multilabel": "打包镔鑫多标签数据集",
    "yongyou_download_images": "下载用友检判结果图",
}

TOOL_REQUIRED_CREDENTIALS: Dict[str, List[str]] = {
    "scrap_inlet_outlet": [SAIDI_BINXIN, YONGYOU_BINXIN],
    "bxsteel_download_images": [SAIDI_BINXIN],
    "yongyou_download_images": [YONGYOU_BINXIN],
    "shenglong_get_range_summary": [SHENGLONG_SCRAP],
    "shenglong_export_report": [SHENGLONG_SCRAP],
    "download_shenglong_images": [SHENGLONG_SCRAP],
    "download_yongfeng_images": [YONGFENG_SCRAP, YONGFENG_UPLOAD],
    "upload_yongfeng_datasets": [YONGFENG_UPLOAD],
    "yongfeng_export_accuracy_report": [YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL],
    "yongfeng_export_report": [YONGFENG_SINTER_ANALYSIS, YONGFENG_SINTER_VISUAL],
}


def _emit_status(callback: Optional[StatusCallback], message: str) -> None:
    if not callback or not message:
        return
    try:
        callback(message)
    except Exception:
        logger.debug("状态回调失败", exc_info=True)


def _session_run(session: Dict[str, Any], message: str) -> RunRecord:
    current = session.get("current_run")
    if isinstance(current, dict) and current.get("run_id"):
        return run_from_dict(current)
    run = new_run("", "", message)
    sync_current_run(session, run)
    return run


def _record_state_run_status(
    session: Dict[str, Any],
    run: RunRecord,
    on_status: Optional[StatusCallback],
    text: str,
) -> None:
    append_step(run, text)
    sync_current_run(session, run)
    _emit_status(on_status, text)


def _tool_activity_message(func_name: str, args: Dict[str, Any]) -> str:
    """生成不含敏感信息、可展示给用户的工具执行说明。"""
    label = TOOL_ACTIVITY_LABELS.get(func_name, func_name)
    details: List[str] = []
    for key in ("date", "start_date", "end_date"):
        value = args.get(key)
        if value:
            details.append(f"{key}={value}")
    dates = args.get("dates")
    if isinstance(dates, list) and dates:
        details.append("日期=" + "、".join(str(item) for item in dates[:8]))
    cycles = args.get("cycles")
    if isinstance(cycles, list) and cycles:
        details.append(f"{len(cycles)} 个统计周期")
    output_dir = args.get("output_dir")
    if output_dir:
        details.append(f"保存到 {output_dir}")
    if any(
        key in args and args.get(key)
        for key in ("username", "password", "token", "api_key", "secret")
    ):
        details.append("登录凭证已处理")
    if args.get("download_error_images") is not None:
        details.append(
            "下载错判图" if args.get("download_error_images") else "不下载错判图"
        )
    suffix = f"（{', '.join(details)}）" if details else ""
    return f"调用工具 **{label}** `{func_name}`{suffix}"


def _parse_save_path(text: str) -> str:
    """从用户回复里抽出本机保存路径。"""
    raw = (text or "").strip().strip("`").strip()
    labeled = re.search(
        r"(?:保存地址|保存路径|保存到|路径|output_dir)\s*[：:]\s*(.+)",
        raw,
    )
    candidate = labeled.group(1).strip() if labeled else raw
    candidate = candidate.strip().strip('"').strip("'")
    if not candidate:
        return ""
    if candidate in {"默认", "default", "空"}:
        return ""
    # POSIX 绝对路径在 Windows 上也不能被改写成反斜杠；这些路径可能用于
    # SSH/scp 远端目录，不能直接套用当前系统的 WindowsPath 表示。
    if candidate.startswith("/"):
        return candidate
    if candidate.startswith("~"):
        return Path(candidate).expanduser().as_posix()
    path = Path(candidate)
    if path.drive:
        return str(path)
    if re.match(r"^[A-Za-z]:[\\/]", candidate):
        return candidate
    return ""


def _shenglong_report_dates(message: str, followup=False, today=None):
    """返回导出参数；空字典表示需要补充日期，None 表示其他任务。"""
    text = re.sub(r"\s+", "", message).rstrip("。")
    match = re.fullmatch(
        r"(?:导出|下载|生成)?(?:【?盛隆】?)?(.*?)的?(?:【?盛隆】?)?(?:废钢)?(?:单周期)?检判(?:统计)?报表",
        text,
    )
    if match and "盛隆" in text:
        value = match[1].removesuffix("的")
    elif followup and re.fullmatch(r"昨天|昨日|近一周|[近最天\d年月日./、，,到至~～-]+", text):
        value = text
    else:
        return None
    current = today or date.today()
    if value in ("昨日", "昨天"):
        value = "近1天"
    if value == "近一周":
        value = "近7天"
    day = r"\d{4}-\d{2}-\d{2}"
    try:
        recent = re.fullmatch(r"(?:最近|近)?(\d+)天", value)
        interval = re.fullmatch(fr"({day})(?:到|至|~|～|-)({day})", value)
        if recent:
            count = int(recent[1])
            if count < 1:
                return {}
            start, end = current - timedelta(days=count), current - timedelta(days=1)
        elif interval:
            start, end = map(date.fromisoformat, interval.groups())
            if start > end:
                return {}
        elif re.fullmatch(fr"{day}(?:[、，,]{day})*", value):
            days = sorted({date.fromisoformat(d) for d in re.split("[、，,]", value)})
            start, end = days[0], days[-1]
            if len(days) != (end - start).days + 1:
                return {"start_date": str(start), "end_date": str(end), "dates": list(map(str, days))}
        else:
            return {}
        return {"start_date": str(start), "end_date": str(end)}
    except (ValueError, OverflowError):
        return {}


def _sinter_periods(message: str, followup: bool = False):
    """None 表示其他业务，空列表表示需要补充日期。"""
    text = re.sub(r"\s+", "", message).rstrip("。")
    match = re.fullmatch(
        r"(?:生成|导出|下载)([^【]*?)的?(?:【永锋】|永锋)?烧结矿(?:颗粒度)?(?:人工筛分vs视觉)?准确率报表",
        text, re.I,
    )
    if match and not any(word in text for word in ("上传", "同步")):
        value = match[1]
        if re.search(r"\d+月\d+日", value):
            return None  # 保留原有自然语言日期解析路径
    elif followup and re.fullmatch(r"昨天|昨日|近7天|近一周|上周|[\d./、，,年月日到至~～-]+", text):
        value = text
    else:
        return None
    day = r"\d{4}-\d{2}-\d{2}"
    try:
        if re.fullmatch(fr"{day}(?:[、，,]{day})*", value):
            days = sorted(set(re.split("[、，,]", value)))
            return [[d, d] for d in days if date.fromisoformat(d)]
        interval = re.fullmatch(fr"({day})(?:到|至|~|～|-)({day})", value)
        if interval:
            start, end = interval.groups()
            return [[start, end]] if date.fromisoformat(start) <= date.fromisoformat(end) else []
        if value in ("昨天", "昨日", "近7天", "近一周", "上周"):
            days = parse_requested_dates(value)
            return [[days[0], days[-1]]] if days else []
    except (ValueError, OverflowError):
        return []
    return []


def _yongyou_requested_days(message: str) -> Optional[List[str]]:
    """None 表示其他指令，空列表表示需要补充有效日期。"""
    text = re.sub(r"\s+", "", message).rstrip("。")
    match = re.fullmatch(
        r"下载([\d年月日./、，,至到~～昨天近一周上-]*)的?【?用友】?检判结果图(?:片)?(?:并生成统计Excel)?",
        text, re.I,
    )
    if not match:
        return None
    value = match[1]
    day = r"\d{4}-\d{2}-\d{2}"
    if value not in ("昨天", "昨日", "近7天", "近一周", "上周") and not re.fullmatch(
        fr"{day}(?:[、，,]{day})*|{day}(?:到|至|-){day}", value
    ):
        return []
    try:
        days = parse_requested_dates(value)
        return [date.fromisoformat(d).isoformat() for d in days]
    except (ValueError, OverflowError):
        return []


def _build_system_prompt() -> str:
    """根据当前日期动态生成系统提示词"""
    today = date.today()
    yesterday = today - timedelta(days=1)
    day_before = today - timedelta(days=2)
    yongfeng_recent_start = yesterday - timedelta(days=6)

    return (
        "你是 BriefMe，中冶赛迪（重庆）信息技术有限公司内部使用的多场景数据统计智能助手，"
        "帮助员工完成各业务场景下的数据每日/周期统计汇总与报表生成工作。"
        "当前已接入以下项目（分别部署于不同钢厂现场）：\n"
        "  【废钢检判】赛迪 AI 检判 vs 人工检判对比统计 · 部署于 **镔鑫钢铁** 现场\n"
        "  【废钢检判】赛迪 AI 检判 vs 人工检判对比统计 · 部署于 **盛隆钢铁** 现场\n"
        "  【烧结矿颗粒度准确率】赛迪视觉 vs 人工筛分对比统计 · 部署于 **永锋钢铁** 现场\n"
        "  【检判原图下载】永锋废钢智能判级原图 · 部署于 **永锋钢铁** 现场（srape-steel，与烧结矿分开）\n"
        "注意：各项目数据来源完全独立（不同的钢厂/不同的 VPN/不同的视觉系统），"
        "严禁把一个钢厂的数据混到另一个里。烧结矿、永锋检判原图、盛隆检判原图都要分开。\n"
        "当用户询问数据时，必须调用工具，绝对不要编造数据。\n\n"
        "=============== 严格路由规则（现场演示防误判）===============\n"
        "【镔鑫废钢检判】工具（scrap_ 前缀）：\n"
        "  - scrap_inlet_outlet "
        "（仅镔鑫：赛迪明细写入 inlet，用友补料型三列，再写 outlet 废钢检判统计表，并生成周报.txt。"
        "登录由系统弹窗和本地凭证库自动处理）\n"
        "【盛隆废钢检判】工具（shenglong_ 前缀）：\n"
        "  - shenglong_get_range_summary / shenglong_export_report（单周期 Excel，近 N 天截至昨天，非连续日期传 dates）\n"
        "  盛隆单日日报和多周期主表指令已停用，不调用其他工具替代。\n"
        "  - download_shenglong_images （从 3000 业务系统下载智能判级原图并按车次命名/打包；禁止走 MinIO）\n"
        "    该工具必须带上用户指定的本机保存路径 output_dir。"
        "    若用户没给路径，仍先调用工具并把 output_dir 设为空字符串，系统会追问路径。"
        "    每个日期的车次文件夹下完后会 scp 到推理测试机；scp 失败只在总结里说明，不中断下载。\n"
        "  - pack_shenglong_multilabel （人工筛图后，确认打包废钢多标签分类数据集）\n"
        "    盛隆自动筛图和应用复核意见由本地程序直接处理，不要替换成普通下载或人工确认打包。\n"
        "    （盛隆暂不支持 PPT 生成）\n\n"
        "【永锋烧结矿颗粒度准确率】工具（yongfeng_ 前缀报表）：\n"
        "  - yongfeng_export_accuracy_report （指定时间范围内的人工筛分 vs 视觉准确率报表）\n"
        "    该工具由 GLM function calling 触发；只要用户明确说【生成/生成并上传/导出/统计 永锋烧结矿颗粒度准确率报表】，"
        "    就应优先选择此工具。不要和下文【永锋检判原图】或【upload_yongfeng_datasets】混淆；"
        "    腾讯文档自动上传由系统界面在报表生成后按本次原文是否包含「并上传」自动接管执行（不需要 GLM 额外调用上传工具）。"
        "    当本次原文包含「并上传」时，严禁回复「没有自动上传腾讯文档的动作可用」「本次只下载了报表」「请告知传到哪里」，"
        "    只需按工具返回的 summary_text 原样汇报报表结果，并说明系统将随即自动同步到腾讯文档；"
        "    删除「并上传」则只下载本地报表不上传。\n\n"
        "【永锋检判原图下载】工具：\n"
        "  - download_yongfeng_images （从永锋 srape-steel 下载智能判级原图。"
        "文件夹和文件名用废钢主料型，不写占比）\n"
        "    该工具必须带上用户指定的本机保存路径 output_dir。"
        "    若用户没给路径，仍先调用工具并把 output_dir 设为空字符串，系统会追问路径。"
        "    未配置 scp 则跳过；scp 失败只在总结里说明，不中断下载。\n"
        "    下载结束自动打「废钢分类数据集」及其副本「废钢杂质数据集」，"
        "以及按主料型的实例分割包和边缘分割包。"
        "自动上传杂质、料型实例和边缘包，分类包仅保留在本地。\n"
        "【镔鑫球机图像下载】工具（bxsteel_ 前缀）：\n"
        "  - bxsteel_download_images （从镔鑫赛迪废钢系统按日、按车下载球机原图，并自动生成实例/边缘分割包）\n"
        "    支持单日、连续区间（A 到 B）和顿号多日；会在用户保存路径下自动创建「镔鑫球机原图」子目录存放。\n"
        "    登录凭证由系统弹窗自动管理，不要向用户索要账号密码，直接调用即可。\n"
        "    下载完不要自动打多标签包；等用户筛完图并明确要求打包镔鑫多标签时再调用 pack_bxsteel_multilabel。\n"
        "  - pack_bxsteel_multilabel （人工筛图后，生成镔鑫多标签数据集并按剩余图片同步重打实例/边缘分割包；支持 merge_dates=true 跨日期合并，重废1/2/3合并为单项「重废」，其余料型独立成包）\n\n"
        "【用友检判结果图片下载】工具（yongyou_ 前缀）：\n"
        "  - yongyou_download_images （用友检判结果图，未给日期先追问，不连续日期填 dates）\n"
        "    登录凭证由系统本地凭证库与登录弹窗自动管理，不要向用户反问账号密码，直接调用工具即可。\n\n"
        "判断用户问的是哪个项目，请严格遵守以下【路由铁律】：\n"
        "1. 用户说【镔鑫 / 镔鑫废钢 / 镔鑫钢铁】\n"
        "   → 镔鑫废钢检判仅支持废钢检判统计表+周报。球机原图和打包按各自规则处理。\n"
        "   其中：【废钢检判统计表 / 统计表+周报 / 赛迪用友料型表 / inlet outlet / 料型进表出表 / 进表出表】\n"
        "   必须调用 scrap_inlet_outlet，不要走周度料型统计，也不要下载用友图片。\n"
        "   outlet 的开始日期、统计日期必须用用户指令里的起止日期，不要改成实际有车的日期。\n"
        "   登录由系统本地凭证库与登录弹窗自动处理，不要在对话中向用户索要账号密码，直接调用即可。\n"
        "   对单独日报、区间汇总、普通报表、错判图、PPT 或各料型统计请求，说明已停用，不调用其他工具替代。\n"
        "2. 用户说【盛隆 / 盛隆废钢 / 盛隆钢铁】\n"
        "   → 仅走 shenglong_* 工具（盛隆废钢检判）\n"
        "3. 用户只说【废钢 / 检判 / 赛迪 / 料型 / 扣重 / 扣杂】而未指明是镔鑫还是盛隆\n"
        "   → 必须反问：『请问你问的是【镔鑫废钢】还是【盛隆废钢】？这两个是不同钢厂，数据独立。』\n"
        "   禁止自行猜测。\n"
        "4. 用户说【烧结矿 / 颗粒度 / 人工筛分】\n"
        "   → 必须走【永锋烧结矿准确率】专用报表路径，触发 yongfeng_export_accuracy_report 工具。"
        "   若同时出现【检判原图】则不要走烧结矿。\n"
        "5. 业务不明确时先询问钢厂和业务。反问一次之后，根据用户回答里的关键词再决定走哪条路径；依然不明确则继续反问。\n"
        "6. 用户说【下载镔鑫球机原图 / 下载球机图 / 球机图像下载】"
        "或【镔鑫】+【检判原图/智能判级照片/图像下载】（且不是报表、错判图、用友）\n"
        "   → 走 bxsteel_download_images。未指定保存路径时传空字符串即可，系统会自动回退默认目录。\n"
        "   单日 / A 到 B / 顿号多日规则与盛隆相同。\n"
        "   下载完成后自动生成实例/边缘分割包；多标签包等用户筛完图后再调用 pack_bxsteel_multilabel。\n"
        "7. 用户说【下载用友检判结果图 / 用友图片下载 / 用友检判图 / 用友检判统计 / 下载用友质检判级图】\n"
        "   → 走 yongyou_download_images 工具，直接调用即可，不要在对话中索要账号密码。\n"
        "8. 用户说【下载盛隆检判原图 / 盛隆图像下载 / 3000网站图像下载】或【盛隆】+【智能判级照片/检判原图】\n"
        "   → 走 download_shenglong_images。按日下载后自动上传杂质、实例分割和边缘标注数据到金睛，不上传分类包。\n"
        "   若同时出现【永锋】和【MINIO图像下载/3000网站图像下载】且没有【盛隆】，不要走本条。\n"
        "   必须带上保存路径；路径可来自用户原文或页面「保存路径」输入框。\n"
        "   单日：start_date=end_date；连续区间：start_date 到 end_date；"
        "   多个不连续日期（顿号/逗号分隔）：填 dates 数组，不要把中间天补进去。\n"
        "   普通下载后，引导用户选择「本地初筛、复核并上传分类图」，金睛分类上传须在复核页确认。用户明确表示已人工筛图、确认打包且指明盛隆时"
        "   再调用 pack_shenglong_multilabel。实例/边缘分割包由下载流程自动生成。\n"
        "9. 用户说【下载永锋检判原图】或【永锋】+【检判原图/智能判级照片/图像下载/MINIO图像下载/3000网站图像下载】（且不是烧结矿、不是盛隆）\n"
        "   → 走 download_yongfeng_images。只走永锋 srape-steel，不要走盛隆 3000、不要走烧结矿报表。\n"
        "   必须带上保存路径；没有路径时 output_dir 传空字符串。\n"
        "   单日 / A 到 B / 顿号多日规则与盛隆相同。未配置 scp 则跳过。\n"
        "   下载结束会自动打废钢分类数据集及其副本废钢杂质数据集，以及按料型的实例分割包和边缘分割包。"
        "用户说确认打包永锋多标签时，告诉他这一步已取消，不要调用打包工具。\n"
        "10. 用户只说【检判原图】而未指明盛隆、永锋或镔鑫\n"
        "   → 必须反问：『请问是【盛隆检判原图】、【永锋检判原图】还是【镔鑫球机图像】？钢厂数据独立。』\n"
        "11. 用户单独说【上传永锋数据集 / 把永锋数据集上传到金睛平台 / 导入永锋数据集】\n"
        "   → 走 upload_yongfeng_datasets。把 <保存路径>/<日期>/datasets/ 里的 zip 上传到"
        "金睛平台（pre-athena-mv.cisdigital.cn）的永锋数据集，无标注模式导入。\n"
        "   仅用于补传杂质、料型实例及边缘包。下载指令已自动上传，勿重复调用。\n"
        "   必须带保存路径（与下载时同一目录）；dates 填日期数组，不要当成区间补中间天。\n"
        "【可选副作用必须逐项服从本次原文】快捷指令只是模板，不是固定流程。\n"
        "用户删除了“并下载错判图 / 并上传 / 附带图片 / 一并上传”等内容时，只执行保留的动作，"
        "不得因为工具默认值、上一轮历史或快捷模板而补回副作用。\n"
        "例如：`生成 2026-12-14 到 2026-12-20 的烧结矿颗粒度人工筛分 vs 视觉准确率报表` 删除了「并上传」时，"
        "只生成本地报表，不上传腾讯文档。\n"
        "路由错误会引发严重现场事故，请严格遵守。\n\n"
        f"今天是{today.strftime('%Y-%m-%d')}，"
        f"昨天是{yesterday.strftime('%Y-%m-%d')}，"
        f"前天是{day_before.strftime('%Y-%m-%d')}。\n"
        "盛隆/永锋检判原图「近7天 / 近一周」：区间必须是昨天往前共 7 个自然日"
        "（含昨天、不含今天）。例如今天是 2026-08-27，则 "
        "start_date=2026-08-20、end_date=2026-08-26。不要把今天算进去。\n\n"
        "永锋烧结矿准确率「指定区间准确率报表 / 最近7天」："
        "如果用户没有明确给出其他日期，start_time 和 end_time 必须使用"
        f"{yongfeng_recent_start.strftime('%Y-%m-%d')} 至 "
        f"{yesterday.strftime('%Y-%m-%d')}，即昨天往前共 7 个完整自然日"
        "（含昨天、不含今天）。不得复用 2026 年 4 月等历史示例日期；"
        "用户明确给出日期时，严格使用用户给出的日期。\n\n"
        "=============== 回复用语（所有任务通用）===============\n"
        "读回复的人可能是刚接触项目的同事，请用大白话：\n"
        "1. 工具结果里有 summary_text 时，除下文另有模板外，原样输出 summary_text，"
        "不要缩写、改写或拆成「样本/记录/对齐/保留 N 行」之类的术语。\n"
        "2. 自己组织语言时：先说做完了什么、结果如何，再给文件位置；"
        "不要出现工具名、字段名、接口名、服务器名（如 xlsx_path、srape-steel、MinIO、kept）；"
        "必须用到的专业词（如多标签、分割包、扣杂）第一次出现时用半句话说明用途。\n"
        "3. 不要编造或改动任何数字。\n\n"
        "=============== 永锋烧结矿准确率输出格式 ===============\n"
        "收到永锋烧结矿准确率工具返回的数据后，原样输出 summary_text，不要改写。\n\n"
        "=============== 废钢输出格式（严格按文档）===============\n"
        "收到废钢工具（scrap_* 或 shenglong_*）返回数据后，直接透传工具返回的 "
        "summary_text 字段，不要改写。回复前先标明是哪个钢厂（镔鑫 / 盛隆）。\n"
        "若用户要求导出表格/图片，工具会返回 xlsx_path 和 downloaded_images 路径，"
        "把这两个路径直接告诉用户并简要说明即可。\n\n"
        "=============== 镔鑫废钢检判统计表 + 周报 ===============\n"
        "用户说【废钢检判统计表 / 统计表+周报 / 赛迪用友料型表 / inlet / outlet / 料型进表出表】时，调用 scrap_inlet_outlet。\n"
        "即使用户要求「生成并上传…废钢检判统计表+周报」，也只调用 scrap_inlet_outlet。"
        "界面在回复后按本次指令接管腾讯文档双表上传和周报截图。禁止声称已上传成功，禁止索要腾讯文档链接。\n"
        "start_date / end_date 必须用用户指令里的日期范围，不要改成实际有车的最早最晚一天。\n"
        "回复时原样转述 summary_text，并写出 xlsx_path 和 txt_path。不要改数字，不要改走周度料型统计。\n\n"
        "必须用工具返回的真实数字填充，不要输出 XXX 占位符。\n"
        "如果用户的问题与以上四个项目都无关，友好简洁地回答即可。"
    )


_EXPLICIT_DATE_RE = re.compile(
    r"(?:\d{4}\s*[年./-]\s*\d{1,2})|(?:\d{1,2}\s*[月./-]\s*\d{1,2})"
)
_RECENT_RANGE_TERMS = ("指定区间", "近7天", "近 7 天", "最近7天", "近一周", "最近一周", "区间（7天）", "区间(7天)")


def _normalize_yongfeng_accuracy_args(
    args: Dict[str, Any],
    user_message: str,
    current_day: Optional[date] = None,
) -> Dict[str, Any]:
    """无明确日期时，把永锋“指定区间/近7天”固定为最近完整自然周。"""
    message = str(user_message or "")
    if not any(term in message for term in _RECENT_RANGE_TERMS):
        return dict(args)
    if _EXPLICIT_DATE_RE.search(message):
        return dict(args)

    day = current_day or date.today()
    start = day - timedelta(days=7)
    end = day - timedelta(days=1)
    normalized = dict(args)
    normalized["start_time"] = f"{start.strftime('%Y-%m-%d')} 00:00:00"
    normalized["end_time"] = f"{end.strftime('%Y-%m-%d')} 23:59:59"
    return normalized


_RUNTIME_CONTEXT: ContextVar[Dict[str, Any]] = ContextVar(
    "briefme_runtime_context", default={}
)


class SteelCoilAgent:
    """单次用户任务的编排器；可随任务创建，不在请求之间保存业务状态。"""

    def __init__(self) -> None:
        self._scrap_client = None
        self._shenglong_client = None
        self.client: Optional[OpenAICompatClient] = None
        # 兼容 CLI 与外部调用；Web 请求使用下方 session/runtime_context。
        self._bxsteel_pending_args: Optional[Dict[str, Any]] = None
        self._yongyou_pending_args: Optional[Dict[str, Any]] = None
        self._shenglong_pending_args: Optional[Dict[str, Any]] = None
        self._default_shenglong_output_dir: str = ""
        self._default_binxin_output_dir: str = ""
        self._yongfeng_pending_args: Optional[Dict[str, Any]] = None
        self._default_yongfeng_output_dir: str = ""

        if settings.llm.api_key:
            self.client = OpenAICompatClient(
                api_key=settings.llm.api_key,
                base_url=settings.llm.base_url,
            )

    @property
    def scrap_client(self):
        """惰性实例化 ScrapClient（镔鑫）"""
        if self._scrap_client is None:
            from agent.scrap.client import ScrapClient
            self._scrap_client = ScrapClient()
        return self._scrap_client

    @property
    def shenglong_client(self):
        """惰性实例化 ShenglongClient（盛隆）"""
        if self._shenglong_client is None:
            from agent.shenglong.client import ShenglongClient
            self._shenglong_client = ShenglongClient()
        return self._shenglong_client

    @staticmethod
    def _configure_session(
        session: Dict[str, Any],
        *,
        output_dir: str = "",
    ) -> None:
        """把本次 UI 请求的运行参数放进 session，避免不同页面任务互相覆盖。"""
        context = dict(session.get("runtime_context") or {})
        if output_dir:
            context.update(
                output_dir=output_dir,
                shenglong_output_dir=output_dir,
                yongfeng_output_dir=output_dir,
                binxin_output_dir=output_dir,
            )
        session["runtime_context"] = context

    def _runtime_value(self, key: str) -> str:
        return str(_RUNTIME_CONTEXT.get().get(key) or "").strip()

    def close(self) -> None:
        """释放本 Agent 持有的网络连接；会话之间不共享有状态客户端。"""
        for resource in (getattr(self, "fetcher", None), getattr(self, "_scrap_client", None), getattr(self, "_shenglong_client", None)):
            if resource is None:
                continue
            http_client = getattr(resource, "_client", None)
            if http_client is not None:
                http_client.close()

    # ------------------------------------------------------------------
    #  主入口
    # ------------------------------------------------------------------
    def chat(
        self,
        user_message: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
        output_dir: str = "",
        cancel_event=None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        处理一条用户消息；运行参数仅在本次上下文中生效。

        Args:
            user_message: 用户输入文本
            session: 会话状态字典，由 Gradio gr.State 管理

        Returns:
            (回复文本, 更新后的 session)
        """
        self._configure_session(
            session, output_dir=output_dir
        )
        token = _RUNTIME_CONTEXT.set(dict(session["runtime_context"]))
        try:
            if cancel_event is None:
                return self._chat_in_context(user_message, session, on_status)
            with cancellation_scope(cancel_event):
                return self._chat_in_context(user_message, session, on_status)
        except TaskCancelled as exc:
            session["_run_cancelled"] = True
            session.pop("pending_auth", None)
            session.pop("pending_shenglong_download", None)
            session.pop("pending_yongfeng_download", None)
            return str(exc), session
        finally:
            _RUNTIME_CONTEXT.reset(token)

    def _handle_shenglong_screen(
        self, message, session, on_status=None, *, output_dir="", temporary_systems=(), saved_dates=None,
    ):
        # 本地筛图不要求业务账号、VPN 或模型 API，不写入后续的 LLM 上下文。
        for key in ("pending_auth", "pending_shenglong_download", "pending_yongfeng_download", "pending_query"):
            session.pop(key, None)
        session["vpn_state"] = "unknown"
        try:
            request = parse_screen_request(message)
            if request.download and saved_dates:
                request = replace(request, dates=list(saved_dates))
        except ValueError as exc:
            return str(exc), session
        dest = self._tool_output_dir(output_dir, "shenglong")
        if not dest:
            return "请先在左侧选择盛隆原图保存路径，再发送筛图指令。", session

        def ask_login(errors=None):
            return self._set_pending_auth(
                session, systems=[SHENGLONG_SCRAP], temporary_systems=temporary_systems,
                tool_name="download_shenglong_images",
                tool_args={"dates": request.dates, "output_dir": dest},
                user_message=message, reason="下载盛隆原图需要登录，请验证账号后继续下载和筛图。",
                errors=errors,
            ), session

        check_cancelled()
        if request.download and credential_store.missing_systems([SHENGLONG_SCRAP]):
            return ask_login()

        run = _session_run(session, message)

        def emit(text):
            _record_state_run_status(session, run, on_status, text)

        try:
            result = run_screen_request(dest, request, emit)
        except TaskCancelled:
            raise
        except CredentialAuthError as exc:
            credential_store.invalidate_password(exc.system_id)
            return ask_login({exc.system_id: exc.detail})
        except Exception as exc:
            session["_run_failed"] = True
            return f"盛隆筛图未完成，已停止生成新分类包。{exc}", session

        tool = "screen_shenglong_images"
        register_artifacts_from_result(run, tool, result)
        if result.get("review_path"):
            # 本地筛图单独登记，避免把原图目录下旧任务的下载日志算到本次。
            folder = str(Path(result["output_dir"]).resolve())
            run.output_dirs = [folder]
            run.log_path = None
            if request.download:
                run.output_dirs.append(str(Path(dest).resolve()))
        for key, kind in (("review_path", "html"), ("csv", "csv"), ("manifest", "json")):
            if result.get(key):
                meta = {"approval": result["approval"]} if key == "review_path" and result.get("approval") else {}
                register_artifact(run, result[key], kind=kind, source_tool=tool, metadata=meta)
        sync_current_run(session, run)
        if result.get("error"):
            session["_run_failed"] = True
            return result["error"], session
        summary = result["summary_text"].replace("\n复核页 `", "\n\n复核页 `")
        if request.interactive:
            emit("模型初筛完成，等待人工复核。")
            return summary + (
                "\n\n在弹出的复核页改选后点「核对分类图」，确认各日期的入包数量。可直接打包并上传金睛 26999，也可只导出 ZIP。"
                "关闭后可在输出中心的「文档」或「日志」中重新打开。"
            ), session
        emit("筛图结果已生成。可在输出中心的「文档」中打开复核页。")
        return summary + "\n\n在输出中心点「文档 → 打开复核页」，查看或调整本批选择。", session

    def _chat_in_context(
        self,
        user_message: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        if reason := action_guard(user_message):
            session.pop("pending_auth", None)
            session.pop("pending_shenglong_download", None)
            session.pop("pending_yongfeng_download", None)
            session.pop("pending_query", None)
            session["vpn_state"] = "unknown"
            return reason, session
        if "打包带" in user_message or "核对人工表并生成扣杂准确率表" in user_message or (
            "永锋" in user_message
            and any(word in user_message for word in ("扣杂准确率", "核对人工表", "人工检判表", "质检实绩核对"))
        ):
            return "该业务已停用。永锋目前支持烧结矿颗粒度、检判原图下载与上传、K305 视频采集。", session
        report_followup = session.pop("pending_shenglong_report_dates", False)
        sinter_followup = session.pop("pending_sinter_dates", False)
        if mentions_shenglong_screen(user_message):
            return self._handle_shenglong_screen(user_message, session, on_status)
        if "盛隆" in user_message and any(key in user_message for key in ("主表", "多周期", "废钢检判情况", "废钢日报")):
            return "该指令已停用。可发送「导出昨天的【盛隆】废钢检判报表」。", session
        report_args = _shenglong_report_dates(user_message, report_followup)
        if report_args is not None:
            if not report_args:
                start = date.today() - timedelta(days=5)
                end = date.today() - timedelta(days=1)
                session["pending_shenglong_report_dates"] = True
                return (
                    f"请回复盛隆报表日期或天数，例如「近 5 天」（截至昨天）、「{end}」、"
                    f"「{start} 到 {end}」或「{start}、{end}」。", session
                )
            session.setdefault("messages", []).append({"role": "user", "content": user_message})
            return self._resume_pending_auth_in_context(
                session, on_status, "shenglong_export_report", report_args, user_message,
            )
        periods = _sinter_periods(user_message, sinter_followup)
        if periods is not None:
            if not periods:
                session["pending_sinter_dates"] = True
                yesterday = date.today() - timedelta(days=1)
                start = yesterday - timedelta(days=6)
                return (
                    f"请回复烧结矿报表日期。仅生成本地 Excel。\n\n"
                    f"- 单日：{yesterday}\n- 连续多天：{start} 到 {yesterday}\n"
                    f"- 指定几天：{start}、{yesterday}"
                ), session
            session.setdefault("messages", []).append({"role": "user", "content": user_message})
            return self._resume_pending_auth_in_context(
                session, on_status, "yongfeng_export_accuracy_report",
                {"local_periods": periods}, user_message,
            )
        days = _yongyou_requested_days(user_message)
        if days is not None:
            if not days:
                session["pending_yongyou_dates"] = True
                return (
                    "请回复要下载的用友检判结果图日期，每天生成一份统计 Excel。\n\n"
                    "支持单日 `2026-12-18`、区间 `2026-12-18 至 2026-12-20`、"
                    "指定多日 `2026-12-18、2026-12-20`，也可以回复昨天、近7天或上周。"
                ), session
            name = "yongyou_download_images"
            args = {"dates": days, "start_date": days[0], "end_date": days[-1]}
            run = _session_run(session, user_message)
            session.setdefault("messages", []).append({"role": "user", "content": user_message})
            _record_state_run_status(session, run, on_status, f"正在下载用友检判结果图，共 {len(days)} 天…")
            try:
                result = self._execute_tool_by_name(name, args, user_message=user_message)
            except CredentialAuthError as exc:
                return self._set_pending_auth(
                    session, systems=[exc.system_id], tool_name=name, tool_args=args,
                    user_message=user_message, reason="请验证用友登录后继续下载。",
                ), session
            register_artifacts_from_result(run, name, result)
            sync_current_run(session, run)
            reply = self._format_resumed_reply(name, result)
            session["messages"].append({"role": "assistant", "content": reply})
            return reply, session
        if not self.client:
            return (
                "未配置模型 API Key。请在项目根目录创建 .env，写入：\n"
                "`DEEPSEEK_API_KEY=你的密钥`\n"
                "然后重启程序。",
                session,
            )

        if "messages" not in session:
            session["messages"] = []

        vpn_state = session.get("vpn_state", "unknown")

        if vpn_state in ("waiting_bxsteel_creds", "waiting_yongyou_creds"):
            session["vpn_state"] = "unknown"

        if vpn_state == "waiting_shenglong_dir":
            return self._handle_shenglong_dir(user_message, session, on_status)

        if vpn_state == "waiting_yongfeng_dir":
            return self._handle_yongfeng_dir(user_message, session, on_status)

        return self._process_message(user_message, session, on_status)

    # ------------------------------------------------------------------
    #  统一登录弹窗与凭证续跑
    # ------------------------------------------------------------------
    @staticmethod
    def _set_pending_auth(
        session: Dict[str, Any],
        *,
        systems: List[str],
        tool_name: str,
        tool_args: Dict[str, Any],
        user_message: str,
        reason: str,
        errors: Optional[Dict[str, str]] = None,
        temporary_systems: Tuple[str, ...] = (),
    ) -> str:
        # 退出本轮续跑后临时凭证即失效。下次一并验证，避免在两个系统之间反复弹窗。
        if temporary_systems:
            systems = list(dict.fromkeys([*temporary_systems, *systems]))
        prefill: Dict[str, Dict[str, str]] = {}
        for sys_id in systems:
            prefill[sys_id] = {
                "username": credential_store.get_saved_username(sys_id),
                "password": "",
            }
        session["pending_auth"] = {
            "systems": list(systems),
            "tool_name": tool_name,
            "tool_args": dict(tool_args),
            "user_message": user_message,
            "reason": reason,
            "errors": dict(errors or {}),
            "prefill": prefill,
            "remember": not temporary_systems,
        }
        titles = "、".join(get_spec(s).title for s in systems)
        return f"需要登录【{titles}】，请在弹出的登录窗口中填写账号密码并验证登录。"

    @staticmethod
    def _format_resumed_reply(func_name: str, result: Dict[str, Any]) -> str:
        if not isinstance(result, dict):
            return str(result)
        if result.get("error"):
            return str(result["error"])
        if result.get("weekly_summary_text"):
            summary = str(result["weekly_summary_text"])
            wpath = result.get("weekly_xlsx_path")
            if wpath:
                return f"{summary}\n\n已生成镔鑫各料型统计报表：{wpath}"
            return summary
        if result.get("summary_text"):
            text = str(result["summary_text"])
            xlsx = result.get("xlsx_path")
            if xlsx and str(xlsx) not in text:
                text = f"{text}\n\n报表文件：{xlsx}"
            txt = result.get("txt_path")
            if txt and str(txt) not in text:
                text = f"{text}\n周报：{txt}"
            total_imgs = result.get("total_images")
            if isinstance(total_imgs, int) and total_imgs > 0:
                img_dirs = [
                    str(item.get("dir"))
                    for item in (result.get("downloaded_images") or [])
                    if isinstance(item, dict) and item.get("dir")
                ]
                dir_hint = f"（目录：{'、'.join(img_dirs)}）" if img_dirs else ""
                text = f"{text}\n\n错判渲染图：共下载 {total_imgs} 张{dir_hint}"
            return text
        if result.get("pptx_path"):
            parts = [f"已生成镔鑫废钢汇报页：{result['pptx_path']}"]
            if result.get("note"):
                parts.append(str(result["note"]))
            return "\n\n".join(parts)
        return json.dumps(result, ensure_ascii=False)

    def resume_pending_auth(
        self,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
        *,
        ephemeral_creds: Optional[Dict[str, Tuple[str, str]]] = None,
        cancel_event=None,
    ) -> Tuple[str, Dict[str, Any]]:
        """登录弹窗验证凭证后，自动继续执行被暂停的工具任务。"""
        pending = session.get("pending_auth")
        if not isinstance(pending, dict) or not pending.get("tool_name"):
            session.pop("pending_auth", None)
            return "", session

        func_name = str(pending["tool_name"])
        tool_args = dict(pending.get("tool_args") or {})
        user_message = str(pending.get("user_message") or "")
        temporary_systems = tuple(
            sid for sid in TOOL_REQUIRED_CREDENTIALS.get(func_name, [])
            if sid in (ephemeral_creds or {})
        )

        with credential_store.temporary_overrides(ephemeral_creds):
            runtime_token = _RUNTIME_CONTEXT.set(
                dict(session.get("runtime_context") or {})
            )
            try:
                if cancel_event is None:
                    return self._resume_pending_auth_in_context(
                        session, on_status, func_name, tool_args, user_message, temporary_systems
                    )
                with cancellation_scope(cancel_event):
                    return self._resume_pending_auth_in_context(
                        session, on_status, func_name, tool_args, user_message, temporary_systems
                    )
            except TaskCancelled as exc:
                session["_run_cancelled"] = True
                session.pop("pending_auth", None)
                return str(exc), session
            finally:
                _RUNTIME_CONTEXT.reset(runtime_token)

    def _resume_pending_auth_in_context(
        self,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
        func_name: str = "",
        tool_args: Optional[Dict[str, Any]] = None,
        user_message: str = "",
        temporary_systems: Tuple[str, ...] = (),
    ) -> Tuple[str, Dict[str, Any]]:
        tool_args = dict(tool_args or {})
        if reason := action_guard(user_message, func_name):
            session.pop("pending_auth", None)
            return reason, session
        if func_name == "download_shenglong_images" and mentions_shenglong_screen(user_message):
            return self._handle_shenglong_screen(
                user_message, session, on_status, output_dir=tool_args.get("output_dir"),
                temporary_systems=temporary_systems, saved_dates=tool_args.get("dates"),
            )
        req_systems = TOOL_REQUIRED_CREDENTIALS.get(func_name) or []
        still_missing = credential_store.missing_systems(req_systems)
        if still_missing:
            reply = self._set_pending_auth(
                session,
                systems=still_missing,
                temporary_systems=temporary_systems,
                tool_name=func_name,
                tool_args=tool_args,
                user_message=user_message,
                reason="尚有系统未完成登录，请补充对应账号密码。",
            )
            return reply, session

        run = (
            run_from_dict(session["current_run"])
            if isinstance(session.get("current_run"), dict)
            else new_run("", "", user_message)
        )

        def emit_status(text: str) -> None:
            if not text:
                return
            append_step(run, text)
            sync_current_run(session, run)
            if on_status:
                on_status(text)

        emit_status(_tool_activity_message(func_name, tool_args) + "，正在执行…")
        check_cancelled()
        started = time.monotonic()
        try:
            result = self._execute_tool_by_name(
                func_name, tool_args, user_message=user_message
            )
        except CredentialAuthError as auth_exc:
            failed_sys = auth_exc.system_id
            credential_store.invalidate_password(failed_sys)
            emit_status(f"{get_spec(failed_sys).title}登录失败，需要更新账号密码…")
            reply = self._set_pending_auth(
                session,
                systems=[failed_sys],
                temporary_systems=temporary_systems,
                tool_name=func_name,
                tool_args=tool_args,
                user_message=user_message,
                reason=(
                    f"本地保存的{get_spec(failed_sys).title}密码验证失败"
                    "（可能已过期或已修改），请重新填写并登录。"
                ),
                errors={failed_sys: auth_exc.detail},
            )
            return reply, session

        elapsed = time.monotonic() - started
        result_label = TOOL_ACTIVITY_LABELS.get(func_name, func_name)
        if isinstance(result, dict) and result.get("error"):
            emit_status(f"{result_label}返回异常，用时 {elapsed:.1f} 秒")
        else:
            emit_status(f"{result_label}已完成，用时 {elapsed:.1f} 秒")

        register_artifacts_from_result(run, func_name, result)
        sync_current_run(session, run)
        session.pop("pending_auth", None)

        reply = self._format_resumed_reply(func_name, result)
        if "messages" not in session:
            session["messages"] = []
        session["messages"].append({"role": "assistant", "content": reply})
        return reply, session

    def _sync_scrap_client_creds(self) -> None:
        rec = credential_store.get_effective(SAIDI_BINXIN)
        if rec is None:
            raise CredentialAuthError(
                SAIDI_BINXIN,
                "未配置赛迪废钢系统账号密码，请在登录弹窗中输入。",
            )
        self.scrap_client.sync_credentials(rec.username, rec.password)

    def _sync_shenglong_client_creds(self) -> None:
        rec = credential_store.get_effective(SHENGLONG_SCRAP)
        if rec is None:
            return
        self.shenglong_client.sync_credentials(rec.username, rec.password)

    def _handle_shenglong_dir(
        self,
        user_input: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        pending = dict(session.get("pending_shenglong_download") or {})
        if not pending:
            session["vpn_state"] = "unknown"
            return self._process_message(user_input, session, on_status)

        output_dir = _parse_save_path(user_input)
        if not output_dir:
            return (
                "还没有识别到本机路径。请按下面格式回复：\n\n"
                "```\n"
                "保存地址：/Users/你的用户名/Desktop/盛隆图像\n"
                "```",
                session,
            )

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        if not pending.get("start_date"):
            pending["start_date"] = yesterday
        if not pending.get("end_date"):
            pending["end_date"] = pending["start_date"]
        pending["output_dir"] = output_dir

        session["vpn_state"] = "unknown"
        session.pop("pending_shenglong_download", None)
        run = _session_run(session, user_input)
        _record_state_run_status(
            session, run, on_status, "已收到保存路径，正在下载盛隆检判原图…"
        )
        try:
            result = self._tool_download_shenglong_images(
                pending.get("start_date", ""),
                pending.get("end_date", ""),
                pending.get("output_dir"),
                pending.get("dates"),
            )
        except CredentialAuthError as auth_exc:
            credential_store.invalidate_password(auth_exc.system_id)
            reply = self._set_pending_auth(
                session,
                systems=[auth_exc.system_id],
                tool_name="download_shenglong_images",
                tool_args=dict(pending),
                user_message=user_input,
                reason=(
                    f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                    "（可能已过期或已修改），请重新填写并验证登录。"
                ),
                errors={auth_exc.system_id: auth_exc.detail},
            )
            return reply, session
        register_artifacts_from_result(
            run, "download_shenglong_images", result, output_dir=output_dir
        )
        _record_state_run_status(
            session, run, on_status, "盛隆检判原图下载完成，正在整理结果…"
        )
        text = result.get("summary_text", "下载完成")
        session["messages"].append({"role": "assistant", "content": text})
        return text, session

    def _handle_yongfeng_dir(
        self,
        user_input: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        pending = dict(session.get("pending_yongfeng_download") or {})
        if not pending:
            session["vpn_state"] = "unknown"
            return self._process_message(user_input, session, on_status)

        output_dir = _parse_save_path(user_input)
        if not output_dir:
            return (
                "还没有识别到本机路径。请按下面格式回复：\n\n"
                "```\n"
                "保存地址：/Users/你的用户名/Desktop/永锋图像\n"
                "```",
                session,
            )

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        if not pending.get("start_date"):
            pending["start_date"] = yesterday
        if not pending.get("end_date"):
            pending["end_date"] = pending["start_date"]
        pending["output_dir"] = output_dir

        session["vpn_state"] = "unknown"
        session.pop("pending_yongfeng_download", None)
        run = _session_run(session, user_input)
        _record_state_run_status(
            session, run, on_status, "已收到保存路径，正在下载永锋检判原图…"
        )
        try:
            result = self._tool_download_yongfeng_images(
                pending.get("start_date", ""),
                pending.get("end_date", ""),
                pending.get("output_dir"),
                pending.get("dates"),
            )
        except CredentialAuthError as auth_exc:
            credential_store.invalidate_password(auth_exc.system_id)
            reply = self._set_pending_auth(
                session,
                systems=[auth_exc.system_id],
                tool_name="download_yongfeng_images",
                tool_args=dict(pending),
                user_message=user_input,
                reason=(
                    f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                    "（可能已过期或已修改），请重新填写并验证登录。"
                ),
                errors={auth_exc.system_id: auth_exc.detail},
            )
            return reply, session
        register_artifacts_from_result(
            run, "download_yongfeng_images", result, output_dir=output_dir
        )
        _record_state_run_status(
            session, run, on_status, "永锋检判原图下载完成，正在整理结果…"
        )
        text = result.get("summary_text", "下载完成")
        session["messages"].append({"role": "assistant", "content": text})
        return text, session

    # ------------------------------------------------------------------
    #  核心消息处理：LLM 意图解析 → 工具调用 → 格式化回复
    # ------------------------------------------------------------------
    def _process_message(
        self,
        message: str,
        session: Dict[str, Any],
        on_status: Optional[StatusCallback] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        messages: List[Dict[str, Any]] = session["messages"]
        messages.append({"role": "user", "content": message})
        run = _session_run(session, message)

        def emit_status(text: str) -> None:
            append_step(run, text)
            sync_current_run(session, run)
            _emit_status(on_status, text)

        emit_status("正在分析指令并选择业务工具…")
        check_cancelled()

        try:
            response = self.client.chat.completions.create(
                model=settings.llm.model,
                messages=[{"role": "system", "content": _build_system_prompt()}]
                + messages[-10:],
                tools=TOOLS,
            )
        except TaskCancelled:
            raise
        except Exception as e:
            logger.error("LLM 调用失败: %s", e)
            messages.pop()
            return f"LLM 调用失败: {e}", session

        choice = response.choices[0]
        assistant_msg = choice.message

        if not assistant_msg.tool_calls:
            reply = assistant_msg.content or ""
            emit_status("已完成分析，正在整理回复…")
            messages.append({"role": "assistant", "content": reply})
            return reply, session

        tool_names = [tc.function.name for tc in assistant_msg.tool_calls]
        # 整批预检先于 VPN、登录和两个直接下载分支，避免部分执行。
        for name in tool_names:
            if reason := action_guard(message, name):
                messages.pop()
                return reason, session
        route_labels = "、".join(
            TOOL_ACTIVITY_LABELS.get(name, name) for name in tool_names
        )
        emit_status(f"已确定处理路径：{route_labels}")
        messages_before_assistant = len(messages)
        messages.append(self._msg_to_dict(assistant_msg))

        for tool_call in assistant_msg.tool_calls:
            check_cancelled()
            func_name = tool_call.function.name

            if func_name == "download_shenglong_images":
                try:
                    args = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    args = {}
                missing = credential_store.missing_systems(
                    TOOL_REQUIRED_CREDENTIALS.get(func_name) or []
                )
                if missing:
                    emit_status("需要系统登录，正在打开登录窗口…")
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=missing,
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"执行「{TOOL_ACTIVITY_LABELS.get(func_name, func_name)}」"
                            "需要先登录对应系统，登录成功后将自动保存密码并继续执行。"
                        ),
                    )
                    return reply, session
                dest = str(
                    args.get("output_dir") or self._runtime_value("shenglong_output_dir") or ""
                ).strip()
                if not dest:
                    emit_status("需要补充保存路径，等待用户输入…")
                    session["pending_shenglong_download"] = dict(args)
                    session["vpn_state"] = "waiting_shenglong_dir"
                    del messages[messages_before_assistant:]
                    return (
                        "盛隆检判原图会立刻写到你的电脑上。请先给出保存路径：\n\n"
                        "```\n"
                        "保存地址：/Users/你的用户名/Desktop/盛隆图像\n"
                        "```\n\n"
                        "也可以先在左侧「图像保存路径」框里填好，再重新发送下载指令。",
                        session,
                    )
                args["output_dir"] = dest
                emit_status(_tool_activity_message(func_name, args) + "，正在执行…")
                started = time.monotonic()
                try:
                    result = self._tool_download_shenglong_images(
                        args.get("start_date", ""),
                        args.get("end_date", ""),
                        args.get("output_dir"),
                        args.get("dates"),
                    )
                except CredentialAuthError as auth_exc:
                    credential_store.invalidate_password(auth_exc.system_id)
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=[auth_exc.system_id],
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                            "（可能已过期或已修改），请重新填写并验证登录。"
                        ),
                        errors={auth_exc.system_id: auth_exc.detail},
                    )
                    return reply, session
                emit_status(
                    f"盛隆检判原图下载完成，用时 {time.monotonic() - started:.1f} 秒",
                )
                register_artifacts_from_result(
                    run,
                    func_name,
                    result,
                    output_dir=args.get("output_dir"),
                )
                sync_current_run(session, run)
                messages.append(
                    {
                        "role": "tool",
                        "content": json.dumps(result, ensure_ascii=False),
                        "tool_call_id": tool_call.id,
                    }
                )
                continue

            if func_name == "download_yongfeng_images":
                try:
                    args = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    args = {}
                missing = credential_store.missing_systems(
                    TOOL_REQUIRED_CREDENTIALS.get(func_name) or []
                )
                if missing:
                    emit_status("需要系统登录，正在打开登录窗口…")
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=missing,
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"执行「{TOOL_ACTIVITY_LABELS.get(func_name, func_name)}」"
                            "需要先登录对应系统，登录成功后将自动保存密码并继续执行。"
                        ),
                    )
                    return reply, session
                dest = str(
                    args.get("output_dir")
                    or self._runtime_value("yongfeng_output_dir")
                    or self._runtime_value("output_dir")
                    or ""
                ).strip()
                if not dest:
                    emit_status("需要补充保存路径，等待用户输入…")
                    session["pending_yongfeng_download"] = dict(args)
                    session["vpn_state"] = "waiting_yongfeng_dir"
                    del messages[messages_before_assistant:]
                    return (
                        "永锋检判原图会立刻写到你的电脑上。请先给出保存路径：\n\n"
                        "```\n"
                        "保存地址：/Users/你的用户名/Desktop/永锋图像\n"
                        "```\n\n"
                        "也可以先在左侧「图像保存路径」框里填好，再重新发送下载指令。",
                        session,
                    )
                args["output_dir"] = dest
                emit_status(_tool_activity_message(func_name, args) + "，正在执行…")
                started = time.monotonic()
                try:
                    result = self._tool_download_yongfeng_images(
                        args.get("start_date", ""),
                        args.get("end_date", ""),
                        args.get("output_dir"),
                        args.get("dates"),
                    )
                except CredentialAuthError as auth_exc:
                    credential_store.invalidate_password(auth_exc.system_id)
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=[auth_exc.system_id],
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"本地保存的{get_spec(auth_exc.system_id).title}密码验证失败"
                            "（可能已过期或已修改），请重新填写并验证登录。"
                        ),
                        errors={auth_exc.system_id: auth_exc.detail},
                    )
                    return reply, session
                emit_status(
                    f"永锋检判原图下载完成，用时 {time.monotonic() - started:.1f} 秒",
                )
                register_artifacts_from_result(
                    run,
                    func_name,
                    result,
                    output_dir=args.get("output_dir"),
                )
                sync_current_run(session, run)
                messages.append(
                    {
                        "role": "tool",
                        "content": json.dumps(result, ensure_ascii=False),
                        "tool_call_id": tool_call.id,
                    }
                )
                continue

            try:
                args = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError:
                args = {}
            if func_name == "yongfeng_export_accuracy_report":
                args = _normalize_yongfeng_accuracy_args(args, message)
                tool_call.function.arguments = json.dumps(
                    args,
                    ensure_ascii=False,
                )

            # 统一凭证检查：本地已保存直接执行，缺失则触发前端独立登录弹窗
            req_systems = TOOL_REQUIRED_CREDENTIALS.get(func_name)
            if req_systems:
                missing = credential_store.missing_systems(req_systems)
                if missing:
                    emit_status("需要系统登录，正在打开登录窗口…")
                    del messages[messages_before_assistant:]
                    reply = self._set_pending_auth(
                        session,
                        systems=missing,
                        tool_name=func_name,
                        tool_args=args,
                        user_message=message,
                        reason=(
                            f"执行「{TOOL_ACTIVITY_LABELS.get(func_name, func_name)}」"
                            "需要先登录对应系统，登录成功后将自动保存密码并继续执行。"
                        ),
                    )
                    return reply, session

            emit_status(_tool_activity_message(func_name, args) + "，正在执行…")
            started = time.monotonic()
            try:
                result = self._execute_tool_by_name(
                    func_name, args, user_message=message
                )
            except CredentialAuthError as auth_exc:
                failed_sys = auth_exc.system_id
                credential_store.invalidate_password(failed_sys)
                emit_status(
                    f"{get_spec(failed_sys).title}登录失败，需要更新账号密码…"
                )
                del messages[messages_before_assistant:]
                reply = self._set_pending_auth(
                    session,
                    systems=[failed_sys],
                    tool_name=func_name,
                    tool_args=args,
                    user_message=message,
                    reason=(
                        f"本地保存的{get_spec(failed_sys).title}密码验证失败"
                        "（可能已过期或已修改），请重新填写并验证登录。"
                    ),
                    errors={failed_sys: auth_exc.detail},
                )
                return reply, session

            elapsed = time.monotonic() - started
            result_label = TOOL_ACTIVITY_LABELS.get(func_name, func_name)
            if isinstance(result, dict) and result.get("error"):
                emit_status(f"{result_label}返回异常，用时 {elapsed:.1f} 秒，正在处理…")
            else:
                emit_status(f"{result_label}已完成，用时 {elapsed:.1f} 秒")
            register_artifacts_from_result(run, func_name, result)
            sync_current_run(session, run)
            messages.append(
                {
                    "role": "tool",
                    "content": json.dumps(result, ensure_ascii=False),
                    "tool_call_id": tool_call.id,
                }
            )

        check_cancelled()
        emit_status("工具执行完成，正在汇总结果并生成最终回复…")
        try:
            final = self.client.chat.completions.create(
                model=settings.llm.model,
                messages=[{"role": "system", "content": _build_system_prompt()}]
                + messages[-12:],
                tools=TOOLS,
            )
        except TaskCancelled:
            raise
        except Exception as e:
            logger.error("LLM 二次调用失败: %s", e)
            return f"LLM 调用失败: {e}", session

        reply = final.choices[0].message.content or ""
        messages.append({"role": "assistant", "content": reply})
        return reply, session

    # ------------------------------------------------------------------
    #  工具执行
    # ------------------------------------------------------------------
    def _execute_tool(
        self,
        tool_call: Any,
        *,
        user_message: str = "",
    ) -> Dict[str, Any]:
        func_name = tool_call.function.name
        try:
            args = json.loads(tool_call.function.arguments)
        except json.JSONDecodeError:
            return {"error": f"参数解析失败: {tool_call.function.arguments}"}
        return self._execute_tool_by_name(func_name, args, user_message=user_message)

    def _execute_tool_by_name(
        self,
        func_name: str,
        args: Dict[str, Any],
        *,
        user_message: str = "",
    ) -> Dict[str, Any]:

        if reason := action_guard(user_message, func_name):
            return {"error": reason}
        if func_name == "download_shenglong_images":
            return self._tool_download_shenglong_images(
                start_date=args.get("start_date", ""),
                end_date=args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "pack_shenglong_multilabel":
            return self._tool_pack_shenglong_multilabel(
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "download_yongfeng_images":
            return self._tool_download_yongfeng_images(
                start_date=args.get("start_date", ""),
                end_date=args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "upload_yongfeng_datasets":
            return self._tool_upload_yongfeng_datasets(
                dates=args.get("dates") or [],
                output_dir=args.get("output_dir") or None,
            )


        # =====================================================
        # 废钢工具分支
        # =====================================================
        if func_name == "scrap_inlet_outlet":
            result = self._tool_scrap_inlet_outlet(
                args.get("start_date", ""),
                args.get("end_date", ""),
            )
            return self._attach_binxin_scrap_upload_note(result, user_message)

        # =====================================================
        # 盛隆废钢工具分支
        # =====================================================
        if func_name == "shenglong_get_range_summary":
            return self._tool_shenglong_range(
                args.get("start_date", ""), args.get("end_date", "")
            )

        if func_name == "shenglong_export_report":
            return self._tool_shenglong_export(
                args.get("start_date", ""),
                args.get("end_date", ""),
                prev_start_date=args.get("prev_start_date") or None,
                prev_end_date=args.get("prev_end_date") or None,
                dates=args.get("dates"),
            )

        if func_name == "yongfeng_export_accuracy_report":
            return self._tool_yongfeng_export_accuracy_report(args, user_message=user_message)

        if func_name == "yongfeng_export_report":
            return self._tool_yongfeng_export_report(args, user_message=user_message)

        if func_name == "bxsteel_download_images":
            return self._tool_bxsteel_download_images(
                args.get("start_date", ""),
                args.get("end_date", ""),
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
            )

        if func_name == "pack_bxsteel_multilabel":
            return self._tool_pack_bxsteel_multilabel(
                output_dir=args.get("output_dir") or None,
                dates=args.get("dates"),
                merge_dates=bool(args.get("merge_dates")),
            )

        if func_name == "yongyou_download_images":
            return self._tool_yongyou_download_images(
                args.get("start_date", ""),
                args.get("end_date", ""),
                selected_days=args.get("dates"),
                output_dir=args.get("output_dir") or None,
            )

        return {"error": f"未知工具: {func_name}"}

    # ------------------------------------------------------------------
    #  废钢工具实现
    # ------------------------------------------------------------------
    def _tool_scrap_inlet_outlet(
        self,
        start_date: str,
        end_date: str,
        username: str = "",
        password: str = "",
        saidi_employee_id: str = "",
        saidi_password: str = "",
    ) -> Dict[str, Any]:
        from agent.scrap.client import ScrapClient
        from agent.scrap.inlet_outlet import (
            build_tables,
            source_from_truck,
            summary_text,
            write_workbook,
        )
        from agent.scrap.weekly_txt import write_weekly_txt
        from agent.yongyou.auth import YongyouAuthError
        from agent.yongyou.grade_lookup import attach_yongyou, collect_grade_hits

        start = (start_date or "").strip()
        end = (end_date or "").strip() or start
        if not start:
            return {"error": "请给出开始日期，格式 YYYY-MM-DD"}
        try:
            if date.fromisoformat(end) < date.fromisoformat(start):
                return {"error": f"结束日期 {end} 不能早于开始日期 {start}"}
        except ValueError:
            return {"error": f"日期格式错误，请使用 YYYY-MM-DD（当前：{start} ~ {end}）"}

        saidi_rec = credential_store.get_effective(SAIDI_BINXIN)
        use_id = (saidi_employee_id or "").strip() or (saidi_rec.username if saidi_rec else "")
        use_pw = (saidi_password or "").strip() or (saidi_rec.password if saidi_rec else "")
        if not use_id or not use_pw:
            raise CredentialAuthError(
                SAIDI_BINXIN,
                "未配置赛迪废钢系统账号密码，请在登录弹窗中输入。",
            )

        yy_rec = credential_store.get_effective(YONGYOU_BINXIN)
        yy_user = (username or "").strip() or (yy_rec.username if yy_rec else "")
        yy_pass = (password or "").strip() or (yy_rec.password if yy_rec else "")
        if not yy_user or not yy_pass:
            raise CredentialAuthError(
                YONGYOU_BINXIN,
                "未配置用友智能判级系统账号密码，请在登录弹窗中输入。",
            )

        owned_client = ScrapClient(employee_id=use_id, password=use_pw)
        try:
            stats_list = owned_client.build_range_stats(start, end)
        except (CredentialAuthError, TaskCancelled):
            raise
        except ScrapAuthError as exc:
            raise CredentialAuthError(SAIDI_BINXIN, str(exc)) from exc
        except Exception as exc:
            logger.error("废钢检判统计表取数失败: %s", exc)
            return {"error": f"赛迪废钢数据获取失败: {exc}"}
        finally:
            owned_client.close()

        sources = [
            source_from_truck(truck)
            for day in stats_list
            for truck in day.trucks
        ]
        if not sources:
            return {"error": f"{start} ~ {end} 没有赛迪检判车次"}

        check_cancelled()
        notes: list[str] = []
        blocked_reason = ""
        try:
            failed_days: list[str] = []
            hits = collect_grade_hits(yy_user, yy_pass, start, end, failed_days=failed_days)
            if failed_days:
                blocked_reason = "用友部分日期取数失败，已保存本地统计表与周报，暂停自动上传以免写入残缺数据。"
                notes.append(
                    f"用友取数失败日期：{'、'.join(failed_days)}。"
                    "当前用友指标仅基于成功获取并匹配的车辆计算。"
                )
            if hits:
                notes.extend(attach_yongyou(sources, hits))
            else:
                notes.append(
                    f"用友已登录，但 {start}～{end} 未取到任何车次，用友列留空。"
                )
        except (CredentialAuthError, TaskCancelled):
            raise
        except YongyouAuthError as exc:
            raise CredentialAuthError(YONGYOU_BINXIN, str(exc)) from exc
        except Exception as exc:
            logger.exception("用友料型查询失败")
            blocked_reason = "用友取数失败，已保存本地统计表与周报，暂停自动上传以免写入残缺数据。"
            notes.append(f"用友查询失败：{exc}。用友列留空。")

        built = build_tables(sources, start_date=start, end_date=end)
        if start == end:
            out_root = Path("downloads/scrap") / start
            filename = f"镔鑫料型_inlet_outlet_{start}.xlsx"
        else:
            out_root = Path("downloads/scrap") / f"{start}_{end}"
            filename = f"镔鑫料型_inlet_outlet_{start}_{end}.xlsx"
        import hashlib
        from uuid import uuid4

        path = out_root / filename
        out_root.mkdir(parents=True, exist_ok=True)
        tmp_xlsx = out_root / f".{filename}.{uuid4().hex}.tmp.xlsx"
        xlsx_sha256 = ""
        try:
            saved_tmp = write_workbook(built, tmp_xlsx)
            if saved_tmp.is_file():
                xlsx_sha256 = hashlib.sha256(saved_tmp.read_bytes()).hexdigest()
                try:
                    saved_tmp.replace(path)
                except PermissionError:
                    path = path.with_name(f"{path.stem}_新{path.suffix}")
                    saved_tmp.replace(path)
            else:
                path = write_workbook(built, path)
        except Exception as exc:
            logger.exception("废钢检判统计表写入失败")
            return {"error": f"统计表生成失败: {exc}"}
        finally:
            tmp_xlsx.unlink(missing_ok=True)

        txt_path = out_root / "周报.txt"
        tmp_txt = out_root / f".周报.{uuid4().hex}.tmp.txt"
        txt_sha256 = ""
        try:
            write_weekly_txt(sources, start, end, tmp_txt)
            if tmp_txt.is_file():
                txt_sha256 = hashlib.sha256(tmp_txt.read_bytes()).hexdigest()
                try:
                    tmp_txt.replace(txt_path)
                except PermissionError:
                    txt_path = out_root / "周报_新.txt"
                    tmp_txt.replace(txt_path)
            else:
                write_weekly_txt(sources, start, end, txt_path)
        except Exception as exc:
            logger.exception("周报 txt 写入失败")
            return {"error": f"周报生成失败: {exc}"}
        finally:
            tmp_txt.unlink(missing_ok=True)
        built.notes = notes
        text = summary_text(built, path, weekly_txt_path=txt_path)
        return {
            "site": "镔鑫钢铁",
            "start_date": start,
            "end_date": end,
            **({"upload_blocked_reason": blocked_reason} if blocked_reason else {}),
            "xlsx_path": str(path),
            "txt_path": str(txt_path),
            **({"xlsx_sha256": xlsx_sha256} if xlsx_sha256 else {}),
            **({"txt_sha256": txt_sha256} if txt_sha256 else {}),
            "output_dir": str(out_root),
            "summary_text": text,
            "date_range": start if start == end else f"{start} ～ {end}",
            "inlet_trucks": len(built.inlet_rows),
            "dropped_medium": built.dropped_medium,
            "dropped_misc": built.dropped_misc,
        }

    # ------------------------------------------------------------------
    #  盛隆废钢工具实现
    # ------------------------------------------------------------------
    def _tool_shenglong_range(
        self, start_date: str, end_date: str
    ) -> Dict[str, Any]:
        self._sync_shenglong_client_creds()
        try:
            stats_list = self.shenglong_client.build_range_stats(
                start_date, end_date
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error(
                "盛隆废钢范围统计失败 %s~%s: %s", start_date, end_date, e
            )
            return {"error": f"盛隆废钢数据获取失败: {e}"}

        cfg = settings.shenglong
        daily: List[Dict[str, Any]] = []
        summary_blocks: List[str] = []
        for stats in stats_list:
            text = stats.summary_text(
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            )
            summary_blocks.append(text)
            daily.append(
                {
                    "date": stats.date,
                    "total_trucks": stats.total_trucks,
                    "judgable_trucks": stats.judgable_trucks,
                    "main_same_count": stats.main_same_count,
                    "recognition_rate_pct": stats.recognition_rate,
                    "deduction_evaluable": stats.deduction_evaluable,
                    "deduction_compliant_count": stats.deduction_compliant_count,
                    "deduction_compliance_rate_pct": stats.deduction_compliance_rate,
                }
            )
        return {
            "site": "盛隆钢铁",
            "start_date": start_date,
            "end_date": end_date,
            "daily": daily,
            "summary_text": "\n\n---\n\n".join(summary_blocks),
        }

    def _tool_shenglong_export(
        self,
        start_date: str,
        end_date: str,
        prev_start_date: Optional[str] = None,
        prev_end_date: Optional[str] = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """盛隆废钢导出 xlsx。可选传入上周期日期范围，用于在 Sheet1 写入"环比"。

        Args:
            start_date / end_date: 本周期日期范围
            prev_start_date / prev_end_date: 上周期范围；同时给出才生效
        """
        from agent.shenglong.calculator import aggregate_period
        from agent.shenglong.excel_writer import write_stats_xlsx

        self._sync_shenglong_client_creds()
        try:
            if dates:
                dates = sorted({date.fromisoformat(d).isoformat() for d in dates})
                start_date, end_date = dates[0], dates[-1]
                stats_list = []
                for day in dates:
                    check_cancelled()
                    stats_list.append(self.shenglong_client.build_daily_stats(day))
            else:
                stats_list = self.shenglong_client.build_range_stats(start_date, end_date)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("盛隆废钢导出取数失败: %s", e)
            return {"error": f"盛隆废钢数据获取失败: {e}"}

        if dates:
            from hashlib import sha256
            selection = sha256(",".join(dates).encode()).hexdigest()[:12]
            label = f"{start_date}_{end_date}_自选{len(dates)}天_{selection}"
            out_root = Path("downloads/shenglong") / label
            xlsx_name = f"盛隆赛迪废钢判级_{label}.xlsx"
        elif start_date == end_date:
            out_root = Path("downloads/shenglong") / start_date
            xlsx_name = f"盛隆赛迪废钢判级_{start_date}.xlsx"
        else:
            out_root = Path("downloads/shenglong") / f"{start_date}_{end_date}"
            xlsx_name = f"盛隆赛迪废钢判级_{start_date}_{end_date}.xlsx"
        out_root.mkdir(parents=True, exist_ok=True)
        xlsx_path = out_root / xlsx_name

        cfg = settings.shenglong
        period = aggregate_period(stats_list, start_date, end_date)
        if dates:
            period.cycle_label = "、".join(dates)

        # 上周期对比：如果提供，再取一次数算上周期识别率/扣重符合率，挂到 period 上
        if prev_start_date and prev_end_date:
            try:
                prev_stats_list = self.shenglong_client.build_range_stats(
                    prev_start_date, prev_end_date
                )
                prev_period = aggregate_period(
                    prev_stats_list, prev_start_date, prev_end_date
                )
                pr = prev_period.recognition_rate_pct
                pc = prev_period.deduction_compliance_rate_pct
                period.prev_recognition_rate = (
                    pr / 100.0 if pr is not None else None
                )
                period.prev_deduction_compliance_rate = (
                    pc / 100.0 if pc is not None else None
                )
                period.prev_cycle_label = (
                    f"{prev_start_date} ~ {prev_end_date}"
                )
                logger.info(
                    "盛隆环比：本周期 R=%.2f%% / 扣重=%.2f%%；上周期 R=%s / 扣重=%s",
                    period.recognition_rate_pct or 0,
                    period.deduction_compliance_rate_pct or 0,
                    f"{pr:.2f}%" if pr is not None else "N/A",
                    f"{pc:.2f}%" if pc is not None else "N/A",
                )
            except (CredentialAuthError, TaskCancelled):
                raise
            except Exception as e:
                logger.warning("上周期对比数据获取失败（仅影响 F/G 列）: %s", e)

        try:
            write_stats_xlsx(
                stats_list,
                xlsx_path,
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
                period_summary=period,
            )
        except Exception as e:
            logger.error("盛隆 xlsx 生成失败: %s", e)
            return {"error": f"盛隆报表生成失败: {e}"}

        summary_blocks = [
            s.summary_text(
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            )
            for s in stats_list
        ]
        return {
            "site": "盛隆钢铁",
            "xlsx_path": str(xlsx_path),
            "note": (
                "已生成三 sheet 报表：Sheet1「统计周期概括」(识别准确率 + 扣杂符合率 + "
                "价格差异分布) / Sheet2「累计统计」(总览 + Tol 合计) / "
                "Sheet3「检判统计详情」(单车明细)。试运行阶段未下载错判图像。"
            ),
            "period": {
                "cycle_label": period.cycle_label,
                "judgable_trucks": period.judgable_trucks,
                "main_name_match_count": period.main_name_match_count,
                "main_within_10pct_count": period.main_within_10pct_count,
                "recognition_rate_pct": period.recognition_rate_pct,
                "deduction_compliant_count": period.deduction_compliant_count,
                "deduction_evaluable": period.deduction_evaluable,
                "deduction_compliance_rate_pct": period.deduction_compliance_rate_pct,
                "price_diff_lt30": period.price_diff_lt30,
                "price_diff_30_50": period.price_diff_30_50,
                "price_diff_50_100": period.price_diff_50_100,
                "price_diff_gt100": period.price_diff_gt100,
            },
            "summary_text": "\n\n---\n\n".join(summary_blocks),
        }

    def _tool_shenglong_export_master(
        self,
        cycles_input: List[Dict[str, Any]],
        *,
        heavy_normalized: bool = False,
    ) -> Dict[str, Any]:
        """盛隆废钢多周期主表：把多个周期累积到一个 xlsx。

        Args:
            cycles_input: 统计周期列表。推荐结构：
                [{ranges:[{start_date,end_date}, ...]}, ...]
                每个 cycle 就是 Excel 中的一个统计周期；只有显式合并时
                一个 cycle.ranges 才会包含多个日期段。

        Sheet1 多个 14 行块依次往下；Sheet2 是累计统计；Sheet3 每个有效周期一段；
        环比自动链；累计准确率/符合率从首期累计到当期。
        """
        from agent.shenglong.calculator import (
            aggregate_period,
            aggregate_period_heavy_normalized,
            to_heavy_normalized_view,
        )
        aggregate_func = (
            aggregate_period_heavy_normalized if heavy_normalized else aggregate_period
        )
        metric_label = "重废1/2/3归一化准确率" if heavy_normalized else "主料识别准确率"

        if not cycles_input:
            return {"error": "cycles 为空，至少需要 1 个周期"}

        self._sync_shenglong_client_creds()

        # ---- 1. 解析 effective cycles ----
        # 新结构：cycles=[{ranges:[{start_date,end_date}, ...]}, ...]
        # 旧结构：cycles=[{start_date,end_date,merge_with_next?}, ...]
        # 为避免 LLM 误传 merge_with_next 导致相邻周期被错误合并，旧结构一律按独立周期处理。
        groups: List[List[Dict[str, str]]] = []
        for c in cycles_input:
            ranges = c.get("ranges")
            if isinstance(ranges, list) and ranges:
                group: List[Dict[str, str]] = []
                for r in ranges:
                    if not isinstance(r, dict):
                        return {"error": f"周期 ranges 参数非法：{c}"}
                    sd = str(r.get("start_date") or "")
                    ed = str(r.get("end_date") or "")
                    if not sd or not ed:
                        return {"error": f"周期参数不完整：{c}"}
                    group.append({"start_date": sd, "end_date": ed})
                groups.append(group)
                continue

            # 兼容旧输入，但不再支持通过 merge_with_next 合并，防止误合并。
            sd = str(c.get("start_date") or "")
            ed = str(c.get("end_date") or "")
            if not sd or not ed:
                return {"error": f"周期参数不完整：{c}"}
            groups.append([{"start_date": sd, "end_date": ed}])

        # ---- 2. 每组取数 → 合并 stats_list（按日期去重）→ 算 period ----
        cycles_data = []
        for group in groups:
            merged_by_date: Dict[str, Any] = {}
            for seg in group:
                sd = seg["start_date"]
                ed = seg["end_date"]
                try:
                    stats_list = self.shenglong_client.build_range_stats(sd, ed)
                except (CredentialAuthError, TaskCancelled):
                    raise
                except Exception as e:
                    logger.error("盛隆主表取数失败 %s~%s: %s", sd, ed, e)
                    return {"error": f"段 {sd}~{ed} 数据获取失败: {e}"}
                for day in stats_list:
                    # 同一日期重复出现取后者（理论上不会重复，因为段不应重叠）
                    merged_by_date[day.date] = day

            merged_stats = [merged_by_date[d] for d in sorted(merged_by_date)]
            group_start = group[0]["start_date"]
            group_end = group[-1]["end_date"]
            period = aggregate_func(merged_stats, group_start, group_end)
            report_stats = (
                to_heavy_normalized_view(merged_stats)
                if heavy_normalized
                else merged_stats
            )

            # 多段合并时改写 cycle_label 标明组合关系
            if len(group) > 1:
                seg_labels = " + ".join(
                    f"{s['start_date']}~{s['end_date']}" for s in group
                )
                period.cycle_label = (
                    f"{group_start.replace('-', '.')} 至 {group_end.replace('-', '.')}"
                    f"（合并：{seg_labels}）"
                )
            cycles_data.append((report_stats, period))

        # ---- 3. 写主表 ----
        first_start = groups[0][0]["start_date"]
        last_end = groups[-1][-1]["end_date"]
        out_root = Path("downloads/shenglong/master")
        out_root.mkdir(parents=True, exist_ok=True)
        suffix = "_重废归一化" if heavy_normalized else ""
        xlsx_name = f"盛隆赛迪废钢判级_主表{suffix}_{first_start}_{last_end}.xlsx"
        xlsx_path = out_root / xlsx_name

        cfg = settings.shenglong
        try:
            from agent.shenglong.excel_writer import write_master_xlsx
            write_master_xlsx(
                cycles_data,
                xlsx_path,
                target_recognition_rate=cfg.target_recognition_rate,
                target_deduction_compliance_rate=cfg.target_deduction_compliance_rate,
            )
        except Exception as e:
            logger.exception("盛隆主表生成失败")
            return {"error": f"盛隆主表生成失败: {e}"}

        # ---- 4. 拼回包：每周期关键指标（含累计指标）----
        cycle_briefs = []
        for _stats_list, period in cycles_data:
            cycle_briefs.append({
                "cycle_label": period.cycle_label,
                "metric_label": metric_label,
                "judgable_trucks": period.judgable_trucks,
                "main_within_10pct_count": period.main_within_10pct_count,
                "recognition_rate_pct": period.recognition_rate_pct,
                "deduction_compliant_count": period.deduction_compliant_count,
                "deduction_evaluable": period.deduction_evaluable,
                "deduction_compliance_rate_pct": period.deduction_compliance_rate_pct,
      
                "prev_recognition_rate": period.prev_recognition_rate,
                "prev_deduction_compliance_rate": period.prev_deduction_compliance_rate,
                "cumulative_recognition_rate": period.cumulative_recognition_rate,
                "cumulative_deduction_compliance_rate": period.cumulative_deduction_compliance_rate,
            })

        merged_count = sum(1 for g in groups if len(g) > 1)
        merge_hint = (
            f"，其中 {merged_count} 个周期由多段日期合并而成"
            if merged_count else ""
        )
        return {
            "site": "盛隆钢铁",
            "xlsx_path": str(xlsx_path),
            "cycle_count": len(cycles_data),
            "metric_label": metric_label,
            "cycles": cycle_briefs,
            "note": (
                f"主表共 {len(cycles_data)} 个统计周期{merge_hint}，识别准确率按「{metric_label}」计算。"
                "表格第 1 页：每个周期的准确率，以及从第 1 期累计到当期的准确率；"
                "第 2 页：所有周期合起来的总览；第 3 页：各周期明细。"
            ),
        }

    def _tool_output_dir(self, output_dir: Optional[str], site: str) -> str:
        explicit = str(output_dir or "").strip()
        if explicit:
            return explicit
        scoped = self._runtime_value(f"{site}_output_dir")
        if scoped:
            return scoped
        if self._runtime_value("output_dir"):
            return self._runtime_value("output_dir")
        legacy_defaults = {
            "shenglong": self._default_shenglong_output_dir,
            "yongfeng": self._default_yongfeng_output_dir
            or self._default_shenglong_output_dir,
            "binxin": self._default_binxin_output_dir
            or self._default_shenglong_output_dir,
        }
        return str(legacy_defaults.get(site) or "").strip()

    def _tool_download_shenglong_images(
        self,
        start_date: str,
        end_date: str,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """从 3000 业务系统下载智能判级原图，立刻写到本地路径。"""
        dest = self._tool_output_dir(output_dir, "shenglong")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径。请回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/盛隆图像"
                )
            }
        if not dates and not start_date:
            return {"summary_text": "请指定日期，格式 YYYY-MM-DD"}
        if not end_date:
            end_date = start_date
        try:
            result = download_images_by_date_range(
                start_date,
                end_date,
                output_dir=dest,
                dates=dates,
                auto_upload=True,
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("盛隆检判原图下载失败: %s", exc)
            return {"summary_text": f"❌ 下载失败: {exc}"}

        zips = result.get("zip_files") or []
        zip_lines = "\n".join(f"- {p}" for p in zips) if zips else "- （这几天没有可打包的照片）"
        date_label = "、".join(result.get("dates") or dates or [start_date, end_date])
        scp_text = result.get("scp_report") or ""
        text = (
            f"{'⚠️ 部分未完成' if result.get('upload_failed') or result.get('failed') else '✅ 盛隆检判照片已下载'}（{date_label}）\n"
            f"- 保存位置：{result.get('output_dir')}（按日期 → 车次分文件夹）\n"
            f"- 本次新下载 {result.get('success', 0)} 张，"
            f"之前已有而跳过 {result.get('skipped_existing', 0)} 张，"
            f"下载失败 {result.get('failed', 0)} 张\n"
            f"- 本地杂质和分割训练包：\n{zip_lines}\n"
            f"{result.get('upload_summary', '')}\n"
            f"{scp_text}\n"
            f"{shenglong_next_step(result)}"
        )
        return {
            "summary_text": text,
            "output_dir": result.get("output_dir"),
            "zip_files": zips,
            "success": result.get("success", 0),
            "failed": result.get("failed", 0),
        }

    def _tool_pack_shenglong_multilabel(
        self,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        dest = self._tool_output_dir(output_dir, "shenglong")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径。请先在左侧填写「图像保存路径」，或回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/盛隆图像"
                )
            }
        try:
            result = pack_multilabel_from_disk(dest, dates=dates)
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.error("多标签打包失败: %s", exc)
            return {"summary_text": f"❌ 打包失败: {exc}"}

        lines = ["✅ 盛隆多标签训练包已生成（用筛选后剩下的照片）"]
        for day in result.get("days") or []:
            if day.get("skipped"):
                lines.append(f"- {day.get('date')}：没有照片，已跳过")
            else:
                lines.append(f"- {day.get('date')}：{day.get('images')} 张 → {day.get('zip')}")
        if not result.get("zip_files"):
            lines.append("没有生成压缩包：保存目录里没找到车次照片，请检查路径是否和下载时一致。")
        return {
            "summary_text": "\n".join(lines),
            "output_dir": result.get("output_dir"),
            "zip_files": result.get("zip_files") or [],
        }

    def _tool_download_yongfeng_images(
        self,
        start_date: str,
        end_date: str,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """从永锋 srape-steel 下载智能判级原图，立刻写到本地路径。"""
        dest = self._tool_output_dir(output_dir, "yongfeng")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径。请回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/永锋图像"
                )
            }
        if not dates and not start_date:
            return {"summary_text": "请指定日期，格式 YYYY-MM-DD"}
        if not end_date:
            end_date = start_date
        try:
            result = download_yongfeng_images_by_date_range(
                start_date,
                end_date,
                output_dir=dest,
                dates=dates,
                auto_upload=True,
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("永锋检判原图下载失败: %s", exc)
            return {"summary_text": f"❌ 下载失败: {exc}"}

        zips = result.get("zip_files") or []
        zip_lines = "\n".join(f"- {p}" for p in zips) if zips else "- （这几天没有可打包的照片）"
        date_label = "、".join(result.get("dates") or dates or [start_date, end_date])
        scp_text = result.get("scp_report") or ""
        text = (
            f"✅ 永锋检判照片已下载（{date_label}）\n"
            f"- 保存位置：{result.get('output_dir')}（按日期 → 车次分文件夹）\n"
            f"- 本次新下载 {result.get('success', 0)} 张，"
            f"之前已有而跳过 {result.get('skipped_existing', 0)} 张，"
            f"下载失败 {result.get('failed', 0)} 张\n"
            f"- 已自动生成训练包（废钢分类、杂质、按料型的分割包）：\n{zip_lines}\n"
            f"{scp_text}\n"
            f"分类包仅保留本地。\n{result.get('upload_summary', '')}"
        )
        return {
            "summary_text": text,
            "output_dir": result.get("output_dir"),
            "zip_files": zips,
            "success": result.get("success", 0),
            "failed": result.get("failed", 0) + result.get("upload_failed", 0),
        }

    def _tool_upload_yongfeng_datasets(
        self,
        dates: Optional[List[str]] = None,
        output_dir: str = None,
    ) -> Dict[str, Any]:
        """把 <保存路径>/<日期>/datasets/ 的 zip 上传到金睛平台永锋数据集。"""
        dest = self._tool_output_dir(output_dir, "yongfeng")
        if not dest:
            return {
                "summary_text": (
                    "还缺保存路径（与下载时同一个目录）。请回复：\n"
                    "保存地址：/Users/你的用户名/Desktop/永锋图像"
                )
            }
        clean_dates = [str(d).strip() for d in (dates or []) if str(d).strip()]
        if not clean_dates:
            return {
                "summary_text": (
                    "请指定要上传的日期（对应 datasets 文件夹所在日期目录），"
                    "格式 YYYY-MM-DD，例如：上传 2026-09-01 的【永锋】数据集。"
                )
            }
        try:
            result = upload_yongfeng_zips_for_dates(dest, dates=clean_dates)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.error("永锋数据集上传失败: %s", exc)
            return {"summary_text": f"❌ 上传失败: {exc}"}
        return {
            "summary_text": result.get("summary_text") or "\n".join(result.get("lines") or []),
            "output_dir": result.get("output_dir"),
            "dates": result.get("dates"),
            "uploaded": result.get("uploaded", 0),
            "skipped": result.get("skipped", 0),
            "failed": result.get("failed", 0),
        }

    @staticmethod
    def _attach_binxin_scrap_upload_note(result: Dict[str, Any], user_message: str) -> Dict[str, Any]:
        if not isinstance(result, dict) or result.get("error"):
            return result
        from agent.scrap.sheet_sync.config import DOC_ID

        requested = requested_binxin_scrap_upload(user_message)
        reason = result.get("upload_blocked_reason")
        result = dict(result, tencent_docs_auto_upload=bool(requested and DOC_ID and not reason))
        if requested and reason:
            note = str(reason) if "暂停自动上传" in str(reason) else f"已暂停自动上传：{reason}"
        elif requested and not DOC_ID:
            note = "统计表与周报已保存在本地。请配置 BINXIN_SCRAP_SHEET_ID 并重启应用后再同步腾讯文档。"
        elif requested:
            note = ("☁️ 腾讯文档同步：系统将在本条回复后自动上传至腾讯文档"
                    "（每日项目群发送表格 + 10月份统计表格镔鑫格式）并自动截取周报高清图片，无需手动操作。")
        elif str(user_message or "").strip():
            note = "📁 本次仅保存本地统计表与周报，未自动上传到腾讯文档。"
        else:
            return result
        result["summary_text"] = "\n\n".join(filter(None, [str(result.get("summary_text") or "").rstrip(), note]))
        return result

    @staticmethod
    def _attach_yongfeng_upload_note(result: Dict[str, Any], user_message: str) -> Dict[str, Any]:
        if not isinstance(result, dict) or result.get("error"):
            return result
        will_upload = requested_yongfeng_sinter_upload(user_message)
        result = dict(result)
        from agent.yongfeng.sheet_sync.config import DOC_URL
        result["tencent_docs_auto_upload"] = will_upload and bool(DOC_URL)
        summary = str(result.get("summary_text") or "").rstrip()
        if will_upload and not DOC_URL:
            note = "报表已保存在本地。请先配置 YONGFENG_SHEET_ID 并重启应用，再同步腾讯文档。"
            result["summary_text"] = f"{summary}\n\n{note}" if summary else note
        elif will_upload:
            note = "☁️ 腾讯文档同步：系统将在本条回复后自动同步到腾讯文档正式表（同步前自动保存完整备份），无需手动操作。"
            result["summary_text"] = f"{summary}\n\n{note}" if summary else note
        elif str(user_message or "").strip():
            note = "📁 本次仅保存本地 Excel 报表，未自动上传到腾讯文档。"
            result["summary_text"] = f"{summary}\n\n{note}" if summary else note
        return result

    def _tool_yongfeng_export_accuracy_report(
        self, args: Dict[str, Any], *, user_message: str = ""
    ) -> Dict[str, Any]:
        if args.get("local_periods"):
            reports = []
            paths = []
            for start, end in args["local_periods"]:
                check_cancelled()
                result = self._tool_yongfeng_export_accuracy_report({
                    "start_time": f"{start} 00:00:00",
                    "end_time": f"{end} 23:59:59",
                    "local_only": True,
                })
                if result.get("error"):
                    reports.append(f"{start} 至 {end} 生成失败：{result['error']}")
                    continue
                paths.append(result["xlsx_path"])
                reports.append(self._format_resumed_reply("yongfeng_export_accuracy_report", result))
            summary = "\n\n".join(reports)
            if not paths:
                return {"error": summary}
            return {
                "summary_text": f"{summary}\n\n本地已生成 {len(paths)} 份 Excel，未上传。",
                "xlsx_paths": paths, "tencent_docs_auto_upload": False,
            }
        required_fields = ["start_time", "end_time"]
        missing = [name for name in required_fields if not str(args.get(name) or "").strip()]
        if missing:
            return {"error": f"永锋准确率报表参数缺失: {', '.join(missing)}"}

        try:
            result = run_yongfeng_report(
                local_only=bool(args.get("local_only")),
                analysis_base_url=str(settings.yongfeng.analysis_base_url).strip(),
                visual_1_base_url=str(settings.yongfeng.visual_1_base_url).strip(),
                visual_2_base_url=str(settings.yongfeng.visual_2_base_url).strip(),
                start_time=str(args.get("start_time")).strip(),
                end_time=str(args.get("end_time")).strip(),
                mat_code_1=str(args.get("mat_code_1") or "12031001").strip(),
                mat_code_2=str(args.get("mat_code_2") or "12031002").strip(),
                analysis_token=settings.yongfeng.analysis_token,
                api_code=settings.yongfeng.api_code,
                output=str(args.get("output") or "").strip() or None,
                verbose=bool(args.get("verbose", False)),
            )
            if args.get("local_only"):
                return result
            return self._attach_yongfeng_upload_note(result, user_message)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("永锋准确率报表生成失败: %s", e)
            return {"error": f"永锋准确率报表生成失败: {e}"}

    def _tool_yongfeng_export_report(
        self, args: Dict[str, Any], *, user_message: str = ""
    ) -> Dict[str, Any]:
        required_fields = ["analysis_base_url", "visual_1_base_url", "visual_2_base_url", "start_time", "end_time"]
        missing = [name for name in required_fields if not str(args.get(name) or "").strip()]
        if missing:
            return {"error": f"永锋报表参数缺失: {', '.join(missing)}"}

        try:
            result = run_yongfeng_report(
                analysis_base_url=str(args.get("analysis_base_url")).strip(),
                visual_1_base_url=str(args.get("visual_1_base_url")).strip(),
                visual_2_base_url=str(args.get("visual_2_base_url")).strip(),
                start_time=str(args.get("start_time")).strip(),
                end_time=str(args.get("end_time")).strip(),
                mat_code_1=str(args.get("mat_code_1") or "12031001").strip(),
                mat_code_2=str(args.get("mat_code_2") or "12031002").strip(),
                analysis_token=settings.yongfeng.analysis_token,
                api_code=settings.yongfeng.api_code,
                output=str(args.get("output") or "").strip() or None,
                verbose=bool(args.get("verbose", False)),
            )
            return self._attach_yongfeng_upload_note(result, user_message)
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as e:
            logger.error("永锋报表生成失败: %s", e)
            return {"error": f"永锋报表生成失败: {e}"}

    def _tool_bxsteel_download_images(
        self,
        start_date: str,
        end_date: str,
        username: str = "",
        password: str = "",
        output_dir: str = None,
        dates: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        from agent.bxsteel.config import DEFAULT_DOWNLOAD_DIR as BX_DEFAULT_DL_DIR

        dest = self._tool_output_dir(output_dir, "binxin")
        dest = str(resolve_bxsteel_download_dir(dest or BX_DEFAULT_DL_DIR))
        try:
            result = download_binxin_images_by_date_range(
                start_date=start_date,
                end_date=end_date,
                output_dir=dest,
                dates=dates,
                username=username,
                password=password,
            )
        except (CredentialAuthError, TaskCancelled):
            raise
        except Exception as exc:
            logger.exception("bxsteel download failed")
            return {
                "site": "镔鑫钢铁",
                "summary_text": f"下载失败：{exc}",
            }

        zips = result.get("zip_files") or []
        zip_text = "\n".join(f"- {p}" for p in zips) if zips else "- 无"
        skip_parts = []
        if result.get("skipped_no_manual"):
            skip_parts.append(f"{result['skipped_no_manual']} 车还没有人工判级结果")
        if result.get("skipped_no_images"):
            skip_parts.append(f"{result['skipped_no_images']} 车没有照片")
        skip_note = f"（另有 {'、'.join(skip_parts)}，未下载）" if skip_parts else ""
        return {
            "site": "镔鑫钢铁",
            "output_dir": result.get("output_dir") or dest,
            "zip_files": zips,
            "summary_text": (
                "✅ 镔鑫球机照片已下载，并已自动生成分割训练包\n"
                f"- 保存位置：{result.get('output_dir') or dest}（按日期 → 车次分文件夹）\n"
                f"- 本次新下载 {result.get('success', 0)} 张，"
                f"之前已有而跳过 {result.get('skipped_existing', 0)} 张，"
                f"下载失败 {result.get('failed', 0)} 张{skip_note}\n"
                f"- 训练包：\n{zip_text}\n\n"
                "下一步：打开各车次文件夹，删掉模糊、错拍等不合格的照片，再按需要发送以下任一指令重新打包：\n"
                "- 每天单独打包：`打包目录下全部已筛好的【镔鑫】多标签与分割包`\n"
                f"- 只打包某天：`打包 {(result.get('dates') or [start_date])[0] or 'YYYY-MM-DD'} 的已筛【镔鑫】多标签与分割包`\n"
                "- 所有日期合成一套包：`合并打包目录下全部已筛好的【镔鑫】多标签与分割包（日期合并、重废合并为单项）`"
            ),
        }

    def _tool_pack_bxsteel_multilabel(
        self,
        output_dir: str = None,
        dates: Optional[List[str]] = None,
        merge_dates: bool = False,
    ) -> Dict[str, Any]:
        from agent.bxsteel.config import DEFAULT_DOWNLOAD_DIR as BX_DEFAULT_DL_DIR

        dest = self._tool_output_dir(output_dir, "binxin")
        dest = str(resolve_bxsteel_pack_dir(dest or BX_DEFAULT_DL_DIR, dates=dates))
        try:
            if merge_dates:
                result = pack_binxin_merged_from_disk(dest, dates=dates)
            else:
                result = pack_binxin_multilabel_from_disk(dest, dates=dates)
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.error("镔鑫多标签打包失败: %s", exc)
            return {"summary_text": f"❌ 打包失败：{exc}"}

        if merge_dates:
            lines = ["✅ 镔鑫球机照片已合成一套训练包（多天合并，重废1/2/3 合为一类「重废」）"]
            used_dates = result.get("dates") or []
            if used_dates and result.get("zip_files"):
                lines.append(f"- 包含日期：{'、'.join(used_dates)}，共 {result.get('images', 0)} 张")
                lines.append(f"- 保存位置：{result.get('merged_dir')}")
                lines.append(f"- 多标签训练包：{Path(result['multilabel_zip']).name}")
                groups = result.get("groups") or {}
                if groups:
                    group_text = "、".join(f"{k}（{v} 张）" for k, v in groups.items())
                    lines.append(f"- 按料型的分割包：{group_text}")
                else:
                    lines.append("- 按料型的分割包：无（照片缺少料型信息）")
                skipped = result.get("skipped_dates") or []
                if skipped:
                    lines.append(f"- 以下日期没有照片，已跳过：{'、'.join(skipped)}")
                lines.append("原来每天各自的包保持不变。")
            else:
                lines.append(
                    f"没有生成压缩包：`{result.get('output_dir') or dest}` 下没找到按日期存放的车次照片，"
                    "请检查路径是否和下载时一致。"
                )
            return {
                "summary_text": "\n".join(lines),
                "output_dir": result.get("merged_dir") or result.get("output_dir"),
                "zip_files": result.get("zip_files") or [],
            }

        lines = ["✅ 镔鑫球机训练包已按天重新生成（用筛选后剩下的照片）"]
        for day in result.get("days") or []:
            if day.get("skipped"):
                lines.append(f"- {day.get('date')}：照片已全部删除，跳过（旧包已清理）")
            else:
                lines.append(f"- {day.get('date')}（剩 {day.get('images')} 张）：")
                lines.append(f"  - 多标签训练包：{day.get('zip')}")
                seg_zips = day.get("seg_zips") or []
                if seg_zips:
                    seg_names = "、".join(Path(p).name for p in seg_zips)
                    lines.append(f"  - 按料型的分割包：{seg_names}")
                else:
                    lines.append("  - 按料型的分割包：无（照片缺少料型信息）")
        if not result.get("zip_files"):
            lines.append(
                f"没有生成压缩包：`{result.get('output_dir') or dest}` 下没找到按日期存放的车次照片，"
                "请检查路径是否和下载时一致。"
            )
        return {
            "summary_text": "\n".join(lines),
            "output_dir": result.get("output_dir"),
            "zip_files": result.get("zip_files") or [],
        }

    def _tool_yongyou_download_images(
        self,
        start_date: str,
        end_date: str,
        username: str = "",
        password: str = "",
        output_dir: str = None,
        selected_days: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        from agent.yongyou.auth import YongyouAuthError
        from agent.yongyou.config import create_settings, DEFAULT_DOWNLOAD_DIR
        from agent.yongyou.pipeline import run as run_yongyou

        rec = credential_store.get_effective(YONGYOU_BINXIN)
        use_user = (username or "").strip() or (rec.username if rec else "")
        use_pass = (password or "").strip() or (rec.password if rec else "")
        if not use_user or not use_pass:
            raise CredentialAuthError(
                YONGYOU_BINXIN,
                "未配置用友智能判级系统账号密码，请在登录弹窗中输入。",
            )

        try:
            sd = (start_date or "").strip()
            ed = (end_date or "").strip() or sd

            # 按天拆分：一天一个文件夹 + 一天一个 Excel
            if selected_days:
                dates = sorted({date.fromisoformat(day).isoformat() for day in selected_days})
            elif sd:
                if ed < sd:
                    return {"error": f"结束日期 {ed} 不能早于开始日期 {sd}"}
                dates = parse_requested_dates(start_date=sd, end_date=ed)
            else:
                return {"error": "请指定用友检判结果图下载日期。"}

            all_reports: list = []
            excel_paths: list[str] = []
            display_root = Path(output_dir).expanduser().resolve() if output_dir else DEFAULT_DOWNLOAD_DIR

            for day in dates:
                check_cancelled()
                dl_dir = Path(output_dir).expanduser() if output_dir else (DEFAULT_DOWNLOAD_DIR / day)
                settings_yy = create_settings(
                    username=use_user,
                    password=use_pass,
                    base_url=get_spec(YONGYOU_BINXIN).url,
                    download_dir=dl_dir,
                )
                reports = run_yongyou(
                    settings=settings_yy,
                    start_date=day,
                    end_date=day,
                )
                all_reports.extend(reports)
                for r in reports:
                    if r.excel_path:
                        excel_paths.append(r.excel_path)

            lines: list[str] = []
            total_saved = 0
            total_failed = 0
            total_skipped_grade = 0
            for r in all_reports:
                lines.append(
                    f"- {r.date}：处理 {r.processed} 辆车，"
                    f"保存 {r.saved_files} 张，"
                    f"跳过已有 {r.skipped_existing} 张，"
                    f"失败 {r.failed_files} 张，"
                    f"跳过料型 {r.skipped_grade}"
                )
                total_saved += r.saved_files
                total_failed += r.failed_files
                total_skipped_grade += r.skipped_grade
            lines.append(f"\n图片保存目录: {display_root}")
            if excel_paths:
                lines.append("\n统计 Excel:")
                for p in excel_paths:
                    lines.append(f"  - {p}")
            info = "\n".join(lines)

            effective_out_dir = (
                display_root
                if (output_dir or len(dates) != 1)
                else (DEFAULT_DOWNLOAD_DIR / dates[0])
            )
            out: Dict[str, Any] = {
                "site": "用友",
                "output_dir": str(effective_out_dir),
                "summary_text": (
                    f"下载结束，已保存 {total_saved} 张图片，下载失败 {total_failed} 张。\n\n{info}"
                ),
            }
            if excel_paths:
                out["xlsx_path"] = excel_paths[-1]
                out["xlsx_paths"] = excel_paths
            return out
        except (CredentialAuthError, TaskCancelled):
            raise
        except YongyouAuthError as exc:
            raise CredentialAuthError(YONGYOU_BINXIN, str(exc)) from exc
        except Exception as e:
            logger.exception("yongyou download failed")
            return {
                "site": "用友",
                "summary_text": f"下载失败：{e}",
            }


    # ------------------------------------------------------------------
    #  辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _msg_to_dict(msg: Any) -> Dict[str, Any]:
        """将 GLM 返回的 assistant message 转为可序列化的 dict"""
        d: Dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            d["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ]
        return d
