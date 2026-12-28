# jd-sms-login

纯协议模拟京东微信小程序短信验证码登录，获取长期有效的 `pt_key` / `pt_pin`。

**完全脱离 Rabbit**：不含 mock `madrabbit`、不含 PyArmor / 商业授权绕过、不启动 Rabbit 进程、不依赖私有加密模块或私有 ONNX 模型，也不用浏览器。

## 功能特性

- **纯协议链路**：`stone eid_token` → `wxapplogin v2/login(init)` → JCAP `fp / check / verify`（拿到 `vt`）→ `sendlogincode` → `dophonelogin` → `plogin islogin` 校验。
- **JCAP 加密纯 Python 实现**：`jcap_crypto.py` 纯标准库实现 XXTEA 变体 `f()`，计算 `ct` / `tk` / `se`。
- **图形验证码（tp=2 图标点选）**：
  - 自动识别：`icon_detect.py` 用纯 NumPy FFT 归一化互相关 + 多尺度投票定位图标（只需 Pillow 解码图片，无需 OpenCV / ONNX）。
  - 手动兜底：网页上展示 `b1` 背景图与 `b2` 提示图标，手动点击或一键换图。
- **H5ST 3.1**：`h5st_node.js` 调用青龙脚本仓库中现成的开源 `jdCrypto.js` 本地计算（限定 `_stk` 11 键签名）。
- **青龙常驻网页**：单文件 `jdlogin_server.py`（纯标准库 `ThreadingHTTPServer` + 内嵌 HTML）常驻 `127.0.0.1:18992`，通过青龙 `5700` 端口 `/jdlogin/` 对外提供带密码保护的登录页面。
- **自愈看门狗**：基于青龙数据库定时任务（cron）+ `flock` 防重入，容器重启、进程崩溃、`ql update` 覆盖 `express.js` 均可自动恢复。
- **既是工具也是 Skill**：根目录自带标准 `SKILL.md`，整个目录可直接作为 Agent Skill 使用。

## 目录结构

```text
jd-sms-login/
├── SKILL.md                    # Agent Skill 说明（触发条件、用法、安全铁律、排障表）
├── README.md                   # 本文件
├── LICENSE                     # MIT License
├── config.example.json         # 配置模板（实际运行自动生成 config.json，0600）
├── references/
│   ├── protocol.md             # sign / ct / tk / se / h5st 公式与精确表单键序、实测坑
│   └── deployment.md           # 青龙部署细节、卸载方法、配置项说明
└── scripts/
    ├── jd_sms_client.py        # 纯协议客户端（curl_cffi 同步会话）
    ├── jcap_crypto.py          # JCAP ct/tk/se 纯 Python 加密
    ├── icon_detect.py          # NumPy FFT 图标点选自动定位
    ├── h5st_node.js            # 调用开源 jdCrypto.js 计算 H5ST 3.1
    ├── jdlogin_server.py       # 网页 + JSON API 服务（含 JDLOGIN_MOCK 本地联调模式）
    ├── apply_proxy_patch.py    # 青龙 Express /jdlogin 反代幂等挂载/卸载
    ├── watchdog.sh             # 带 flock 的看门狗脚本
    └── deploy_qinglong.py      # 容器内一键安装器
```

## 安全铁律（使用前必读）

1. **绝不自动发短信**：`sendlogincode` 会真实触发运营商短信。自动流程最多只跑到 `verified`（拿到 `vt`）；短信验证码只能由用户本人在网页上亲自点击发送。服务端强制同一手机号 **60 秒冷却 + 1 小时最多 3 次**，且要求 `vt` 获取时间在 480 秒内。
2. **绝不静默覆盖他人 `JD_COOKIE`**：登录成功默认只写入本地 `accounts/` 与 `latest_cookie.json`（0600）。同步到青龙 `JD_COOKIE` 必须手动点击网页按钮；默认按钮是**合并模式**（保留其他已有账号，同 `pt_pin` 行替换、新 `pt_pin` 追加）。覆盖模式在检测到其他账号且未二次确认时会被服务端直接拒绝（`need_confirm`）。
3. **凭据只留本地**：`config.json`（含网页访问密码）、`accounts/`、`latest_cookie.json`、青龙 Cookie 一律不提交进 Git（`.gitignore` 已默认排除）。

## 快速开始

### 1. 部署到青龙容器（常驻网页，推荐）

把整个仓库（或仅 `scripts/` 目录）上传到青龙容器内（例如 `/tmp/jd-sms-login`），在**容器内**以 root 执行：

```bash
python3 /tmp/jd-sms-login/scripts/deploy_qinglong.py --ql-pass '青龙admin密码'
# 可选：--password 自定义网页访问密码（不传则自动生成强随机密码）
# 可选：--dir 自定义安装目录（默认 /ql/data/jd_login_web）
# 可选：--no-cron 不注册看门狗定时任务
```

如果青龙脚本目录里已有开源 `jdCrypto.js`（例如 `shufflewzc_faker4` 仓库 `function/jdCrypto.js`），安装器会自动找到它；找不到时可手动指定：

```bash
export JDCRYPTO_JS=/ql/data/scripts/<你的仓库>/function/jdCrypto.js
python3 /tmp/jd-sms-login/scripts/deploy_qinglong.py --ql-pass '青龙admin密码'
```

安装完成后：

- 公网入口：`http://<服务器IP>:5700/jdlogin/`
- 内网直连：`http://127.0.0.1:18992/`
- 访问密码：安装器最后打印的「访问密码」，也可在容器 `<安装目录>/config.json` 中查看。

> 提示：如果本机开了 HTTP 代理（`HTTP_PROXY`），请把服务器 IP 加入直连/白名单（`NO_PROXY`）再访问，否则可能被代理解析到错误的面板。

卸载 `/jdlogin` 反代挂载（字节级还原 `express.js`，保留备份）：

```bash
python3 /ql/data/jd_login_web/apply_proxy_patch.py --remove
pm2 restart qinglong
```

### 2. 本地 Mock 联调（零网络、零短信、零文件副作用）

不连京东服务器即可体验完整网页与 API 流程：

```bash
JDLOGIN_MOCK=1 python3 scripts/jdlogin_server.py --port 18992
# 浏览器打开 http://127.0.0.1:18992/ ，密码见终端输出或同目录 config.json
```

Mock 模式下：手动点选坐标 `x > 50` 即视为通过，任意 4~8 位数字短信码返回模拟 `pt_key`；**不会写任何 Cookie 文件、不会更新 `islogin`、也不能写入真实青龙环境变量**。

### 2.1 可选：公开给访客免密使用（绑定独立域名）

如果你希望**公开这个登录页，让访客登录他们自己的京东号并复制各自的 `pt_key`**：

在服务器 `<安装目录>/config.json` 里设置：

```json
{
  "disable_password": true,
  "global_send_per_hour": 0
}
```

然后执行 `sh <安装目录>/watchdog.sh` 或重启 `jdlogin_server.py` 生效。免密模式下：

- 打开网页直接进入登录界面，无任何密码门槛；访问者完成图形验证后自己点击发送短信并登录，复制完整 Cookie 带走。
- 为防止陌生人改动你的服务器：**自动禁用**一键读写青龙 `JD_COOKIE` 接口（返回 403，页面隐藏同步区块），也不覆盖你本地 islogin 监控的 `cookie.json` 和 `latest_cookie.json`（访客记录只按 `pt_pin` 存到 `accounts/`）。
- 仍保留单手机号 60s 冷却 + 1h ≤3 次的防短信轰炸限制，以及单 IP 每小时发码限频；`global_send_per_hour > 0` 可额外开启全站小时总量限制。
- 用域名反代时，Nginx 把 `/` 反代到 `http://127.0.0.1:5700/jdlogin/`（或直接反代到容器内 `18992` 端口）即可，前端会自动适配根路径；建议用 `certbot` 申请 HTTPS 证书。

### 3. 纯 Python 客户端（自己编排脚本）

依赖：Python 3.10+、`curl_cffi`、`numpy`、`Pillow`；Node.js + 开源 `jdCrypto.js`。

```bash
pip install curl_cffi numpy pillow
export JDCRYPTO_JS=/path/to/jdCrypto.js
```

```python
import sys
sys.path.insert(0, 'scripts')
from jd_sms_client import JDSmsClient, check_islogin

c = JDSmsClient()
c.init('13800000000')
r = c.solve_captcha_auto(max_attempts=5)
if not r.get('ok'):
    raise SystemExit('自动识别未通过，请改用网页手动点选: ' + r.get('msg', ''))

print('vt ready（图形验证已通过，尚未发送短信）')

# 以下两步会发送真实短信，仅由本人确认后手动执行：
# d = c.send_login_code('13800000000', '86')
# assert d.get('err_code') == 0, d
# res = c.dophonelogin('13800000000', input('输入6位短信码: '), '86')
# print(res['ck'], check_islogin(res['ck']))
```

## 作为 Skill 使用

本目录就是标准 Skill 目录（根目录含 `SKILL.md`）：

```bash
cp -r jd-sms-login ~/.workbuddy/skills/jd-sms-login
# 或 Claude Code: ~/.claude/skills/jd-sms-login
```

## 更多文档

- 协议细节与已验证签名样本：[`references/protocol.md`](references/protocol.md)
- 部署细节、配置项与自愈机制：[`references/deployment.md`](references/deployment.md)
- Agent Skill 说明、Web API 契约与排障表：[`SKILL.md`](SKILL.md)

## License

MIT（见 [LICENSE](LICENSE)）。`h5st_node.js` 运行时调用外部开源 `jdCrypto.js`，其版权与许可证归原作者所有。
