---
name: jd-sms-login
description: "纯协议模拟京东微信小程序短信验证码登录，获取长期有效的 pt_key / pt_pin（完全不依赖 Rabbit、madrabbit、PyArmor、浏览器或私有 ONNX 模型）。内置纯 Python JCAP 加密与 tp=2 图标点选自动识别（NumPy FFT 模板匹配 + Pillow，附网页手动点选兜底），H5ST 3.1 使用开源 jdCrypto.js（node 本地计算），支持一键常驻部署到青龙面板容器（Alpine/musl 或 Debian 均可）并通过青龙 5700 端口 /jdlogin/ 提供带密码保护的网页登录页，可保存 pt_key 并由用户手动确认后合并同步到青龙 JD_COOKIE。当用户说「京东短信登录」「京东小程序登录拿 pt_key」「模拟京东登录 pt_key」「青龙京东 Cookie 失效重新登录」「京东登录图形验证码自动识别」「不用 Rabbit 登京东」「JCAP tp=2 点选」「sendlogincode / dophonelogin / wxapplogin」「青龙部署京东登录网页」时使用。不适用于京东 App 账号密码登录、扫码登录、批量注册新号或代他人批量接码。"
license: MIT
description_zh: "京东小程序纯协议短信登录拿 pt_key（脱离 Rabbit/PyArmor）：JCAP 点选自动识别+手动兜底、网页登录常驻青龙 /jdlogin/，默认不覆盖已有 JD_COOKIE。"
description_en: "Pure-protocol JD WeChat mini-program SMS login to obtain pt_key without Rabbit/PyArmor: pure-Python JCAP crypto, NumPy icon-click solver with web manual fallback, H5ST 3.1 via open-source jdCrypto.js, and a persistent web login page mounted on Qinglong /jdlogin/."
metadata:
  version: 1.0.0
  display_name: 京东小程序纯协议短信登录（pt_key）
  display_name_en: JD Wxapp SMS Login
  author: joe12801
  tags:
    - jd
    - pt_key
    - sms-login
    - qinglong
    - jcap
    - wxapp
---

# 京东小程序纯协议短信登录（pt_key）

纯 Python + Node 实现京东微信小程序短信登录全链路，**零 Rabbit 依赖、零 PyArmor、零浏览器、零私有加密模块 / ONNX 模型**：

```
stone eid_token → wxapplogin v2/login(init) → JCAP fp / check / verify（tp=2 图标点选，拿到 vt）
→ [用户本人点击] sendlogincode（发短信）→ [用户填入短信码] dophonelogin → pt_key / pt_pin → islogin 校验
```

所有协议常量、`sign` 公式、`ct/tk/se` 明文结构、表单键序与实测坑均来自原生抓包逐字节核对，见 `references/protocol.md`；部署细节见 `references/deployment.md`。

## 铁律（务必先读）

- **绝不擅自发真实短信**：`sendlogincode` 会真实扣费/触发运营商短信并消耗风控额度。**任何自动测试、排障、验收都只能跑到 `verified`（拿到 `vt`）为止**；`sendlogincode` 只能由用户本人在网页上亲自点击触发（或在用户明确要求并确认号码后由用户自己执行 CLI）。脚本与服务端**没有任何自动发短信路径**。
- **发码限速不可绕过**：Web 服务端强制同手机号 **60 秒冷却 + 1 小时最多 3 次**；`vt` 有效期很短（要求获取后约 8 分钟内使用，越快越好），且一次图形验证只能支撑有限次尝试，失败需重新验证。
- **绝不静默覆盖青龙已有 `JD_COOKIE`**：登录成功只落盘到 `<安装目录>/accounts/` 和 `latest_cookie.json`。同步到青龙环境变量必须由用户在网页手动点击；默认按钮为 **合并模式**（同 `pt_pin` 行替换、新 `pt_pin` 追加，保留其他账号）；「覆盖全部账号」在检测到其他 `pt_pin` 且未二次确认时会被服务端直接拒绝（返回 `need_confirm`）。
- **公开给访客免密使用（可选）**：若用户明确要求「去掉密码公开给别人登录」，将 `config.json` 设为 `"disable_password": true` 重启服务即可。该模式下自动隐藏并禁用读写青龙环境变量的接口（返回 403）、不覆盖 `islogin` 监控 Cookie 与 `latest_cookie.json`，仍保留单手机号 60s/3 次冷却与单 IP 发码限频（`global_send_per_hour` 可选全站小时总量上限）；访客复制自己的 `pt_key`/Cookie 带走。详见 `references/deployment.md`。
- **凭据即账号**：`pt_key`、访问密码、`config.json`、`accounts/`、抓包含 `salt`/`jcap_sid` 的 JSON 一律视为敏感凭据，只存本地（0600），**严禁提交 Git 仓库**。
- **两个 `sign` 公式不要混**：`init` 末尾拼 `345{GSALT}`；`sendlogincode` / `dophonelogin` 末尾拼 `{country_code}{phone}3410{salt}`——**后面绝不再拼 `GSALT`**！改公式前先看 `references/protocol.md` 的已验证哈希样本。
- **合规边界**：仅用于登录本人账号或已明确授权的账号；不用于批量养号、买卖账号或绕过平台风控批量注册。

## 方式零：独立 Docker 容器（无需青龙，GitHub Actions 预构建 amd64/arm64 镜像）

任意普通 Linux 服务器（x86_64 / ARM64）可直接拉取 Docker Hub 公开镜像运行：

```bash
docker run -d --name jd-sms-login --restart unless-stopped \
  -p 18992:18992 -e JDLOGIN_PASS='设置访问密码' \
  -v jdlogin-data:/data joe1280/jd-sms-login:latest
# 浏览器访问 http://<服务器IP>:18992/ ；GHCR 镜像为 ghcr.io/joe12801/jd-sms-login:latest
```

- 镜像内置 Node 22、Python 3.11 venv、`curl_cffi`/`numpy`/`Pillow`、锁定 commit 且 SHA256 校验的 `jdCrypto.js` + `jdCommon.js` 及全部 npm 依赖；CI 每次推送前自动跑健康检查、H5ST 离线签名与 Mock 全流程冒烟测试（绝不发真实短信）。
- 数据持久化目录为 `/data`（由环境变量 `JDLOGIN_DATA_DIR` 控制；不设该环境变量时默认仍是脚本所在目录，青龙内行为不变）。
- 常用环境变量：`JDLOGIN_PASS`（非空即覆盖旧密码）、`JDLOGIN_DISABLE_PASSWORD=1`（免密公开模式，自动禁用青龙环境变量接口）、`JDLOGIN_GLOBAL_SEND_PER_HOUR`、`QL_LOOPBACK`（如需从独立容器同步到外部青龙 API，设为 `http://<青龙IP>:5700` 并配置 `QL_ADMIN_PASS`）。详细说明见 `references/deployment.md` 第 7 节。

## 方式一：常驻网页（推荐，青龙 5700 端口 `/jdlogin/`）

把 `scripts/` 整个目录上传到目标青龙容器内（或挂载进容器），在**容器内**以 root 执行一次：

```bash
python3 /path/to/scripts/deploy_qinglong.py --ql-pass '青龙admin密码'
# 可选：--password 自定义网页访问密码（不传则自动生成强随机密码并打印）
# 可选：--dir 修改安装目录（默认 /ql/data/jd_login_web）
```

部署脚本会自动完成：

1. 复制运行文件到 `/ql/data/jd_login_web/`，将 `curl_cffi` 安装到本地 `pylibs/`（不污染全局包；Alpine musl aarch64 已实测），检测 `numpy` 与 `Pillow`。
2. 生成 0600 权限的 `config.json`（含随机访问密码、HMAC secret，以及若提供则写入 `ql_admin_pass` 用于同步青龙环境变量）。
3. 幂等给 `/ql/static/build/loaders/express.js` 打补丁（在 `cors()` 之后、`body_parser`/JWT **之前**挂载 `/jdlogin` 原生流式反代到 `127.0.0.1:18992`）；仅当文件真实变更时才 `pm2 restart qinglong`（约 5~9 秒恢复）。
4. 通过青龙**数据库定时任务 API** 创建 `jd_login_web_watchdog`（`*/2 * * * *`）看门狗任务，并立即拉起 `jdlogin_server.py`。
5. 自检 `127.0.0.1:18992/api/ping` 与 `127.0.0.1:5700/jdlogin/api/ping` 均返回 `{"ok":true}`。

完成后把地址和密码交给用户本人操作：

```
网址：http://<服务器IP>:5700/jdlogin/
密码：部署脚本输出的「访问密码」（保存在容器 /ql/data/jd_login_web/config.json）
```

网页操作流程：
1. 输入访问密码 → 输入本人手机号 → 点「开始登录 / 自动识别」（默认自动模式，实测多数首轮 4~7 秒通过；也可选手动模式直接在 `b1` 背景图上点击与顶部提示条 `b2` 一致的图标）。
2. 图形验证通过后页面停在 `verified`（**此时没有发出任何短信**）。
3. 核对手机号无误后，**由用户本人点击「发送短信验证码」**，收到 6 位短信码填入，点击登录。
4. 成功后页面展示 `pt_key`、`pt_pin`、完整 Cookie、`refresh_time` 及实时 `islogin` 检测结果，文件保存在 `/ql/data/jd_login_web/accounts/`。
5. 如需供青龙农场脚本使用，点页面上的 **「合并同步到青龙 JD_COOKIE（保留其他账号）」**。

> **为什么不靠 `extra.sh` 自启？** 青龙容器只有在 `config.sh` 的 `EnableExtraShell == "true"` 时才会执行 `extra.sh`（默认常为空字符串）。本方案用**青龙数据库 cron** 跑看门狗（与青龙自身任务同一机制，容器重启后自动恢复进 crontab），最可靠。若执行了 `ql update` 覆盖 `express.js`，看门狗也会在 2 分钟内自动补回 `/jdlogin/` 挂载并重启 `qinglong`。

## 方式二：纯 Python 客户端（不写网页，自己编排）

依赖：
- Python 3.10+，包：`curl_cffi`、`numpy`、`Pillow`（建议 `pip install --target pylibs curl_cffi` 后把 `pylibs` 加入 `PYTHONPATH`，Alpine 可直接装 musllinux wheel）。
- Node.js（用于算 `h5st`）和开源 `jdCrypto.js`（如青龙脚本仓库 `shufflewzc_faker4` 自带的 `function/jdCrypto.js`）。指定方式三选一：
  - 环境变量 `export JDCRYPTO_JS=/path/to/jdCrypto.js`
  - `JDSmsClient(jdcrypto_js='/path/to/jdCrypto.js')`
  - 直接把 `jdCrypto.js` 放到 `h5st_node.js` 同目录（也会自动扫 `/ql/data/scripts/*/function/jdCrypto.js` 等常见目录）。

```python
import sys
sys.path.insert(0, 'scripts')          # 含 jd_sms_client.py / jcap_crypto.py / icon_detect.py
from jd_sms_client import JDSmsClient, check_islogin

c = JDSmsClient()                       # 内部自动把 pylibs 加入 sys.path
c.init('13800000000')                   # stone + /cgi-bin/v2/login，拿 salt / wx_token / phonelogin_jcap_sid

# 1) 图形验证：自动识别（最多 5 次，失败不抛异常而是返回 need_manual）
r = c.solve_captcha_auto(max_attempts=5)
if not r.get('ok'):
    pair = c.get_captcha_pair(refresh=True)   # pair 含 b1(275x170 base64)、b2(108x36 base64)
    # 把 pair['b1'] / pair['b2'] 展示给用户，人工给出点击坐标后调用：
    # vr = c.verify_xy(x, y)
    raise SystemExit('请人工完成图形点选: ' + r.get('msg', ''))

# 2) 确认 vt 已就绪 —— 调试到此为止，绝不自动执行下面两步！
print('vt ready, islogin 无需此步')

# 3) 仅在用户明确要求发码时调用（真实短信）：
# d = c.send_login_code('13800000000', '86')
# assert d.get('err_code') == 0, d

# 4) 用户输入短信码后登录：
# res = c.dophonelogin('13800000000', '123456', '86')
# if res['ck']:
#     print(res['ck'], check_islogin(res['ck']))
```

## Web API 速查（便于二次集成）

鉴权：除 `GET /`、`GET /api/ping`、`POST /api/auth` 外，均需请求头 `X-Auth-Token: <token>`（`token` 由 `POST /api/auth {"password": "..."}` 返回）。

| 接口 | 方法 / 主要参数 | 说明 |
|---|---|---|
| `/api/ping` | GET | 健康检查（免鉴权） |
| `/api/auth` | POST `password` | 换 `token`（每 IP 5 分钟限 15 次） |
| `/api/start` | POST `phone, mode`（`auto`/`manual`） | 初始化 + 图形验证；`auto` 自动识别失败会退回 `need_manual` 并附题图；**绝不发短信** |
| `/api/status` | POST `task_id` | 查询状态、日志、`cooldown`（距可发码剩余秒数） |
| `/api/manual_verify` | POST `task_id, x, y` | 提交手动点选坐标（x,y 基于 275×170 原图坐标系） |
| `/api/captcha_refresh` | POST `task_id` | 换一张验证码 |
| `/api/auto_captcha` | POST `task_id` | 对当前会话重试自动识别 |
| `/api/send_code` | POST `task_id` | **真实发短信**（强制 `vt` 年龄 <480s、60s/号冷却、3 次/号/小时） |
| `/api/do_login` | POST `task_id, code` | 用短信验证码登录，成功自动保存文件并做 `islogin` 检查 |
| `/api/ql_env_info` | POST `{}` | 返回青龙现有 `JD_COOKIE` 概览（**`pt_key` 已脱敏打码**） |
| `/api/apply_ql_env` | POST `task_id, mode, confirm_overwrite` | `mode='append'` 合并；`mode='replace'` 覆盖（有其他账号且未确认则拒绝） |

本地联调 Web UI（不碰京东网络）：

```bash
JDLOGIN_MOCK=1 python3 scripts/jdlogin_server.py --port 18992
# 浏览器开 http://127.0.0.1:18992/ ，访问密码见终端打印/ config.json
# Mock 模式下手动点选 x > 50 即视为通过，任意 4~8 位数字验证码返回模拟 pt_key；
# Mock 模式不写任何真实 Cookie 文件、不碰 islogin 目录，且服务端禁止写入青龙 JD_COOKIE。
```

## 排障速查表

| 现象 | 根因与处理 |
|---|---|
| `fp` 报 `JSONDecodeError: Expecting value` 或拿到 8601 字节 HTML | JCAP 请求 URL 拼成 `.../wxappfp`（少斜杠）。正确是 `https://wxapplogin.m.jd.com/jcap/cgi-bin/wxapp/fp`（代码内已用 `'/' + path.lstrip('/')` 处理） |
| `fp`/`check` 一直失败或拿不到 `tp=2` | `cookies['guid']` 被 `init` 响应里的新 `guid` 覆盖了！必须保留 `init` 请求时发送的同一个 64 位 hex `guid`（代码中存到 `init_resp_guid` 但不覆盖 cookie） |
| `check` 拉到的题不是点选题（`tp` 不是 2） | 要用 `init` 返回的 **`phonelogin_jcap_sid`** 作 `jcap_sid`（而不是普通 `login_jcap_sid`），并把 `jcap_sid` 传给 `sendlogincode` |
| `sendlogincode` 报签名错误 | 末尾多拼了 `GSALT`。`sign = md5('3000' + wxappid + '2.0.2' + ts + country_code + phone + '3410' + salt)` |
| `dophonelogin` 报 `h5st` 相关错误 | 1) `jdCrypto.js` 找不到（设 `JDCRYPTO_JS`）；2) `h5st` 的 `ua` 必须用 `H5ST_UA`（Windows MicroMessenger UA），而 HTTP 请求 UA 是安卓 `DEFAULT_UA`，二者不同是原生设计；3) `_stk` 固定为 11 个排序键（**不含 `agreement`**），`pin='asdf'` |
| 浏览器打开 `/jdlogin/` 显示的是青龙面板首页 | `express.js` 挂载丢失或被 `ql update` 覆盖。运行 `sh <安装目录>/watchdog.sh` 立即修复（看门狗也会 2 分钟内自动修） |
| 网页一直转圈 / 502「登录服务未启动」 | `jdlogin_server.py` 未运行。看 `<安装目录>/watchdog.log` 和 `server.log`，手动执行 `sh <安装目录>/watchdog.sh` |
| 容器重启后服务没自动起来 | 看门狗只写了 `extra.sh` 但青龙 `EnableExtraShell` 不是 `true`。必须用 `deploy_qinglong.py` 注册**青龙数据库 cron 任务**（面板「定时任务」里能看到 `jd_login_web_watchdog`） |
| 本机访问服务器 IP 偶发 502 / 打到无关面板 | 本机开了 HTTP 代理（如 `HTTP_PROXY=127.0.0.1:xxxx`）导致流量被代理解析到别处。脚本内所有 loopback 请求均已禁用代理；外部直连请用 `urllib.request.ProxyHandler({})` 或关闭代理访问 |
| 同步后另一个京东号 Cookie 没了 | 点了「覆盖全部」。以后用默认「合并同步」；覆盖按钮已做服务端二次确认拦截 |

## 文件说明

- `scripts/jd_sms_client.py`：纯协议客户端（`curl_cffi` 同步会话，TLS 指纹 `chrome131_android`），含 `check_islogin`。
- `scripts/jcap_crypto.py`：纯标准库 XXTEA 变体 `f()` 加密（JCAP `ct`/`tk`/`se` 参数）。
- `scripts/icon_detect.py`：纯 NumPy FFT 归一化互相关 + 多尺度投票图标定位（仅需 Pillow 解码）。
- `scripts/h5st_node.js`：调用开源 `jdCrypto.js` 计算 `H5ST 3.1`（`stkObj` 限定 11 键签名）。
- `scripts/jdlogin_server.py`：纯标准库 `ThreadingHTTPServer` 单文件网页 + API（内嵌 HTML，无需前端构建）。
- `scripts/apply_proxy_patch.py`：幂等挂载/卸载青龙 Express `/jdlogin` 反代（`--remove` 字节级还原，`--check` 检查）。
- `scripts/watchdog.sh`：带 `flock` 防重入的看门狗（拉起服务 + 补回反代挂载）。
- `scripts/deploy_qinglong.py`：容器内一键部署器（依赖、配置、反代、看门狗 cron、自检）。
