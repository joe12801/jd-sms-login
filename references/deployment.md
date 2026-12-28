# 青龙容器常驻部署详解与避坑

## 1. 运行环境实测结论

- 目标环境：青龙面板 Docker 容器（实测 Alpine musl **aarch64**，也兼容 Debian/glibc；Python 3.11、Node 22/24 均可）。
- 依赖最小集：
  - 系统 Python 3 + `numpy` + `Pillow`（很多青龙镜像已预装）。
  - `curl_cffi`（带原生 `.so`，装在 `<安装目录>/pylibs` 下即可，`jd_sms_client.py` 会自动把同级 `pylibs` 插进 `sys.path`）。Alpine 上直接 `python3 -m pip install --target /ql/data/jd_login_web/pylibs curl_cffi` 会拉到 musllinux wheel（实测 `curl_cffi 0.17.1` 正常）。
  - Node.js + 开源 `jdCrypto.js`（青龙拉取的 `shufflewzc_faker4` 等脚本仓库里就有 `function/jdCrypto.js`，`h5st_node.js` 自动扫描 `/ql/data/scripts`、`/ql/scripts`、`/scripts`、`/ql/data/repo` 下的 `*/function/jdCrypto.js` 和 `*/utils/jdCrypto.js`）。
- 本服务**不依赖**任何 Rabbit 运行时、`/tmp/rb_root`、Rabbit 私有 Python、PyArmor、mock `madrabbit`、私有 `.so` 或私有 ONNX 模型。容器内杀掉并删除这些研究残留后，服务照常独立运行。

## 2. 端口与挂载架构

```
浏览器 → http://<IP>:5700/jdlogin/... （青龙 Express，公开端口 5700）
        └─ app.use('/jdlogin', ...) 原生 http.request 流式反代
            → http://127.0.0.1:18992/... （jdlogin_server.py，仅监听 loopback）
```

- `jdlogin_server.py` 只监听 `127.0.0.1:18992`（可用 `--host`/`--port` 或环境变量 `JDLOGIN_HOST`/`JDLOGIN_PORT` 改，但改了端口要同步 `apply_proxy_patch.py` 和 `watchdog.sh` 里的端口），不直接对外暴露，外网只能经青龙 `5700` 端口访问。
- Express 挂载点会自动剥离 `/jdlogin` 前缀（后端收到的 `req.url` 是 `/` 或 `/api/...`）。前端 JS 自动检测 `location.pathname.indexOf('/jdlogin') === 0` 来拼 `BASE`，所以直接访问 `http://127.0.0.1:18992/`（本机调试）也能正常工作。

## 3. `express.js` 补丁为什么必须挂在 `cors()` 之后、body-parser 之前

- 文件路径：容器内 `/ql/static/build/loaders/express.js`（可用环境变量 `QL_EXPRESS_JS` 覆盖）。
- 锚点：`    app.use((0, cors_1.default)());`。
- 青龙自身在路由前注册了 `body_parser` 和 JWT 鉴权中间件；如果把 `/jdlogin` 挂在它们后面，请求体会被提前消费或要求青龙登录态。
- 本补丁把代码插在该锚点**后面紧接着的位置**（仍在 body-parser/JWT 之前），用 Node 原生 `http.request` 把 `req` 直接 `pipe` 给 `127.0.0.1:18992`，响应剔除 `connection`/`transfer-encoding`/`keep-alive` 后回写，不碰请求体解析。
- 标记：`// JD_LOGIN_PROXY_MOUNT_V1` … `// END_JD_LOGIN_PROXY_MOUNT_V1`，幂等。
- 首次安装自动备份原文件到 `<安装目录>/backups/express.js.orig`。
- `python3 apply_proxy_patch.py --remove` 可精确移除补丁块（恢复锚点原样）；退出码约定：文件变更返回 `10`（`watchdog.sh` 据此执行 `pm2 restart qinglong`），无变更返回 `0`。
- `pm2 restart qinglong` 在青龙容器内约 5~9 秒完成，重启期间短暂断开后自动恢复。

## 4. 自启与看门狗（重点避坑）

- **坑：`extra.sh` 默认不执行。** 青龙只有在 `config.sh` 里 `EnableExtraShell="true"` 时才在启动时执行 `extra.sh`。往 `extra.sh` 追加一行可以作为辅助，但**绝不能只靠它**。
- **可靠机制：青龙数据库 cron 任务。**
  - `deploy_qinglong.py` 调用青龙 loopback API `POST http://127.0.0.1:5700/api/crons` 创建任务：
    - `name`: `jd_login_web_watchdog`
    - `command`: `sh /ql/data/jd_login_web/watchdog.sh`（按 `--dir` 实际目录生成）
    - `schedule`: `*/2 * * * *`
  - 青龙调度器会把启用的任务写入容器 `/etc/crontabs/root`（行内带 `ID=<任务ID>`，以 `bash ... system-cron.sh` 形式执行）。重启容器后 crond 由青龙恢复，看门狗 2 分钟内拉起一切。
  - 若同名任务已存在但处于禁用状态，`deploy_qinglong.py` 会自动调用 `/api/crons/enable` 启用；命令或周期不一致会 `PUT /api/crons` 修正，不会重复建多个任务。
- **看门狗职责（`watchdog.sh`）：**
  1. `flock -n /tmp/jdlogin_watchdog.lock` 防并发重入（手动跑 + cron 同时触发不会起两个服务）。
  2. `curl` 探测 `127.0.0.1:18992/api/ping`：非 200 时 kill 残留 `jdlogin_server.py`，在子 shell 里 `unset` 所有代理变量并 `nohup setsid python3 ...` 脱离会话启动（因此 cron 任务脚本退出后，服务进程被 init 收养、`PPID=1` 继续常驻，不会被 task runner 连带清理）。实测杀进程后手动执行看门狗，约 4 秒恢复 200，且多次 cron tick 后进程稳定存活。
  3. 运行 `apply_proxy_patch.py`，若返回 `10` 则 `pm2 restart qinglong`（自动修复 `ql update` 覆盖挂载的情况）。
  4. 自动截断超过 2MB 的 `watchdog.log` / `server.log`。

## 5. 手动运维常用命令（在青龙容器内执行）

```bash
# 立即拉起服务并确保反代已挂载
sh /ql/data/jd_login_web/watchdog.sh

# 查看服务与看门狗日志
tail -n 50 /ql/data/jd_login_web/server.log
tail -n 50 /ql/data/jd_login_web/watchdog.log

# 检查进程与端口
ps -eo pid,ppid,args | grep jdlogin_server.py | grep -v grep
netstat -tlnp | grep -E '18992|5700'

# 查看当前网页访问密码（不要外发）
cat /ql/data/jd_login_web/config.json

# 卸载反代挂载（会重启青龙使卸载生效）
python3 /ql/data/jd_login_web/apply_proxy_patch.py --remove
pm2 restart qinglong
# 如需连看门狗 cron 一起撤掉：在青龙面板「定时任务」里删除/禁用 jd_login_web_watchdog
```

## 6. 与青龙 `JD_COOKIE` 及 islogin 检查的联动规则

- **不自动碰 `JD_COOKIE`**：登录成功后只写：
  - `<dir>/accounts/<safe_pin>.json` 和 `.txt`（0600）
  - `<dir>/latest_cookie.json`（0600，含 `ck`/`pt_key`/`pt_pin`/`ts` 等）
- **若存在 islogin 定时检查目录** `/ql/data/jd_islogin`（可用 `config.json` 的 `islogin_dir` 或环境变量 `JDLOGIN_ISLOGIN_DIR` 改）：会自动备份旧的 `cookie.json` 到 `backups/`，原子写入新 `cookie.json`，并把 `state.json` 的 `last_check_ts` 置 0，让既有 islogin 检查脚本下一轮立即检查新 Cookie。若该目录不存在则自动跳过，不影响登录本身。
- **同步到青龙 `JD_COOKIE`**（仅用户网页点击触发）：
  - 青龙 API 鉴权（两种方式，OpenAPI 优先）：
    - **OpenAPI 应用凭据（推荐）**：配置环境变量 `QL_CLIENT_ID` / `QL_CLIENT_SECRET` 或 `config.json` 的 `ql_client_id` / `ql_client_secret`（青龙面板「系统设置 → 应用设置」创建，需勾选「环境变量」权限）。服务向 `<QL_LOOPBACK>/open/auth/token` 获取令牌并缓存于 `<dir>/.ql_openapi_cache.json`（0600，按返回 `expiration` 提前 5 分钟过期），接口自动映射到 `/open/envs`。令牌有效期约 30 天，且不会触发管理员单点登录互踢。若配置了 OpenAPI 但凭据失效，会直接报错提示，不会静默回退到密码登录。
    - **管理员密码登录（兜底）**：未配置 OpenAPI 时，优先用环境变量 `QL_ADMIN_PASS` 或 `config.json` 的 `ql_admin_pass`；未配置时尝试从 `config.json` `ql_pass_source_file`（默认 `/ql/data/pw_node/watchdog.sh`）提取 `QL_ADMIN_PASS=`。向 `http://127.0.0.1:5700/api/user/login`（loopback，禁代理）请求 JWT 并缓存于 `<dir>/.ql_jwt_cache.json`（0600），401 时自动重登重试一次。
  - 注意青龙单管理员 JWT 特性：新的登录可能使旧 JWT 失效，服务已做 401 自动重登，不会因此中断；外部自建工具调青龙 API 遇到 401 也应自行刷新 JWT，别高频猛刷登录接口。
  - 多行合并：青龙允许一条 `JD_COOKIE` 里存多行 `pt_key=...;pt_pin=...;`（或用 `&` 分隔的农场格式按原行保留）。合并逻辑按行解析 `pt_pin`，同 pin 行替换、新 pin 追加，其他账号原样保留。`mode='replace'` 若检测到已有其他 `pt_pin` 且 `confirm_overwrite != True`，服务端直接返回 `need_confirm` 拒绝执行。
- **MOCK 模式零副作用**：`JDLOGIN_MOCK=1` 仅用于本地网页/接口联调，登录成功不会写 `accounts/`、`latest_cookie.json` 或 `islogin` 目录，也不会发 `islogin` 请求，`/api/apply_ql_env` 会被服务端直接拒绝。
- **免密公开模式（`disable_password: true`）**：适用于「公开给访客登录各自账号、自取 `pt_key`」的场景。
  - 网页直接打开即进入登录主界面（不显示密码卡片），所有图形验证与登录 API 均免 `X-Auth-Token` 可用。
  - **保护宿主资产**：免密模式下服务端强制拒绝 `/api/ql_env_info` 和 `/api/apply_ql_env`（返回 403），页面同步青龙区块自动隐藏；访客登录成功后只把记录保存在服务端 `accounts/<pin>.json/.txt`（0600），**不覆盖 `latest_cookie.json`、不改 islogin 监控目录的 `cookie.json`/`state.json`**，也不碰青龙 `JD_COOKIE`。
  - 防滥用：保留单手机号 60s 冷却 + 1h 最多 3 次；按访客 IP 限制 `/api/start` 30 次/10 分钟、`/api/send_code` 20 次/小时。若配置了 `global_send_per_hour > 0` 还会附加全站小时总条数上限（默认 `0` = 不限全站总量）。
  - 反代到域名根路径时（例如 `location / { proxy_pass http://127.0.0.1:5700/jdlogin/; ... }`），前端会自动识别 `BASE='/'`；建议 Nginx 再配一层 `location ~ ^/api/(ql_env_info|apply_ql_env)$ { return 403; }` 并在代理中覆盖 `X-Forwarded-For $remote_addr` 防止伪造来源 IP。
  - 想恢复密码保护：把 `config.json` 的 `disable_password` 改回 `false`（或去掉 `JDLOGIN_DISABLE_PASSWORD=1` 环境变量），重启服务即可，原密码仍保留。
- **`config.json` 完整可选键**（参考根目录 `config.example.json`）：
  - `password`：网页访问密码（首次启动缺省自动生成 `token_urlsafe(9)` 并写回）。
  - `disable_password`：设为 `true` 开启免密公开模式（默认 `false`）；等价环境变量 `JDLOGIN_DISABLE_PASSWORD=1`。
  - `global_send_per_hour`：免密模式下可选的全站短信小时总上限，`0` 表示不按全站总量限制（仍受单号与单 IP 限制）。
  - `secret`：HMAC 签名密钥（自动生成 64 位 hex）。
  - `ql_client_id` / `ql_client_secret`：可选，青龙 OpenAPI 应用凭据（推荐，用于同步 `JD_COOKIE`）。
  - `ql_admin_pass`：可选，青龙管理员密码，用于同步 `JD_COOKIE`（未配置 OpenAPI 时使用）。
  - `ql_pass_source_file`：可选，从指定脚本提取 `QL_ADMIN_PASS` 的路径。
  - `islogin_dir`：可选，islogin 检查脚本目录。
  - `jdcrypto_js`：可选，`jdCrypto.js` 的绝对路径（找不到时 `h5st_node.js` 自动搜索常见青龙脚本目录）。

## 7. 独立 Docker 容器部署（GitHub Actions 多架构构建）

仓库根目录提供 `Dockerfile`、`docker-compose.yml` 与 `.github/workflows/docker.yml`，可在任意安装了 Docker 的 Linux 服务器（x86_64 或 ARM64，如甲骨文 ARM 机）上直接运行，**不要求安装青龙面板**。

### 镜像与构建流水线

- 镜像地址（两边均已实测**公开免登录** `docker pull`）：
  - Docker Hub：`joe1280/jd-sms-login:latest`
  - GHCR：`ghcr.io/joe12801/jd-sms-login:latest`
- 架构：`linux/amd64`、`linux/arm64`。
- 基础镜像：`node:22-bookworm-slim`（自带 Node 22），安装 Debian 12 自带 Python 3.11 到独立 venv `/opt/venv`。
- 镜像内置内容：
  - Python 依赖固定在 `docker/requirements.txt`（`curl_cffi==0.17.1`、`numpy==2.4.6`、`Pillow==13.0.0`，均有 amd64/arm64 二进制 wheel，无需 gcc 编译）。
  - `jdCrypto.js` 与 **`jdCommon.js`** 固定在 `shufflewzc/faker4` 的具体 commit（`c3b9633c…`），下载时做 **SHA256 强校验**，放到 `/app/lib/`。注意 `jdCrypto.js` 依赖 `./jdCommon` 和 npm 包 `crypto-js`，而 `jdCommon.js` 在顶层 `require` 中还会加载 `axios`、`console-table-printer`、`https-proxy-agent`（这些包已全部写入 `docker/package.json` 并用 `npm ci` + lockfile 安装到 `/app/node_modules`）。
  - 应用脚本放在只读代码目录 `/app`，运行状态放在数据目录 `/data`（环境变量 `JDLOGIN_DATA_DIR=/data`）。
- CI 流程（`.github/workflows/docker.yml`）：
  1. 在 GitHub Runner 本地构建 `linux/amd64` 镜像并运行 `docker/smoke_test.sh`：密码鉴权与错误密码拒绝、未授权访问青龙接口返回 401、`config.json` 持久化到挂载目录、容器内离线 `compute_h5st` 生成 8 段 H5ST、`JDLOGIN_PASS` 覆盖持久化密码、`JDLOGIN_MOCK=1` 全流程登录与零 Cookie 落盘校验。
  2. 冒烟测试全绿后，用 buildx + QEMU 构建 `linux/amd64,linux/arm64` 多架构清单，同时推送到 Docker Hub（登录凭据存于 GitHub Secrets `DOCKERHUB_TOKEN`）与 GHCR（自动 `GITHUB_TOKEN`）。
  3. 纯文档改动（`*.md`、`SKILL.md`、`references/` 等）不会触发镜像重构建。

### 容器配置与数据目录

- 代码内目录解析规则：`DATA_DIR = os.environ.get('JDLOGIN_DATA_DIR') or ROOT`（默认仍是脚本所在目录，因此青龙内现有安装完全不受影响）。
- 新增/相关环境变量：
  - `JDLOGIN_DATA_DIR`：配置、账号、备份、JWT 缓存等运行数据的根目录（容器默认 `/data`）。
  - `JDLOGIN_PASS`：网页访问密码。只要非空就会覆盖 `config.json` 里的旧密码；留空则沿用 `config.json`（首次自动生成）。
  - `JDLOGIN_DISABLE_PASSWORD=1`：开启免密公开模式（等同于 `config.json` 的 `disable_password: true`）。
  - `JDLOGIN_GLOBAL_SEND_PER_HOUR`：覆盖 `config.json` 的 `global_send_per_hour`。
  - `JDLOGIN_HOST` / `JDLOGIN_PORT`：监听地址与端口（镜像内默认 `0.0.0.0:18992`）。
  - `QL_LOOPBACK`：青龙 API 基地址。独立容器默认 `http://127.0.0.1:5700` 指向容器自身（即不连外部青龙）；如需同步到外部青龙，改为 `http://<青龙IP>:5700` 并配置 `QL_CLIENT_ID`/`QL_CLIENT_SECRET`（推荐）或 `QL_ADMIN_PASS`。
- 运行示例：
  ```bash
  docker run -d --name jd-sms-login --restart unless-stopped \
    -p 18992:18992 -e JDLOGIN_PASS='your-strong-pass' \
    -v jdlogin-data:/data joe1280/jd-sms-login:latest
  ```
- 反向代理（如 Nginx / Caddy）：直接把域名根路径 `/` 代理到 `http://127.0.0.1:18992/`（无需 `/jdlogin` 前缀），并在代理头里传 `X-Forwarded-For $remote_addr`（`$proxy_add_x_forwarded_for`）以便单 IP 限频识别真实访客 IP。

