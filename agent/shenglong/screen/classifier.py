"""在固定的盛隆视觉特征上训练独立的入包分类头。推理与验收共用同一决策。"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter

from .engine import MODEL_SHA256, STATIONS, VERSION, Scores

SCHEMA = "sl-quality-grid-1"
SIZE = len(Scores.__annotations__) + 4 * 4 * (4 + 3) + 1
# 未知相机、无料型、极端遮挡、陌生纹理等保护条件不能由新模型直接放行。
RESOLVABLE = frozenset({"sparse", "conflict"})


def features(scores, patches, rails, station):
    """去掉水印附近的行，再将废钢和侧栏响应各按 4×4 分区取均值。"""
    def pooled(grid):
        h, w, c = grid.shape
        blocks = grid.reshape(4, h // 4, 4, w // 4, c)
        return blocks.mean(axis=(1, 3)).ravel().tolist()

    return [*scores.serializable().values(), *pooled(patches[1:9, 1:9]),
            *pooled(rails[2:18, 2:18]), float(station == "53")]


def fingerprint(model):
    data = json.dumps(model, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def validate(model, digest):
    """仅装载绑定当前基础权重、尺寸和工艺规则的有限数值，禁止执行反序列化代码。"""
    if (not isinstance(model, dict) or model.get("schema") != SCHEMA
            or model.get("base") != MODEL_SHA256 or model.get("rules") != VERSION
            or fingerprint(model) != digest
            or not model.get("stations") or not set(model["stations"]) <= STATIONS):
        raise ValueError("筛图分类头与当前基础模型不匹配。")
    for field in ("mean", "scale", "weights"):
        values = model[field]
        if len(values) != SIZE or not all(math.isfinite(v) for v in values):
            raise ValueError("筛图分类头参数无效。")
    if min(model["scale"]) <= 0 or not math.isfinite(model["bias"]):
        raise ValueError("筛图分类头参数无效。")


def probability(model, x):
    if len(x) != SIZE or not all(map(math.isfinite, x)):
        raise ValueError("图片特征异常。")
    logit = model["bias"] + sum(
        w * max(-4., min(4., (value - mu) / sd))
        for w, value, mu, sd in zip(model["weights"], x, model["mean"], model["scale"])
    )
    return 1 / (1 + math.exp(-max(-35., min(35., logit))))


def decide(model, station, decision, reason, x):
    """保留硬性限制。初筛有明确结论时，强分歧最多升级为人工复核。"""
    if model is None or station not in model["stations"]:
        return decision, reason, None
    p = probability(model, x)
    if decision == "review" and reason in RESOLVABLE:
        if p >= .90:
            return "keep", "learned_keep", p
        if p <= .10:
            return "drop", "learned_drop", p
    if (decision == "keep" and p < .05) or (decision == "drop" and p > .95):
        return "review", "learned_conflict", p
    return decision, reason, p


def fit(train, stations):
    """带 L2 正则的逻辑回归。按类别和车次平衡，避免长连拍主导训练。"""
    import numpy as np

    x = np.asarray([r["features"] for r in train], dtype=np.float64)
    y = np.asarray([r["label"] == "keep" for r in train], dtype=np.float64)
    if x.shape != (len(y), SIZE) or not np.isfinite(x).all() or len(set(y)) != 2:
        raise ValueError("训练特征或类别无效。")
    counts = Counter((r["group"], r["label"]) for r in train)
    weight = np.array([1. / counts[r["group"], r["label"]] for r in train])
    for label in (0, 1):
        weight[y == label] *= .5 / weight[y == label].sum()
    # 用显式单轴归约，避免小矩阵在不同 CPU 数学库上走不同的矩阵乘法路径。
    mean = np.einsum("i,ij->j", weight, x)
    sd = np.maximum(.03, np.sqrt(np.einsum("i,ij->j", weight, (x - mean) ** 2)))
    x = np.clip((x - mean) / sd, -4., 4.)
    x = np.column_stack([x, np.ones(len(y))])
    beta = np.zeros(SIZE + 1)
    # 固定正则强度和步长上界，不使用留出车次调参。
    rate = 1 / (.25 * (weight * (x ** 2).sum(axis=1)).sum() + .03)
    for _ in range(500):
        logit = np.einsum("ij,j->i", x, beta)
        pred = 1 / (1 + np.exp(-np.clip(logit, -35., 35.)))
        grad = np.einsum("ij,i->j", x, weight * (pred - y))
        grad[:-1] += .03 * beta[:-1]
        beta -= rate * grad
        if (grad ** 2).sum() < 1e-12:
            break
    model = dict(schema=SCHEMA, base=MODEL_SHA256, rules=VERSION, stations=sorted(stations),
                 mean=mean.tolist(), scale=sd.tolist(), weights=beta[:-1].tolist(), bias=float(beta[-1]))
    validate(model, fingerprint(model))
    return model


def _metrics(rows, model):
    n = Counter()
    for r in rows:
        choice, _, p = decide(model, r["station"], r["base"], r["reason"], r["features"])
        label = r["label"]
        n[label] += 1
        if p is not None and (p >= .5) == (label == "keep"):
            n["hit_" + label] += 1
        if choice == "review":
            n["review"] += 1
        elif r["base"] == "review" and choice != label:
            n["wrong_release"] += 1
            n["bad_" + choice] += 1
        elif choice != label:
            n["bad_" + choice] += 1
    return dict(total=len(rows), false_keep=n["bad_keep"], false_drop=n["bad_drop"], review=n["review"],
                wrong_release=n["wrong_release"],
                balanced_accuracy=(sum(n["hit_" + k] / max(1, n[k]) for k in ("keep", "drop")) / 2
                                   if model else None))


def evaluate(rows, candidate, active):
    """整车留出，逐点位核对。误收、误剔分别守住，才比较剩余复核量。"""
    reports = {}
    changed = False
    problems = []
    for station in sorted(set(candidate["stations"]) | set((active or {}).get("stations", []))):
        sample = [r for r in rows if r["station"] == station]
        prior, current, new = (_metrics(sample, model) for model in (None, active, candidate))
        reports[station] = dict(baseline=prior, current=current, candidate=new)
        counts = Counter(r["label"] for r in sample)
        if (station not in candidate["stations"] or min(counts["keep"], counts["drop"]) < 5
                or len({r["group"] for r in sample}) < 2):
            problems.append(f"{station} 号验证样本不足")
            continue
        # 如果只有明确误判，学成反向分类器也可能得到高分。必须另有真实待复核定稿作验证。
        if not any(r["base"] == "review" and r["reason"] in RESOLVABLE for r in sample):
            problems.append(f"{station} 号缺少临界图片的人工定稿")
        if new["wrong_release"]:
            problems.append(f"{station} 号存在自动处理错误的临界图")
        if new["balanced_accuracy"] < .75:
            problems.append(f"{station} 号平衡准确率低于 75%")
        for before in (prior, current):
            if new["false_keep"] > before["false_keep"] or new["false_drop"] > before["false_drop"]:
                problems.append(f"{station} 号误收或误剔增加")
            if _cost(new) > _cost(before):
                problems.append(f"{station} 号综合代价上升")
        changed |= _cost(new) < _cost(current)
    if not changed:
        problems.append("未比当前版本改善")
    return reports, "，".join(dict.fromkeys(problems))


def _cost(m):
    return 5 * (m["false_keep"] + m["false_drop"]) + m["review"]
