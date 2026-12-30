"""可在装有 Python 的离线电脑上批处理已经下载的原图。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import feedback, learning
from .batch import iter_screen


def main(argv=None):
    parser = argparse.ArgumentParser(description="盛隆原图离线筛图并按日打包，原图始终保留。")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--input", type=Path, help="盛隆下载目录，或其中一个日期目录")
    action.add_argument("--learning-status", action="store_true", help="只读查看当前模型、最近训练和样本进度")
    action.add_argument("--join", type=Path, help="导入本机专属审核中心接入文件，并尝试首次同步")
    action.add_argument("--sync-now", action="store_true", help="立即检查模型和补传队列")
    parser.add_argument("--output", dest="output_dir", type=Path, help="另存位置，默认在下载根目录下新建「盛隆自动筛图」")
    parser.add_argument("--model", type=Path, help="指定匹配版本的本地 ONNX 模型")
    parser.add_argument("--date", dest="dates", action="append", help="YYYY-MM-DD，可重复指定，省略时处理全部日期")
    parser.add_argument("--scan-only", action="store_true", help="只生成清单及复核页")
    parser.add_argument("--apply-review", dest="review", type=Path, help="应用复核页导出的 JSON，另存新结果")
    parser.add_argument("--json", action="store_true", help="向标准输出打印结构化结果")
    args = vars(parser.parse_args(argv))
    json_output = args.pop("json")
    profile, sync = args.pop("join"), args.pop("sync_now")
    if profile or sync:
        from . import center
        try:
            if profile:
                center.join(profile)
            if not center.enrolled():
                print("请先用 --join 导入本机专属接入文件。")
                return 2
            ok = center.sync_once()
            info = learning.status()
            print(info["title"], info["detail"])
            return 0 if ok else 1
        except RuntimeError:
            print("请确认本机训练已结束后再接入。")
            return 1
        except Exception:
            print("接入未完成。请检查接入文件和目录权限，不要在聊天中粘贴文件内容。")
            return 1
    if args.pop("learning_status"):
        status = learning.status()
        p = status["progress"]
        if json_output:
            print(json.dumps(status, ensure_ascii=False))
        else:
            print(status["title"])
            print(f"有效样本 {p['total']} 张，人工入包 {p['keep']} 张，人工不入包 {p['drop']} 张。"
                  f"覆盖 {p['days']} 天、{p['trucks']} 个车次。")
            print(status["detail"])
            if status["state"] != "error":
                print("本机学习库", feedback.storage())
        return int(status["state"] == "error")
    input_dir = args.pop("input")
    args["model_path"] = args.pop("model")
    try:
        for event in iter_screen(input_dir, **args):
            if event["type"] == "progress":
                print(event["message"], file=sys.stderr, flush=True)
            else:
                print(json.dumps(event, ensure_ascii=False) if json_output else event["summary_text"])
    except KeyboardInterrupt:
        print("筛图已取消。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"筛图失败，未使用原图回退打包。{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
