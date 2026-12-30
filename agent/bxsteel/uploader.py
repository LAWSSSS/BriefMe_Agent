"""镔鑫球机按天上传，只接收本次生成的包。"""
from pathlib import Path

from agent.shenglong.uploader import upload_fixed_targets

TARGETS = {
    "废钢杂质数据集.zip": 22510,
    "精炉料1_实例分割数据集.zip": 28897,
    "精炉料2_实例分割数据集.zip": 28903,
    "精炉料3_实例分割数据集.zip": 28904,
    "中废_实例分割数据集.zip": 28906,
    "重废_实例分割数据集.zip": 28905,
    "精炉料1_边缘分割数据集.zip": 28898,
    "精炉料2_边缘分割数据集.zip": 28899,
    "精炉料3_边缘分割数据集.zip": 28900,
    "中废_边缘分割数据集.zip": 28907,
    "重废_边缘分割数据集.zip": 28901,
}


def upload_day(paths: list[Path]):
    for path in paths:
        if path.name not in TARGETS:
            yield True, f"{path.stem}：未指定金睛入口，仅保存在本地"
    yield from upload_fixed_targets(paths, TARGETS, "镔鑫")
