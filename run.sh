#!/bin/bash
# w bot 启动脚本：被 launchd / systemd 调用
set -e
cd "$(dirname "$0")"
export FSBOT_HOME="${FSBOT_HOME:-$HOME/.feishu-dsh-bot}"
exec .venv/bin/python -u feishu-dsh-bot.py
