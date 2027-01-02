# 🖥️ OBSDNHOST 自动续期监控（Camoucat 版，原 Camoufox）

本项目参考 [tserverjs/acl-camoufox](https://github.com/tserverjs/acl-camoufox) 编写，使用 Python + [Camoucat](https://github.com/daijro/camoucat)（原 Camoufox，开源、免费、无需 license key 的反检测 Firefox 浏览器），自动完成 OBSDNHOST 的登录、进入服务详情页、点击 **Renew** 续期，并在续期成功后通过企业微信机器人推送中文美化后的最新 Renewal 信息（附 JSON 文本数据）。

## ✨ 功能流程

1. 打开 <https://obsdnhost.com/login>，填写邮箱、密码，处理登录页的 Cloudflare Turnstile，完成登录。
2. 登录后进入 Dashboard，定位 **Active Services** 区域，读取服务卡片信息，并点击 **Manage** 按钮进入服务器详情页。
3. 在详情页读取 Renewal 区域，例如：

   ```text
   Renewal

   Expires on Dec 19, 2026 16:17 (22 hours from now)
   Renew
   ```

4. **没有 Renew 按钮时**（续期时间未到）：对比 Renewal 信息中的到期时间与当前 UTC 时间，判断是否需要续期；未到续期时间则推送精简消息：

   ```text
   未到续期时间
   🌐 平台：OBSDNHOST
   🖥️ 服务器：Pico-Free-Tier #224
   📋 服务信息：#224 • N/A | Price ₹0.00 | Next Due Never
   Renewal
   Expires on Dec 26, 2026 16:17 (6 days from now)
   ```

   如果对比结果显示已经到期但页面仍没有 Renew 按钮，则推送“已到续期时间，但页面没有 Renew 按钮，请手动处理”+ Renewal 信息。

5. **有 Renew 按钮时**：服务详情页的免费续期表单（`#free-renewal`）有一个独立的 Turnstile，脚本先完成验证，再点击 **Renew**（如出现确认框会自动确认），等待页面更新并重新读取到期时间；对比点击前后的绝对时间判断是否成功，成功后推送点击 Renew 后的最新 Renewal 信息（附 JSON txt）。
6. **服务器状态检查**：处理完续期后读取详情页的服务器状态标签（`[data-status-label]`）。如果状态是 `Offline`，自动点击 `[data-power-signal="start"]` 的 **Start** 按钮；正常情况下状态会从 `Offline` 变为 `Starting`（也可能直接变为 `Online`）。脚本最多等待 `SERVER_START_WAIT_SECONDS` 秒（默认 30），只要变为 `Starting` 或 `Online` 就视为启动请求成功。随后读取 `#pterodactyl-overview` 的完整 Server Overview 信息（服务器名、ID、节点、Uptime、状态、CPU/RAM/磁盘/网络、Provisioning Limits 等）并发送。未到续期时间但服务器离线时同样会执行 Start。
7. 企业微信通知使用 `msgtype: text` 纯文本（txt 文本）格式，中文美化后发送，并保存到 `screenshots/renewal_result.json` / `screenshots/renewal_result.txt`。

> 页面上如果存在多个 Active Services，脚本会依次处理（默认最多 `MAX_SERVICES=10` 个），并在一条推送中汇总所有服务的结果。

## ✅ 实测验证

已在 GitHub Actions 上实测通过完整链路：登录 → 处理 Turnstile → Dashboard 的 Active Services → Manage → 读取 Renewal / Expires on → 处理续期表单的第二个 Turnstile → 点击 Renew → 到期时间延后（续期成功）。

> 关键点：
> - 登录页的 Turnstile iframe 在 Shadow DOM 中，CSS 选择器定位不到，脚本通过 `page.frames` + 隐藏 input token 处理；
> - 服务详情页的免费续期表单（`#free-renewal`）还有**第二个 Turnstile**，点击 Renew 前必须通过，否则会提示 `The CAPTCHA is required.`；
> - 站点偶尔不会执行 `#free-renewal` 里的初始化脚本（表现为 `#cf-turnstile-free-renewal` 为空、`window.turnstile` 未定义、没有 Turnstile frame）。此时脚本会自动等待 5 秒，随后**手动加载 Turnstile API 并 render 组件**，再把 token 写回 Livewire 的 `captcha` 属性。
> - Turnstile sitekey 不再写死：脚本会从当前页面 HTML（含 Livewire effects 内嵌脚本）中动态提取最新 sitekey，避免站点更换 key 后出现“站点密钥无效”；也可用环境变量 `TURNSTILE_SITEKEY` 强制覆盖。

## 📁 目录结构

```text
.
├── renew-auto.py                                 # 主 Python 自动续期脚本
├── requirements.txt                              # Python 依赖（与 bothosting-camoufox 同步）
├── .env.example                                  # 本地 .env 配置模板
├── renew-auto-run.sh                             # 本地带界面运行脚本（读取 .env.local）
├── setup_secrets.py                              # 一键写入 Actions Secrets（libsodium 加密）
├── trigger_workflows.py                          # 外部定时触发 workflow_dispatch
├── .github/
│   └── workflows/
│       └── obsdnhost-renew.yml                   # GitHub Actions 工作流
├── screenshots/                                  # 调试截图与结果 JSON/TXT（运行时生成）
├── videos/                                       # 操作录屏 .webm（运行时生成）
└── README.md
```

## 🔧 环境变量

### 脚本运行所需

| 环境变量 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `OBSDNHOST_USER` | **是** | - | OBSDNHOST 账号邮箱 |
| `OBSDNHOST_PASS` | **是** | - | OBSDNHOST 账号密码 |
| `WECHAT_WEBHOOK_KEY` | 否 | `""` | 企业微信机器人 Webhook Key（只填 key，不要带完整 URL） |
| `PROXY_SERVER` | 否 | `""` | 代理地址，例如 `socks5://127.0.0.1:40000`；留空则直连 |
| `OBSDNHOST_LOGIN_URL` | 否 | `https://obsdnhost.com/login` | 登录页地址 |
| `OBSDNHOST_DASHBOARD_URL` | 否 | `https://obsdnhost.com/dashboard` | 登录后的控制台地址 |
| `CAMOUCAT_HEADLESS` / `HEADLESS` | 否 | `true` | 推荐 `true`（新版 Camoucat 原生无头）；`false` 本地有显示器；`virtual` / `virtual-gpu` 已弃用（仅 Linux） |
| `CAMOUCAT_OS` / `CAMOUFOX_OS` | 否 | 宿主 OS | 身份 OS：`windows` / `macos` / `linux`。标准构建默认宿主 OS 最隐蔽；跨 OS 需 Camoucat Pro 或 `CAMOUCAT_I_KNOW=true` |
| `CAMOUCAT_LOCALE` / `BROWSER_LOCALE` / `CAMOUFOX_LOCALE` | 否 | `en-US` | 浏览器语言（默认 en-US 与 GitHub 出口 IP 更一致；使用代理时可设为对应地区语言） |
| `CAMOUCAT_GEOIP` | 否 | 自动 | 留空由 Camoucat 自动判断（有代理时启用、直连时关闭）；`true` 强制按出口 IP 对齐时区/地区/WebRTC；`false` 关闭；GeoIP 初始化失败会自动降级关闭 |
| `CAMOUCAT_CANVAS_NOISE` | 否 | 不设置 | 留空交给 Camoucat 决定（宿主 OS + 未指定 GPU 时保持 stock Firefox）；可设 `true` / `false` |
| `CAMOUCAT_HUMANIZE` | 否 | `true` | 驱动侧 myuri 拟人化输入 |
| `CAMOUCAT_DISABLE_COOP` | 否 | `true` | 关闭 COOP，便于点击 Turnstile 这类跨域 iframe 中的元素 |
| `CAMOUCAT_MAIN_WORLD_EVAL` | 否 | `true` | 允许 `page.evaluate("mw:...")` 在页面主世界执行（读取 `window.turnstile` 等） |
| `CAMOUCAT_I_KNOW` | 否 | `true` | 接受跨 OS 身份/泄漏告警（默认宿主 OS 时不会触发；显式指定其它 OS 时需要） |
| `HUMAN_TYPE_MIN_DELAY` / `HUMAN_TYPE_MAX_DELAY` | 否 | `0.08` / `0.22` | 逐字符输入的随机间隔（秒），与 bothosting-camoufox 同步 |
| `HUMAN_TYPE_PAUSE_RATE` | 否 | `0.10` | 随机出现较长思考停顿的概率（0~1） |
| `ENABLE_VIDEO` | 否 | `true` | 是否录屏；`false` 可关闭 |
| `WATCHDOG_SECONDS` | 否 | `900` | 看门狗硬超时（秒），超时后强制退出并推送告警 |
| `MAX_SERVICES` | 否 | `10` | 最多处理的 Active Services 数量 |
| `RENEW_WAIT_SECONDS` | 否 | `45` | 点击 Renew 后等待到期时间变化的最长秒数 |
| `TURNSTILE_TIMEOUT` | 否 | `90` | 每次 Turnstile 验证等待的最长秒数（与 bothosting-camoufox 一致） |
| `SERVER_START_WAIT_SECONDS` | 否 | `30` | 点击 Start 后等待状态变为 Starting/Online 的最长秒数 |
| `LOGIN_MAX_ATTEMPTS` | 否 | `4` | 登录最多尝试次数；邮箱框未出现或 Turnstile 未通过时自动清 cookie、重载登录页重试 |

### GitHub Actions 工作流额外使用

| Secret / Variable | 说明 |
| :--- | :--- |
| `secrets.OBSDNHOST_USER` | OBSDNHOST 账号邮箱 |
| `secrets.OBSDNHOST_PASS` | OBSDNHOST 账号密码 |
| `secrets.WECHAT_WEBHOOK_KEY` | 企业微信机器人 Webhook Key |
| `secrets.GOST_PROXY` | 可选，GOST 代理节点地址，例如 `relay+tls://user:pass@example.com:8443`；未配置时自动直连 |
| `vars.CAMOUCAT_OS` | 可选，覆盖身份 OS（默认 `linux`） |
| `vars.BROWSER_LOCALE`（兼容 `vars.CAMOUCAT_LOCALE` / `vars.CAMOUFOX_LOCALE`） | 可选，覆盖浏览器语言 |
| `vars.ENABLE_VIDEO` | 可选，设为 `false` 彻底关闭录屏 |

## 🚀 本地运行

需要 Python 3.11+（建议 Python 3.12）。

```bash
pip install --upgrade pip
# requirements.txt 与 bothosting-camoufox 同步，安装最新版 Camoucat 等依赖
pip install --upgrade -r requirements.txt
python -m camoucat fetch

# 如果 camoucat fetch 报 GitHub API 限流（403 rate limit exceeded）：
# export GITHUB_TOKEN=ghp_xxx 后重试

# 复制 .env.example 为 .env 并填写账号、企业微信 Key 等
cp .env.example .env

# 方式一：直接运行（读取 .env）
python renew-auto.py

# 方式二：本地带界面运行（读取 .env.local，HEADLESS=false 会弹出浏览器窗口）
./renew-auto-run.sh
```

检查录屏 ffmpeg 是否可用（可选）：

```bash
python renew-auto.py --check-ffmpeg
```

## ☁️ GitHub Actions 自动运行

仓库已内置工作流 [.github/workflows/obsdnhost-renew.yml](.github/workflows/obsdnhost-renew.yml)：

- 每天北京时间 10:00（UTC 02:00）定时执行一次；
- 支持在 Actions 页面手动 `workflow_dispatch`；
- 推送到 `main` 分支（且修改了脚本或工作流）时触发一次，方便验证。

首次使用请到仓库 **Settings → Secrets and variables → Actions** 添加（未配置时推送触发的运行会在脚本步骤提示未配置账号）：

1. `OBSDNHOST_USER`：OBSDNHOST 账号邮箱
2. `OBSDNHOST_PASS`：OBSDNHOST 账号密码
3. `WECHAT_WEBHOOK_KEY`：企业微信机器人 Webhook Key
4. `GOST_PROXY`（可选）：GOST 代理节点；不填则 GitHub runner 直连

也可以用脚本一次写入（值只写不可读，需要带 repo 权限的 token）：

```bash
pip install pynacl requests python-dotenv
export GITHUB_TOKEN=ghp_xxx
export OBSDNHOST_USER='you@example.com'
export OBSDNHOST_PASS='your-password'
export WECHAT_WEBHOOK_KEY='xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx'
python setup_secrets.py --repo tserverjs/obsdnhost-camoufox
```

工作流与 bothosting-camoufox 同步：安装中文字体、locale、Xvfb、最新版 Camoucat 等依赖、Firefox 运行库和录屏 ffmpeg，并：

- 上传 `obsdnhost-screenshots-<run_id>-<run_attempt>` Artifact：所有调试截图，以及 `renewal_result.json` / `renewal_result.txt`；
- 将操作录屏 `videos/obsdnhost-renew.webm` 和运行日志 `run.log` 上传到 Release `recording-latest`，可直接下载原始文件（非 zip）。

> ⚠️ GitHub Actions 的 `schedule` 在个人低活跃仓库上可能延迟数小时甚至整次跳过。
> 如果要求更准时，可以使用外部 cron 调用
> [trigger_workflows.py](trigger_workflows.py)（走 `workflow_dispatch` REST 接口），
> 或使用 cron-job.org 等在线 cron 服务直接 POST：
> `https://api.github.com/repos/tserverjs/obsdnhost-camoufox/actions/workflows/obsdnhost-renew.yml/dispatches`，
> 请求体为 `{"ref":"main"}`，Header 携带 `Authorization: Bearer <token>`。
> 不建议配置过于频繁的 cron，避免同一服务在可续期期间被重复续期。

如需调整执行频率，修改工作流中的 cron 即可。注意该站点续期逻辑可能只在临近到期时才有效；
运行次数过多也可能产生多次续期，请根据实际续期规则设置合适频率。

## 📦 推送消息示例

### 未到续期时间（没有 Renew 按钮）

```text
未到续期时间
🌐 平台：OBSDNHOST
🏷️ 服务：Pico-Free-Tier #224
📋 服务信息：#224 • N/A | Price ₹0.00 | Next Due Never
Renewal
Expires on Dec 30, 2026 07:02 (6 days from now)
🖥️ 服务器名称：jjboomweb
🆔 服务器 ID：e7baf10c
⚡ 服务器状态：启动中（Starting）
...（完整资源与配置限制信息同上）
```

### 续期成功（有 Renew 按钮并点击成功）

```text
续期成功
🌐 平台：OBSDNHOST
🏷️ 服务：Pico-Free-Tier #224
📋 服务信息：#224 • N/A | Price ₹0.00 | Next Due Never
Renewal
Expires on Jan 03, 2027 20:07 (6 days from now)
You can renew from Dec 31, 2026 20:07
🖥️ 服务器名称：jjboomweb
🆔 服务器 ID：e7baf10c
⚡ 服务器状态：离线 → 启动中（已点击 Start）
⏱️ 运行时间：00h 13m 27s
📍 节点地址：node-01.obsdnhost.com:25797
🕒 信息生成时间：Sun, Dec 27, 2026 8:39 PM
📊 CPU：0.00% / 50%
🧠 内存：0.01 GiB / 256 MiB
💾 磁盘：0.00 GiB / 2 GiB
🌐 网络：Out 110.68 KiB / In 53.43 KiB
📦 配置限制：
   • 内存：256 MiB
   • CPU：50%
   • 磁盘：2 GiB
   • Allocation：1
   • 数据库：0
   • 备份：0

JSON 数据（txt 格式）：
{
  "checked_at_beijing": "2026-12-18 20:30:00",
  "services": [
    {
      "service_name": "Pico-Free-Tier #224",
      "action": "renewed",
      "expires_before": "Expires on Dec 19, 2026 16:17 (22 hours from now)",
      "expires_after": "Expires on Dec 26, 2026 16:17 (7 days from now)",
      "success": true,
      ...
    }
  ]
}
```

企业微信 text 消息有 2048 字节上限，脚本会自动按字节分片发送（`（1/N）`、`（2/N）`…），避免内容过多整条发送失败。

## 🩺 调试与故障排查

- 所有关键步骤都会自动截图到 `screenshots/`；GitHub Actions 运行失败时可在 Artifacts 中查看。
- 如果找不到 Manage / Renew 按钮，请查看对应截图和日志：
  - `screenshots/login_failed.png` / `01_login_page.png` / `02_turnstile_check.png`：登录与 Turnstile；
  - `screenshots/*_dashboard_active_services.png`：Dashboard 服务卡片；
  - `screenshots/*_detail_before_renew.png`：详情页 Renewal 区域；
  - `screenshots/*_final_detail.png`：续期后的页面。
- 如果点击 Renew 后页面提示 `The CAPTCHA is required.`，说明续期表单的 Turnstile 没有通过。脚本会自动定位 `#free-renewal` 表单内的第二个 Turnstile（iframe 在 Shadow DOM 中，需通过 `page.frames` 处理），通过隐藏 input `cf-turnstile-response` 检查 token。
- Camoucat 的 `page.evaluate()` 默认在隔离世界运行，看不到页面自己的 `window.turnstile` / `window.Livewire`；脚本已开启 `main_world_eval=True`，需要访问页面全局变量的回退脚本通过 `mw:` 前缀在主世界执行。
- 如果日志里看到 Turnstile 显示“站点密钥无效”，说明站点更换了 sitekey。当前版本会动态从页面脚本中提取最新 sitekey（并保留 `TURNSTILE_SITEKEY` 环境变量覆盖），无需手工改代码。
- 登录页报 `#email` 等待超时（页面被 Cloudflare 拦截/加载慢）或登录 Turnstile 失败时，脚本会自动清 cookie、重新打开登录页并重试，最多 `LOGIN_MAX_ATTEMPTS` 次；遇到 Turnstile 反馈报告 frame 会提前判定失败，不再空等 60 秒。
- 如果配置了 `PROXY_SERVER` 但代理出口被 Turnstile/Cloudflare 拦截（日志一直停在 `Checking your Browser…` 且 token_len=0），脚本会自动关闭代理、改用直连重试一次；Turnstile 会先等待自动完成并确认 token 稳定后再继续，避免频繁点击打断挑战。
- 如果点击 Renew 后跳转到账单/结账页面，通常说明该续期需要手动支付，脚本会推送“可能需要手动支付”的说明。
- 页面改版导致文案变化时，可调整 `renew-auto.py` 中的 `MARK_MANAGE_JS` / `EXTRACT_RENEWAL_JS` 里的按钮与字段匹配规则。

## 🧬 人类化输入与点击

- Camoucat 基于 Firefox，Playwright 驱动走的是 Juggler 协议，**不是 Chromium CDP**；因此无法直接使用 Chromium CDP 指令，也不应该为了“CDP”而换成 Chromium（Chrome 自动化特征反而更容易被识别）。
- 当前脚本使用 Camoucat 自带的 `humanize=True`（myuri 人类鼠标轨迹/滚动/键盘），并参考 bothosting-camoufox 使用带贝塞尔轨迹的人类点击：
  - 点击先滚动到元素、随机落点，再用贝塞尔曲线移动鼠标、随机按压时长完成 `page.mouse.down/up`；
  - Turnstile 复选框/组件区域也使用同一套人类点击，坐标点击不再走机械的 `frame body.click`；
  - 邮箱、密码改为逐字符 `keyboard.type` + 随机停顿输入，不用 `fill()` 一次性写入；
  - Turnstile 先等待 3 秒自动完成，确认 token 稳定后才继续，避免频繁点击打断挑战；
  - 页面操作之间加入随机等待。
- 这样做的效果等同于（且更适合 Firefox 内核的）人类化操作，比直接发 CDP 事件更自然。

## ⬆️ 关于 Camoucat 版本

- 项目已从 `camoufox` 改名为 `camoucat`；`requirements.txt` 中写的是 `camoucat[geoip]`，**不固定版本**，每次运行都会安装最新版。
- 依赖与 `bothosting-camoufox` 同步（包含 `python-dotenv` 等），脚本支持读取项目根目录的 `.env`，本地可用 `.env.example` 快速配置。
- 代码优先 `from camoucat.sync_api import Camoucat`，并提供旧版 `camoufox` 回退，兼容本地仅安装旧包的环境。
- 默认 `CAMOUCAT_LOCALE=en-US`、`headless=true`、宿主 OS 身份（`CAMOUCAT_OS` 默认取当前系统），并启用 `disable_coop=True`、`main_world_eval=True` 与 `humanize=True`。`canvas_noise` 默认不强制设置，交给 Camoucat 按 OS/GPU 决定。
- `geoip` 默认交给 Camoucat 自动判断（有代理时启用、直连时关闭）；GeoIP 数据库/出口 IP 查询失败时会自动关闭 `geoip` 重试，避免因网络问题导致启动失败。
- 若某次最新版出现兼容问题，可临时在 `requirements.txt` 固定版本排查，修复后去掉版本号即可。

## ⚠️ 说明

- Camoucat（原 Camoufox）完全免费、开源，无需 license key；依赖不固定版本，自动使用 PyPI 最新版。
- 凭证仅从环境变量读取，不会写入代码或日志。
- 请遵守 OBSDNHOST 的服务条款，合理设置自动续期频率。
