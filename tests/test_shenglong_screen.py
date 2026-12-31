"""离线筛图、复核、打包和联动下载。测试不访问业务系统，不需要私有权重。"""
from __future__ import annotations

import json
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from agent import core
from agent.image_download_route import (
    is_shenglong_image_download,
    is_shenglong_multilabel_pack,
    mentions_shenglong_screen,
)
from agent.shenglong import downloader, screen_route
from agent.shenglong.packager import MULTILABEL_NAME
from agent.shenglong.screen.batch import iter_screen, screen_from_disk
from agent.shenglong.screen.engine import Scores, ScreeningModel, choose
from agent.shenglong.screen_route import parse_screen_request, run_screen_request
from agent.task_control import TaskCancelled


DATE = "2026-12-25"
NEXT = "2026-12-26"
LOCAL = f"自动筛图并打包 {DATE} 的【盛隆】检判原图"
ALL = "自动筛图并打包保存目录下全部日期的【盛隆】检判原图"
COMBO = f"下载 {DATE} 的【盛隆】检判原图并自动筛图打包多标签"

GOOD = Scores(.9, .7, .8, .1, .05, .08, 100, 90, 100, 90, .35, .88, .9, .95, .65, .12, .9, .85, .12, .78)
BAD = replace(GOOD, inspection_view=.03, clear=.05)
BORDER = replace(GOOD, grad=39)


def _engine(*scores):
    responses = iter(scores)
    return SimpleNamespace(score=lambda im: next(responses) if scores else GOOD)


def _photo(root, frame=1, day=DATE, truck="truck", station="36", label="medium_40_houjian_60"):
    path = root / day / truck / f"{day.replace('-', '')}_{label}_{station}_1_{frame}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (960, 540), (int(frame), 15, 75)).save(path)
    return path


def _manifest(result):
    return json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))


def _export(root, result, changes, **extra):
    m = _manifest(result)
    doc = {
        "batch": m["batch"], "version": m["version"], "dates": [d["date"] for d in m["days"]],
        "scope": [r["path"] for r in m["rows"]] if m["scoped"] else None, "changes": changes,
    }
    doc.update(extra)
    p = root / "复核意见.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


@pytest.mark.parametrize("station,score,expected", [
    ("36", GOOD, ("keep", "ok")),
    ("53", GOOD, ("keep", "ok")),
    ("0", GOOD, ("review", "station")),
    ("36", replace(GOOD, familiarity=.62), ("review", "novel")),
    ("36", replace(GOOD, wall_x=.78, wall_peak=.9, material=.27, useful=.46, clear=.17,
                   global_material=.87, offcenter=.08), ("review", "side")),
    ("36", BAD, ("drop", "yard")),
    ("53", replace(GOOD, grad=5, lap=5), ("drop", "blur")),
    ("36", BORDER, ("review", "soft")),
    ("36", replace(GOOD, offcenter=.94, useful=.3, clear=.2), ("drop", "outside")),
    ("53", replace(GOOD, magnet=.6, useful=.4, clear=.07), ("drop", "equipment")),
    ("53", replace(GOOD, all_floor=.8, global_material=.1, material=.05,
                   useful=.04, clear=.03), ("drop", "empty")),
    ("36", replace(GOOD, wall_x=.86, material=.5), ("review", "side")),
    ("36", replace(GOOD, useful=.01, clear=.09), ("review", "conflict")),
])
def test_criteria(station, score, expected):
    assert choose(score, station) == expected


def test_daily_archive_is_only_passed_original_files(tmp_path):
    a = _photo(tmp_path)
    b = _photo(tmp_path, 2)
    c = _photo(tmp_path, 3)
    d = _photo(tmp_path, 4, NEXT, station="53")
    old = a.parent.parent / "datasets" / (MULTILABEL_NAME + ".zip")
    old.parent.mkdir()
    old.write_bytes(b"prior")
    (old.parent / "stale.jpg").write_bytes(a.read_bytes())
    (a.parent / "partial.jpg.part").write_bytes(b"partial")
    before = [p.read_bytes() for p in (a, b, c, d, old)]
    result = screen_from_disk(tmp_path, engine=_engine(GOOD, BORDER, BAD, GOOD))
    assert (result["keep"], result["review"], result["drop"]) == (2, 1, 1)
    assert len(result["zip_files"]) == 2
    assert all(Path(result[k]).is_file() for k in ("csv", "manifest", "review_path"))
    assert [p.read_bytes() for p in (a, b, c, d, old)] == before
    for src, path in zip((a, d), result["zip_files"]):
        assert Path(path).name == old.name
        with zipfile.ZipFile(path) as z:
            assert z.testzip() is None
            assert z.namelist() == [f"images/{src.name}"]
            assert z.read(z.namelist()[0]) == src.read_bytes()
    later = screen_from_disk(tmp_path / DATE, engine=_engine(BAD, BORDER, BAD))
    assert later["total"] == 3 and later["zip_files"] == []
    assert later["days"][0]["trucks_without_keep"] == ["truck"]
    assert later["output_dir"] != result["output_dir"]
    assert all(Path(f).exists() for f in result["zip_files"])


def test_bad_names_broken_images_and_collisions_are_not_packed(tmp_path):
    a = _photo(tmp_path)
    _photo(tmp_path, truck="other")
    _photo(tmp_path, 2, station="72")
    _photo(tmp_path, 3).write_bytes(b"no image")
    Image.new("RGB", (20, 20)).save(_photo(tmp_path, 4))
    _photo(tmp_path, 5, label="unknown_0")
    _photo(tmp_path, 6, label="medium_105")
    (a.parent / "wrong.jpg").write_bytes(a.read_bytes())
    res = screen_from_disk(tmp_path, engine=_engine())
    assert not res["zip_files"]
    m = _manifest(res)
    reasons = [r["reason"] for r in m["rows"]]
    assert sorted(reasons) == sorted(["station", "name", "decode", "shape", "collision", "collision", "label", "label"])
    assert res["review"] == len(reasons)
    bad = next(r["id"] for r in m["rows"] if r["reason"] == "decode")
    with pytest.raises(ValueError, match="无法应用"):
        screen_from_disk(tmp_path, review=_export(tmp_path, res, {bad: "keep"}), engine=_engine())


def test_unsafe_input_and_date_selection(tmp_path):
    src = _photo(tmp_path)
    for dates in [["../bad"], ["2026-02-30"], "2026-12-25", []]:
        with pytest.raises(ValueError):
            screen_from_disk(tmp_path, dates=dates, engine=_engine())
    with pytest.raises(ValueError, match="日期"):
        screen_from_disk(tmp_path / DATE, dates=[NEXT], engine=_engine())
    with pytest.raises(ValueError, match="输出目录"):
        screen_from_disk(tmp_path, output_dir=src.parent, engine=_engine())
    with pytest.raises(ValueError, match="未找到原图"):
        screen_from_disk(tmp_path, dates=[NEXT], engine=_engine())
    with pytest.raises(ValueError, match="不匹配"):
        screen_from_disk(tmp_path, sources=[tmp_path / "other.jpg"], engine=_engine())


def test_skip_symbolic_links(tmp_path):
    src = _photo(tmp_path)
    target = src.with_name(src.stem + "1.jpg")
    try:
        target.symlink_to(src)
    except OSError:
        pytest.skip("此系统不允许创建符号链接")
    res = screen_from_disk(tmp_path, engine=_engine())
    assert [r["reason"] for r in _manifest(res)["rows"]] == ["ok", "symlink"]
    assert res["review"] == res["keep"] == 1


def test_review_replay_rejects_other_files_and_new_decisions(tmp_path):
    a = _photo(tmp_path)
    b = _photo(tmp_path, 2)
    _photo(tmp_path, 3, day=NEXT)
    original = screen_from_disk(tmp_path, dates=[DATE], scan_only=True, engine=_engine(GOOD, BORDER))
    assert not original["zip_files"] and original["total"] == 2
    edits = {"000001": "drop", "000002": "keep"}
    saved = _export(tmp_path, original, edits)
    result = screen_from_disk(tmp_path, review=saved, engine=_engine(GOOD, BORDER))
    assert result["total"] == 2
    assert _manifest(result)["batch"] == _manifest(original)["batch"]
    with zipfile.ZipFile(result["zip_files"][0]) as z:
        assert z.namelist() == [f"images/{b.name}"]
    with pytest.raises(ValueError, match="不匹配"):
        screen_from_disk(tmp_path, review=saved, engine=_engine(GOOD, GOOD))
    a.write_bytes(b.read_bytes())
    with pytest.raises(ValueError, match="不匹配"):
        screen_from_disk(tmp_path, review=saved, engine=_engine(GOOD, BORDER))


def test_review_replay_preserves_download_scope(tmp_path):
    a = _photo(tmp_path)
    _photo(tmp_path, 2)
    original = screen_from_disk(tmp_path, sources=[a], engine=_engine(BORDER))
    saved = _export(tmp_path, original, {"000001": "keep"})
    _photo(tmp_path, 3)
    new = screen_from_disk(tmp_path, review=saved, engine=_engine(BORDER))
    assert new["total"] == new["keep"] == 1 and _manifest(new)["scoped"]
    for extra in [
        {"scope": ["../data.jpg"]}, {"version": "old"}, {"scope": None},
        {"changes": {"not_an_id": "keep"}}, {"changes": {"000001": "yes"}},
    ]:
        saved = _export(tmp_path, original, extra.pop("changes", {}), **extra)
        with pytest.raises(ValueError):
            screen_from_disk(tmp_path, review=saved, engine=_engine(BORDER, GOOD, GOOD))


def test_cancelled_or_changed_during_pack_is_atomic(tmp_path):
    src = _photo(tmp_path)
    stop = False

    def check():
        if stop:
            raise TaskCancelled("测试取消")

    dest = tmp_path / "result"
    with pytest.raises(TaskCancelled):
        for event in iter_screen(tmp_path, engine=_engine(), output_dir=dest, check=check):
            stop = "按日打包" in event["message"]
    assert not list(dest.iterdir())
    with pytest.raises(ValueError, match="发生了变化"):
        for event in iter_screen(tmp_path, engine=_engine(), output_dir=dest):
            if "按日打包" in event["message"]:
                src.write_bytes(b"changed")
    assert not list(dest.iterdir())


def test_mismatched_model_fails_closed_before_downloading(monkeypatch, tmp_path):
    model = tmp_path / "model.onnx"
    monkeypatch.setenv("SHENGLONG_SCREEN_MODEL", str(model))
    download = MagicMock()
    monkeypatch.setattr(screen_route, "iter_download_images", download)
    with pytest.raises(FileNotFoundError):
        run_screen_request(tmp_path, parse_screen_request(COMBO), lambda _: None)
    model.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="不匹配"):
        ScreeningModel()
    download.assert_not_called()
    assert not list(tmp_path.rglob("*.zip"))



@pytest.mark.parametrize("message", [
    "如何自动筛图打包 2026-12-25 的【盛隆】检判原图",
    "不要" + COMBO,
    "取消" + ALL,
    "如果" + COMBO,
    LOCAL + "并上传金睛",
    LOCAL + "并删除不合格的图",
    LOCAL + "和永锋",
    LOCAL + "并合并打包",
    "自动筛图并打包【盛隆】原图",
    "下载全部日期的【盛隆】原图并自动筛图",
    "请问" + COMBO + "吗",
    "应用【盛隆】筛图复核并打包 relative.json",
])
def test_ambiguous_commands_cannot_fall_into_legacy_pack_or_download(message):
    assert mentions_shenglong_screen(message)
    assert not is_shenglong_multilabel_pack(message)
    assert not is_shenglong_image_download(message)
    with pytest.raises(ValueError):
        parse_screen_request(message)


def test_offline_and_online_route_are_separate(tmp_path):
    for text in (LOCAL, ALL, f"自动筛选已下载的【盛隆】{DATE} 原图并打包多标签",
                 f"上次下载的【盛隆】原图 {DATE} 自动筛图并打包"):
        req = parse_screen_request(text)
        assert req.download is False and req.scan_only is False
        assert req.dates == (None if text == ALL else [DATE])
    assert parse_screen_request(f"只筛图 {DATE} 的【盛隆】检判原图").scan_only
    assert parse_screen_request(f"自动筛图 {DATE}、2026-12-28 盛隆原图").dates == [DATE, "2026-12-28"]
    assert parse_screen_request(f"盛隆检判原图 {DATE} 至 {NEXT} 自动筛图").dates == [DATE, NEXT]
    path = tmp_path / "镔鑫与盛隆" / "测试 复核意见.json"
    assert parse_screen_request(f'应用【盛隆】筛图复核并打包 "{path}"').review == path
    assert parse_screen_request(COMBO).download
    assert is_shenglong_image_download(f"下载 {DATE} 的【盛隆】检判原图")
    assert is_shenglong_multilabel_pack("确认打包保存目录下已筛完的【盛隆】废钢多标签分类数据集")


@pytest.fixture
def agent(monkeypatch):
    obj = core.SteelCoilAgent()
    obj.client = None
    monkeypatch.setattr(screen_route, "ScreeningModel", _engine)
    monkeypatch.setattr(core.credential_store, "get_saved_username", lambda _: "")
    yield obj
    obj.close()


def test_local_review_from_gradio_quick_prompt(tmp_path, monkeypatch):
    import app
    from agent import artifacts

    _photo(tmp_path)
    remote = MagicMock()
    monkeypatch.setattr(screen_route, "ScreeningModel", _engine)
    monkeypatch.setattr(screen_route, "iter_download_images", remote)
    monkeypatch.setattr(app, "_save_download_dir_preference", lambda _: None)
    monkeypatch.setattr(artifacts, "ARTIFACT_HISTORY_PATH", tmp_path / "history.json")
    project, business, command = "盛隆钢铁", "废钢检判原图采集", "本地初筛、复核并上传分类图"
    message = app._quick_prompts()[project][business][command]
    demo = app.build_ui()
    route = next(f.fn for f in demo.fns.values() if getattr(f.fn, "__name__", "") == "_cancelled_route_handler")
    session = {"pending_shenglong_report_dates": True, "pending_shenglong_dates": True}
    frames = list(route(message, [{"role": "user", "content": message}], session,
                        str(tmp_path), project, business, command))
    final = frames[-1][2]
    run = final["current_run"]
    assert run["status"] == "success", frames[-1][0][-1]
    assert not final.get("pending_shenglong_report_dates") and not final.get("pending_shenglong_dates")
    assert Path(run["output_dirs"][0], "复核.html").is_file()
    assert not list(tmp_path.rglob("*.zip"))
    remote.assert_not_called()


def test_local_agent_no_credentials_no_network(agent, tmp_path, monkeypatch):
    _photo(tmp_path)
    creds, remote = MagicMock(), MagicMock()
    monkeypatch.setattr(core.credential_store, "missing_systems", creds)
    monkeypatch.setattr(screen_route, "iter_download_images", remote)
    cb = []
    (tmp_path / "download_progress.log").write_text("old")
    original = core.new_run("盛隆", "废钢检判原图采集", ALL, str(tmp_path)).to_dict()
    reply, session = agent.chat(
        ALL, {"messages": [], "current_run": original}, on_status=cb.append, output_dir=str(tmp_path)
    )
    assert "已入包 1 张" in reply and session["messages"] == []
    run = session["current_run"]
    assert {a["kind"] for a in run["artifacts"]} == {"zip", "csv", "json", "html"}
    assert Path(run["output_dirs"][0], "复核.html").is_file()
    assert run["log_path"] is None
    assert any("已筛选" in msg for msg in cb)
    res = {"manifest": str(Path(run["output_dirs"][0], "manifest.json"))}
    saved = _export(tmp_path, res, {"000001": "drop"})
    reply, new = agent.chat(f"应用【盛隆】筛图复核并打包 {saved}", {}, output_dir=str(tmp_path))
    assert "未生成 ZIP" in reply and len(new["current_run"]["artifacts"]) == 3
    creds.assert_not_called()
    remote.assert_not_called()


def test_agent_preflight_cancel_and_error(agent, tmp_path):
    reply, _ = agent.chat(LOCAL, {})
    assert "保存路径" in reply
    _, session = agent.chat(LOCAL, {}, output_dir=str(tmp_path))
    assert session["_run_failed"] is True
    stop = threading.Event()
    stop.set()
    _, session = agent.chat(LOCAL, {}, output_dir=str(tmp_path), cancel_event=stop)
    assert session["_run_cancelled"] is True
    assert not list(tmp_path.iterdir())


def test_login_then_resume_uses_original_download_dates(agent, monkeypatch, tmp_path):
    missing = MagicMock(side_effect=[[core.SHENGLONG_SCRAP], []])
    monkeypatch.setattr(core.credential_store, "missing_systems", missing)
    source = _photo(tmp_path)
    download = MagicMock(return_value=iter([{"type": "done", "result": {
        "source_files": [str(source)], "failed": 0, "zip_files": [], "success": 1, "skipped_existing": 0,
    }}]))
    monkeypatch.setattr(screen_route, "iter_download_images", download)
    monkeypatch.setattr(screen_route, "parse_requested_dates", MagicMock(side_effect=[[DATE], [NEXT]]))
    reply, session = agent.chat(COMBO.replace(DATE, "昨天"), {}, output_dir=str(tmp_path))
    assert "需要登录" in reply and session["pending_auth"]["tool_args"]["dates"] == [DATE]
    download.assert_not_called()
    reply, session = agent.resume_pending_auth(session)
    download.assert_called_once_with(output_dir=str(tmp_path), dates=[DATE], include_sources=True)
    assert not session.get("pending_auth") and "已入包 1 张" in reply


@pytest.mark.parametrize("failed,files", [(1, ["partial.jpg"]), (0, [])])
def test_partial_and_empty_download_do_not_pack_old_files(tmp_path, monkeypatch, failed, files):
    _photo(tmp_path)
    monkeypatch.setattr(screen_route, "ScreeningModel", _engine)
    monkeypatch.setattr(screen_route, "iter_download_images", lambda **kw: iter([{
        "type": "done", "result": {"failed": failed, "source_files": files, "zip_files": []},
    }]))
    result = run_screen_request(tmp_path, parse_screen_request(COMBO), lambda _: None)
    assert "未生成新的分类包" in result["error"] and not result["zip_files"]
    assert not list(tmp_path.rglob("*.zip"))


def test_real_downloader_uses_current_files_only_for_both_new_and_resume(tmp_path, monkeypatch):
    old = _photo(tmp_path, 9, truck="old")
    client = MagicMock()
    client.__enter__.return_value = client
    client.query_list_by_date.return_value = [
        SimpleNamespace(create_time="00:00", flow_code="flow1", car_number="A1", station_number="53")
    ]
    client.get_detail_by_flow.return_value = {
        "manualCheckResultVO": {"avgResult": [{"steelType": 1, "avgRate": 1}]},
        "totalCheckResult": {"allOriginImageUrls": ["mock://1", "mock://2"]},
    }
    fetch = MagicMock(side_effect=lambda client, url, dest: dest.write_bytes(old.read_bytes()))
    sync = MagicMock(return_value=downloader.SyncResult(ok=True, skipped=False))
    monkeypatch.setattr(downloader, "ShenglongClient", lambda: client)
    monkeypatch.setattr(downloader, "_download_image", fetch)
    monkeypatch.setattr(downloader, "sync_date_folder", sync)
    monkeypatch.setattr(screen_route, "ScreeningModel", lambda: _engine(GOOD, BAD))
    for message in ("新下载 2 张", "复用 2 张"):
        result = run_screen_request(tmp_path, parse_screen_request(COMBO), lambda _: None)
        assert message in result["summary_text"]
        assert len(result["zip_files"]) == 3
        assert result["total"] == 2 and result["keep"] == 1 and result["drop"] == 1
        assert _manifest(result)["scoped"]
        with zipfile.ZipFile(result["zip_files"][-1]) as z:
            assert z.namelist() == ["images/20261225_zhongfei1_100_53_1_1.jpg"]
    assert fetch.call_count == sync.call_count == 2


def test_history_opens_review_in_new_tab_only_for_screen_run(tmp_path):
    import app
    review = tmp_path / "复核.html"
    review.write_text("<!doctype html>", encoding="utf-8")

    def markup(command):
        return app._artifact_history_html(
            {"command": command}, [str(review)], title="文档", empty_text="空", status_label="成功"
        )

    assert 'target="_blank" rel="noopener noreferrer"' in markup(ALL)
    assert "打开复核页" in markup(ALL)
    assert "下载文件" in markup("其他任务")
    assert "打开复核页" not in markup("其他任务")

def test_ground_and_equipment_behind_truck_only_trigger_review_at_53():
    conflict = replace(GOOD, outside=.42, magnet=.13, material=.51)
    assert choose(conflict, "53") == ("review", "background")
    assert choose(conflict, "36") == ("keep", "ok")


def test_label_holds_whole_car_but_images_still_checked(tmp_path):
    _photo(tmp_path, 1, label="unknown_0")
    _photo(tmp_path, 2, label="unknown_0")
    _photo(tmp_path, 3, label="unknown_0")
    _photo(tmp_path, 4, truck="other")
    res = screen_from_disk(tmp_path, engine=_engine(GOOD, GOOD, BORDER, BAD))
    m = _manifest(res)
    rows = [r for r in m["rows"] if r["truck"] == "truck"]
    assert (res["review"], res["drop"], res["keep"]) == (2, 1, 1)
    assert res["pending_labels"] == 2 and res["label_trucks"] == 1
    assert res["days"][0]["label_issues"] == {"truck": 3}
    assert [r["image_decision"] for r in rows] == ["keep", "review", "drop"]
    assert [r["reason"] for r in rows] == ["label", "label", "yard"]
    with zipfile.ZipFile(res["zip_files"][0]) as z:
        assert len(z.namelist()) == 1
        assert "unknown" not in z.namelist()[0]
    for r in rows:
        with pytest.raises(ValueError, match="无法应用"):
            screen_from_disk(tmp_path, review=_export(tmp_path, res, {r["id"]: "keep"}),
                             engine=_engine(GOOD, GOOD, BORDER, BAD))
