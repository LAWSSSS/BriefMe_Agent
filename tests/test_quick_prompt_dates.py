from datetime import date, timedelta

from app import _quick_prompt_catalog, _quick_prompts
from agent.core import _normalize_yongfeng_accuracy_args
from agent.image_download_route import (
    is_ambiguous_multilabel_pack,
    is_binxin_image_download,
    is_binxin_merged_pack,
    is_binxin_multilabel_pack,
    is_dual_plant_image_or_pack_request,
    is_shenglong_image_download,
    mentions_shenglong_screen,
    is_shenglong_multilabel_pack,
    is_yongfeng_dataset_upload,
    is_yongfeng_image_download,
    is_yongfeng_multilabel_pack,
)



def test_shenglong_single_period():
    from agent.core import SteelCoilAgent, _shenglong_report_dates
    from agent.shenglong.models import DailyShenglongStats
    from agent.tools import TOOLS
    from unittest.mock import patch
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from contextlib import chdir
    from openpyxl import load_workbook

    removed = {"shenglong_get_daily_summary", "shenglong_export_master_report",
               "shenglong_export_heavy_master_report"}
    assert removed.isdisjoint(t["function"]["name"] for t in TOOLS)
    template = "导出 {} 的【盛隆】废钢检判报表"
    for value in ("近 5 天", "2026-12-27 到 2026-12-31"):
        assert _shenglong_report_dates(template.format(value), today=date(2027, 1, 1)) == {
            "start_date": "2026-12-27", "end_date": "2026-12-31"}
    for value in ("", "近0天", "2026-02-30", "2026-12-31 至 2026-12-26"):
        assert _shenglong_report_dates(template.format(value)) == {}
    agent = SteelCoilAgent()
    with TemporaryDirectory() as tmp, chdir(tmp), patch(
        "agent.core.credential_store.missing_systems", return_value=[]
    ), patch.object(agent, "_sync_shenglong_client_creds"), patch.object(
        agent.shenglong_client, "build_daily_stats", side_effect=DailyShenglongStats
    ) as daily:
        _, session = agent.chat(template.format(""), {})
        assert session["pending_shenglong_report_dates"]
        reply, _ = agent.chat("2026-12-20、2026-12-22、2026-12-20", session)
        assert [c.args[0] for c in daily.call_args_list] == ["2026-12-20", "2026-12-22"]
        files = list(Path("downloads/shenglong").rglob("*.xlsx"))
        assert len(files) == 1 and str(files[0]) in reply, reply
        wb = load_workbook(files[0])
        assert len(wb.sheetnames) == 3
        assert "2026-12-20、2026-12-22" in wb.worksheets[-1]["A1"].value
        wb.close()


def test_sinter_local_dates():
    from unittest.mock import patch
    from agent.core import SteelCoilAgent, _sinter_periods

    template = "生成 {} 的【永锋】烧结矿颗粒度人工筛分 vs 视觉准确率报表"
    assert _sinter_periods(template.format("2026-02-30")) == []
    assert _sinter_periods(template.format("2026-12-23 到 2026-12-21")) == []
    agent = SteelCoilAgent()
    with patch("agent.core.credential_store.missing_systems", return_value=[]), patch(
        "agent.core.run_yongfeng_report", return_value={"xlsx_path": "test.xlsx", "summary_text": "ok"}
    ) as run:
        _, session = agent.chat(template.format(""), {})
        assert session["pending_sinter_dates"] and not run.called
        _, session = agent.chat("2026-12-21、2026-12-23", session)
        assert [c.kwargs["start_time"][:10] for c in run.call_args_list] == ["2026-12-21", "2026-12-23"]
        agent.chat(template.format("2026-12-21 到 2026-12-23"), {})
        assert run.call_count == 3 and run.call_args.kwargs["end_time"] == "2026-12-23 23:59:59"
        assert all(c.kwargs["local_only"] for c in run.call_args_list)


def test_yongyou_download_dates():
    from agent.core import _yongyou_requested_days, SteelCoilAgent
    commands = _quick_prompts(date(2026, 12, 25))["镔鑫钢铁"]["用友检判统计"]
    assert commands == {"下载检判结果图": "下载 2026-12-24 的用友检判结果图片并生成统计 Excel"}
    assert _yongyou_requested_days(commands["下载检判结果图"]) == ["2026-12-24"]
    assert _yongyou_requested_days("下载 2026-12-18 至 2026-12-20 的用友检判结果图") == [
        "2026-12-18", "2026-12-19", "2026-12-20",
    ]
    assert _yongyou_requested_days("下载 2026-02-30 的用友检判结果图") == []
    assert _yongyou_requested_days("下载昨天的【镔鑫】球机原图") is None
    agent = SteelCoilAgent()
    try:
        _, session = agent._chat_in_context("下载用友检判结果图", {})
        assert session["pending_yongyou_dates"]
        calls = []
        def fake_download(*args, **kwargs):
            calls.append(kwargs["selected_days"])
            return {"summary_text": "完成"}
        agent._tool_yongyou_download_images = fake_download
        agent._chat_in_context("下载 2026-12-18、2026-12-20 的用友检判结果图片并生成统计 Excel", {})
        assert calls == [["2026-12-18", "2026-12-20"]]
    finally:
        agent.close()


def test_binxin_date_followup():
    from app import _image_date_reply, parse_binxin_dates

    for reply, expected in [
        ("2026-12-18", ["2026-12-18"]),
        ("2026-12-18、2026-12-20", ["2026-12-18", "2026-12-20"]),
        ("2026-12-18 至 2026-12-20", ["2026-12-18", "2026-12-19", "2026-12-20"]),
        ("2026-12-18、20", []),
    ]:
        session = {"pending_binxin_dates": True}
        message = _image_date_reply(reply, session)
        assert is_binxin_image_download(message)
        assert parse_binxin_dates(message) == expected
        assert _image_date_reply(reply, session) == reply
    assert len(parse_binxin_dates("上周")) == 7
    assert date.fromisoformat(parse_binxin_dates("上周")[0]).weekday() == 0
    other = "下载昨天的【盛隆】检判原图"
    assert _image_date_reply(other, {"pending_binxin_dates": True}) == other


def test_quick_prompt_week_ranges_use_seven_complete_days():
    current_day = date(2026, 11, 13)
    expected_start = "2026-11-06"
    expected_end = "2026-11-12"

    prompts = _quick_prompts(current_day)
    catalog = _quick_prompt_catalog(current_day)

    # 每条快捷指令都必须配有非空中文「说明」提示，且不含过期硬编码示例年份日期
    for proj, businesses in catalog.items():
        for biz, commands in businesses.items():
            for cmd, (text, hint) in commands.items():
                assert text.strip(), f"{proj}/{biz}/{cmd} 待发送内容为空"
                assert hint.strip(), f"{proj}/{biz}/{cmd} 缺少说明提示"
                for stale in ("2026-04-14", "2026-08-01", "2026-09-01"):
                    assert stale not in text, f"{proj}/{biz}/{cmd} 不应包含写死的旧日期 {stale}"

    binxin = prompts["镔鑫钢铁"]["废钢检判"]
    assert list(binxin) == ["近 7 天废钢检判统计表+周报"]
    from agent.tools import TOOLS
    names = [t["function"]["name"] for t in TOOLS]
    assert [name for name in names if name.startswith("scrap_")] == ["scrap_inlet_outlet"]
    assert expected_start in binxin["近 7 天废钢检判统计表+周报"]
    assert expected_end in binxin["近 7 天废钢检判统计表+周报"]
    weekly = binxin["近 7 天废钢检判统计表+周报"]
    assert weekly.startswith("生成并上传 ")
    assert "并上传" in catalog["镔鑫钢铁"]["废钢检判"]["近 7 天废钢检判统计表+周报"][1]
    for route in (is_binxin_image_download, is_binxin_multilabel_pack, is_binxin_merged_pack,
                  is_shenglong_image_download, is_shenglong_multilabel_pack, is_yongfeng_dataset_upload,
                  is_yongfeng_image_download, is_yongfeng_multilabel_pack):
        assert not route(weekly), route.__name__

    ballcam = prompts["镔鑫钢铁"]["球机图像下载"]
    assert ballcam == {"下载球机原图": f"下载 {expected_end} 的【镔鑫】球机原图"}
    assert f"下载 {expected_start} 到 {expected_end} 的【镔鑫】球机原图" in catalog["镔鑫钢铁"]["球机图像下载"]["下载球机原图"][1]

    yf_orig = prompts["永锋钢铁"]["检判原图下载与上传"]
    assert list(yf_orig) == ["下载检判原图并上传金睛"]
    assert yf_orig["下载检判原图并上传金睛"] == f"下载 {expected_end} 的【永锋】检判原图并上传金睛"
    assert "上传数据集到金睛平台" not in yf_orig

    assert {"打包带钢卷", "废钢扣杂准确率核对"}.isdisjoint(prompts["永锋钢铁"])

    yongfeng = prompts["永锋钢铁"]["烧结矿颗粒度"]["生成准确率报表"]
    yongfeng_hint = catalog["永锋钢铁"]["烧结矿颗粒度"]["生成准确率报表"][1]
    assert yongfeng.startswith("生成 ") and "上传" not in yongfeng
    assert expected_start not in yongfeng
    assert expected_end in yongfeng
    assert "2026-04-01" not in yongfeng
    assert "不上传" in yongfeng_hint and f"{expected_start}、{expected_end}" in yongfeng_hint
    assert not is_yongfeng_dataset_upload(yongfeng)
    assert not is_yongfeng_image_download(yongfeng)
    assert not is_yongfeng_dataset_upload(yongfeng.replace("烧结矿", "永锋烧结矿"))
    assert not is_yongfeng_image_download(yongfeng.replace("烧结矿", "永锋烧结矿"))

    # 盛隆原图与单周期报表
    sl_orig = prompts["盛隆钢铁"]["检判原图下载"]
    assert list(sl_orig.keys()) == [
        "下载检判原图并上传金睛",
        "下载并初筛，人工复核后导出",
        "本地初筛并复核（指定日期）",
        "本地初筛并复核（全部日期）",
        "下载并自动筛图打包（指定日期）",
        "本地自动筛图打包（指定日期）",
        "本地自动筛图打包（全部日期）",
        "只筛图（指定日期）",
        "人工筛图后打包多标签（全部日期）",
        "人工筛图后打包多标签（指定日期）",
    ]
    sl_scrap = prompts["盛隆钢铁"]["废钢检判"]
    assert sl_scrap == {"单周期检判报表": f"导出 {expected_end} 的【盛隆】废钢检判报表"}

    start = date.fromisoformat(expected_start)
    end = date.fromisoformat(expected_end)
    assert (end - start).days + 1 == 7
    assert end == current_day - timedelta(days=1)


def test_all_quick_prompts_hit_exact_expected_route():
    prompts = _quick_prompts(date(2026, 11, 13))

    # 永锋检判原图下载与上传
    yf_orig = prompts["永锋钢铁"]["检判原图下载与上传"]
    assert is_yongfeng_image_download(yf_orig["下载检判原图并上传金睛"])
    assert not is_yongfeng_dataset_upload(yf_orig["下载检判原图并上传金睛"])
    assert is_yongfeng_dataset_upload("上传 2026-12-28 的【永锋】数据集")
    assert not is_yongfeng_image_download("上传 2026-12-28 的【永锋】数据集")

    # 镔鑫球机下载与三种打包严格区分（按天分别打包绝不误入合并打包）
    bx = prompts["镔鑫钢铁"]["球机图像下载"]
    assert is_binxin_image_download(bx["下载球机原图"])
    for per_day in ("按天分别打包目录下全部已筛好的【镔鑫】多标签与分割包", "打包 2026-12-18 的已筛【镔鑫】多标签与分割包"):
        assert is_binxin_multilabel_pack(per_day)
        assert not is_binxin_merged_pack(per_day)
        assert not is_binxin_image_download(per_day)
    merged = "合并打包目录下全部已筛好的【镔鑫】多标签与分割包"
    assert is_binxin_multilabel_pack(merged)
    assert is_binxin_merged_pack(merged)
    assert not is_binxin_image_download(merged)

    # 盛隆原图下载与筛图后打包
    sl = prompts["盛隆钢铁"]["检判原图下载"]
    assert is_shenglong_image_download(sl["下载检判原图并上传金睛"])
    assert not mentions_shenglong_screen(sl["下载检判原图并上传金睛"])
    for name, prompt in sl.items():
        if name.startswith(("下载并", "本地", "只筛图")):
            assert mentions_shenglong_screen(prompt), name
            assert not is_shenglong_image_download(prompt), name
            assert not is_shenglong_multilabel_pack(prompt), name
    assert is_shenglong_multilabel_pack(sl["人工筛图后打包多标签（全部日期）"])
    assert is_shenglong_multilabel_pack(sl["人工筛图后打包多标签（指定日期）"])
    assert not is_shenglong_image_download(sl["人工筛图后打包多标签（全部日期）"])

    # 任何快捷指令都不能触发多厂冲突或模糊打包反问
    for proj, businesses in prompts.items():
        for biz, commands in businesses.items():
            for cmd, text in commands.items():
                assert not is_dual_plant_image_or_pack_request(text), f"{proj}/{biz}/{cmd}"
                assert not is_ambiguous_multilabel_pack(text), f"{proj}/{biz}/{cmd}"
                assert not is_yongfeng_multilabel_pack(text), f"{proj}/{biz}/{cmd}"


def test_yongfeng_recent_range_is_enforced_when_message_has_no_explicit_date():
    current_day = date(2026, 11, 13)
    normalized = _normalize_yongfeng_accuracy_args(
        {
            "start_time": "2026-04-01 00:00:00",
            "end_time": "2026-04-07 23:59:59",
        },
        "生成永锋烧结矿指定区间准确率报表",
        current_day=current_day,
    )

    assert normalized["start_time"] == "2026-11-06 00:00:00"
    assert normalized["end_time"] == "2026-11-12 23:59:59"


def test_yongfeng_explicit_dates_are_not_overridden():
    args = {
        "start_time": "2026-04-01 00:00:00",
        "end_time": "2026-04-07 23:59:59",
    }
    normalized = _normalize_yongfeng_accuracy_args(
        args,
        "生成 2026-04-01 到 2026-04-07 的永锋烧结矿指定区间准确率报表",
        current_day=date(2026, 11, 13),
    )

    assert normalized == args
