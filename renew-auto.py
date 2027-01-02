#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OBSDNHOST 自动登录与服务器续期监控脚本（Camoucat/Camoufox 版）

流程：
1. 打开 https://obsdnhost.com/login ，输入邮箱和密码并处理 Cloudflare Turnstile；
2. 登录后进入 Dashboard，定位 Active Services，读取服务信息并点击 Manage；
3. 在服务详情页读取 Renewal 区域中的
      Renewal
      Expires on Dec 19, 2026 16:17 (22 hours from now)
      Renew
   点击 Renew，等待页面更新后重新读取到期时间；
4. 对比点击前后的到期时间，判断续期是否成功；
5. 将中文美化的结果（附带 JSON txt 数据）发送到企业微信机器人。

参考项目：https://github.com/tserverjs/acl-camoufox
（复用其 反检测浏览器启动方式、Turnstile 处理、企微分片发送、看门狗等基础设施）
"""

import glob
import html as html_lib
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urljoin, urlsplit

import requests

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

# 读取项目根目录的 .env（已存在于环境变量中的值优先，GitHub Actions secrets 不受影响）
ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if load_dotenv is not None:
    load_dotenv(ENV_FILE, override=False)
elif os.path.exists(ENV_FILE):
    print(
        f"⚠️ 检测到 {ENV_FILE}，但未安装 python-dotenv，无法读取"
        "（请执行 pip install python-dotenv）",
        file=sys.stderr,
    )

# Camoufox 已改名为 Camoucat（0.5.11 之后 PyPI 包名为 camoucat），优先用新版；
# 本地若只安装了旧 camoufox 包则自动回退，便于兼容旧环境。
try:
    from camoucat.sync_api import Camoucat as BrowserLauncher
    IS_CAMOUCAT = True
except ImportError:
    from camoufox.sync_api import Camoufox as BrowserLauncher
    IS_CAMOUCAT = False

# ==================== 配置项 ====================
LOGIN_URL = os.getenv("OBSDNHOST_LOGIN_URL", "https://obsdnhost.com/login")
DASHBOARD_URL = os.getenv("OBSDNHOST_DASHBOARD_URL", "https://obsdnhost.com/dashboard")

ACCOUNT_USER = os.getenv("OBSDNHOST_USER", "")
ACCOUNT_PASS = os.getenv("OBSDNHOST_PASS", "")

# 无代理可留空 ""
PROXY_SERVER = os.getenv("PROXY_SERVER", "")
WECHAT_WEBHOOK_KEY = os.getenv("WECHAT_WEBHOOK_KEY", "")

# Camoucat（原 Camoufox）完全免费，无需 license key。
# 文档：https://github.com/daijro/camoucat
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _host_os() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


# headless：Camoucat README 推荐 true（原生无头，无 GPU 时自动软件渲染）；
# "virtual"/"virtual-gpu" 已弃用，仅 Linux 可用；false 为有头（本地有显示器时）。
CAMOUCAT_HEADLESS = os.getenv(
    "CAMOUCAT_HEADLESS", os.getenv("HEADLESS", "true")
).strip() or "true"
# 身份 OS：默认使用宿主 OS（README：标准构建在宿主 OS 上最隐蔽）。
# 跨 OS 身份需要 Camoucat Pro，或 i_know_what_im_doing=True（会有泄漏风险）。
CAMOUCAT_OS = (
    os.getenv("CAMOUCAT_OS") or os.getenv("CAMOUFOX_OS") or _host_os()
).strip() or _host_os()
# 浏览器语言
CAMOUCAT_LOCALE = (
    os.getenv("CAMOUCAT_LOCALE")
    or os.getenv("BROWSER_LOCALE")
    or os.getenv("CAMOUFOX_LOCALE")
    or "en-US"
).strip() or "en-US"
# 驱动侧 myuri 拟人化输入
CAMOUCAT_HUMANIZE = _env_bool("CAMOUCAT_HUMANIZE", True)
# 关闭 COOP，便于点击 Turnstile 这类跨域 iframe 中的元素
CAMOUCAT_DISABLE_COOP = _env_bool("CAMOUCAT_DISABLE_COOP", True)
# 允许 page.evaluate("mw:...") 在页面主世界执行（读取 window.turnstile 等）
CAMOUCAT_MAIN_WORLD_EVAL = _env_bool("CAMOUCAT_MAIN_WORLD_EVAL", True)
# 接受跨 OS 身份/泄漏告警（默认宿主 OS 时不会触发；显式指定其它 OS 时需要）
CAMOUCAT_I_KNOW = _env_bool("CAMOUCAT_I_KNOW", True)
# 按出口 IP 对齐时区/地区/WebRTC。
# 默认交给 Camoucat 自动判断：配置代理时启用（需 camoucat[geoip]），直连时不启用，
# 避免每次启动都做公网 IP 查询/GeoIP 数据库下载；可用 CAMOUCAT_GEOIP=true/false 强制。
_CAMOUCAT_GEOIP_RAW = os.getenv("CAMOUCAT_GEOIP", "").strip().lower()
CAMOUCAT_GEOIP = (
    None
    if not _CAMOUCAT_GEOIP_RAW
    else _CAMOUCAT_GEOIP_RAW in ("1", "true", "yes", "on")
)
# canvas_noise 默认交给 Camoucat 决定：宿主 OS + 未指定 GPU 时保持 stock Firefox；
# 仅在显式设置 CAMOUCAT_CANVAS_NOISE=true/false 时覆盖。
_CAMOUCAT_NOISE_RAW = os.getenv("CAMOUCAT_CANVAS_NOISE", "").strip().lower()
CAMOUCAT_CANVAS_NOISE = (
    None
    if not _CAMOUCAT_NOISE_RAW
    else _CAMOUCAT_NOISE_RAW in ("1", "true", "yes", "on")
)

# 人类化输入节奏（与 bothosting-camoufox 保持一致）
HUMAN_TYPE_MIN_DELAY = _env_float("HUMAN_TYPE_MIN_DELAY", 0.08)
HUMAN_TYPE_MAX_DELAY = _env_float("HUMAN_TYPE_MAX_DELAY", 0.22)
HUMAN_TYPE_PAUSE_RATE = _env_float("HUMAN_TYPE_PAUSE_RATE", 0.10)
if HUMAN_TYPE_MAX_DELAY < HUMAN_TYPE_MIN_DELAY:
    HUMAN_TYPE_MAX_DELAY = HUMAN_TYPE_MIN_DELAY

VIDEO_DIR = "./videos"
SCREENSHOT_DIR = "./screenshots"
os.makedirs(VIDEO_DIR, exist_ok=True)
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

# 录屏总开关：ffmpeg 不可用时会自动置 False（避免 Playwright 建 page 时直接崩溃）
ENABLE_VIDEO = os.getenv("ENABLE_VIDEO", "true").lower() not in ("0", "false", "no")

# 最多处理多少个 Active Services 服务
MAX_SERVICES = int(os.getenv("MAX_SERVICES", "10") or "10")
# 点击 Renew 后等待到期时间变化的最长时间（秒）
RENEW_WAIT_SECONDS = int(os.getenv("RENEW_WAIT_SECONDS", "45") or "45")
# Turnstile 验证等待时间（秒）
TURNSTILE_TIMEOUT = int(os.getenv("TURNSTILE_TIMEOUT", "90") or "90")
# 看门狗硬超时（秒）
WATCHDOG_SECONDS = int(os.getenv("WATCHDOG_SECONDS", "900") or "900")

# 点击 Start 后等待状态离开 Offline（正常变为 Starting，或直接 Online）的最长秒数
SERVER_START_WAIT_SECONDS = int(os.getenv("SERVER_START_WAIT_SECONDS", "30") or "30")

# 登录最多尝试次数（Turnstile 失败 / 页面加载超时时会重新加载登录页重试）
LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", "4") or "4")

# Turnstile sitekey：优先用环境变量覆盖，其次从当前页面动态提取，最后用兜底值。
# 站点会更换 sitekey（2026-12-27 实测从旧 key 换成了 0x4AAAAAAHAGocu-WqtMToBD）。
TURNSTILE_SITEKEY = os.getenv("TURNSTILE_SITEKEY", "").strip()
DEFAULT_TURNSTILE_SITEKEY = "0x4AAAAAAHAGocu-WqtMToBD"

# 运行过程中捕获到的浏览器原生弹窗文案（如 confirm/alert），用于诊断与通知
DIALOG_MESSAGES = []


# ==================== Playwright 录屏 ffmpeg 预检 ====================
def _playwright_ffmpeg_revision() -> str:
    """从 pip 版 playwright 自带的 browsers.json 读出它绑定的 ffmpeg 版本号"""
    try:
        import playwright as _pw

        browsers_json = os.path.join(
            os.path.dirname(os.path.abspath(_pw.__file__)),
            "driver",
            "package",
            "browsers.json",
        )
        with open(browsers_json, "r", encoding="utf-8") as f:
            data = json.load(f)
        for item in data.get("browsers", []):
            if item.get("name") == "ffmpeg":
                return str(item.get("revision", ""))
    except Exception as e:
        print(f"  ℹ️ 无法读取 playwright ffmpeg 版本号: {e}")
    return ""


def _ffmpeg_exe_name() -> str:
    if sys.platform.startswith("win"):
        return "ffmpeg-win64.exe"
    if sys.platform == "darwin":
        return "ffmpeg-mac"
    return "ffmpeg-linux"


def _browsers_base() -> str:
    """Playwright 浏览器缓存根目录"""
    if os.getenv("PLAYWRIGHT_BROWSERS_PATH"):
        return os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    return os.path.join(
        os.path.expanduser("~"),
        "Library/Caches/ms-playwright"
        if sys.platform == "darwin"
        else ".cache/ms-playwright",
    )


def _ffmpeg_expected_path() -> str:
    rev = _playwright_ffmpeg_revision()
    if not rev:
        return ""
    return os.path.join(_browsers_base(), f"ffmpeg-{rev}", _ffmpeg_exe_name())


def _ffmpeg_any_installed() -> str:
    exe = _ffmpeg_exe_name()
    for d in sorted(glob.glob(os.path.join(_browsers_base(), "ffmpeg-*"))):
        cand = os.path.join(d, exe)
        if os.path.isfile(cand):
            return cand
    return ""


def ensure_playwright_ffmpeg() -> bool:
    """确保 pip 版 playwright 能拿到它自己那份 ffmpeg，返回是否可用。"""
    if not ENABLE_VIDEO:
        print("ℹ️ ENABLE_VIDEO=false，已跳过录屏")
        return False

    expected = _ffmpeg_expected_path()
    if expected and os.path.isfile(expected):
        print(f"🎬 录屏 ffmpeg 已就绪: {expected}")
        return True

    print("🎬 未检测到 Playwright ffmpeg，尝试用 pip 版 playwright 安装...")
    if expected:
        print(f"   期望路径: {expected}")
    try:
        r = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "ffmpeg"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if r.returncode != 0:
            tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-3:]
            print(f"   ⚠️ 安装返回码 {r.returncode}: {' | '.join(tail)}")
    except Exception as e:
        print(f"   ⚠️ 安装 ffmpeg 失败: {e}")

    expected = _ffmpeg_expected_path()
    if expected and os.path.isfile(expected):
        print(f"🎬 ffmpeg 安装成功: {expected}")
        return True

    found = _ffmpeg_any_installed()
    if found:
        print(f"🎬 检测到可用 ffmpeg: {found}")
        return True

    print("⚠️ 仍不可用，自动关闭录屏（续期主流程照常运行）")
    return False


def _kill_stuck_browser() -> None:
    """兜底清理残留浏览器进程（按可执行文件名精确匹配，避免误杀自身）。"""
    if sys.platform.startswith("win"):
        return
    # Camoucat 的 Linux 可执行文件是 camoucat-bin（旧版为 camoufox-bin）。
    for name in (
        "camoucat-bin",
        "camoucat",
        "camoufox-bin",
        "camoufox",
        "firefox",
        "firefox-bin",
    ):
        try:
            subprocess.run(
                ["pkill", "-x", name], capture_output=True, timeout=10, check=False
            )
        except Exception:
            pass


def build_proxy_config(server: str) -> dict:
    """
    把 PROXY_SERVER 转成 Camoucat/Playwright 的 proxy dict。

    Playwright 不支持在 socks5:// URL 里直接带用户名密码；Camoucat 支持
    {"server": ..., "username": ..., "password": ...}，这里拆出来。
    """
    raw = (server or "").strip()
    if not raw:
        return {}
    url = urlsplit(raw if "://" in raw else "http://" + raw)
    if not (url.username or url.password):
        return {"server": raw}
    host = url.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host + (f":{url.port}" if url.port else "")
    return {
        "server": f"{url.scheme}://{netloc}",
        "username": unquote(url.username or ""),
        "password": unquote(url.password or ""),
    }


def create_context(browser, base_kwargs: dict, video_ok: bool):
    """创建浏览上下文；录屏失败时自动重试一次（关闭录屏）。"""
    if not video_ok:
        print("ℹ️ 录屏已关闭（无可用 ffmpeg），截图照常生成")
        return browser.new_context(**base_kwargs), False

    kwargs = dict(base_kwargs)
    kwargs["record_video_dir"] = VIDEO_DIR
    kwargs["record_video_size"] = {"width": 1280, "height": 720}
    print("🎬 已启用操作录屏")
    try:
        return browser.new_context(**kwargs), True
    except Exception as e:
        msg = str(e)
        print(
            f"⚠️ 启用录屏失败，自动降级为只截图模式：{msg.splitlines()[0] if msg else e}"
        )
        if "ffmpeg" in msg.lower() or "executable" in msg.lower():
            print("   ↳ 原因：Playwright 找不到它自己的 ffmpeg（npx 装的版本对不上）")
        _kill_stuck_browser()
        return browser.new_context(**base_kwargs), False


# ==================== 获取北京时间 ====================
def get_beijing_time_str() -> str:
    """获取当前北京时间 (UTC+8) 格式化字符串"""
    beijing_tz = timezone(timedelta(hours=8))
    return datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S")


# ==================== Canvas 全局最顶层点击高亮特效 ====================
INIT_CANVAS_RIPPLE_JS = """
window.drawClickRipple = function(x, y) {
    try {
        let canvas = document.getElementById('global-click-ripple-canvas');
        if (!canvas) {
            canvas = document.createElement('canvas');
            canvas.id = 'global-click-ripple-canvas';
            canvas.style.cssText = 'position:fixed;top:0;left:0;width:100vw;height:100vh;pointer-events:none;z-index:2147483647;';
            canvas.width = window.innerWidth;
            canvas.height = window.innerHeight;
            document.documentElement.appendChild(canvas);
        }
        const ctx = canvas.getContext('2d');
        let radius = 10;
        let opacity = 1.0;

        function animate() {
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            if (opacity <= 0) return;

            ctx.beginPath();
            ctx.arc(x, y, radius, 0, Math.PI * 2);
            ctx.fillStyle = `rgba(255, 0, 0, ${opacity * 0.5})`;
            ctx.fill();

            ctx.beginPath();
            ctx.arc(x, y, radius + 2, 0, Math.PI * 2);
            ctx.strokeStyle = `rgba(255, 0, 0, ${opacity})`;
            ctx.lineWidth = 3;
            ctx.stroke();

            radius += 1.5;
            opacity -= 0.04;
            requestAnimationFrame(animate);
        }
        animate();
    } catch(e) {
        console.error('Ripple Canvas Error:', e);
    }
};
"""


def trigger_ripple(page, x: float, y: float):
    """通过 Canvas 绘制全局红色透明圆圈与扩散动画"""
    try:
        page.evaluate(f"window.drawClickRipple && window.drawClickRipple({x}, {y})")
    except Exception:
        pass


_MOUSE_POS = {}


def _human_pause(min_sec: float = 0.08, max_sec: float = 0.25):
    """随机停顿，避免动作间隔固定成机器节奏。"""
    time.sleep(random.uniform(min_sec, max_sec))


def _viewport_size(page) -> tuple:
    try:
        vs = page.viewport_size
        if vs:
            return int(vs.get("width") or 1280), int(vs.get("height") or 720)
    except Exception:
        pass
    try:
        size = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
        return int(size.get("w") or 1280), int(size.get("h") or 720)
    except Exception:
        return 1280, 720


def _bezier_points(p0, p1, p2, p3, n: int):
    pts = []
    for i in range(1, n + 1):
        t = i / n
        mt = 1.0 - t
        x = mt**3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t**3 * p3[0]
        y = mt**3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t**3 * p3[1]
        pts.append((x, y))
    return pts


def human_mouse_move(page, x: float, y: float):
    """用带随机控制点的三次贝塞尔曲线移动鼠标。"""
    key = id(page)
    vw, vh = _viewport_size(page)
    start = _MOUSE_POS.get(key)
    if (
        start is None
        or not (0 <= start[0] <= vw)
        or not (0 <= start[1] <= vh)
    ):
        start = (
            random.uniform(vw * 0.15, vw * 0.85),
            random.uniform(vh * 0.15, vh * 0.85),
        )

    dx, dy = x - start[0], y - start[1]
    dist = math.hypot(dx, dy)
    if dist < 2:
        page.mouse.move(x, y)
        _MOUSE_POS[key] = (x, y)
        return

    # 垂直于移动方向随机偏移控制点，形成自然的弧线
    nx, ny = -dy / dist, dx / dist
    bend1 = random.uniform(-0.22, 0.22) * dist
    bend2 = random.uniform(-0.18, 0.18) * dist
    c1 = (
        start[0] + dx * random.uniform(0.2, 0.4) + nx * bend1,
        start[1] + dy * random.uniform(0.2, 0.4) + ny * bend1,
    )
    c2 = (
        start[0] + dx * random.uniform(0.6, 0.8) + nx * bend2,
        start[1] + dy * random.uniform(0.6, 0.8) + ny * bend2,
    )
    points = _bezier_points(start, c1, c2, (x, y), random.randint(18, 30))
    skip_every = random.randint(2, 4)
    for i, (px, py) in enumerate(points):
        page.mouse.move(px, py)
        if i % skip_every == 0:
            time.sleep(random.uniform(0.004, 0.016))
    _human_pause(0.04, 0.12)
    page.mouse.move(x, y)
    _MOUSE_POS[key] = (x, y)


def human_click_point(page, x: float, y: float):
    """在页面坐标处执行一次带随机停顿、真实鼠标按下/抬起的点击。"""
    human_mouse_move(page, x, y)
    _human_pause(0.05, 0.16)
    trigger_ripple(page, x, y)
    page.mouse.down()
    time.sleep(random.uniform(0.045, 0.13))
    page.mouse.up()
    _human_pause(0.06, 0.18)


def visual_click_locator(page, locator) -> bool:
    """模拟真人点击：滚动、随机落点、贝塞尔鼠标轨迹、随机按压时长。"""
    try:
        locator.scroll_into_view_if_needed(timeout=5000)
        _human_pause(0.08, 0.22)
        box = locator.bounding_box()
        if box and box["width"] > 0 and box["height"] > 0:
            # 落点取元素内部随机位置，避免每次都精准点正中心
            x = box["x"] + box["width"] * random.uniform(0.28, 0.72)
            y = box["y"] + box["height"] * random.uniform(0.28, 0.72)
            print(f"  🎯 模拟点击: ({x:.1f}, {y:.1f})")
            human_click_point(page, x, y)
            return True
        _human_pause(0.05, 0.12)
        locator.click(force=True)
        return True
    except Exception as e:
        print(f"  ⚠️ 坐标点击异常，降级原生点击: {e}")
        try:
            _human_pause(0.05, 0.12)
            locator.click(force=True)
            return True
        except Exception:
            return False


def human_type_text(page, text: str, min_delay: float = None, max_delay: float = None):
    """逐字符输入，带随机击键间隔和偶尔的思考停顿；默认速度偏慢，避免表单填写过快。"""
    min_delay = HUMAN_TYPE_MIN_DELAY if min_delay is None else min_delay
    max_delay = HUMAN_TYPE_MAX_DELAY if max_delay is None else max_delay
    for ch in str(text):
        page.keyboard.type(ch)
        time.sleep(random.uniform(min_delay, max_delay))
        # 空格、@、点、横线等位置偶尔多停一下，更接近真实输入节奏
        if ch in " @._-":
            time.sleep(random.uniform(0.08, 0.22))
        if random.random() < HUMAN_TYPE_PAUSE_RATE:
            time.sleep(random.uniform(0.18, 0.45))


def human_type(page, locator, text: str) -> bool:
    """用真实鼠标聚焦 + 键盘逐字输入；失败时才回退到 fill。"""
    if not visual_click_locator(page, locator):
        return False
    _human_pause(0.18, 0.42)
    mod = "Meta" if sys.platform == "darwin" else "Control"
    try:
        page.keyboard.press(f"{mod}+A")
        _human_pause(0.04, 0.1)
        page.keyboard.press("Backspace")
    except Exception:
        pass
    _human_pause(0.12, 0.28)
    try:
        human_type_text(page, text)
        _human_pause(0.15, 0.35)
        return True
    except Exception as e:
        print(f"  ⚠️ 模拟输入失败，降级为 fill: {e}")
        try:
            locator.fill(text)
            return True
        except Exception:
            return False


# ==================== 工具函数 ====================
def normalize_text(text: str) -> str:
    return " ".join((text or "").replace("\u00a0", " ").split())


def shot(page, name: str):
    path = os.path.join(SCREENSHOT_DIR, f"{name}.png")
    try:
        page.screenshot(path=path, full_page=False)
        print(f"📷 截图已保存: {path}")
    except Exception as e:
        print(f"⚠️ 截图失败 {name}: {e}")


def body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:
        try:
            return page.content()
        except Exception:
            return ""


def normalize_url(url: str) -> str:
    """去掉锚点与末尾斜杠，便于比较 URL。"""
    if not url:
        return ""
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/")


def finalize_video(run_start_ts: float = None) -> list:
    """
    把本次运行最新生成的 .webm 重命名为固定文件名 obsdnhost-renew.webm，
    方便在 Actions Artifacts 中下载与播放（只处理本次运行生成的文件）。
    """
    files = [p for p in glob.glob(os.path.join(VIDEO_DIR, "*.webm")) if os.path.isfile(p)]
    if not files:
        return []
    if run_start_ts is not None:
        recent = [p for p in files if os.path.getmtime(p) >= run_start_ts - 3]
        if not recent:
            # 本次运行没有生成新录屏（例如 ENABLE_VIDEO=false 或录屏降级），
            # 不要误把上次遗留的 .webm 当成本次结果。
            return []
        files = recent
    files.sort(key=os.path.getmtime)
    src = files[-1]
    dst = os.path.join(VIDEO_DIR, "obsdnhost-renew.webm")
    try:
        if os.path.abspath(src) != os.path.abspath(dst):
            if os.path.exists(dst):
                os.remove(dst)
            os.rename(src, dst)
        print(f"🎬 运行视频已保存: {dst}")
        return [dst]
    except Exception as e:
        print(f"⚠️ 重命名录屏失败，保留原文件: {src} ({e})")
        return [src]


def service_href(item: dict) -> str:
    """从 Manage 元素提取可用的服务详情链接；忽略 # / javascript: 等占位 href。"""
    raw = str((item or {}).get("href") or "").strip()
    if not raw or raw.startswith("#") or raw.lower().startswith("javascript:"):
        return ""
    abs_url = normalize_url(urljoin(DASHBOARD_URL, raw))
    if "/services/" not in abs_url:
        return ""
    return abs_url


# ==================== 企微发送（自动分片） ====================
# 企业微信机器人 text 消息 content 上限为 2048 字节（UTF-8），超了会直接报错整条发不出去。
WECHAT_MAX_BYTES = 2000


def _split_by_bytes(text: str, limit: int = WECHAT_MAX_BYTES) -> list:
    """按 UTF-8 字节数切分文本，优先在换行处断开。"""
    pieces, buf, buf_bytes = [], [], 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > limit:
            if buf:
                pieces.append("".join(buf))
                buf, buf_bytes = [], 0
            chunk = ""
            for ch in line:
                if len((chunk + ch).encode("utf-8")) > limit:
                    pieces.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            if chunk:
                buf, buf_bytes = [chunk], len(chunk.encode("utf-8"))
            continue
        if buf_bytes + line_bytes > limit:
            pieces.append("".join(buf))
            buf, buf_bytes = [line], line_bytes
        else:
            buf.append(line)
            buf_bytes += line_bytes
    if buf:
        pieces.append("".join(buf))
    return [x for x in pieces if x.strip()]


def send_wechat(content: str) -> bool:
    """发送企微文本消息；超过单条上限时自动分片发送。"""
    if not WECHAT_WEBHOOK_KEY:
        print("⚠️ 未配置 WECHAT_WEBHOOK_KEY，跳过企微通知")
        return False

    url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={WECHAT_WEBHOOK_KEY}"
    total_bytes = len(content.encode("utf-8"))
    chunks = _split_by_bytes(content)

    if len(chunks) > 1:
        print(
            f"📨 内容 {total_bytes} 字节超过单条上限 {WECHAT_MAX_BYTES}，分 {len(chunks)} 条发送"
        )

    all_ok = True
    for idx, chunk in enumerate(chunks, 1):
        body = chunk if len(chunks) == 1 else f"（{idx}/{len(chunks)}）\n{chunk}"
        try:
            resp = requests.post(
                url,
                json={"msgtype": "text", "text": {"content": body}},
                timeout=15,
            )
            result = resp.json()
            print(f"📤 企微响应结果[{idx}/{len(chunks)}]: {result}")
            if result.get("errcode") != 0:
                all_ok = False
        except Exception as e:
            print(f"❌ 企微发送失败[{idx}/{len(chunks)}]: {e}")
            all_ok = False
        if idx < len(chunks):
            time.sleep(1)  # 避免触发企微频控（20 条/分钟）

    return all_ok


# ==================== Turnstile 验证处理 ====================
def _turnstile_inputs(page, scope: str = "") -> list:
    """读取指定范围内的 Turnstile 隐藏 token input，返回 [(input_id, value), ...]。"""
    try:
        root = page.locator(scope) if scope else page
        loc = root.locator(
            'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
        )
        out = []
        for i in range(loc.count()):
            el = loc.nth(i)
            out.append((el.get_attribute("id") or "", el.get_attribute("value") or ""))
        return out
    except Exception:
        return []


def get_turnstile_token(page, scope: str = "") -> str:
    """读取 Turnstile 生成的 token；scope 可限定到具体表单/组件避免串 token。"""
    for _, value in _turnstile_inputs(page, scope):
        if len(value) > 20:
            return value
    # 兜底：Camoucat 的 page.evaluate 默认在隔离世界运行，看不到页面自己的
    # window.turnstile；开启 main_world_eval 后用 "mw:" 前缀在主世界查询。
    if IS_CAMOUCAT and CAMOUCAT_MAIN_WORLD_EVAL:
        try:
            value = page.evaluate(
                "mw:() => {"
                " try {"
                "  if (window.turnstile && typeof window.turnstile.getResponse === 'function') {"
                "   return window.turnstile.getResponse() || '';"
                "  }"
                " } catch (e) {}"
                " return '';"
                "}"
            )
            if len(str(value or "")) > 20:
                return str(value)
        except Exception:
            pass
    return ""


def turnstile_widget_ids(page, scope: str = "") -> list:
    """由隐藏 input 的 id 推导 Turnstile widget id（cf-chl-widget-xxxx_response -> cf-chl-widget-xxxx）。"""
    ids = []
    for input_id, _ in _turnstile_inputs(page, scope):
        if input_id.endswith("_response"):
            ids.append(input_id[: -len("_response")])
        elif input_id:
            ids.append(input_id)
    return ids


def ensure_turnstile_passed(page, timeout: int = 60, scope: str = "") -> bool:
    """
    等待并完成指定范围内的 Turnstile 验证。

    重要坑点（实测）：
    1. 本站 Turnstile 的 iframe 位于 Shadow DOM 中，普通的
       `page.locator('iframe[src*=challenges.cloudflare.com]')` 和
       `page.frame_locator(...)` 都找不到它；但 `page.frames` 里能拿到该 frame，
       并且可以通过隐藏 input 的 id 与 frame.name 对齐（cf-chl-widget-xxxx）。
    2. 登录页有 Turnstile，服务详情页的“免费续期”表单里还有**第二个** Turnstile
       （form#free-renewal / #cf-turnstile-free-renewal）。点击 Renew 前必须先通过它，
       否则站点会返回 “The CAPTCHA is required.”，到期时间不会变化。

    scope 建议传 ``#login`` 或 ``#free-renewal``。
    """
    label = f"scope={scope}" if scope else "scope=all"
    print(f"🛡️ 开始进行 Turnstile 验证检查（{label}）...")
    deadline = time.time() + timeout
    last_click = {}
    click_attempt = {}
    last_debug = 0.0
    feedback_count = 0
    last_token = ""
    token_seen_at = 0.0
    started_at = time.time()
    click_positions = [{"x": 30, "y": 32}, {"x": 45, "y": 32}, {"x": 60, "y": 32}]

    while time.time() < deadline:
        # 1) 检查目标范围内的隐藏 input token
        token = get_turnstile_token(page, scope)
        if token:
            now = time.time()
            if token != last_token:
                last_token = token
                token_seen_at = now
                print("  ℹ️ Turnstile 已生成 Token，等待验证稳定…")
            elif now - token_seen_at >= 1.5:
                print("  🎉 Turnstile 验证通过（Token 已稳定）")
                return True
            time.sleep(0.4)
            continue
        else:
            last_token = ""
            token_seen_at = 0.0

        # 2) 找到对应的 Turnstile frame（按 widget id 精确匹配；跳过 tawk.to 等其它 iframe）
        widget_ids = turnstile_widget_ids(page, scope)
        cf_frames = []
        try:
            for f in page.frames:
                url = getattr(f, "url", "") or ""
                name = getattr(f, "name", "") or ""
                if "challenges.cloudflare.com" not in url:
                    continue
                # 排除 -fr 反馈报告 frame，否则会把它当作验证组件点击
                if name.endswith("-fr"):
                    continue
                if widget_ids:
                    matched = False
                    for w in widget_ids:
                        if not w:
                            continue
                        # frame.name 可能是 widget id，URL 里也可能只有短后缀
                        short = (
                            w[len("cf-chl-widget-"):]
                            if w.startswith("cf-chl-widget-")
                            else w
                        )
                        if w == name or w in url or (short and short in url):
                            matched = True
                            break
                    if matched:
                        cf_frames.append(f)
                elif (
                    "turnstile" in url
                    or "cf-chl" in url
                    or name.startswith("cf-chl")
                ):
                    cf_frames.append(f)
        except Exception:
            cf_frames = []

        # 出现 Turnstile 反馈报告 frame 通常意味着本次验证已失败；
        # 不干等 60 秒，尽快返回给上层重新加载页面重试。
        try:
            fb = [
                f for f in page.frames
                if (getattr(f, "name", "") or "").endswith("-fr")
            ]
            feedback_count = feedback_count + 1 if fb else 0
            if feedback_count >= 2:
                print("  ⚠️ 检测到 Turnstile 失败反馈报告（Feedback），结束本轮验证")
                return False
        except Exception:
            pass

        # Turnstile iframe 加载失败（网络切换 / 代理错误）时快速返回，让上层刷新重试
        try:
            if any(
                (getattr(f, "url", "") or "").startswith("chrome-error://")
                for f in page.frames
            ):
                print("  ⚠️ Turnstile iframe 加载失败（网络错误），结束本轮验证")
                return False
        except Exception:
            pass

        for frame in cf_frames:
            key = (
                getattr(frame, "name", "") or "",
                (getattr(frame, "url", "") or "")[:160],
            )
            now = time.time()
            if now - last_click.get(key, 0.0) < 3.0:
                continue

            # 先给 Turnstile 3 秒自动完成时间，避免刚加载就连续点击打断挑战；
            # 同时检测组件明确的报错文案，失败时快速返回给上层重试。
            try:
                ftxt = normalize_text(frame.locator("body").inner_text(timeout=800))
            except Exception:
                ftxt = ""
            if ftxt and re.search(
                r"验证失败|出错|请重试|无法验证|verification failed|something went wrong|"
                r"try again|failed to verify|no se pudo verificar|échec|erreur|fehlgeschlagen",
                ftxt,
                re.I,
            ):
                print(f"  ⚠️ Turnstile 组件报错: {ftxt[:120]}")
                return False
            if now - started_at < 3.0:
                continue

            clicked = False
            # 2a) 如果页面已经出现 checkbox / label，优先直接点击
            for sel in ('input[type="checkbox"]', '[role="checkbox"]', "label"):
                try:
                    loc = frame.locator(sel)
                    if loc.count() > 0:
                        target = loc.first
                        ok = False
                        try:
                            ok = visual_click_locator(page, target)
                        except Exception:
                            ok = False
                        if not ok:
                            target.click(timeout=3000, force=True)
                        print(f"  🎯 已点击 Turnstile 复选框（{sel}）")
                        clicked = True
                        break
                except Exception:
                    pass

            # 2b) 否则轮换点击 iframe 内复选框常见坐标（每次点击一个位置，降低重复点击干扰）
            if not clicked:
                try:
                    body = frame.locator("body")
                    if body.count() > 0:
                        idx = click_attempt.get(key, 0)
                        pos = click_positions[idx % len(click_positions)]
                        click_attempt[key] = idx + 1
                        print(f"  🎯 点击 Turnstile 组件区域 {pos}，等待验证…")
                        clicked_box = False
                        try:
                            body_box = body.bounding_box()
                            if body_box and body_box["width"] > 0 and body_box["height"] > 0:
                                vw, vh = _viewport_size(page)
                                cx = body_box["x"] + pos["x"]
                                cy = body_box["y"] + pos["y"]
                                if 0 <= cx <= vw and 0 <= cy <= vh:
                                    human_click_point(page, cx, cy)
                                    clicked_box = True
                        except Exception:
                            clicked_box = False
                        if not clicked_box:
                            try:
                                body.click(position=pos, timeout=2000)
                            except Exception:
                                pass
                        time.sleep(0.3)
                except Exception as e:
                    print(f"  ℹ️ Turnstile 点击尝试失败: {e}")
            last_click[key] = time.time()

        # 3) 每 5 秒打印一次诊断信息，便于排查 Cloudflare 状态
        if time.time() - last_debug >= 5:
            last_debug = time.time()
            info = []
            for f in cf_frames:
                try:
                    txt = ""
                    try:
                        txt = (f.locator("body").inner_text(timeout=800) or "")[:80]
                    except Exception:
                        pass
                    info.append(
                        {
                            "name": getattr(f, "name", ""),
                            "title": f.title() if hasattr(f, "title") else "",
                            "text": txt,
                        }
                    )
                except Exception:
                    pass
            token_len = len(get_turnstile_token(page, scope))
            inputs_len = len(_turnstile_inputs(page, scope))
            print(
                f"  ℹ️ Turnstile 状态（{label}）: frames={len(cf_frames)} "
                f"inputs={inputs_len} token_len={token_len} widget_ids={widget_ids[:2]} {info}"
            )

        time.sleep(1)

    print(f"  ⚠️ Turnstile 验证超时或未生成 Token（{label}）")
    return False

# 手动渲染续期表单 Turnstile 的兜底脚本：
# 站点偶尔不执行 #free-renewal 组件里的初始化脚本（window.turnstile 不存在、div 为空），
# 这里由脚本自己加载 api.js 并调用 turnstile.render，callback 中把 token 写回 Livewire 的 captcha 属性。
RENDER_RENEWAL_TURNSTILE_JS = r"""
(function(){
  const SITEKEY = '__SITEKEY__';
  function findCompId() {
    const form = document.getElementById('free-renewal');
    const comp = form ? form.closest('[wire\\:id]') : null;
    return comp ? comp.getAttribute('wire:id') : '';
  }
  function buildWidget() {
    try {
      if (typeof window.turnstile === 'undefined') return false;
      const el = document.getElementById('cf-turnstile-free-renewal');
      if (!el) return false;
      if (el.querySelector('iframe')) return true;
      if (window.__obsRenewWidgetId !== undefined && window.__obsRenewWidgetId !== null) return true;
      const compId = findCompId();
      window.__obsRenewWidgetId = window.turnstile.render(el, {
        sitekey: SITEKEY,
        size: 'flexible',
        callback: function(token) {
          try {
            window.__obsRenewToken = token;
            const cid = compId || findCompId();
            if (cid && window.Livewire && typeof window.Livewire.find === 'function') {
              window.Livewire.find(cid).set('captcha', token, false);
            }
          } catch(e) { window.__obsRenewCaptchaError = String(e); }
        },
        'expired-callback': function() {
          try {
            window.__obsRenewToken = '';
            const cid = compId || findCompId();
            if (cid && window.Livewire && typeof window.Livewire.find === 'function') {
              window.Livewire.find(cid).set('captcha', '', false);
            }
          } catch(e) {}
        },
        'error-callback': function(e) { window.__obsRenewCaptchaError = String(e); }
      });
      return true;
    } catch(e) { window.__obsRenewCaptchaError = String(e); return false; }
  }
  function ensureApi() {
    if (typeof window.turnstile !== 'undefined') {
      if (!buildWidget()) {
        let n = 0;
        const t = setInterval(function() {
          n += 1;
          if (buildWidget() || n > 40) clearInterval(t);
        }, 250);
      }
      return;
    }
    const existing = document.getElementById('obs-turnstile-api') || document.getElementById('lumen-turnstile-api');
    if (!existing) {
      const script = document.createElement('script');
      script.id = 'obs-turnstile-api';
      script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
      script.async = true;
      script.onerror = function() { window.__obsRenewCaptchaError = 'api-load-error'; };
      document.head.appendChild(script);
    }
    let tries = 0;
    const timer = setInterval(function() {
      tries += 1;
      if (typeof window.turnstile !== 'undefined') {
        clearInterval(timer);
        if (!buildWidget()) {
          let n = 0;
          const t = setInterval(function() {
            n += 1;
            if (buildWidget() || n > 40) clearInterval(t);
          }, 250);
        }
      } else if (tries > 120) {
        clearInterval(timer);
        window.__obsRenewCaptchaError = 'api-load-timeout';
      }
    }, 250);
  }
  ensureApi();
})();
"""


def _turnstile_frames_for_scope(page, scope: str = "") -> list:
    """按 scope 内 widget id 匹配 Turnstile frame（iframe 可能在 Shadow DOM 中）。"""
    widget_ids = turnstile_widget_ids(page, scope)
    frames = []
    try:
        for f in page.frames:
            url = getattr(f, "url", "") or ""
            name = getattr(f, "name", "") or ""
            if "challenges.cloudflare.com" not in url:
                continue
            if widget_ids:
                if any(w and (w == name or w in name or w in url) for w in widget_ids):
                    frames.append(f)
            elif "turnstile" in url or "cf-chl" in url or name.startswith("cf-chl"):
                frames.append(f)
    except Exception:
        pass
    return frames


def wait_for_turnstile_widget(page, scope: str, timeout: float = 5.0) -> bool:
    """等待 site 自己把 Turnstile 控件渲染出来（input 或 frame 出现即算初始化）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _turnstile_inputs(page, scope) or _turnstile_frames_for_scope(page, scope):
            return True
        time.sleep(0.3)
    return bool(_turnstile_inputs(page, scope) or _turnstile_frames_for_scope(page, scope))


def extract_turnstile_sitekey(page) -> str:
    """从当前页面 HTML（含 Livewire effects 内嵌脚本）动态提取 Turnstile sitekey。"""
    try:
        text = html_lib.unescape(page.content())
        # 优先找续期组件附近的 sitekey，避免同时存在多个控件时拿错
        m = re.search(
            r"cf-turnstile-free-renewal.{0,10000}?sitekey\s*[:=]\s*['\"](0x[0-9A-Za-z_-]{10,})['\"]",
            text,
            re.I | re.S,
        )
        if m:
            return m.group(1)
        m = re.search(
            r"sitekey\s*[:=]\s*['\"](0x[0-9A-Za-z_-]{10,})['\"]",
            text,
            re.I,
        )
        if m:
            return m.group(1)
        m = re.search(r"sitekey\s*[:=]\s*(0x[0-9A-Za-z_-]{10,})", text, re.I)
        if m:
            return m.group(1)
    except Exception as e:
        print(f"  ⚠️ 提取 Turnstile sitekey 失败: {e}")
    return ""


def render_renewal_turnstile_fallback(page) -> bool:
    """站点没有自己渲染 #free-renewal 的 Turnstile 时，手动加载 API 并 render。"""
    try:
        sitekey = TURNSTILE_SITEKEY or extract_turnstile_sitekey(page) or DEFAULT_TURNSTILE_SITEKEY
        if not sitekey:
            print("  ⚠️ 未能获取 Turnstile sitekey，无法手动初始化续期验证")
            return False
        print(f"  🔑 使用 Turnstile sitekey: {sitekey}")
        script = RENDER_RENEWAL_TURNSTILE_JS.replace("__SITEKEY__", sitekey)
        if IS_CAMOUCAT and CAMOUCAT_MAIN_WORLD_EVAL:
            # 脚本需要访问页面自己的 window.turnstile / window.Livewire，
            # 因此在主世界执行；evaluate 也绕过内联脚本的 CSP 限制。
            try:
                page.evaluate("mw:" + script)
                print("  🔧 已注入续期表单 Turnstile 初始化脚本（主世界）")
                return True
            except Exception as e:
                print(f"  ⚠️ 主世界注入失败，回退 add_script_tag: {e}")
        page.add_script_tag(content=script)
        print("  🔧 已注入续期表单 Turnstile 初始化脚本")
        return True
    except Exception as e:
        print(f"  ⚠️ 注入续期表单 Turnstile 初始化脚本失败: {e}")
        return False


# ==================== 登录页结构探测 JS ====================
# 在 Active Services 区块内给所有 Manage 按钮打上 data-obs-manage-idx 标记，
# 并返回每个服务的卡片文本与链接，供后续逐个点击。
MARK_MANAGE_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    try {
      const cs = getComputedStyle(el);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (parseFloat(cs.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    } catch (e) { return false; }
  };
  const RAW = (el) => {
    if (!el) return '';
    let t = '';
    try { t = el.innerText || ''; } catch (e) { t = ''; }
    if (!t) { try { t = el.textContent || ''; } catch (e2) { t = ''; } }
    return t;
  };
  const T = (el) => RAW(el).replace(/\s+/g, ' ').trim();

  document.querySelectorAll('[data-obs-manage-idx]').forEach(e => e.removeAttribute('data-obs-manage-idx'));

  const findManage = (root) => {
    const out = [];
    const add = (el) => { if (el && vis(el) && out.indexOf(el) === -1) out.push(el); };
    if (!root) return out;
    root.querySelectorAll('a, button, [role="button"]').forEach(el => {
      const t = T(el);
      if (/^(manage|manage service|manage server|管理|管理服务|管理服务器)$/i.test(t)) add(el);
    });
    if (!out.length) {
      root.querySelectorAll('a[href*="/services/"]').forEach(el => add(el));
    }
    return out;
  };

  const candidates = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,div,span,p,a,button'));
  let heading = null;
  for (const el of candidates) {
    if (!vis(el)) continue;
    if (/^(active services|活跃服务|活动服务)$/i.test(T(el))) { heading = el; break; }
  }

  let container = null;
  if (heading) {
    let n = heading;
    while (n && n !== document.body) {
      if (findManage(n).length) { container = n; break; }
      n = n.parentElement;
    }
  }
  if (!container) {
    let best = null, bestLen = 1e9;
    for (const el of candidates) {
      if (!vis(el)) continue;
      const t = T(el);
      if (!t || t.length > 4000) continue;
      if (/active services|活跃服务|活动服务/i.test(t) && findManage(el).length) {
        if (t.length < bestLen) { best = el; bestLen = t.length; }
      }
    }
    container = best || (heading ? heading.parentElement : null) || document.body;
  }

  let buttons = findManage(container);
  if (!buttons.length && container !== document.body) {
    buttons = findManage(container.parentElement || document.body);
  }
  if (!buttons.length) buttons = findManage(document);

  const items = [];
  buttons.slice(0, 20).forEach((btn, idx) => {
    btn.setAttribute('data-obs-manage-idx', String(idx));

    // 找到服务卡片容器：
    // 1) 首选最近的 <article> 或带 border + rounded / card 类的祖先（本站实际是 <article>）；
    // 2) 找不到时再逐级向上，但遇到多个 Manage 或其它 Dashboard 分区标题（Unpaid Invoices 等）就停。
    let best = null;
    let n = btn.parentElement;
    for (let depth = 0; depth < 8 && n && n !== document.body; depth++) {
      const tag = n.tagName;
      const cls = String(n.className || '');
      const isCardLike = tag === 'ARTICLE' || /\bcard\b/i.test(cls) || (/rounded/.test(cls) && /border/.test(cls));
      if (isCardLike && T(n).length > T(btn).length + 5) { best = n; break; }
      n = n.parentElement;
    }

    if (!best) {
      let card = btn;
      best = btn.parentElement || btn;
      for (let depth = 0; depth < 8; depth++) {
        const p = card.parentElement;
        if (!p || p === document.body) break;
        let pCount = 0;
        p.querySelectorAll('a, button, [role="button"]').forEach(el => {
          if (vis(el) && /^(manage|manage service|manage server|管理|管理服务|管理服务器)$/i.test(T(el))) pCount++;
        });
        if (pCount > 1) break;
        let badHeading = false;
        p.querySelectorAll('h1,h2,h3,h4,h5,h6').forEach(h => {
          if (/^(active services|unpaid invoices|open tickets|announcements|活跃服务|活动服务)$/i.test(T(h))) badHeading = true;
        });
        if (badHeading) break;
        const pt = T(p);
        if (pt.length > 500) break;
        if (pt.length >= T(btn).length) best = p;
        card = p;
      }
    }

    let cardTitle = '';
    if (best) {
      const h = best.querySelector('h1,h2,h3,h4,h5,h6');
      if (h) cardTitle = T(h);
    }

    let href = btn.getAttribute('href') || '';
    if (!href) {
      const a = btn.querySelector('a[href]');
      if (a) href = a.getAttribute('href') || '';
      if (!href && btn.closest) {
        const anc = btn.closest('a[href]');
        if (anc) href = anc.getAttribute('href') || '';
      }
    }

    const rawLines = RAW(best).split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    items.push({
      idx: idx,
      button_text: T(btn),
      href: href,
      card_title: cardTitle,
      card_text: T(best),
      card_lines: rawLines.slice(0, 15)
    });
  });

  return {
    items: items,
    total_manage: buttons.length,
    url: location.href,
    container_text: T(container).slice(0, 1500)
  };
}
"""

# 读取服务详情页的 Renewal 区域：
# 找到同时包含 Renewal 与 Expires on 的最小元素作为容器，提取到期时间行，
# 并给容器内的 Renew 按钮打上 data-obs-renew-btn 标记。
EXTRACT_RENEWAL_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    try {
      const cs = getComputedStyle(el);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (parseFloat(cs.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    } catch (e) { return false; }
  };
  const RAW = (el) => {
    if (!el) return '';
    let t = '';
    try { t = el.innerText || ''; } catch (e) { t = ''; }
    if (!t) { try { t = el.textContent || ''; } catch (e2) { t = ''; } }
    return t;
  };
  const norm = (s) => s.replace(/\r/g, '').split('\n').map(x => x.trim()).filter(Boolean).join('\n');

  const all = Array.from(document.querySelectorAll('body *'));
  const cands = [];
  for (const el of all) {
    if (!vis(el)) continue;
    const raw = RAW(el);
    if (!raw || raw.length > 2500) continue;
    if (/renewal|续期/i.test(raw) && /expires\s+on|到期时间|到期于/i.test(raw)) {
      cands.push({ el: el, len: raw.length });
    }
  }
  cands.sort((a, b) => a.len - b.len);
  let container = cands.length ? cands[0].el : null;
  let found = !!container;

  if (!container) {
    const c2 = [];
    for (const el of all) {
      if (!vis(el)) continue;
      const raw = RAW(el);
      if (raw && raw.length < 900 && /expires\s+on|到期时间|到期于/i.test(raw)) {
        c2.push({ el: el, len: raw.length });
      }
    }
    c2.sort((a, b) => a.len - b.len);
    if (c2.length) { container = c2[0].el; found = true; }
  }

  const ctext = container ? norm(RAW(container)) : '';
  let expiresLine = '';
  for (const line of ctext.split('\n')) {
    if (/expires\s+on|到期时间|到期于/i.test(line)) { expiresLine = line; break; }
  }
  if (!expiresLine && container) {
    const m = RAW(container).match(/(?:Expires\s+on|到期时间[：:]?|到期于)[^\n]*/i);
    if (m) expiresLine = m[0].trim();
  }

  document.querySelectorAll('[data-obs-renew-btn]').forEach(e => e.removeAttribute('data-obs-renew-btn'));
  const isRenew = (el) => /^(renew(\s+(now|service|server))?|续期|续订)$/i.test(RAW(el).replace(/\s+/g, ' ').trim());
  let btn = null;
  if (container) {
    const inner = Array.from(container.querySelectorAll('button, a, [role="button"]'))
      .filter(el => vis(el) && isRenew(el));
    if (inner.length) btn = inner[0];
  }
  if (!btn) {
    const globalBtns = Array.from(document.querySelectorAll('button, a, [role="button"]'))
      .filter(el => vis(el) && isRenew(el));
    if (globalBtns.length) btn = globalBtns[0];
  }
  if (btn) btn.setAttribute('data-obs-renew-btn', '1');

  return {
    found: found,
    renewal_text: ctext,
    expires_line: expiresLine,
    has_renew_button: !!btn,
    renew_button_text: btn ? RAW(btn).replace(/\s+/g, ' ').trim() : '',
    url: location.href,
    title: document.title || '',
    body_snippet: norm(RAW(document.body)).slice(0, 800)
  };
}
"""

# 点击 Renew 后如弹出确认框/原生 confirm，则标记并点击确认按钮（不点击原始 Renew 按钮，避免重复提交）
MARK_CONFIRM_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    try {
      const cs = getComputedStyle(el);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (parseFloat(cs.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    } catch (e) { return false; }
  };
  const RAW = (el) => {
    if (!el) return '';
    let t = '';
    try { t = el.innerText || ''; } catch (e) { t = ''; }
    if (!t) { try { t = el.textContent || ''; } catch (e2) { t = ''; } }
    return t;
  };
  const T = (el) => RAW(el).replace(/\s+/g, ' ').trim();

  document.querySelectorAll('[data-obs-confirm-btn]').forEach(e => e.removeAttribute('data-obs-confirm-btn'));
  const hard = /^(confirm|confirm renewal|confirm renew|yes|确认|确认续期|确定)$/i;
  const inDialogWords = /^(confirm|confirm renewal|confirm renew|renew|yes|submit|continue|ok|确认|确认续期|续期|继续|确定)$/i;
  const dialogSel = '[role="dialog"], [aria-modal="true"], .modal, .modal.show, .swal2-popup, .fixed, .dialog, .popup';

  const cands = Array.from(document.querySelectorAll('button, a, [role="button"], input[type="submit"], input[type="button"]'))
    .filter(el => vis(el) && !el.hasAttribute('data-obs-renew-btn'));

  let chosen = null;
  for (const el of cands) {
    const t = T(el);
    if (!t || !inDialogWords.test(t)) continue;
    if (el.closest && el.closest(dialogSel)) { chosen = el; break; }
  }
  if (!chosen) {
    for (const el of cands) {
      const t = T(el);
      if (t && hard.test(t)) { chosen = el; break; }
    }
  }
  if (chosen) {
    chosen.setAttribute('data-obs-confirm-btn', '1');
    return { marked: true, text: T(chosen) };
  }
  return { marked: false };
}
"""

# 采集页面上的提示/报错文案，方便失败时一并推送
EXTRACT_NOTICES_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    try {
      const cs = getComputedStyle(el);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (parseFloat(cs.opacity || '1') === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    } catch (e) { return false; }
  };
  const RAW = (el) => {
    if (!el) return '';
    let t = '';
    try { t = el.innerText || ''; } catch (e) { t = ''; }
    if (!t) { try { t = el.textContent || ''; } catch (e2) { t = ''; } }
    return t;
  };
  const out = [];
  const sels = ['[role="alert"]', '.alert', '.swal2-popup', '.toast', '.text-red-500', '.text-red-600', '.text-danger', '[class*="error"]'];
  for (const sel of sels) {
    document.querySelectorAll(sel).forEach(el => {
      if (!vis(el)) return;
      const t = RAW(el).replace(/\s+/g, ' ').trim();
      if (t && t.length >= 3 && t.length <= 500 && !/^\d+$/.test(t) && out.indexOf(t) === -1) out.push(t);
    });
  }
  return out.slice(0, 5);
}
"""


# 读取详情页 “Server Overview” 的信息（名称、ID、节点、状态、资源使用、配置限制等）
EXTRACT_SERVER_INFO_JS = r"""
() => {
  const T = (el) => {
    if (!el) return '';
    let t = '';
    try { t = el.innerText || ''; } catch (e) { t = ''; }
    if (!t) { try { t = el.textContent || ''; } catch (e2) { t = ''; } }
    return (t || '').replace(/\s+/g, ' ').trim();
  };
  const root = document.querySelector('#pterodactyl-overview') || document;
  const q = (sel) => root.querySelector(sel);
  const out = {};
  const statusEl = document.querySelector('[data-status-label]');
  if (statusEl) out.status = T(statusEl);
  const nameEl = root.querySelector('h2');
  if (nameEl) out.name = T(nameEl);
  for (const sp of Array.from(root.querySelectorAll('span'))) {
    const t = T(sp);
    const m = t.match(/^ID\s+([A-Za-z0-9_-]+)$/i);
    if (m) { out.server_id = m[1]; break; }
  }
  const up = q('[data-uptime]');
  if (up) out.uptime = T(up);
  const cp = q('[data-copy-value]');
  if (cp) out.node = cp.getAttribute('data-copy-value') || T(cp);
  for (const h of Array.from(root.querySelectorAll('h1'))) {
    if (/server\s+overview/i.test(T(h))) {
      const p = h.parentElement ? h.parentElement.querySelector('p') : null;
      if (p) out.generated = T(p).replace(/^Generated\s*/i, '');
      break;
    }
  }
  const pair = (a, b) => {
    const x = T(q(a)), y = T(q(b));
    if (!x && !y) return '';
    if (x && y) return x + ' / ' + y;
    return x || y;
  };
  out.cpu = pair('[data-cpu-used]', '[data-cpu-limit]');
  out.ram = pair('[data-memory-used]', '[data-memory-limit]');
  out.disk = pair('[data-disk-used]', '[data-disk-limit]');
  const no = q('[data-network-out]');
  if (no) out.network_out = T(no);
  const ni = q('[data-network-in]');
  if (ni) out.network_in = T(ni);
  const limits = {};
  ['memory','cpu','disk','allocation','database','backups'].forEach(k => {
    const el = q('[data-limit-label="' + k + '"]');
    if (el) limits[k] = T(el);
  });
  if (!limits.memory) {
    const ml = q('[data-memory-limit]');
    if (ml) limits.memory = T(ml);
  }
  out.limits = limits;
  return out;
}
"""


# ==================== 登录流程 ====================
def login(page, max_attempts: int = None) -> tuple:
    """打开登录页 -> 填账号密码 -> Turnstile -> 提交登录；失败/超时时自动重试。"""
    last_error = "登录失败"
    attempts = max_attempts if max_attempts and max_attempts > 0 else LOGIN_MAX_ATTEMPTS
    for attempt in range(1, attempts + 1):
        print(f"🌐 登录尝试 {attempt}/{attempts}: 打开登录页: {LOGIN_URL}")
        try:
            # 清掉旧 cookie，避免上一轮失败/挑战状态影响本轮 Turnstile
            try:
                page.context.clear_cookies()
            except Exception:
                pass
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)
            shot(page, "01_login_page" if attempt == 1 else f"01_login_page_attempt{attempt}")

            email_input = page.locator("#email")
            try:
                email_input.wait_for(state="visible", timeout=20000)
            except Exception as e:
                last_error = (
                    "登录页未显示邮箱输入框（可能被 Cloudflare 拦截或页面加载超时）"
                    f": {str(e).splitlines()[0]}"
                )
                print(f"  ⚠️ 第 {attempt} 次尝试失败: {last_error}")
                shot(page, f"login_attempt{attempt}_email_missing")
                page.wait_for_timeout(2000)
                continue

            # 使用逐字、带随机停顿的人类化输入（不要用 fill 一瞬间写入）
            human_type(page, email_input, ACCOUNT_USER)
            time.sleep(random.uniform(0.25, 0.55))

            password_input = page.locator("#password")
            human_type(page, password_input, ACCOUNT_PASS)
            time.sleep(random.uniform(0.35, 0.7))

            turnstile_ok = ensure_turnstile_passed(page, timeout=TURNSTILE_TIMEOUT, scope="#login")
            shot(page, "02_turnstile_check" if attempt == 1 else f"02_turnstile_check_attempt{attempt}")
            if not turnstile_ok:
                last_error = "Cloudflare Turnstile 验证未通过"
                print(f"  ⚠️ 第 {attempt} 次尝试失败: {last_error}")
                page.wait_for_timeout(2000)
                continue

            submit_btn = page.locator('#login button[type="submit"]')
            if submit_btn.count() == 0:
                submit_btn = page.locator('button[type="submit"]')
            if submit_btn.count() > 0:
                visual_click_locator(page, submit_btn.first)
            else:
                password_input.press("Enter")

            # 等待跳转离开登录页（或页面上出现 Active Services）
            deadline = time.time() + 30
            while time.time() < deadline:
                try:
                    if "login" not in page.url.lower():
                        break
                    if re.search(r"active services|活跃服务", body_text(page), re.I):
                        break
                except Exception:
                    pass
                time.sleep(0.7)

            page.wait_for_timeout(1500)
            shot(page, "03_after_login" if attempt == 1 else f"03_after_login_attempt{attempt}")

            if "login" in page.url.lower():
                err = "登录失败，仍停留在登录页"
                try:
                    txt = body_text(page)
                    m = re.search(
                        r"(these credentials[^\n]*|invalid[^\n]*|captcha[^\n]*|incorrect[^\n]*|error[^\n]*)",
                        txt,
                        re.I,
                    )
                    if m:
                        err += f"：{m.group(1).strip()}"
                except Exception:
                    pass
                last_error = err
                print(f"  ⚠️ 第 {attempt} 次尝试失败: {err}")
                page.wait_for_timeout(2000)
                continue

            print(f"✅ 登录成功，当前页面: {page.url}")
            return True, ""
        except Exception as e:
            first_line = str(e).splitlines()[0] if str(e) else str(e)
            last_error = f"登录异常: {first_line}"
            print(f"  ⚠️ 第 {attempt} 次尝试异常: {first_line}")
            try:
                shot(page, f"login_attempt{attempt}_exception")
            except Exception:
                pass
            page.wait_for_timeout(2000)
            continue

    return False, f"{last_error}（已尝试 {attempts} 次）"

# ==================== Dashboard / Active Services ====================
def load_dashboard(page) -> dict:
    """打开 Dashboard 并标记 Active Services 下的 Manage 按钮。"""
    print(f"📊 打开控制台: {DASHBOARD_URL}")
    try:
        page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        print(f"⚠️ 打开控制台异常: {e}")
    page.wait_for_timeout(2500)

    if "login" in page.url.lower():
        return {"items": [], "login_required": True, "url": page.url}

    deadline = time.time() + 20
    last = {}
    while time.time() < deadline:
        try:
            last = page.evaluate(MARK_MANAGE_JS) or {}
            if last.get("items"):
                break
            txt = body_text(page)
            if re.search(r"active services|活跃服务", txt, re.I) and last.get("total_manage", 0) > 0:
                break
        except Exception:
            pass
        time.sleep(1)

    try:
        final = page.evaluate(MARK_MANAGE_JS) or last
    except Exception:
        final = last
    if "login" in page.url.lower():
        final["login_required"] = True
    return final or {}


def derive_service_name(item: dict) -> str:
    """从服务卡片中提取服务/服务器名称（优先 <article> 内的标题）。"""
    title = " ".join(str(item.get("card_title") or "").split())
    if title:
        return title[:100]
    lines = [str(x).strip() for x in (item.get("card_lines") or []) if str(x).strip()]
    skip = re.compile(
        r"^(manage|manage service|manage server|管理|管理服务|管理服务器|renew|renewal|active|active services|dashboard|home)$",
        re.I,
    )
    for line in lines:
        if skip.match(line):
            continue
        # 跳过纯数字/计数字样（例如 Active Services 数量角标 "1"），避免服务名变成单个数字
        if re.fullmatch(r"[\d\s]+", line):
            continue
        if len(line) <= 100:
            return line
    text = " ".join(str(item.get("card_text") or "").split())
    return text[:80] if text else "未命名服务"


def derive_service_card_info(item: dict) -> str:
    """提取服务卡片上的服务器信息（去掉标题/Manage 按钮，保留 ID、价格、Next Due 等）。"""
    title = " ".join(str(item.get("card_title") or "").split())
    text = " ".join(str(item.get("card_text") or "").split())
    if title and text.startswith(title):
        text = text[len(title):].strip()
    text = re.sub(r"\s*Manage\s*$", "", text, flags=re.I).strip()
    if not text:
        lines = [str(x).strip() for x in (item.get("card_lines") or []) if str(x).strip()]
        lines = [
            l for l in lines
            if l != title and not re.fullmatch(r"manage|管理|管理服务", l, re.I)
        ]
        text = " | ".join(lines)
    # 在常见字段前加分隔符，避免连成一坨
    text = re.sub(r"\s+(Price|Next Due|Status|Product|Plan|Location)\b", r" | \1", text)
    return text.strip(" |")[:300]


# ==================== 服务器状态 / Start ====================
SERVER_STATUS_ZH = {
    "online": "在线",
    "offline": "离线",
    "starting": "启动中",
    "stopping": "停止中",
    "restarting": "重启中",
}


def status_zh(status: str) -> str:
    s = (status or "").strip()
    if not s:
        return "未知"
    return SERVER_STATUS_ZH.get(s.lower(), s)


def get_server_status(page) -> str:
    """读取服务详情页的服务器状态标签（[data-status-label]），例如 Offline / Starting / Online。"""
    try:
        return (
            page.evaluate(
                """() => {
                    const el = document.querySelector('[data-status-label]');
                    return el ? (el.innerText || el.textContent || '').trim() : '';
                }"""
            )
            or ""
        ).strip()
    except Exception:
        return ""


def ensure_server_online(page, result: dict) -> None:
    """
    续期后/详情页检查服务器状态：
    - 如果状态是 Offline，则点击 [data-power-signal="start"] 的 Start 按钮；
    - 正常情况 Offline → Starting（也接受快速变为 Online），不要求必须等到 Online；
    - 把 server_status / server_status_before / server_status_after / notice 写入结果。
    """
    try:
        notice_before = (result.get("notice") or "").strip()
        status_before = get_server_status(page)
        if not status_before:
            print("  ℹ️ 未找到服务器状态标签，跳过 Start 检查")
            return

        result["server_status_before"] = status_before
        result["server_status"] = status_before
        if notice_before and notice_before.strip().lower() != status_before.lower():
            result["page_notice"] = notice_before
        result["notice"] = status_before
        print(f"  ℹ️ 服务器状态: {status_before}")

        lower = status_before.lower()
        if lower == "online":
            result["server_status_after"] = status_before
            result["server_start_online"] = True
            result["server_started"] = True
            return
        if lower == "starting":
            print("  ℹ️ 服务器已在 Starting 状态，无需点击 Start")
            result["server_status_after"] = status_before
            result["server_start_online"] = False
            result["server_started"] = True
            return

        if lower == "offline":
            start_btn = page.locator('button[data-power-signal="start"]')
            if start_btn.count() == 0:
                start_btn = page.locator('button:has-text("Start"), button:has-text("启动")')
            if start_btn.count() > 0:
                print("  ▶️ 服务器 Offline，点击 Start 按钮...")
                result["server_start_clicked"] = bool(visual_click_locator(page, start_btn.first))
            else:
                print("  ⚠️ 服务器 Offline，但未找到 Start 按钮")
                result["server_start_clicked"] = False
        else:
            print(f"  ℹ️ 服务器状态为 {status_before}，不执行 Start")
            result["server_status_after"] = status_before
            return

        # 等待状态离开 Offline：正常变为 Starting（也接受 Online）
        deadline = time.time() + SERVER_START_WAIT_SECONDS
        last_status = status_before
        while time.time() < deadline:
            page.wait_for_timeout(2000)
            st = get_server_status(page)
            if st and st != last_status:
                print(f"  ℹ️ 服务器状态变化: {last_status} → {st}")
                last_status = st
            if st.lower() in ("starting", "online"):
                result["server_status_after"] = st
                result["server_status"] = st
                result["notice"] = st
                result["server_start_online"] = st.lower() == "online"
                result["server_started"] = True
                print(f"  ✅ 服务器状态已变为 {st}")
                return

        result["server_status_after"] = last_status
        result["server_status"] = last_status
        result["notice"] = last_status
        result["server_start_online"] = last_status.lower() == "online"
        result["server_started"] = last_status.lower() in ("starting", "online")
        print(
            f"  ⚠️ 等待 {SERVER_START_WAIT_SECONDS}s 后服务器状态仍为 {last_status}"
            "（未变为 Starting/Online）"
        )
    except Exception as e:
        print(f"  ⚠️ 检查/启动服务器状态失败: {e}")


def extract_server_info(page) -> dict:
    """读取详情页 Server Overview 的服务器信息。"""
    try:
        data = page.evaluate(EXTRACT_SERVER_INFO_JS) or {}
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"  ⚠️ 读取服务器详情失败: {e}")
        return {}


def attach_server_info(page, result: dict) -> None:
    """提取 Server Overview 并写入结果；同步 notice 为服务器状态标签。"""
    info = extract_server_info(page)
    if info:
        result["server_info"] = info
        st = (info.get("status") or "").strip()
        if st:
            result["server_status"] = st
            result["notice"] = st
        print(
            "  📋 服务器详情: "
            f"name={info.get('name') or '-'} id={info.get('server_id') or '-'} "
            f"status={info.get('status') or '-'} node={info.get('node') or '-'} "
            f"uptime={info.get('uptime') or '-'}"
        )

# ==================== Renewal 解析与比较 ====================
def parse_expiry_line(line: str) -> dict:
    """
    解析类似：
        Expires on Dec 19, 2026 16:17 (22 hours from now)
    返回 raw / absolute / relative / dt。
    """
    line = " ".join((line or "").split())
    info = {"raw": line, "absolute": "", "relative": "", "dt": None}
    if not line:
        return info

    m = re.search(r"(?:Expires\s+on|到期时间[:：]?|到期于)\s*(.+)$", line, re.I)
    tail = m.group(1).strip() if m else line.strip()

    mr = re.search(r"\(([^()]*)\)\s*$", tail)
    if mr:
        info["relative"] = mr.group(1).strip()
        absolute = tail[: mr.start()].strip()
    else:
        absolute = tail.strip()
    info["absolute"] = absolute

    if absolute:
        # 手动解析 "Dec 19, 2026 16:17"（不依赖系统 locale，避免中文环境下 %b 解析失败）
        month_map = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        m2 = re.match(
            r"^([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$",
            absolute,
        )
        if m2:
            mon = month_map.get(m2.group(1)[:3].lower())
            if mon:
                try:
                    info["dt"] = datetime(
                        int(m2.group(3)),
                        mon,
                        int(m2.group(2)),
                        int(m2.group(4) or 0),
                        int(m2.group(5) or 0),
                        int(m2.group(6) or 0),
                    )
                except ValueError:
                    info["dt"] = None

        if info["dt"] is None:
            for fmt in (
                "%Y-%m-%d %H:%M",
                "%Y-%m-%d %H:%M:%S",
                "%d %b %Y %H:%M",
                "%d %B %Y %H:%M",
            ):
                try:
                    info["dt"] = datetime.strptime(absolute, fmt)
                    break
                except ValueError:
                    continue
    return info


def compare_renewal(before_line: str, after_line: str) -> dict:
    """对比续期前后的到期时间，判断是否成功。"""
    b = parse_expiry_line(before_line)
    a = parse_expiry_line(after_line)
    info = {
        "before": b["raw"],
        "after": a["raw"],
        "before_absolute": b["absolute"],
        "after_absolute": a["absolute"],
        "before_relative": b["relative"],
        "after_relative": a["relative"],
        "success": False,
        "reason": "",
    }
    if not b["absolute"]:
        info["reason"] = "续期前未解析到到期时间"
        return info
    if not a["absolute"]:
        info["reason"] = "续期后未获取到新的到期时间"
        return info

    if b["dt"] is not None and a["dt"] is not None:
        info["success"] = a["dt"] > b["dt"]
        info["reason"] = "到期时间已延后，续期成功" if info["success"] else "到期时间未延后，续期未成功"
    else:
        info["success"] = a["absolute"] != b["absolute"]
        info["reason"] = "到期时间文本已变化" if info["success"] else "到期时间文本未变化，续期未成功"
    return info


_RELATIVE_UNIT_SECONDS = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
    "month": 2592000,
    "year": 31536000,
}


def parse_relative_seconds(text: str):
    """解析 Renewal 中的相对时间（如 '6 days from now' / '3 hours ago'）为秒数；失败返回 None。"""
    t = " ".join((text or "").lower().split())
    if not t:
        return None
    future = "from now" in t
    past = "ago" in t
    if not future and not past:
        return None
    m = re.search(r"(\d+|a|an)\s*(second|minute|hour|day|week|month|year)s?", t)
    if m:
        num = 1 if m.group(1) in ("a", "an") else int(m.group(1))
        unit = m.group(2)
    elif "few seconds" in t:
        num, unit = 1, "second"
    else:
        return None
    seconds = num * _RELATIVE_UNIT_SECONDS[unit]
    return seconds if future else -seconds


def evaluate_renewal_deadline(expires_line: str) -> dict:
    """
    页面没有 Renew 按钮时，对比 Renewal 的到期时间与当前 UTC 时间，判断是否未到续期时间。

    返回的 deadline_check 会写入结果 JSON，方便核对；其中：
      - expires_at_utc：按字面把 Renewal 的日期当作 UTC 得到的时间
      - now_utc：当前 UTC 时间
      - remaining_seconds：括号内相对时间换算的秒数（正数表示还有剩余）
    """
    parsed = parse_expiry_line(expires_line)
    now_utc = datetime.now(timezone.utc)
    info = {
        "now_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "expires_absolute": parsed["absolute"],
        "expires_relative": parsed["relative"],
        "expires_at_utc": "",
        "remaining_seconds": None,
        "not_due": True,
        "reason": "",
    }

    abs_dt = parsed.get("dt")
    abs_not_due = None
    if abs_dt is not None:
        abs_utc = abs_dt.replace(tzinfo=timezone.utc)
        info["expires_at_utc"] = abs_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
        abs_not_due = abs_utc > now_utc

    rel_seconds = parse_relative_seconds(parsed.get("relative") or "")
    if rel_seconds is not None:
        info["remaining_seconds"] = rel_seconds

    if abs_not_due is True:
        info["not_due"] = True
        info["reason"] = (
            f"当前 UTC（{info['now_utc']}）早于到期时间（{info['expires_at_utc']}），未到续期时间"
        )
    elif abs_not_due is False:
        # Renewal 的绝对时间可能是站点本地时区（如 IST），字面按 UTC 比较可能提前“过期”；
        # 若括号内的相对时间仍明确显示在未来，则判为未到续期时间。
        if rel_seconds is not None and rel_seconds > 0:
            info["not_due"] = True
            info["reason"] = (
                f"按 UTC 比较显示已过（{info['expires_at_utc']} < {info['now_utc']}），"
                "但 Renewal 相对时间仍为未来（站点时区可能非 UTC），判定未到续期时间"
            )
        else:
            info["not_due"] = False
            info["reason"] = (
                f"当前 UTC（{info['now_utc']}）已到达/超过到期时间（{info['expires_at_utc']}）"
            )
    elif rel_seconds is not None:
        info["not_due"] = rel_seconds > 0
        info["reason"] = "按 Renewal 相对时间判定" + ("未到续期时间" if info["not_due"] else "已到期")
    else:
        # 两者都解析不了：页面没有 Renew 按钮，保守按未到续期时间处理
        info["not_due"] = True
        info["reason"] = "无法解析到期时间，且页面无 Renew 按钮，按未到续期时间处理"

    return info


def extract_renewal_data(page) -> dict:
    try:
        data = page.evaluate(EXTRACT_RENEWAL_JS) or {}
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"  ⚠️ 读取 Renewal 信息失败: {e}")
        return {}


def wait_for_renewal_page(page, timeout: int = 25) -> dict:
    """等详情页的 Renewal 信息渲染出来。"""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        data = extract_renewal_data(page)
        if data:
            last = data
            if data.get("found") and data.get("expires_line"):
                return data
        time.sleep(0.8)
    return last


def click_confirm_if_present(page) -> str:
    """点击 Renew 后如出现确认弹窗，则点击确认；返回被点击按钮的文案。"""
    deadline = time.time() + 6
    while time.time() < deadline:
        try:
            res = page.evaluate(MARK_CONFIRM_JS) or {}
        except Exception:
            res = {}
        if res.get("marked"):
            loc = page.locator('[data-obs-confirm-btn="1"]').first
            print(f"  🎯 发现确认按钮『{res.get('text', '')}』")
            if visual_click_locator(page, loc):
                time.sleep(1.2)
                return str(res.get("text") or "确认")
        time.sleep(0.6)
    return ""


# ==================== 单个服务续期处理 ====================
def make_result_base(service_name: str, url: str = "") -> dict:
    return {
        "service_name": service_name,
        "service_card_text": "",
        "service_card_info": "",
        "url": url,
        "renewal_before": "",
        "renewal_after": "",
        "expires_before": "",
        "expires_after": "",
        "success": False,
        "action": "error",
        "status": "未完成",
        "reason": "",
        "notice": "",
        "page_notice": "",
        "server_status": "",
        "server_status_before": "",
        "server_status_after": "",
        "server_start_clicked": False,
        "server_start_online": False,
        "server_started": False,
        "server_info": {},
        "deadline_check": {},
        "checked_at": get_beijing_time_str(),
    }


def process_service_detail(page, service_name: str, tag: str) -> dict:
    """处理单个服务详情页：读取 Renewal -> 点击 Renew -> 对比到期时间。"""
    result = make_result_base(service_name, page.url)
    shot(page, f"{tag}_detail_before_renew")

    data = wait_for_renewal_page(page, timeout=25)
    if not data or not data.get("found"):
        result["reason"] = "详情页未找到 Renewal / Expires on 信息"
        result["url"] = page.url
        result["action"] = "error"
        result["status"] = "读取失败"
        print(f"  ⚠️ {result['reason']}")
        return result

    before_text = data.get("renewal_text", "")
    before_expires = data.get("expires_line", "")
    result.update(
        {
            "renewal_before": before_text,
            "expires_before": before_expires,
            "url": data.get("url") or page.url,
        }
    )
    print("  ℹ️ 续期前 Renewal 信息:")
    for line in (before_text or "").splitlines():
        print(f"     {line}")

    if not before_expires:
        result["reason"] = "未从 Renewal 区域解析到 Expires on 到期时间"
        result["action"] = "error"
        result["status"] = "读取失败"
        print(f"  ⚠️ {result['reason']}")
        return result

    # 有些页面 Renew 按钮会稍晚渲染，找不到时再等一会儿重试一次
    if not data.get("has_renew_button"):
        page.wait_for_timeout(2500)
        data2 = extract_renewal_data(page)
        if data2.get("has_renew_button"):
            data = data2
            before_text = data.get("renewal_text", before_text)
            before_expires = data.get("expires_line", before_expires)
            result.update(
                {
                    "renewal_before": before_text,
                    "expires_before": before_expires,
                    "url": data.get("url") or result["url"],
                }
            )
        else:
            # 页面没有 Renew 按钮：对比 Renewal 信息与当前 UTC 时间，判断是否未到续期时间
            check = evaluate_renewal_deadline(before_expires)
            result["deadline_check"] = check
            if check.get("not_due"):
                result["action"] = "not_due"
                result["status"] = "未到续期时间"
                result["reason"] = ""
                print(f"  ⏳ 未到续期时间（{check.get('reason')}）")
            else:
                result["action"] = "due_no_button"
                result["status"] = "已到续期时间但无 Renew 按钮"
                result["reason"] = "已到续期时间，但页面没有 Renew 按钮，请手动处理"
                print(f"  ⚠️ {result['reason']}")
            shot(page, f"{tag}_renew_button_missing")
            # 即使未到续期时间，如果服务器 Offline 也自动点击 Start
            ensure_server_online(page, result)
            attach_server_info(page, result)
            return result

    # ⚠️ 免费续期表单里有独立的 Turnstile：点击 Renew 前必须先通过它，
    #    否则站点会返回 “The CAPTCHA is required.”，到期时间不会变化。
    renew_scope = ""
    try:
        if page.locator("#free-renewal").count() > 0:
            renew_scope = "#free-renewal"
        elif page.locator("#cf-turnstile-free-renewal").count() > 0:
            renew_scope = "#cf-turnstile-free-renewal"
        else:
            # 兜底：服务详情页上任何非登录的 Turnstile 控件
            for sel in ('[id^="cf-turnstile-"]', 'input[name="cf-turnstile-response"]'):
                loc = page.locator(sel)
                if loc.count() > 0:
                    widget = loc.first
                    wid = widget.get_attribute("id") or ""
                    if wid.startswith("cf-turnstile-"):
                        renew_scope = f"#{wid}"
                    break
    except Exception:
        renew_scope = ""

    if renew_scope:
        print(f"🛡️ 检测到续期表单验证区域: {renew_scope}，先通过 Turnstile...")
        # 站点偶尔不会执行 #free-renewal 组件里的初始化脚本（window.turnstile 未加载、
        # #cf-turnstile-free-renewal 为空、inputs=0 / frames=0）。等待几秒仍未初始化时，
        # 由脚本手动加载 Turnstile API 并 render，callback 会把 token 写回 Livewire captcha。
        try:
            if not wait_for_turnstile_widget(page, renew_scope, timeout=5):
                print(
                    "  ⚠️ 页面未自动渲染续期 Turnstile，"
                    "将手动加载 API 并初始化组件..."
                )
                render_renewal_turnstile_fallback(page)
                time.sleep(2.0)
        except Exception as e:
            print(f"  ⚠️ 检测/初始化续期 Turnstile 失败: {e}")
        if not ensure_turnstile_passed(page, timeout=TURNSTILE_TIMEOUT, scope=renew_scope):
            result["reason"] = "续期表单的 Turnstile 验证未通过"
            result["action"] = "failed"
            result["status"] = "续期失败"
            print(f"  ⚠️ {result['reason']}")
            shot(page, f"{tag}_renew_captcha_failed")
            return result
        # 通过验证后重新确认 Renew 按钮仍在
        if page.locator('[data-obs-renew-btn="1"]').count() == 0:
            page.wait_for_timeout(1000)
            try:
                page.evaluate(EXTRACT_RENEWAL_JS)
            except Exception:
                pass

    # 点击 Renew
    dialog_start = len(DIALOG_MESSAGES)
    print("  👆 点击 Renew 按钮...")
    renew_btn = page.locator('[data-obs-renew-btn="1"]').first
    if not visual_click_locator(page, renew_btn):
        result["reason"] = "点击 Renew 按钮失败"
        result["action"] = "failed"
        result["status"] = "续期失败"
        print(f"  ⚠️ {result['reason']}")
        return result

    page.wait_for_timeout(2000)
    shot(page, f"{tag}_after_click_renew")

    clicked_confirm = click_confirm_if_present(page)
    if clicked_confirm:
        print(f"  👆 已点击确认按钮: {clicked_confirm}")
        page.wait_for_timeout(1500)
        shot(page, f"{tag}_after_confirm")

    # 等待到期时间变化；期间必要时刷新详情页
    deadline = time.time() + RENEW_WAIT_SECONDS
    next_reload = time.time() + 8
    last = {}
    success_seen = False

    while time.time() < deadline:
        page.wait_for_timeout(1200)
        cur = extract_renewal_data(page)
        if cur:
            last = cur
            if cur.get("found") and cur.get("expires_line"):
                cmp = compare_renewal(before_expires, cur.get("expires_line"))
                if cmp.get("success"):
                    success_seen = True
                    result["renewal_after"] = cur.get("renewal_text", "")
                    result["expires_after"] = cur.get("expires_line", "")
                    result["url"] = cur.get("url") or page.url
                    break

        # 如果跳到了账单/结账页，通常需要手动支付，提前结束等待
        if re.search(r"/(invoices?|checkout|cart)(/|$|\?)", page.url, re.I):
            result["reason"] = "点击 Renew 后跳转到账单/结账页面，可能需要手动支付"
            break

        if time.time() >= next_reload:
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)
            except Exception as e:
                print(f"  ⚠️ 刷新详情页失败: {e}")
            next_reload = time.time() + 10

    # 最终再读一次页面（确保拿到最新的 Renewal 信息）
    try:
        final = wait_for_renewal_page(page, timeout=10)
        if final and final.get("found"):
            last = final
    except Exception:
        pass

    after_text = (last or {}).get("renewal_text", "")
    after_expires = (last or {}).get("expires_line", "")
    if after_text:
        result["renewal_after"] = after_text
        result["expires_after"] = after_expires
        result["url"] = (last or {}).get("url") or page.url

    if after_expires:
        cmp = compare_renewal(before_expires, after_expires)
        result["success"] = bool(cmp.get("success"))
        result["reason"] = cmp.get("reason", "")
        if success_seen:
            result["success"] = True
    elif success_seen:
        result["success"] = True
    else:
        result["success"] = False
        if not result.get("reason"):
            result["reason"] = "续期后未获取到到期时间"

    result["status"] = "续期成功" if result["success"] else "续期失败"
    result["action"] = "renewed" if result["success"] else "failed"
    if result["success"]:
        result["reason"] = result.get("reason") or "到期时间已延后，续期成功"

    try:
        notices = page.evaluate(EXTRACT_NOTICES_JS) or []
        notice_items = [str(x) for x in notices if x]
        new_dialogs = DIALOG_MESSAGES[dialog_start:]
        if new_dialogs:
            notice_items.extend([f"弹窗提示：{m}" for m in new_dialogs if m])
        if notice_items:
            result["notice"] = "；".join(notice_items)[:500]
    except Exception:
        pass

    # 续期成功/失败/已处理完后：检查服务器状态；Offline 则点击 Start 并等待 Starting/Online
    ensure_server_online(page, result)
    attach_server_info(page, result)

    result["checked_at"] = get_beijing_time_str()
    print(f"  📊 续期结果: {result['status']}")
    print(f"  🔄 续期前: {result['expires_before']}")
    print(f"  🔄 续期后: {result['expires_after'] or '未获取到'}")
    if result.get("reason"):
        print(f"  ℹ️ 说明: {result['reason']}")
    shot(page, f"{tag}_final_detail")
    return result


# ==================== 消息美化 ====================
def append_service_header(lines: list, r: dict):
    """在消息里附上平台与服务信息。"""
    lines.append("🌐 平台：OBSDNHOST")
    lines.append(f"🏷️ 服务：{r.get('service_name') or '未命名服务'}")
    info = " ".join((r.get("service_card_info") or "").split())
    if info:
        lines.append(f"📋 服务信息：{info}")


def append_server_details(lines: list, r: dict):
    """附上中文美化的 Server Overview：服务器名称/ID/状态/运行时间/节点/资源/配置限制。"""
    info = r.get("server_info") or {}
    name = (info.get("name") or "").strip()
    if name:
        lines.append(f"🖥️ 服务器名称：{name}")
    else:
        lines.append(f"🖥️ 服务器：{r.get('service_name') or '未命名服务器'}")
    if info.get("server_id"):
        lines.append(f"🆔 服务器 ID：{info['server_id']}")

    before = (r.get("server_status_before") or "").strip()
    after = (r.get("server_status_after") or info.get("status") or r.get("server_status") or "").strip()
    if r.get("server_start_clicked"):
        b = status_zh(before or "Offline")
        a = status_zh(after or before)
        if after.lower() in ("starting", "online"):
            lines.append(f"⚡ 服务器状态：{b} → {a}（已点击 Start）")
        else:
            lines.append(f"⚡ 服务器状态：{b} → {a}（已点击 Start，状态未变化）")
    elif before and after and before.lower() != after.lower():
        lines.append(f"⚡ 服务器状态：{status_zh(before)} → {status_zh(after)}")
    elif after:
        lines.append(f"⚡ 服务器状态：{status_zh(after)}（{after}）")

    if info.get("uptime"):
        lines.append(f"⏱️ 运行时间：{info['uptime']}")
    if info.get("node"):
        lines.append(f"📍 节点地址：{info['node']}")
    if info.get("generated"):
        lines.append(f"🕒 信息生成时间：{info['generated']}")
    if info.get("cpu"):
        lines.append(f"📊 CPU：{info['cpu']}")
    if info.get("ram"):
        lines.append(f"🧠 内存：{info['ram']}")
    if info.get("disk"):
        lines.append(f"💾 磁盘：{info['disk']}")
    if info.get("network_out") or info.get("network_in"):
        lines.append(
            f"🌐 网络：Out {info.get('network_out') or '-'} / In {info.get('network_in') or '-'}"
        )
    limits = info.get("limits") or {}
    limit_labels = [
        ("memory", "内存"),
        ("cpu", "CPU"),
        ("disk", "磁盘"),
        ("allocation", "Allocation"),
        ("database", "数据库"),
        ("backups", "备份"),
    ]
    present = [(k, label) for k, label in limit_labels if str(limits.get(k) or "").strip()]
    if present:
        lines.append("📦 配置限制：")
        for k, label in present:
            lines.append(f"   • {label}：{limits[k]}")


def format_wechat_message(results: list, beijing_time_str: str) -> str:
    """
    按结果类型生成精简的企业微信消息：

    - 未到续期时间（没有 Renew 按钮）：第一行「未到续期时间」，后面紧跟 Renewal 信息；
    - 续期成功：第一行「续期成功」，后面紧跟点击 Renew 后的最新 Renewal 信息，并附 JSON txt；
    - 续期失败/异常：只给简短原因与当前 Renewal 信息，不再堆叠无意义的“未获取到”字段。
    """
    lines = []
    renewed_any = False

    for i, r in enumerate(results):
        action = r.get("action") or ("renewed" if r.get("success") else "error")
        service = r.get("service_name") or "未命名服务"

        if action == "not_due":
            lines.append("未到续期时间")
            append_service_header(lines, r)
            lines.extend((r.get("renewal_before") or "Renewal 信息未获取到").splitlines())
            append_server_details(lines, r)

        elif action == "due_no_button":
            lines.append("已到续期时间，但页面没有 Renew 按钮，请手动处理")
            append_service_header(lines, r)
            lines.extend((r.get("renewal_before") or "Renewal 信息未获取到").splitlines())
            append_server_details(lines, r)

        elif action == "renewed":
            renewed_any = True
            lines.append("续期成功")
            append_service_header(lines, r)
            lines.extend((r.get("renewal_after") or r.get("renewal_before") or "Renewal 信息未获取到").splitlines())
            append_server_details(lines, r)

        elif action == "failed":
            lines.append("续期失败")
            append_service_header(lines, r)
            if r.get("reason"):
                lines.append(f"原因：{r['reason']}")
            latest = (r.get("renewal_after") or r.get("renewal_before") or "").strip()
            if latest:
                lines.extend(latest.splitlines())
            append_server_details(lines, r)
            page_notice = r.get("page_notice") or r.get("notice")
            if page_notice:
                lines.append(f"页面提示：{page_notice}")

        else:
            lines.append("执行异常")
            if service:
                lines.append(f"🖥️ 服务：{service}")
            if r.get("reason"):
                lines.append(f"原因：{r['reason']}")
            if r.get("url"):
                lines.append(f"页面：{r['url']}")

        if i != len(results) - 1:
            lines.append("")

    if renewed_any:
        payload = {"checked_at_beijing": beijing_time_str, "services": results}
        lines.append("")
        lines.append("JSON 数据（txt 格式）：")
        # 企业微信 text 单条上限 2048 字节：这里用紧凑 JSON，尽量保证整条通知一次发出
        lines.append(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    return "\n".join(lines)


def save_result_files(results: list, beijing_time_str: str, message: str):
    """将 JSON 与可读文本落盘，随 GitHub Actions artifact 上传。"""
    try:
        payload = {"checked_at_beijing": beijing_time_str, "services": results}
        json_path = os.path.join(SCREENSHOT_DIR, "renewal_result.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        txt_path = os.path.join(SCREENSHOT_DIR, "renewal_result.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(message)
        print(f"📝 结果已保存: {json_path} / {txt_path}")
    except Exception as e:
        print(f"⚠️ 保存结果文件失败: {e}")


# ==================== 看门狗 ====================
def _start_watchdog() -> threading.Timer:
    """超时后强杀浏览器并退出，避免静默卡死"""

    def _boom():
        print(f"\n⏰ 看门狗触发：脚本运行超过 {WATCHDOG_SECONDS}s，强制中止！", flush=True)
        _kill_stuck_browser()
        try:
            send_wechat(
                f"❌ OBSDNHOST 续期脚本超时中止\n\n运行超过 {WATCHDOG_SECONDS}s 仍无结果。\n"
                f"⏰ 北京时间：{get_beijing_time_str()}"
            )
        except Exception:
            pass
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(3)

    t = threading.Timer(WATCHDOG_SECONDS, _boom)
    t.daemon = True
    t.start()
    return t


# ==================== 主流程 ====================
def _is_geoip_error(exc: Exception) -> bool:
    """判断启动失败是否与 GeoIP 数据库/出口 IP 查询有关。"""
    msg = str(exc).lower()
    return any(
        key in msg
        for key in (
            "geoip",
            "geolocation",
            "public_ip",
            "ipify",
            "invalidip",
            "ip address",
            "ip-api",
            "proxy exit",
            "download",
            "timed out",
            "timeout",
        )
    )


@contextmanager
def _launch_browser(launch_kwargs: dict):
    """启动 Camoucat；GeoIP 初始化失败时自动关闭 geoip 重试。"""
    cm = None
    try:
        cm = BrowserLauncher(**launch_kwargs)
        browser = cm.__enter__()
    except Exception as e:
        if launch_kwargs.get("geoip") is False or not _is_geoip_error(e):
            raise
        first_line = str(e).splitlines()[0] if str(e) else str(e)
        print(f"⚠️ Camoucat 启动时 GeoIP 初始化失败，自动关闭 geoip 后重试: {first_line}")
        retry_kwargs = dict(launch_kwargs)
        retry_kwargs["geoip"] = False
        cm = BrowserLauncher(**retry_kwargs)
        browser = cm.__enter__()
    try:
        yield browser
    except BaseException:
        cm.__exit__(*sys.exc_info())
        raise
    else:
        cm.__exit__(None, None, None)


def _should_retry_direct(reason: str) -> bool:
    """登录失败原因是否可能是代理出口被 Turnstile/Cloudflare 拦截。"""
    r = (reason or "").lower()
    return any(
        key in r
        for key in (
            "turnstile",
            "captcha",
            "登录页未显示邮箱",
            "加载超时",
            "登录异常",
        )
    )


def run_browser_session(launch_kwargs: dict, video_ok: bool, login_attempts: int = None):
    """启动浏览器并完成登录/续期；返回 (results, fatal_exc, video_ok)。"""
    results = []
    page = None
    fatal_exc = None

    def _on_dialog(dialog):
        try:
            print(f"  💬 原生弹窗: {dialog.message}")
            DIALOG_MESSAGES.append(str(dialog.message))
            dialog.accept()
        except Exception:
            pass

    try:
        with _launch_browser(launch_kwargs) as browser:
            # 不覆盖 viewport/locale/Accept-Language：交给 Camoucat 的浏览器身份与
            # NewBrowser 默认值（窗口尺寸被伪装时默认 no_viewport），避免与指纹不一致。
            context, video_ok = create_context(browser, {}, video_ok)
            context.add_init_script(INIT_CANVAS_RIPPLE_JS)
            page = context.new_page()
            page.on("dialog", _on_dialog)

            login_ok, login_err = login(page, max_attempts=login_attempts)
            if not login_ok:
                r = make_result_base("登录", page.url if page else LOGIN_URL)
                r["reason"] = login_err
                r["status"] = "登录失败"
                results.append(r)
                shot(page, "login_failed")
            else:
                processed_urls = set()
                cursor = 0

                for round_idx in range(MAX_SERVICES):
                    dash = load_dashboard(page)
                    if dash.get("login_required"):
                        r = make_result_base("会话", page.url)
                        r["reason"] = "登录会话已过期，无法继续访问控制台"
                        r["status"] = "会话失效"
                        results.append(r)
                        break

                    items = dash.get("items") or []
                    if not items:
                        if not results:
                            r = make_result_base("Active Services", DASHBOARD_URL)
                            r["reason"] = "未在 Active Services 下找到 Manage 按钮"
                            r["status"] = "未找到服务"
                            results.append(r)
                        break

                    # 选择一个尚未处理过的服务
                    pick = None
                    pick_pos = -1
                    for pos, it in enumerate(items):
                        href = service_href(it)
                        if href:
                            if href in processed_urls:
                                continue
                        elif pos < cursor:
                            continue
                        pick = it
                        pick_pos = pos
                        break

                    if pick is None:
                        break

                    service_name = derive_service_name(pick)
                    print(f"🔎 处理 Active Services 服务: {service_name}")
                    shot(page, f"{round_idx + 1:02d}_dashboard_active_services")

                    manage_loc = page.locator(
                        f'[data-obs-manage-idx="{pick.get("idx")}"]'
                    ).first
                    clicked = visual_click_locator(page, manage_loc)
                    if not clicked:
                        r = make_result_base(service_name, page.url)
                        r["service_card_text"] = pick.get("card_text") or ""
                        r["service_card_info"] = derive_service_card_info(pick)
                        r["reason"] = f"点击 Manage 按钮失败（idx={pick.get('idx')}）"
                        results.append(r)
                        cursor = pick_pos + 1
                        pick_href = service_href(pick)
                        if pick_href:
                            processed_urls.add(pick_href)
                        continue

                    page.wait_for_timeout(2000)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    page.wait_for_timeout(1200)

                    res = process_service_detail(page, service_name, f"{round_idx + 1:02d}")
                    res["service_card_text"] = pick.get("card_text") or ""
                    res["service_card_info"] = derive_service_card_info(pick)
                    results.append(res)

                    detail_url = normalize_url(page.url)
                    if "/services/" in detail_url:
                        processed_urls.add(detail_url)
                    pick_href = service_href(pick)
                    if pick_href:
                        processed_urls.add(pick_href)
                    cursor = pick_pos + 1
                    page.wait_for_timeout(800)

            # 视频在 context 关闭时生成，稍等录制收尾
            try:
                page.wait_for_timeout(2000)
            except Exception:
                pass

    except Exception as e:
        fatal_exc = e
        print(f"❌ 运行发生异常: {e}")
        r = make_result_base("运行异常", page.url if page else "")
        r["reason"] = str(e)
        r["status"] = "运行异常"
        results.append(r)
    finally:
        _kill_stuck_browser()

    return results, fatal_exc, video_ok


def main():
    run_start_ts = time.time()
    beijing_now = get_beijing_time_str()
    print(f"⏰ 开始运行（北京时间）：{beijing_now}")

    if not ACCOUNT_USER or not ACCOUNT_PASS:
        msg = "❌ OBSDNHOST 续期脚本未配置账号，请设置 OBSDNHOST_USER / OBSDNHOST_PASS"
        print(msg)
        send_wechat(f"{msg}\n⏰ 北京时间：{beijing_now}")
        sys.exit(2)

    # 解析浏览器的 headless 取值
    headless_raw = CAMOUCAT_HEADLESS.strip().lower()
    if headless_raw in ("false", "0", "no", "off"):
        headless_opt: object = False
    elif headless_raw in ("true", "1", "yes", "on", "headless"):
        headless_opt = True
    else:
        headless_opt = CAMOUCAT_HEADLESS.strip()  # 例如 "virtual" / "virtual-gpu"
    if (
        isinstance(headless_opt, str)
        and headless_opt.startswith("virtual")
        and not sys.platform.startswith("linux")
    ):
        print("⚠️ headless=virtual 仅支持 Linux，自动改用 headless=True")
        headless_opt = True

    launch_kwargs = {
        "headless": headless_opt,
        "humanize": CAMOUCAT_HUMANIZE,
        # 默认使用宿主 OS 身份（Camoucat README 推荐；跨 OS 需要 Pro 或 i_know_what_im_doing）
        "os": CAMOUCAT_OS,
        "locale": CAMOUCAT_LOCALE,
        # 允许点击跨域 iframe（如 Turnstile 复选框）里的元素
        "disable_coop": CAMOUCAT_DISABLE_COOP,
        "i_know_what_im_doing": CAMOUCAT_I_KNOW,
    }
    # geoip=None 表示交给 Camoucat 自动判断（有代理时启用）；失败时会自动降级关闭重试
    if CAMOUCAT_GEOIP is not None:
        launch_kwargs["geoip"] = CAMOUCAT_GEOIP
    if IS_CAMOUCAT:
        # 允许 page.evaluate("mw:...") 在页面主世界执行（读取 window.turnstile 等）
        launch_kwargs["main_world_eval"] = CAMOUCAT_MAIN_WORLD_EVAL
    if CAMOUCAT_CANVAS_NOISE is not None:
        launch_kwargs["canvas_noise"] = CAMOUCAT_CANVAS_NOISE
    proxy_cfg = build_proxy_config(PROXY_SERVER)
    if proxy_cfg:
        launch_kwargs["proxy"] = proxy_cfg

    print(
        "🚀 Camoucat 启动配置: "
        f"os={CAMOUCAT_OS} locale={CAMOUCAT_LOCALE} headless={headless_opt} "
        f"geoip={'auto' if CAMOUCAT_GEOIP is None else CAMOUCAT_GEOIP} "
        f"humanize={CAMOUCAT_HUMANIZE} "
        f"proxy={'已配置' if proxy_cfg else '直连'}"
    )

    video_ok = ensure_playwright_ffmpeg()
    results, fatal_exc, video_ok = run_browser_session(
        launch_kwargs,
        video_ok,
        # 代理出口若被 Turnstile 拦截，重试同代理意义不大，尽快回退直连
        login_attempts=(1 if proxy_cfg else None),
    )

    # 代理出口被 Turnstile/Cloudflare 拦截时，自动关闭代理改用直连重试一次
    proxy_failed = False
    if proxy_cfg:
        if (
            results
            and results[0].get("status") == "登录失败"
            and _should_retry_direct(results[0].get("reason"))
        ):
            proxy_failed = True
        elif fatal_exc is not None and any(
            k in str(fatal_exc).lower() for k in ("proxy", "socks", "tunnel")
        ):
            proxy_failed = True

    if proxy_failed:
        login_reason = (
            results[0].get("reason") if results else str(fatal_exc)
        )
        print(f"⚠️ 代理出口登录失败（{login_reason}），关闭代理改用直连重试...")
        retry_kwargs = dict(launch_kwargs)
        retry_kwargs.pop("proxy", None)
        results2, fatal_exc2, video_ok = run_browser_session(
            retry_kwargs,
            video_ok,
            login_attempts=LOGIN_MAX_ATTEMPTS,
        )
        if results2:
            results, fatal_exc = results2, fatal_exc2

    # 统一生成消息、保存文件并发送
    now_str = get_beijing_time_str()
    if not results:
        r = make_result_base("OBSDNHOST", "")
        r["reason"] = "未执行任何续期操作"
        r["status"] = "无结果"
        results.append(r)
    message = format_wechat_message(results, now_str)
    print("📤 即将发送的推送文本:\n" + message)
    save_result_files(results, now_str, message)
    send_wechat(message)

    if fatal_exc is not None:
        raise fatal_exc

    videos = finalize_video(run_start_ts)
    if videos:
        for v in videos:
            print(f"🎬 运行视频已生成: {v}")
    elif video_ok:
        print("ℹ️ 本次未生成视频文件（录屏被禁用或时长过短）")

    print("✅ OBSDNHOST 续期流程结束！")


if __name__ == "__main__":
    # 自检模式：只检查录屏 ffmpeg 是否可用
    if "--check-ffmpeg" in sys.argv:
        print("=" * 60)
        print(f"Python: {sys.version.split()[0]}  Platform: {sys.platform}")
        print(f"缓存存放目录: {_browsers_base()}")
        print(f"期望 ffmpeg 版本号: {_playwright_ffmpeg_revision() or '(读取失败)'}")
        print(f"期望 ffmpeg 路径: {_ffmpeg_expected_path() or '(未知)'}")
        print(f"已存在的 ffmpeg 目录: {glob.glob(os.path.join(_browsers_base(), 'ffmpeg-*'))}")
        print(f"扫描到的可执行文件: {_ffmpeg_any_installed() or '(无)'}")
        ok = ensure_playwright_ffmpeg()
        print("=" * 60)
        print("✅ 录屏可用" if ok else "⚠️ 录屏不可用（脚本会自动降级为只截图）")
        sys.exit(0 if ok else 1)

    _start_watchdog()
    main()
