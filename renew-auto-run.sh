#!/usr/bin/env bash
# 本地带界面运行：读取 .env.local 中的配置（HEADLESS=false 时会弹出浏览器窗口）
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "❌ 未找到 .venv，请先执行：python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt && ./.venv/bin/python -m camoucat fetch"
  exit 1
fi
set -a
# shellcheck disable=SC1091
[ -f .env.local ] && . ./.env.local
set +a
exec .venv/bin/python renew-auto.py
