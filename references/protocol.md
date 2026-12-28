# 京东小程序短信登录协议细节（实测核对版）

所有结论均在**完全断网 HTTP 层 mock**下与原生客户端输出做过逐字段/键序对比，并在 168 Alpine 容器用纯 Python 客户端实测通过图形验证（未在测试中发送任何真实短信）。文中示例值均为脱敏/虚构值。

## 1. 固定常量

| 名称 | 值 | 说明 |
|---|---|---|
| `APPID` | `3000` | 表单 `appid` |
| `WXAPPID` | `wx73247c7819d61796` | 主小程序 `wxappid`（用于 `sign` 与登录接口） |
| `PAPPID` | `wxefe655223916819e` | 表单 `pappid` |
| `CLIENT_VER` | `2.0.2` | 表单 `client_ver` |
| `GSALT` | `sb2cwlYyaCSN1KUv5RHG3tmqxfEb8NKN` | **仅 `init` 的 `sign` 使用** |
| `RETURNURL` | `/pages/login/web-view/web-view` | 回调页路径（未做 URL 编码直接放进拼接串） |
| 登录域名 | `https://wxapplogin.m.jd.com` | |
| JCAP 基础路径 | `https://wxapplogin.m.jd.com/jcap/cgi-bin/wxapp` | 注意末尾**不带** `/`，拼接口名时必须加 `'/'` |
| 登录 Referer | `https://servicewechat.com/wx73247c7819d61796/813/page-frame.html` | |
| JCAP Referer | `https://servicewechat.com/wx91d27dbf599dff74/748/page-frame.html` | JCAP 自己的小程序 Referer，与登录 Referer 不同 |
| HTTP 请求 UA | 安卓微信 `DEFAULT_UA`（`MicroMessenger/8.0.56... MiniProgramEnv/android`） | `curl_cffi` `impersonate='chrome131_android'` |
| H5ST `ua` 参数 | Windows 微信 `H5ST_UA`（`MicroMessenger/7.0.20... WindowsWechat...`） | **与 HTTP 请求 UA 不同**，原生就是如此 |

## 2. `sign` 公式（两种，极易搞错）

### `init`（`POST /cgi-bin/v2/login`）
```
sign = md5(f"3000{WXAPPID}2.0.2{ts}345{GSALT}")
```
其中 `ts = int(time.time())`（**秒**，10 位字符串）。表单字符串**手工按序拼接**（不编码 `returnurl`）：
```
eid_token={eid_token}&returnurl={RETURNURL}&wxappid={WXAPPID}&pappid={PAPPID}&appid=3000&client_ver=2.0.2&ts={ts}&sign={sign}
```

### `sendlogincode` 与 `dophonelogin`（共用同一公式）
```
sign = md5(f"3000{WXAPPID}2.0.2{ts}{country_code}{phone}3410{salt}")
```
- `ts` 为**秒级**时间戳；`salt` 来自 `init` 响应 `salt`。
- **末尾没有 `GSALT`！** 旧写法 `...3410{salt}{GSALT}` 是错的。
- 双样本离线验证（`hashlib.md5` hook 捕获原生输入）：
  - `ts` 取样本对应值、示例盐 `saltMock12345678901234567890`，拼接串哈希 `784d0491031c5ea34fed99f9d0ee70f0` 与原生表单完全一致。
  - 合成样本 `3000wx73247c7819d617962.0.2179847858386138001380003410SALT_TEST_ABC123` → `md5` = `2b3681d27cd773d9d5537e8757ac94ab`。

## 3. `stone` eid_token

- URL：`https://we.jd.com/stone/1/L64RTJ562VJEYNEQN67XMUWSR4UFLOIQHJYZ3MWERRIKJGP24SDSBDS4I4AMVU24Y3Y7A4UPDICN2`（POST body 为编码后的字符串，非表单）。
- 编码流程：紧凑 JSON → `urllib.parse.quote(js, safe='/')` → 标准 base64 去 `=` → 按下表替换字母表，末尾加 `/`：
  - 标准：`ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/`
  - 替换：`23IL<N01c7KvwZO56RSTAfghiFyzWJqVabGH4PQdopUrsCuX*xeBjkltDEmn89.-`
- 返回 JSON `code == 0` 时 `data.tk` 即 `eid_token`（客户端缓存 480 秒复用）。

## 4. `init`（`/cgi-bin/v2/login`）响应处理要点

- 成功 `err_code == 0`，关键字段：`salt`、`wx_token`、`login_jcap_sid`、**`phonelogin_jcap_sid`**。
- **必须用 `phonelogin_jcap_sid` 作为后续 JCAP 的 `si`（`self.jcap_sid`）**：用它 `check` 拉到的验证码是 `tp=2` 图标点选题（`b1` 275×170 主图 + `b2` 108×36 顶部提示条）；普通 `login_jcap_sid` 容易拿到非点选题型。
- **绝对不要用 `init` 响应里的 `guid` 覆盖 `self.cookies['guid']`**！
  - 初始 `self.cookies` 包含随机 64 位 hex `guid`（以及空 `pt_pin`/`pt_key`/`pt_token`），`init` 及后续所有请求都显式传同一个 `self.cookies`。
  - 一旦覆盖，`jcap` `fp` 与 `init` 会话绑定断裂，后续验证失败。
- `jcap` 请求通过校验后把响应里的 `fp` 写进 `self.cookies['jcap_dvzw_fp']`。

## 5. JCAP 加密（`jcap_crypto.py`）

纯 Python XXTEA 变体（`tdat_version=99992`，密钥字符串 `E736B80A35290F193C2034A8021CC63B`，32 位小端有符号整数数组，最后追加原文字节长度，base64url 去 `=`）。

### `ct` 明文（`build_ct`）
```
plain = rnd[len = ts % 19] + f"{len(sid):04d}" + sid + compact_json(obj) + str(ts)
obj = {
  "account":"","ccode":"","pr":1.5,"scr":"414x780,414x716","pt":"windows","lan":"zh_CN",
  "cpu":"","dnm":"microsoft","dbn":"microsoft","dmd":"microsoft","anm":"wx73247c7819d61796",
  "avs":"4.143.3","os":"Windows","osv":"Unknown","capfp": capfp或{}, "mem":65368,"sdv":"2.0.2"
}
```
- `fp` 时 `capfp` 传 `{}`；`check`/`verify` 时 `capfp` 传 `self.fp`（字符串）。`rnd` 为随机小写字母+数字。

### `tk` 明文（`build_tk`）
```
plain = str(ts) + f"{len(sid):04d}" + sid + f"{len(st):04d}" + st + f"{len(t):06d}" + t + h_json + rnd[len = ts % 41]
```
- 拉题 `check`：`t = ''`，`h_json = '{}'`。
- 验证 `check`：`t` 为紧凑 JSON `{"ht":170.15,"wt":275.15,"x":X,"y":Y}`（整数坐标），`h_json = '{}'`，且 **URL 表单 `version=1`**（拉题时 `version=2`）。
- `se`（刷新 `refresh` 用）：`f_py(json({"nonce": 16位随机小写字母, "token": st, "sid": sid}))`（紧凑 JSON）。

### 同一请求内 `ct` 和 `tk` 的 `ts` 必须完全相同
`ts = int(time.time()) * 1000`（毫秒整数）在同一个请求里生成一次传给两者，不能分别调用两次时间函数。

### JCAP 请求格式
- URL：`JCAP_BASE + '/' + path.lstrip('/')`（`path` 传 `'fp'` / `'check'` / `'refresh'`）。
- `Content-Type: application/x-www-form-urlencoded;charset=UTF-8`，body 为按序拼接的**未编码字符串**（例如 `f'si={sid}&ct={ct}&version=2&lang=1&client=wxapp'`；`ct`/`tk`/`se` 是 base64url 本身安全，`si` 直接拼）。实测直接传 `data=str` 与原生 wire 一致。
- 响应里 `img` 可能是 JSON 字符串也可能是 dict，需兼容解析。
- `verify_xy` 失败响应若带新 `img`，要 `merged.update(im)` 合并到 `self.img`（保留 `b2` 提示条，只更新变化的字段），不能整体丢弃旧 `img`。
- `verify` 成功判据：`d.get('code') == 0 and d.get('vt')`，保存 `self.vt`（通常 192 位左右字符串）。
- 换题限速：`refresh` 建议间隔 ≥1.15~1.2 秒，避免风控。

## 6. `sendlogincode`（`/cgi-bin/v2/sendlogincode`）

`data` 为 **dict**（`curl_cffi` 自动 urlencode），**键序固定如下**（与原生 wire 完全一致）：

```
jcap_sid, verify_token, phone, country_code, wx_token, wxappid, pappid, appid, client_ver, ts, sign
```

Headers：
```
user-agent: {DEFAULT_UA}
Referer: {LOGIN_REFERER}
Host: wxapplogin.m.jd.com
Content-Type: application/x-www-form-urlencoded
```

- 成功返回 `err_code == 0`（原生非 0 时对外返回 `err_msg`）。服务端强制：`vt` 必须存在且获取时间 < 480 秒；同手机号 60 秒冷却、1 小时最多 3 次。

## 7. `dophonelogin`（`/cgi-bin/v2/dophonelogin`）与 H5ST 3.1

表单 `data` **精确键序（14 键）**：

```
auth_code, phone, country_code, agreement, returnurl, wx_token, wxappid, pappid, appid, client_ver, ts, sign, _stk, h5st
```

- `agreement` 是用户协议与隐私政策 JSON 数组字符串（见 `jd_sms_client.py` 常量 `AGREEMENT`）。
- `_stk` = 逗号拼接的 11 个排序键（**不含 `agreement`、不含 `_stk`、不含 `h5st`**）：
  ```
  appid,auth_code,client_ver,country_code,pappid,phone,returnurl,sign,ts,wx_token,wxappid
  ```
- 用于计算 `h5st` 的 `body`（传给签名器的原始字典）含全部 12 个业务键（含 `agreement`），但**实际参与哈希的只有 `_stk` 指定的 11 个键**（`h5st_node.js` 构造 `stkObj` 并覆写 `h._makeSign` 的入参为 `stkObj`）。
- `h5st` 参数：
  - `appId = '84a79'`（注意：`body` 里的 `appid` 字段是 `'3000'`，而 `h5st` 配置的 `appId` 是 `'84a79'`，两个不要混）
  - `version = '3.1.0'`（传入开源 `jdCrypto.js` 时归一为 `'3.1'`，输出第 5 段为 `3.1`）
  - `ua` = `H5ST_UA`（Windows MicroMessenger UA，277 字符）
  - `pin = 'asdf'`（原生 hook 里 `pt_pin` 值就是字面量 `'asdf'`，不是真实京东 pin！）
  - `_stk` = 上述 11 键数组，`functionId = 'dophonelogin'`
- 开源 `jdCrypto.js`（`shufflewzc_faker4` 等仓库自带）导出 `H5st.getH5st(...)`，返回 `{h5st: '...'}`。原生 `get_h5st` 返回的也是 **dict `{'h5st': ...}`**（若 mock 成字符串会导致原生后续索引报 `TypeError: string indices must be integers`）。我们直接读返回里的 `h5st` 字符串拼进表单。
- 注意开源 `jdCrypto.js` 首次 `getH5st` 会走其内部的算法 token 获取（`request_algo`）并缓存；在 168 实测约 1 秒内完成，产出的 `h5st` 为 8 段分号分隔，各段长度 `[17, 16, 5, 92, 64, 3, 13, 256]`，与原生完全一致。
- 登录结果提取 `pt_key` / `pt_pin` 顺序：JSON 根及 `data/result/dataValue` 子对象 → `r.cookies`/`sess.cookies` → `Set-Cookie` 头与响应文本正则兜底。`pt_pin` 需 `urllib.parse.unquote`。
- 组装 Cookie：`pt_key={pt_key};pt_pin={pt_pin};`。

## 8. 有效性检查 `islogin`

- GET `https://plogin.m.jd.com/cgi-bin/ml/islogin`，带 `Cookie: pt_key=...;pt_pin=...;` 与移动端 UA。
- 返回 JSON `islogin == '1'` 且 HTTP 200 表示登录态有效。
