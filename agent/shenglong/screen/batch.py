"""只读原图，按批次生成可撤销的筛选清单、离线复核页和原图 ZIP。"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import tempfile
import uuid
import zipfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from PIL import Image, ImageOps

from . import classifier, feedback, learning
from .engine import BLOCKED, MODEL_SHA256, REASONS, STATIONS, VERSION, Scores, ScreeningModel, choose, choose_base
from .review import write_review


DATASET = "废钢多标签分类数据集.zip"
LABEL = re.compile(r"[a-zA-Z][a-zA-Z0-9]*_[0-9]{1,3}(?:_[a-zA-Z][a-zA-Z0-9]*_[0-9]{1,3})*")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
FORM = re.compile(r"([0-9]{8})_([^/\\:\x00-\x1f]+)_([0-9]+)_([0-9]+)_([0-9]+)")
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
STATUS = {"keep": "入包", "review": "待复核", "drop": "不入包"}


def _input_dirs(root, dates):
    if not root.is_dir():
        raise FileNotFoundError(f"找不到原图目录 {root}")
    if DAY.fullmatch(root.name):  # 也接受直接选中某一天
        if dates is not None and list(dates) != [root.name]:
            raise ValueError("选择的日期与单日目录不符，请改选上一级目录。")
        dates, root = [root.name], root.parent
    if dates is None:
        dates = sorted(p.name for p in root.iterdir() if DAY.fullmatch(p.name) and p.is_dir())
    if not dates or isinstance(dates, str):
        raise ValueError("请选择含 YYYY-MM-DD/车次/原图 的目录，并核对日期。")
    selected = []
    for day in dates:
        if not isinstance(day, str) or not DAY.fullmatch(day):
            raise ValueError(f"日期格式错误 {day!r}，应为 YYYY-MM-DD。")
        date.fromisoformat(day)
        if day not in selected:
            selected.append(day)
    return root, selected


def _sources(root, selected, check):
    files = []
    for day in selected:
        folder = root / day
        if folder.is_symlink():
            raise ValueError(f"日期目录不能是符号链接 {day}")
        if not folder.is_dir():
            continue
        for truck in sorted(folder.iterdir()):
            check()
            if truck.name.casefold() == "datasets" or truck.name.startswith("."):
                continue
            if truck.is_symlink():
                raise ValueError(f"车次目录不能是符号链接 {truck.name}")
            if not truck.is_dir():
                continue
            for src in sorted(truck.iterdir()):
                if src.name.startswith(".") or src.suffix.lower() not in EXTS:
                    continue
                if src.is_symlink() or src.is_file():
                    files.append(src)
    if not files:
        raise ValueError("未找到原图。请选择包含「日期/车次/原图」的原图下载目录。")
    return files


def _raw(root, src):
    if (src.is_symlink() or src.parent.is_symlink() or src.parent.parent.is_symlink()
            or not src.resolve().is_relative_to(root)):
        raise ValueError(f"原图位置异常 {src.name}，已停止。")
    return src.read_bytes()


def _inspect(root, src, model, duplicate, preview, head=None, site_id="shenglong"):
    day = src.parent.parent.name
    relative = src.relative_to(root).as_posix()
    match = FORM.fullmatch(src.stem)
    station = match[3] if match else ""
    row = dict(
        path=relative, day=day, station=station, truck=src.parent.name,
        number=match[4] if match else "", frame=match[5] if match else "",
        sha256="", decision="review", reason="unreadable", scores={},
    )
    if src.is_symlink():
        row["reason"] = "symlink"
        return row
    try:
        data = _raw(root, src)
    except OSError:
        return row
    row["sha256"] = hashlib.sha256(data).hexdigest()
    try:
        with Image.open(io.BytesIO(data)) as original:
            original.draft("RGB", (960, 540))
            im = ImageOps.exif_transpose(original).convert("RGB")
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        row["reason"] = "decode"
        return row
    if duplicate:
        row["reason"] = "collision"
    elif (not match or match[1] != day.replace("-", "")
          or not int(match[4]) or not int(match[5])):
        row["reason"] = "name"
    else:
        # 缺人工料型不应让整车跳过图像判断。画面结论和能否作为训练样本分开记。
        valid_label = (LABEL.fullmatch(match[2]) and "unknown" not in match[2].lower()
                       and 0 < max(map(int, match[2].split("_")[1::2])) <= 100)
        if site_id == "binxin":
            valid_label = True  # 已逐图核对车次元数据及原始料型占比
        if site_id == "yongfeng":
            from agent.yongfeng.scrap_dict import DOWNLOAD_MAIN_TYPES
            names = {en: zh for zh, en in DOWNLOAD_MAIN_TYPES.values()}
            label = match[2]
            valid_label = (label in names and src.parent.name.startswith(day + "_")
                           and re.search(r"_" + re.escape(names[label]) + r"(?:_[0-9]+)?$", src.parent.name) is not None)
        if (site_id == "shenglong" and station not in STATIONS) or not int(station):
            row["reason"] = "station"
        elif im.width < 640 or abs(im.width / im.height - 16 / 9) > .10:
            row["reason"] = "shape"
        else:
            if head and valid_label:
                scores, patches, rails = model.measure(im)
                values = classifier.features(scores, patches, rails, station)
                base, reason = choose(scores, station)
                choice, why, p = classifier.decide(head, station, base, reason, values)
                row.update(base_decision=base, base_reason=reason, decision=choice, reason=why,
                           head_score=None if p is None else round(p, 6))
            else:
                scores = model.score(im)
                row["decision"], row["reason"] = choose_base(scores) if site_id != "shenglong" else choose(scores, station)
            row["scores"] = scores.serializable()
        if not valid_label:
            row["needs_label"] = True
            row["image_decision"], row["image_reason"] = row["decision"], row["reason"]
            if row["decision"] != "drop":
                row["decision"], row["reason"] = "review", "label"
    im.thumbnail((560, 315), Image.Resampling.BILINEAR)
    im.save(preview, "JPEG", quality=78)
    return row


def _load_review(path):
    if not path:
        return None
    file = Path(path).expanduser()
    if file.suffix.lower() != ".json" or not file.is_file():
        raise ValueError("请选择复核页导出的 JSON 文件。")
    doc = json.loads(file.read_text(encoding="utf-8-sig"))
    if (not isinstance(doc, dict) or doc.get("version") != VERSION
            or not isinstance(doc.get("dates"), list) or not doc["dates"]):
        raise ValueError("请使用当前模型版本复核页导出的 JSON 文件。")
    if "review_id" in doc and (not isinstance(doc["review_id"], str)
                               or not re.fullmatch(r"[a-f0-9]{24}", doc["review_id"])):
        raise ValueError("复核批次编号无效。")
    return doc


def _batch_id(rows, selected, scoped, head):
    # 绑定版本、文件相对位置与内容，拒绝将旧复核结果套到已变化的目录。
    identity = [VERSION, MODEL_SHA256, selected, scoped]
    if rows and rows[0].get("site") in ("yongfeng", "binxin"):
        identity.append(rows[0]["site"])
    if head:
        identity.append(head)  # 基础版沿用原指纹，旧的复核意见仍可回放。
    digest = hashlib.sha256(json.dumps(identity).encode())
    for row in rows:
        digest.update(json.dumps([row[k] for k in ("path", "sha256", "decision", "reason")],
                                 ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def _review_decisions(rows, payload, selected, scoped, head=""):
    batch = _batch_id(rows, selected, scoped, head)
    overrides = {}
    if payload is not None:
        if payload["dates"] != selected or payload.get("batch") != batch or payload.get("head", "") != head:
            raise ValueError("复核文件与原图、日期或模型版本不匹配，未生成新包。")
        overrides = payload.get("changes")
        if not isinstance(overrides, dict) or not set(overrides).issubset({r["id"] for r in rows}):
            raise ValueError("复核文件包含未知图片。")
    for row in rows:
        manual = overrides.get(row["id"], "")
        if row["id"] in overrides and (
            manual not in ("keep", "drop") or row["reason"] in BLOCKED or row.get("needs_label")
        ):
            raise ValueError(f"无法应用复核意见 {row['id']}，请核对原图。")
        row["manual"] = manual
        row["final"] = manual or row["decision"]
    return batch


def _pack(stage, root, selected, rows, scan_only, check, dataset=DATASET):
    days = []
    for day in selected:
        check()
        daily = [r for r in rows if r["day"] == day]
        counts = Counter(r["final"] for r in daily)
        trucks = {r["truck"] for r in daily}
        passed = {r["truck"] for r in daily if r["final"] == "keep"}
        stat = {"date": day, "total": len(daily), "zip": "",
                "trucks": len(trucks), "trucks_without_keep": sorted(trucks - passed),
                **{k: counts[k] for k in STATUS}}
        unlabeled = Counter(r["truck"] for r in daily if r.get("needs_label"))
        stat["label_issues"] = dict(sorted(unlabeled.items()))
        stat["pending_labels"] = sum(r["reason"] == "label" for r in daily)
        days.append(stat)
        if not counts["keep"] or scan_only:
            continue
        target = stage / day / "datasets" / dataset
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for row in daily:
                if row["final"] != "keep":
                    continue
                check()
                src = root / row["path"]
                data = _raw(root, src)
                if hashlib.sha256(data).hexdigest() != row["sha256"]:
                    raise ValueError(f"筛选后文件发生了变化 {src.name}，请在下载完成后重试。")
                zf.writestr("images/" + src.name, data)
        stat["zip"] = target.relative_to(stage).as_posix()
    return days


def _csv_value(v):
    # 防止任意车次目录名被表格软件当作公式处理。
    return "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v


def _write_csv(stage, rows):
    with (stage / "筛图明细.csv").open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(["编号", "日期", "点位", "车次", "图序", "自动判断", "原因", "人工修订", "最终选择",
                      "原图相对路径", "SHA256", "画面判断", "画面原因", "需补料型", *Scores.__annotations__,
                      "基础判断", "基础原因", "回流模型得分"])
        for r in rows:
            fields = [
                r["id"], r["day"], r["station"], r["truck"], r["frame"], STATUS[r["decision"]],
                REASONS[r["reason"]], STATUS.get(r["manual"], ""), STATUS[r["final"]],
                r["path"], r["sha256"], STATUS[r.get("image_decision", r["decision"])],
                REASONS[r.get("image_reason", r["reason"])], "是" if r.get("needs_label") else "",
                *(r["scores"].get(k, "") for k in Scores.__annotations__),
                STATUS.get(r.get("base_decision"), ""), REASONS.get(r.get("base_reason"), ""), r.get("head_score", ""),
            ]
            out.writerow(map(_csv_value, fields))


def _nothing():
    pass


def iter_screen(input_dir, *, dates=None, output_dir=None, model_path=None, scan_only=False,
                review=None, check=_nothing, engine=None, sources=None, interactive=False, site_id="shenglong"):
    """按指定日期处理，dates=None 表示显式选择根目录下所有日期。"""
    check()
    if interactive and (not scan_only or review is not None):
        raise ValueError("人工复核必须从未打包的初筛结果开始。")
    if not str(input_dir or "").strip():
        raise ValueError("请先选择原图下载目录。")
    external = site_id != "shenglong"
    if external and not interactive:
        raise ValueError("分类图必须先人工复核。")
    site = {"shenglong": "盛隆", "yongfeng": "永锋", "binxin": "镔鑫"}[site_id]
    payload = _load_review(review)
    if payload is not None and dates is None:
        dates = payload["dates"]
    root, selected = _input_dirs(Path(input_dir).expanduser().resolve(), dates)
    files = _sources(root, selected, check)
    original_count = len(files)
    if site_id == "binxin":
        from agent.bxsteel.screen import verified_file
        files = [p for p in files if verified_file(p, FORM.fullmatch(p.stem))]
    else:
        files = [p for p in files if not (p.parent / ".briefme_meta.json").exists()]
        if site_id == "yongfeng":
            from agent.yongfeng.scrap_dict import DOWNLOAD_MAIN_TYPES
            codes = {v[1] for v in DOWNLOAD_MAIN_TYPES.values()}
            files = [p for p in files if (m := FORM.fullmatch(p.stem)) and m[2] in codes]
        elif interactive and not sources:
            files = [p for p in files if not ((m := FORM.fullmatch(p.stem)) and
                     m[3] not in STATIONS and "_" not in m[2])]
    excluded = original_count - len(files)
    if not files:
        raise ValueError(f"未找到可核验的{site}原图，跳过 {excluded} 张。请核对厂区目录、车次记录与图片名称。")
    if payload is not None and payload.get("scope") is not None:
        scope = payload["scope"]
        if sources is not None or not isinstance(scope, list) or not all(isinstance(s, str) for s in scope):
            raise ValueError("复核范围无效。")
        allowed = {p.relative_to(root).as_posix(): p for p in files}
        if any(s not in allowed for s in scope) or len(scope) != len(set(scope)):
            raise ValueError("复核文件中的原图已移动或不存在。")
        sources = [allowed[s] for s in scope]
    if sources is not None:
        requested = {Path(p).absolute() for p in sources}
        files = [p for p in files if p in requested]
        if not files or len(requested) != len(files):
            raise ValueError("指定原图与当前目录不匹配，未生成分类包。")
    copies = Counter((p.parent.parent.name, p.name.casefold()) for p in files)
    parent = Path(output_dir).expanduser().resolve() if output_dir else root / f"{site}自动筛图"
    rel = parent.relative_to(root) if parent.is_relative_to(root) else None
    if rel is not None and rel.parts and DAY.fullmatch(rel.parts[0]):
        raise ValueError("请将筛图输出目录放在各日期原图目录之外。")
    if parent == root:
        parent = root / f"{site}自动筛图"
    if parent.is_symlink() or (output_dir and Path(output_dir).expanduser().is_symlink()):
        raise ValueError("请使用真实的筛图输出目录。")
    check()
    if engine is None:
        engine = ScreeningModel(model_path)
    requested = payload.get("head", "") if payload is not None else None
    if payload is not None and not isinstance(requested, str):
        raise ValueError("复核文件中的模型版本无效。")
    head_id, head, head_warning = ("", None, "") if external else learning.select_head(requested)
    parent.mkdir(parents=True, exist_ok=True)
    created = datetime.now().astimezone()
    target = parent / (created.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=parent) as td:
        temp = Path(td)
        stage = temp / "result"
        stage.mkdir()
        rows = []
        for i, src in enumerate(files, 1):
            check()
            uid = f"{i:06d}"
            collision = copies[(src.parent.parent.name, src.name.casefold())] > 1
            row = _inspect(root, src, engine, collision, temp / f"{uid}.jpg", head, site_id)
            if external:
                row["site"] = site_id
            row["id"] = uid
            rows.append(row)
            if i == 1 or i % 10 == 0 or i == len(files):
                yield {"type": "progress", "message": f"已筛选 {i}/{len(files)} 张"}
        batch = _review_decisions(rows, payload, selected, sources is not None, head_id)
        yield {"type": "progress", "message": "正在整理清单" if scan_only else "正在核对原图并按日打包"}
        days = _pack(stage, root, selected, rows, scan_only, check)
        manifest = {
            "version": VERSION, "model_sha256": MODEL_SHA256, "batch": batch,
            "created": created.isoformat(timespec="seconds"), "scan_only": scan_only,
            "days": days, "rows": rows, "scoped": sources is not None,
        }
        # 同一批初筛反复导出应覆盖旧意见；另起一批即使文件相同，也不能清掉上次人工标签。
        if payload is None:
            manifest["review_id"] = uuid.uuid4().hex[:24]
        elif "review_id" in payload:
            manifest["review_id"] = payload["review_id"]
        if head_id:
            manifest["head"] = head_id
        reviewed = payload is not None and not scan_only
        if reviewed:
            manifest.update(revision=feedback.revision(payload), reviewed_at=feedback.now(),
                            feedback=feedback.counts(rows))
            feedback.archive(stage, manifest, lambda r: _raw(root, root / r["path"]), check)
        if external:
            manifest["site"] = site_id
        if interactive:
            manifest["interactive"] = True
        encoded = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        (stage / "manifest.json").write_bytes(encoded)
        # 只在发起复核时保存可信的输入目录和初筛快照指纹，网页不能提供路径。
        approval = {"root": str(root), "sha256": hashlib.sha256(encoded).hexdigest()}
        del encoded
        _write_csv(stage, rows)
        write_review(stage / "复核.html", root, temp, manifest, check)
        check()
        stage.rename(target)
    warning = "" if external else learning.after_screen(model_path, folder=target, manifest=manifest if reviewed else None)
    status = {"title": "共用 v5 基础模型", "detail": f"{site}点位未单独校准，请核对入包与不入包图片"} if external else learning.status()
    counts = Counter(r["final"] for r in rows)
    packages = [str(target / d["zip"]) for d in days if d["zip"]]
    lines = [
        f"{site}离线筛图完成，共 {len(rows)} 张。",
        f"{'可入包' if scan_only else '已入包'} {counts['keep']} 张，待复核 {counts['review']} 张，"
        f"不入包 {counts['drop']} 张。原图和已有压缩包均保留。",
    ]
    lines.append(f"本批使用 {learning.name(head_id)}。{status['title']}。{status['detail']}")
    if excluded:
        lines.append(f"已跳过 {excluded} 张来源不符或无法核验的图片，不参与复核和上传。")
    if head_warning or warning:
        lines.append(head_warning + warning)
    if reviewed:
        total = sum(manifest["feedback"].values())
        lines.append(f"人工定稿与初筛不同的图片共 {total} 张。")
        if total:
            lines.append(f"回流原图与明细 「{target / feedback.FOLDER}」")
    for d in days:
        lines.append(f"- {d['date']}  通过 {d['keep']}，待复核 {d['review']}，排除 {d['drop']}"
                     if d["total"] else f"- {d['date']}  未找到原图，已跳过。")
    label_trucks = sum(len(d["label_issues"]) for d in days)
    pending = sum(d["pending_labels"] for d in days)
    if label_trucks:
        lines.append(f"{label_trucks} 个车次缺少有效料型。待复核中有 {pending} 张待补料型，"
                     f"其余 {counts['review'] - pending} 张可单独处理。请按车次核对原始记录后重跑。")
    no_pass = sum(len(d["trucks_without_keep"]) for d in days)
    if no_pass:
        lines.append(f"有 {no_pass} 个车次目录没有通过的图，可在复核页查看。")
    lines.extend([f"复核页 `{target / '复核.html'}`", f"输出目录 `{target}`"])
    if counts["review"] and not interactive:
        lines.append("待复核图默认不入包。可在复核页改选，导出意见后另存新包。")
    if interactive:
        lines.append("分类包尚未生成。请在复核页确认入包范围，未处理的待复核图默认不入包。")
    elif scan_only:
        lines.append("本次只生成清单，未打包。")
    elif not packages:
        lines.append("没有通过筛选的图片，未生成 ZIP。")
    else:
        lines.append("每天的分类包保存在该日期的 datasets 目录。")
    yield {
        "type": "result", "summary_text": "\n".join(lines), "output_dir": str(target),
        "zip_files": packages, "days": days, "review_path": str(target / "复核.html"),
        "manifest": str(target / "manifest.json"), "csv": str(target / "筛图明细.csv"),
        "total": len(rows), "pending_labels": pending, "label_trucks": label_trucks,
        "screen_model": learning.name(head_id), "learning": status, "warning": head_warning + warning,
        **({"feedback": manifest["feedback"]} if reviewed else {}),
        **({"approval": approval} if interactive else {}),
        **{k: counts[k] for k in STATUS},
    }


def screen_from_disk(input_dir, **options):
    for event in iter_screen(input_dir, **options):
        if event["type"] == "result":
            return event
    raise RuntimeError("筛图任务未结束。")
