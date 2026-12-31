"""本机 BriefMe 复核页。入口绑定已完成的初筛任务，网页无权指定文件路径。"""
from __future__ import annotations

import logging
import re
import zipfile
from functools import lru_cache
from pathlib import Path

from fastapi import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response

from agent import artifacts
from .screen import center, feedback
from .screen.approval import Approval


_PREFIX = "/briefme/shenglong-review"
_KEY = re.compile(r"[a-f0-9]{32}")
def _export_tool(review):
    return f"export_{review.site}_review"

_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}
_log = logging.getLogger(__name__)


def review_url(run, path=None):
    if not run or run.get("status") != "success":
        return ""
    for item in run.get("artifacts") or ():
        if (item.get("source_tool") in ("screen_shenglong_images", "screen_yongfeng_images", "screen_binxin_images") and item.get("kind") == "html"
                and (item.get("metadata") or {}).get("approval")
                and (not path or item.get("path") == str(path))
                and _KEY.fullmatch(item.get("artifact_id") or "")):
            return f"{_PREFIX}/{item['artifact_id']}"
    return ""


@lru_cache(maxsize=5)
def _from_history(key):
    # 运行记录由服务端生成。重启后仍能从历史任务进入同一批。
    for run in artifacts.load_artifact_history():
        if review_url(run) != f"{_PREFIX}/{key}":
            continue
        item = next(a for a in run["artifacts"] if a["artifact_id"] == key)
        snapshot = Path(item["path"]).with_name("manifest.json")
        settings = item["metadata"]["approval"]
        review = Approval(snapshot, settings["root"], settings["sha256"])
        if item["source_tool"] != f"screen_{review.site}_images":
            raise ValueError("复核任务与钢厂不符。")
        return run["run_id"], review
    raise KeyError("未找到本次复核")


def _attach(run_id, review, result):
    directory = Path(result["directory"])

    def edit(run):
        # 输出中心只展示本次最新版本，旧版目录保留。下载时的分割包不能被覆盖。
        run.artifacts = [a for a in run.artifacts if a.source_tool != _export_tool(review)]
        for day in result["days"]:
            artifacts.register_artifact(
                run, directory / day["date"] / "datasets" / review.dataset,
                kind="zip", source_tool=_export_tool(review), metadata={"date": day["date"], "review": result["revision"]},
            )
        counts = result.get("feedback", {})
        files = [("筛图明细.csv", "csv", "csv"), ("复核意见.json", "json", "changes")]
        if sum(counts.values()):
            files.append((Path(feedback.FOLDER) / feedback.INDEX, "csv", "feedback"))
        for name, kind, key in files:
            artifacts.register_artifact(run, directory / name, kind=kind, source_tool=_export_tool(review),
                                        metadata={"review": result["revision"], "file_key": key})
        artifacts.append_step(run, f"人工复核已导出 {result['keep']} 张，按日生成 {len(result['days'])} 个分类包。"
                              f"人工改判 {counts.get('removed', 0) + counts.get('rescued', 0)} 张，"
                              f"待复核定稿 {counts.get('resolved', 0)} 张。" + result.get("warning", ""))

    if review._current() != result["revision"]:
        return False
    return artifacts.update_finished_run(run_id, edit)


def _local(request, key):
    if not _KEY.fullmatch(key) or request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return False
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        return False
    if request.method == "POST":
        return (request.headers.get("origin") == f"{request.url.scheme}://{request.headers['host']}"
                and request.headers.get("x-briefme-review") == "confirm"
                and request.headers.get("content-type", "").split(";")[0].strip() == "application/json")
    return True


def _error(text, status=400):
    return JSONResponse({"error": text}, status_code=status, headers=_HEADERS)


def mount_review_routes(app, *, lookup=_from_history, on_complete=_attach):
    """与 Gradio 共用本机地址。独立预览可以绑定单个指定的批次。"""
    path = _PREFIX + "/{key}"
    if any(getattr(route, "path", None) == path for route in app.routes):
        return

    def page(request: Request, key: str):
        if not _local(request, key):
            return _error("请从本机 BriefMe 打开复核页。", 403)
        try:
            from .review_upload import last_report
            review = lookup(key)[1]
            return HTMLResponse(review.page(upload_report=last_report(review, review._current())), headers=_HEADERS)
        except (ValueError, OSError, KeyError, TypeError):
            return HTMLResponse(
                '<html lang="zh-CN"><meta charset="utf-8"><title>复核页无法打开</title>'
                '<h2>复核页无法打开</h2><p>请检查原图目录和初筛清单是否仍在原位。'
                '也可以在 BriefMe 中重新选择本地初筛。</p></html>',
                status_code=404, headers=_HEADERS,
            )

    def training(request: Request, key: str):
        if not _local(request, key):
            return _error("请从本机打开。", 403)
        try:
            return JSONResponse(lookup(key)[1].training(), headers=_HEADERS)
        except (KeyError, ValueError, OSError):
            return _error("未找到对应的初筛批次。", 404)

    def sync(request: Request, key: str, payload: dict):
        if not _local(request, key) or set(payload) != {"confirm"} or payload["confirm"] is not True:
            return _error("请从本机复核页确认同步。", 403)
        try:
            lookup(key)
        except (KeyError, ValueError, OSError):
            return _error("未找到对应的初筛批次。", 404)
        if not center.enrolled():
            return _error("请先导入本机的接入文件。", 409)
        center.kick()
        return JSONResponse({"scheduled": True}, status_code=202, headers=_HEADERS)

    def image(request: Request, key: str, uid: str, full: bool = False):
        if not _local(request, key):
            return _error("请从本机打开。", 403)
        try:
            data, mime = lookup(key)[1].image(uid, full)
            return Response(data, media_type=mime, headers=_HEADERS)
        except (ValueError, OSError, KeyError):
            return _error("原图不可用或已改变，请重新初筛。", 404)

    def publish(request: Request, key: str, payload: dict):
        if not _local(request, key):
            return _error("请从本机复核页确认导出。", 403)
        try:
            run_id, review = lookup(key)
            result = review.publish(payload)
        except KeyError:
            return _error("原任务已不在历史中，请重新初筛。", 404)
        except ValueError as exc:
            return _error(str(exc), 409)
        except (OSError, zipfile.BadZipFile):
            return _error("无法核对原图或写入分类包。请检查原文件、目录权限和剩余空间。", 409)
        if on_complete:
            try:
                result["recorded"] = on_complete(run_id, review, result)
            except Exception:
                _log.exception("复核包已生成，登记到原任务失败")
                result["recorded"] = False
        return JSONResponse(result, headers=_HEADERS)

    def upload(request: Request, key: str, payload: dict):
        if not _local(request, key):
            return _error("请从本机复核页确认上传。", 403)
        from .review_upload import submit
        try:
            run_id, review = lookup(key)
            report = submit(review, payload)
        except (KeyError, TypeError):
            return _error("未找到原任务，请从输出中心重新打开。", 404)
        except (ValueError, OSError, zipfile.BadZipFile, RuntimeError):
            return _error("无法上传。请核对最新定稿、分类包和原图，确认没有其他窗口正在提交。", 409)
        if on_complete:
            try:
                def record(run):
                    for item in run.artifacts:
                        if (item.source_tool == _export_tool(review) and item.kind == "zip"
                                and item.metadata.get("review") == report["revision"]):
                            item.metadata["classification_status"] = "verified" if report["ok"] else "unconfirmed"
                    artifacts.append_step(run, report["summary"] + report["error"])

                artifacts.update_finished_run(run_id, record)
            except Exception:
                _log.exception("登记金睛分类上传结果失败")
        return JSONResponse(report, headers=_HEADERS)

    def download(request: Request, key: str, revision: str, name: str):
        if not _local(request, key):
            return _error("请从本机打开。", 403)
        try:
            file, filename = lookup(key)[1].download(revision, name)
            return FileResponse(file, filename=filename, media_type="application/octet-stream", headers=_HEADERS)
        except (ValueError, OSError, KeyError):
            return _error("这个文件已移动或不存在，请核对导出目录。", 404)

    for suffix, endpoint, method in (
        ("", page, "GET"), ("/image/{uid}", image, "GET"), ("/training", training, "GET"),
        ("/sync", sync, "POST"), ("/export", publish, "POST"), ("/upload", upload, "POST"),
        ("/files/{revision}/{name}", download, "GET"),
    ):
        app.add_api_route(path + suffix, endpoint, methods=[method], include_in_schema=False,
                          name="shenglong_review_" + endpoint.__name__)
