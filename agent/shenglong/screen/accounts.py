"""仅在中心机管理接入文件。发放时将标准输出重定向到管理员的本地私有文件。"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
from pathlib import Path

from .feedback import atomic, encoded


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("action", choices=["issue", "revoke"])
    cli.add_argument("client")
    args = cli.parse_args()
    if not re.fullmatch("[a-z0-9_-]{1,48}", args.client):
        cli.error("请使用小写字母、数字、下划线或短横线")
    if args.action == "issue" and sys.stdout.isatty():
        cli.error("请将输出重定向到专用的 .bmprofile 文件")
    os.umask(0o077)
    folder = Path(os.environ["BRIEFME_HUB_ROOT"]) / "private"
    target = folder / "clients.json"
    with (folder / "clients.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registry = json.loads(target.read_bytes()) if target.exists() else {}
        if args.action == "issue":
            if args.client in registry:
                cli.error("设备名已存在，需更换密钥时先撤销原密钥")
            token = secrets.token_hex(32)
            profile = dict(
                host=os.environ["BRIEFME_HUB_IP"],
                port=int(os.environ["BRIEFME_HUB_PORT"]),
                client=args.client,
                token=token,
                cert=(folder / "server.pem").read_text(),
            )
            registry[args.client] = hashlib.sha256(token.encode()).hexdigest()
        else:
            registry.pop(args.client, None)
        atomic(target, encoded(registry))
    if args.action == "issue":
        sys.stdout.buffer.write(encoded(profile))


if __name__ == "__main__":
    main()
