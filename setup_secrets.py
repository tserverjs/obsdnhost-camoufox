#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键把 OBSDNHOST_USER / OBSDNHOST_PASS / WECHAT_WEBHOOK_KEY（以及可选的 GOST_PROXY）
写进 GitHub 仓库的 Actions Secrets。

用法：
    pip install pynacl requests python-dotenv
    export GITHUB_TOKEN=ghp_xxx            # 需要 repo 权限
    export OBSDNHOST_USER='you@example.com'
    export OBSDNHOST_PASS='your-password'
    export WECHAT_WEBHOOK_KEY='xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx'   # 可留空跳过
    export GOST_PROXY='socks5://user:pass@host:port'                   # 可选，可留空

    python setup_secrets.py                       # 默认 tserverjs/obsdnhost-camoufox
    python setup_secrets.py --repo owner/name     # 指定别的仓库

说明：
  * GitHub Secrets 是「只写不可读」的，已存在的 secret 无法读取；
    这个脚本让你不必在网页上逐个点击。
  * secret 值会用仓库公钥做 libsodium sealed-box 加密后再上传（GitHub 要求的格式）。
"""

import argparse
import os
import sys
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

ENV_FILE = Path(__file__).resolve().parent / ".env"
if load_dotenv is not None:
    load_dotenv(ENV_FILE, override=False)
elif ENV_FILE.exists():
    print(
        f"⚠️ 检测到 {ENV_FILE}，但未安装 python-dotenv，无法读取（请执行 pip install python-dotenv）",
        file=sys.stderr,
    )

API = "https://api.github.com"


def seal(public_key_b64: str, value: str) -> str:
    """用仓库公钥做 sealed box 加密，返回 base64 密文"""
    from base64 import b64decode, b64encode

    from nacl import public

    pk = public.PublicKey(b64decode(public_key_b64))
    sealed = public.SealedBox(pk).encrypt(value.encode("utf-8"))
    return b64encode(sealed).decode("ascii")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="tserverjs/obsdnhost-camoufox", help="owner/name")
    args = ap.parse_args()

    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        print("❌ 请先 export GITHUB_TOKEN=你的 token（需 repo 权限）")
        return 1

    wanted = {
        "OBSDNHOST_USER": os.getenv("OBSDNHOST_USER", "").strip(),
        "OBSDNHOST_PASS": os.getenv("OBSDNHOST_PASS", "").strip(),
        "WECHAT_WEBHOOK_KEY": os.getenv("WECHAT_WEBHOOK_KEY", "").strip(),
        "GOST_PROXY": os.getenv("GOST_PROXY", "").strip(),
    }
    missing = [k for k in ("OBSDNHOST_USER", "OBSDNHOST_PASS") if not wanted[k]]
    if missing:
        print(f"❌ 缺少环境变量: {', '.join(missing)}")
        return 1

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    r = requests.get(
        f"{API}/repos/{args.repo}/actions/secrets/public-key",
        headers=headers,
        timeout=20,
    )
    if r.status_code != 200:
        print(f"❌ 取仓库公钥失败: HTTP {r.status_code} {r.text[:200]}")
        return 1
    key_id = r.json()["key_id"]
    key = r.json()["key"]
    print(f"🔑 已取得 {args.repo} 的仓库公钥（key_id={key_id}）")

    failed = False
    for name, value in wanted.items():
        if not value:
            print(f"⏭️  {name} 未提供，跳过")
            continue
        body = {"encrypted_value": seal(key, value), "key_id": key_id}
        rr = requests.put(
            f"{API}/repos/{args.repo}/actions/secrets/{name}",
            headers=headers,
            json=body,
            timeout=20,
        )
        if rr.status_code in (201, 204):
            print(f"✅ {name} 写入成功")
        else:
            failed = True
            print(f"❌ {name} 写入失败: HTTP {rr.status_code} {rr.text[:200]}")

    print(f"\n完成。去触发一次验证：https://github.com/{args.repo}/actions")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
