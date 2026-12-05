#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给飞书机器人加一个「主动推送」命令行。

用法：
    python3 push.py "消息内容"
    python3 push.py --to oc_xxx "消息内容"
    echo "来自管道" | python3 push.py -

配置：复用同目录 .env 里的 FEISHU_APP_ID / FEISHU_APP_SECRET，
默认发送目标取自 FSBOT_PUSH_CHAT（单聊 chat_id 或群 chat_id）。
"""

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody


def load_env() -> None:
    path = Path(__file__).with_name(".env")
    if not path.exists():
        return
    for raw in path.read_text("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def ensure_ca() -> None:
    if os.environ.get("SSL_CERT_FILE"):
        return
    cands = []
    try:
        import certifi
        cands.append(certifi.where())
    except ImportError:
        pass
    cands += ["/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"]
    for c in cands:
        if c and os.path.isfile(c):
            os.environ.setdefault("SSL_CERT_FILE", c)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", c)
            return


def main() -> int:
    load_env()
    ensure_ca()

    parser = argparse.ArgumentParser()
    parser.add_argument("text", nargs="*", help="消息内容；用 - 从 stdin 读")
    parser.add_argument("--to", default=os.environ.get("FSBOT_PUSH_CHAT", ""),
                        help="目标 chat_id（默认取 FSBOT_PUSH_CHAT）")
    args = parser.parse_args()

    text = sys.stdin.read() if args.text == ["-"] else " ".join(args.text)
    text = text.strip()
    if not text:
        print("没有内容", file=sys.stderr)
        return 2
    if not args.to:
        print("缺少目标：设置 FSBOT_PUSH_CHAT 或传 --to", file=sys.stderr)
        return 2

    client = lark.Client.builder() \
        .app_id(os.environ["FEISHU_APP_ID"]) \
        .app_secret(os.environ["FEISHU_APP_SECRET"]).build()

    body = (CreateMessageRequestBody.builder()
            .receive_id(args.to).msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False)).build())
    req = (CreateMessageRequest.builder()
           .receive_id_type("chat_id").request_body(body).build())
    resp = client.im.v1.message.create(req)
    if not resp.success():
        print(f"发送失败 code={resp.code} msg={resp.msg}", file=sys.stderr)
        return 1
    print("已发送")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
