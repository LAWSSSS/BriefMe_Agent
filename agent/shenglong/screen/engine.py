"""盛隆 36、53 号点位。使用冻结的 ONNX 模型和 CPU，不调用外部服务。"""
from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image


MODEL_FILE = "shenglong-screen-v5.onnx"
MODEL_SHA256 = "c1e28ea868773070d4e62b196aa558d0e908b344dbba81353609beda1a643349"
VERSION = "sl-v5.1"
STATIONS = frozenset({"36", "53"})
REASONS = {
    "ok": "斗内废钢可辨",
    "learned_keep": "回流模型判断可入包",
    "learned_drop": "回流模型判断不入包",
    "learned_conflict": "回流模型和基础判断有分歧，请核对",
    "background": "车外或设备的局部特征强于废钢，需核对取景",
    "novel": "局部纹理与常见废钢图差异较大",
    "blur": "画面模糊或可辨纹理极少",
    "outside": "主要拍到车斗外",
    "equipment": "吸盘或设备遮挡主体",
    "empty": "斗底裸露，余料很少",
    "absent": "未看清斗内废钢",
    "soft": "清晰度临界",
    "crop": "设备或车外区域占比较大",
    "sparse": "斗内可见废钢偏少",
    "yard": "没有拍到有效的车斗近景",
    "view": "取景与已校准的车斗画面差异较大",
    "conflict": "局部取景与整图废钢判断不一致",
    "side": "车斗偏出画面，需核对侧栏",
    "station": "此点位未校准",
    "label": "缺少料型信息，请核对分类标签",
    "name": "名称或日期与下载规则不符",
    "shape": "画幅与样本不符",
    "collision": "当天有重名文件，无法安全入包",
    "decode": "文件损坏或无法解码",
    "symlink": "已跳过符号链接",
    "unreadable": "无法读取文件",
}
BLOCKED = frozenset({"collision", "decode", "symlink", "unreadable", "name"})


@dataclass(frozen=True)
class Scores:
    # 分类响应均为辅助信号，不是分割面积、真实概率或料型占比。
    visibility: float
    material: float
    right_material: float
    floor: float
    outside: float
    magnet: float
    lap: float
    grad: float
    right_lap: float
    right_grad: float
    wall_x: float
    wall_peak: float
    global_material: float
    inspection_view: float
    center_material: float
    all_floor: float
    useful: float
    clear: float
    offcenter: float
    familiarity: float

    def serializable(self) -> dict:
        return {k: round(float(v), 6) for k, v in asdict(self).items()}


def choose(s: Scores, station: str) -> tuple[str, str]:
    """仅排除证据一致的废图。分歧、未校准或临界帧默认留给复核。"""
    if station not in STATIONS:
        return "review", "station"
    return choose_base(s, station)


def choose_base(s: Scores, station: str = "") -> tuple[str, str]:
    """共用画面判断。永锋不套用盛隆 36、53 的机位特例。"""
    if s.inspection_view < .18:
        return ("review", "view") if s.clear >= .65 else ("drop", "yard")
    # 平整钢板、暗部有时也缺少纹理。除极度模糊外，结合模型判断。
    soft = s.grad < 31 and s.lap < 26
    right_soft = station == "36" and s.right_grad < 32 and s.right_lap < 25
    if (s.grad < 15 and s.lap < 9) or (
        (soft or right_soft) and s.clear < .18 and s.useful < .30
        and s.global_material < .55
    ):
        return "drop", "blur"

    # 36 号常偏向画面右侧，53 号也有从正上方拍摄、同时露出两侧栏杆的画面。
    side = station == "36" and s.wall_peak >= .50 and s.wall_x > .50 and s.material < .70
    outside = (side and s.wall_x >= .65 and s.wall_peak >= .60 and s.material < .60)
    blocked = s.magnet >= .46 or (s.magnet >= .30 and s.right_material < .24 and station == "36")
    empty = s.all_floor > .53 or (station == "36" and s.floor > .52 and s.right_material < .25)
    if outside or s.offcenter > .50 or s.outside > .60:
        # 偶尔从相反方向看车斗，栏杆会出现在右边。整图和侧栏冲突时保留复核。
        if outside and s.offcenter < .25 and s.global_material >= .70 and s.useful >= .25:
            return "review", "side"
        if (outside or s.offcenter > .85 or s.outside > .65) and s.clear < .35 and s.useful < .68:
            return "drop", "outside"
        if s.useful >= .18 or s.clear >= .20:
            return "review", "side"
    if blocked and s.useful < .50 and s.clear < .45:
        return "drop", "equipment"
    if s.useful < .20 and s.clear < .22:
        if s.global_material >= .65 or (s.material > .42 and s.visibility > .60):
            return "review", "conflict"
        return "drop", "empty" if empty or s.all_floor > .38 else "absent"
    if s.inspection_view < .48:
        return "review", "view"
    if s.grad < 50 or right_soft:
        return "review", "soft"
    if blocked or s.magnet >= .32:
        return "review", "crop"
    if side and s.clear < .80:
        return "review", "side"
    if empty or s.material < .15:
        return "review", "conflict" if s.clear >= .60 else "sparse"
    if s.useful < .70 or s.clear < .55:
        return "review", "sparse" if s.global_material < .55 else "conflict"
    # 和清晰样本的 5×5 特征均值做余弦比较。罕见内容只交复核，不直接排除。
    if s.familiarity < .643:
        return "review", "novel"
    # 53 号相机可能隔着车斗看见场地上的废钢。局部非主体信号更强时只交复核。
    if station == "53" and s.outside + s.magnet > s.material:
        return "review", "background"
    return "keep", "ok"


def resolve_model_path(path=None) -> Path:
    configured = path or os.getenv("SHENGLONG_SCREEN_MODEL", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    folder = Path(__file__).resolve().parent
    if folder.parent.name == "shenglong":  # BriefMe 仓库
        return folder.parents[2] / ".runtime" / "models" / MODEL_FILE
    return folder.parent / "models" / MODEL_FILE  # 离线独立包


def _sharpness(im: Image.Image, np):
    # 固定尺度计算整幅和料堆一侧的高频信息，避开时间和点位水印。
    gray = im.resize((960, 540), Image.Resampling.BILINEAR).convert("L")
    x = np.asarray(gray, dtype=np.float32)[54:438, :]
    a, b = x[1:-1, :-2], x[1:-1, 2:]
    c, d = x[:-2, 1:-1], x[2:, 1:-1]
    lap = np.abs(a + b + c + d - 4 * x[1:-1, 1:-1])
    grad = np.sqrt((b - a) ** 2 + (d - c) ** 2)
    return [float(np.percentile(v, 99)) for v in (lap, grad, lap[:, 500:], grad[:, 500:])]


class ScreeningModel:
    """同一批次复用一个推理会话。没有权重时禁止回退到未筛选打包。"""

    def __init__(self, path=None, *, threads=4):
        model = resolve_model_path(path)
        if not model.is_file():
            raise FileNotFoundError(
                f"未找到盛隆筛图模型 {model}。请安装私有离线包或配置 SHENGLONG_SCREEN_MODEL。"
            )
        with model.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != MODEL_SHA256:
                raise ValueError(f"盛隆筛图权重与 {VERSION} 不匹配，未打包。请检查模型版本。")
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError("请先从私有离线包安装筛图依赖，或安装 requirements-screening.txt。") from exc
        ort.disable_telemetry_events()
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(threads, os.cpu_count() or 1)
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(model), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.np = np

    def score(self, im: Image.Image) -> Scores:
        return self.measure(im)[0]

    def measure(self, im: Image.Image):
        """一遍推理同时返回规则分数和两个局部分类网格。"""
        np = self.np
        img = im.resize((640, 640), Image.Resampling.BILINEAR)
        x = np.asarray(img, dtype=np.float32).transpose(2, 0, 1)[None].copy() / np.float32(255.)
        vis, heat, wall, overview, quality, familiarity = self.session.run(
            ["visibility", "patches", "rails", "overview", "quality", "familiarity"], {"images": x}
        )
        if not all(np.isfinite(t).all() for t in (vis, heat, wall, overview, quality, familiarity)):
            raise RuntimeError("模型输出异常，已停止本次打包。")
        # 36 号相机通常从左侧向右拍。侧栏偏右时，画面左侧的废钢可能位于车外。
        h = heat[0, 1:-1]
        cols = wall[0, 2:-2, :, 1].mean(axis=0)
        return Scores(
            float(vis.item()), float(h[:, :, 0].mean()), float(h[:, 5:, 0].mean()),
            float(h[:, 5:, 1].mean()), float(h[:, :, 2].mean()), float(h[:, :, 3].mean()),
            *_sharpness(im, np),
            (int(cols.argmax()) + .5) / len(cols), float(cols.max()),
            float(overview[0, 0]), float(overview[0, 1]),
            float(h[:, 2:-2, 0].mean()), float(h[:, :, 1].mean()),
            *map(float, quality[0]), float(familiarity.item()),
        ), heat[0], wall[0]
