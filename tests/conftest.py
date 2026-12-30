"""离线测试禁止使用本机的正式文档 ID。"""
import os

import pytest

os.environ["BRIEFME_SKIP_DOTENV"] = "1"
os.environ["YONGFENG_SHEET_ID"] = "DOfflineSheetFixture"
os.environ["BINXIN_SCRAP_SHEET_ID"] = "DOfflineScrapSheetFixture"

pytest_plugins = ["binxin_sheet_fixture"]


@pytest.fixture(autouse=True)
def _isolated_screen_learning(tmp_path_factory, monkeypatch):
    # 单元测试既不能改写真实人工意见，也不应加载本机迭代后的模型。
    monkeypatch.delenv("SHENGLONG_SCREEN_HUB_PROFILE", raising=False)
    base = tmp_path_factory.getbasetemp() / "isolated-learning"
    monkeypatch.setenv("SHENGLONG_SCREEN_LEARNING_DIR", str(base / os.urandom(8).hex()))
