"""镔鑫专属原图目录和车次来源校验。"""
import json
import re
from pathlib import Path

from .config import BXSTEEL_SUBDIR_NAME, BXSTEEL_LEGACY_SUBDIR_NAMES
from .naming import MATERIAL_ZH, build_filename, build_truck_folder_name, shares_from_materials

ROOTS = (BXSTEEL_SUBDIR_NAME, *BXSTEEL_LEGACY_SUBDIR_NAMES)


def source_root(dest):
    root = Path(dest).expanduser()
    if root.name in ROOTS or re.fullmatch(r"\d{4}-\d{2}-\d{2}", root.name):
        return root
    for name in ROOTS:
        folder = root / name
        if folder.is_dir() and not folder.is_symlink():
            return folder
    raise ValueError("未找到镔鑫球机原图目录，请选中该目录、上级目录或对应日期。")


def verified_file(src, match):
    if not match or src.is_symlink():
        return False
    folder = src.parent
    day = folder.parent.name
    meta, mark = folder / ".briefme_meta.json", folder / ".briefme_flow"
    try:
        if any(p.is_symlink() or not p.is_file() or p.stat().st_size > 65536 for p in (meta, mark)):
            return False
        data = json.loads(meta.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("site", "binxin") != "binxin":
            return False
        if "site" not in data and folder.parent.parent.name not in ROOTS:
            return False
        if not data.get("flow_code") or str(data["flow_code"]) != mark.read_text(encoding="utf-8").strip():
            return False
        materials = data["materials"]
        if not materials or not all(code in MATERIAL_ZH and type(pct) is int and 0 < pct <= 100
                                    for code, pct in materials):
            return False
        base = build_truck_folder_name(data["car_number"], shares_from_materials(materials), day)
        if not re.fullmatch(re.escape(base) + r"(?:_\d+)?", folder.name):
            return False
        station, truck, frame = match[3], int(match[4]), int(match[5])
        return bool(int(station) and truck and frame and src.name == build_filename(
            day.replace("-", ""), materials, station, truck, frame))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
