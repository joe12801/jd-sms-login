#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone JD wxapp SMS login Web service (pure protocol, no Rabbit / no PyArmor).

Binds 127.0.0.1:18992 by default (designed to sit behind Qinglong's /jdlogin/ reverse proxy).
- Access password gate (config.json, 0600) + HMAC token
- Per-IP and per-phone rate limits, 60s SMS cooldown, never auto-sends SMS
- Auto tp=2 icon captcha (pure NumPy/Pillow) + manual click fallback on the page
- Shows / saves pt_key & ck; links to /ql/data/jd_islogin/cookie.json
- NEVER silently overwrites Qinglong JD_COOKIE belonging to another account
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('JDLOGIN_DATA_DIR') or ROOT
CONFIG_PATH = os.path.join(DATA_DIR, 'config.json')
ACCOUNTS_DIR = os.path.join(DATA_DIR, 'accounts')
BACKUP_DIR = os.path.join(DATA_DIR, 'backups')
DEFAULT_ISLOGIN_DIR = '/ql/data/jd_islogin'
ISLOGIN_DIR = DEFAULT_ISLOGIN_DIR  # re-resolved from config/env after load_config()
QL_JWT_CACHE = os.path.join(DATA_DIR, '.ql_jwt_cache.json')
QL_OPENAPI_CACHE = os.path.join(DATA_DIR, '.ql_openapi_cache.json')
QL_LOOPBACK = os.environ.get('QL_LOOPBACK', 'http://127.0.0.1:5700')

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(ACCOUNTS_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)


def atomic_write_json(path, obj, mode=0o600):
    tmp = path + '.tmp.%d' % threading.get_ident()
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def atomic_write_text(path, text, mode=0o600):
    tmp = path + '.tmp.%d' % threading.get_ident()
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding='utf-8') as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    changed = False
    env_pass = os.environ.get('JDLOGIN_PASS')
    if env_pass and cfg.get('password') != env_pass:
        cfg['password'] = env_pass
        changed = True
    elif not cfg.get('password'):
        cfg['password'] = env_pass or secrets.token_urlsafe(9)
        changed = True
    if not cfg.get('secret'):
        cfg['secret'] = secrets.token_hex(32)
        changed = True
    if changed:
        atomic_write_json(CONFIG_PATH, cfg, 0o600)
    return cfg


CFG = load_config()
if os.environ.get('JDLOGIN_GLOBAL_SEND_PER_HOUR') is not None and os.environ.get('JDLOGIN_GLOBAL_SEND_PER_HOUR') != '':
    try:
        CFG['global_send_per_hour'] = max(0, int(os.environ['JDLOGIN_GLOBAL_SEND_PER_HOUR']))
    except Exception:
        pass
ISLOGIN_DIR = os.environ.get('JDLOGIN_ISLOGIN_DIR') or CFG.get('islogin_dir') or DEFAULT_ISLOGIN_DIR
AUTH_TOKEN = hmac.new(CFG['secret'].encode(), ('jdlogin-web-v1:' + CFG['password']).encode(), hashlib.sha256).hexdigest()
AUTH_DISABLED = bool(CFG.get('disable_password')) or os.environ.get('JDLOGIN_DISABLE_PASSWORD') == '1'
# Optional split mode: public reverse proxy injects 'X-Jdsms-Public: 1' (trusted only when public_via_header is on).
# Requests without that header require the normal password and can sync to Qinglong.
PUBLIC_VIA_HEADER = bool(CFG.get('public_via_header')) or os.environ.get('JDLOGIN_PUBLIC_VIA_HEADER') == '1'

# ---------------------------------------------------------------- rate limits
RATE_LOCK = threading.Lock()
RATE = {}            # key -> list of timestamps
PHONE_SENDS = {}     # phone -> list of sms send timestamps


def hit_rate(key, limit, window):
    now = time.time()
    with RATE_LOCK:
        arr = [t for t in RATE.get(key, []) if now - t < window]
        if len(arr) >= limit:
            RATE[key] = arr
            return False
        arr.append(now)
        RATE[key] = arr
        # occasional cleanup
        if len(RATE) > 5000:
            for k in list(RATE.keys())[:500]:
                RATE[k] = [t for t in RATE[k] if now - t < window]
        return True


def phone_sms_allowed(phone):
    now = time.time()
    with RATE_LOCK:
        arr = [t for t in PHONE_SENDS.get(phone, []) if now - t < 3600]
        PHONE_SENDS[phone] = arr
        last_gap = now - arr[-1] if arr else 9999
        if arr and last_gap < 60:
            return False, int(60 - last_gap) + 1, '发送过于频繁，请 %d 秒后再试' % (int(60 - last_gap) + 1)
        if len(arr) >= 3:
            return False, int(3600 - (now - arr[0])), '该手机号 1 小时内最多发送 3 次验证码'
        return True, 0, ''


def record_phone_send(phone):
    with RATE_LOCK:
        PHONE_SENDS.setdefault(phone, []).append(time.time())


# ---------------------------------------------------------------- Qinglong env API (explicit opt-in only)
def get_ql_admin_token(force=False):
    now = time.time()
    if not force and os.path.exists(QL_JWT_CACHE):
        try:
            d = json.load(open(QL_JWT_CACHE, encoding='utf-8'))
            if now - float(d.get('ts', 0)) < 1500 and d.get('token'):
                return d['token']
        except Exception:
            pass
    passw = os.environ.get('QL_ADMIN_PASS') or CFG.get('ql_admin_pass') or ''
    if not passw:
        src_file = CFG.get('ql_pass_source_file') or '/ql/data/pw_node/watchdog.sh'
        try:
            s = open(src_file, encoding='utf-8').read()
            m = re.search(r'QL_ADMIN_PASS\s*=\s*([^\s]+)', s)
            if m:
                passw = m.group(1).strip('\'"')
        except Exception:
            pass
    if not passw:
        raise RuntimeError('未配置青龙管理员密码（可在 config.json 中设置 ql_admin_pass 或环境变量 QL_ADMIN_PASS）')
    body = json.dumps({'username': os.environ.get('QL_ADMIN_USER') or 'admin', 'password': passw}).encode()
    req = urllib.request.Request(QL_LOOPBACK + '/api/user/login', data=body, method='POST', headers={'Content-Type': 'application/json'})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=15) as r:
        res = json.loads(r.read().decode('utf-8'))
    tok = ((res.get('data') or {}).get('token')) or ''
    if not tok:
        raise RuntimeError('青龙登录失败: ' + str(res.get('message') or res)[:120])
    try:
        atomic_write_json(QL_JWT_CACHE, {'token': tok, 'ts': now}, 0o600)
    except Exception:
        pass
    return tok


def get_ql_openapi_creds():
    cid = os.environ.get('QL_CLIENT_ID') or CFG.get('ql_client_id') or ''
    csec = os.environ.get('QL_CLIENT_SECRET') or CFG.get('ql_client_secret') or ''
    return str(cid).strip(), str(csec).strip()


def get_ql_openapi_token(force=False):
    now = time.time()
    if not force and os.path.exists(QL_OPENAPI_CACHE):
        try:
            d = json.load(open(QL_OPENAPI_CACHE, encoding='utf-8'))
            if float(d.get('exp', 0)) - 300 > now and d.get('token'):
                return d['token']
        except Exception:
            pass
    cid, csec = get_ql_openapi_creds()
    if not (cid and csec):
        raise RuntimeError('未配置青龙 OpenAPI ql_client_id / ql_client_secret')
    qs = urllib.parse.urlencode({'client_id': cid, 'client_secret': csec})
    req = urllib.request.Request(QL_LOOPBACK + '/open/auth/token?' + qs, method='GET')
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=15) as r:
        res = json.loads(r.read().decode('utf-8'))
    d = (res.get('data') or {}) if isinstance(res, dict) else {}
    tok = d.get('token') or ''
    if not tok:
        raise RuntimeError('青龙 OpenAPI 获取 token 失败（请核对应用设置中的 Client ID/Secret）: %s' % str(res.get('message') if isinstance(res, dict) else res)[:120])
    raw_exp = d.get('expiration')
    try:
        exp = float(raw_exp)
        if exp <= 0:
            exp = now + 25 * 86400
        elif exp < now:
            exp = now + exp  # duration in seconds
    except Exception:
        exp = now + 25 * 86400
    try:
        atomic_write_json(QL_OPENAPI_CACHE, {'token': tok, 'exp': exp}, 0o600)
    except Exception:
        pass
    return tok


def ql_api(path, method='GET', body=None):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    cid, csec = get_ql_openapi_creds()
    use_open = bool(cid and csec)
    for attempt in range(2):
        if use_open:
            tok = get_ql_openapi_token(force=(attempt > 0))
            req_path = '/open/' + path[len('/api/'):] if path.startswith('/api/') else path
        else:
            tok = get_ql_admin_token(force=(attempt > 0))
            req_path = path
        data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
        req = urllib.request.Request(
            QL_LOOPBACK + req_path, data=data, method=method,
            headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'},
        )
        try:
            with op.open(req, timeout=15) as r:
                res = json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            txt = e.read().decode('utf-8', 'ignore')[:200]
            if e.code == 401 and attempt == 0:
                continue
            raise RuntimeError('青龙接口 HTTP %d: %s' % (e.code, txt))
        if isinstance(res, dict) and res.get('code') == 401 and attempt == 0:
            continue
        return res
    return {}


def ql_auth_mode():
    cid, csec = get_ql_openapi_creds()
    return 'openapi' if (cid and csec) else 'admin_login'


def parse_ck_pins(value):
    pins = []
    for line in str(value or '').splitlines():
        m = re.search(r'pt_pin=([^;\s]+)', line)
        if m:
            pins.append(urllib.parse.unquote(m.group(1)))
    return pins


def get_jd_cookie_envs():
    res = ql_api('/api/envs?searchValue=JD_COOKIE', 'GET')
    if isinstance(res, dict) and res.get('code') not in (None, 200):
        raise RuntimeError('读取青龙环境变量失败(code=%s): %s' % (res.get('code'), res.get('message') or ''))
    data = res.get('data') or []
    if isinstance(data, dict):
        data = data.get('data') or data.get('list') or []
    return [e for e in data if e.get('name') == 'JD_COOKIE']


def ql_cookie_overview():
    envs = get_jd_cookie_envs()
    items = []
    for e in envs:
        v = str(e.get('value') or '')
        lines = [ln for ln in v.splitlines() if ln.strip()]
        pins = parse_ck_pins(v)
        masked_lines = []
        for ln in lines:
            masked_lines.append(re.sub(r'(pt_key=)([A-Za-z0-9_\-]{6})[A-Za-z0-9_\-]*', r'\1\2****', ln))
        items.append({'id': e.get('id'), 'pins': pins, 'accounts': masked_lines, 'count': len(lines)})
    return {'ok': True, 'envs': items, 'ql_auth': ql_auth_mode()}


def apply_ql_env(ck, new_pin, mode, confirm_overwrite=False):
    if not ck or not new_pin:
        return {'ok': False, 'msg': '缺少有效 cookie'}
    envs = get_jd_cookie_envs()
    existing_pins = []
    for e in envs:
        existing_pins.extend(parse_ck_pins(e.get('value')))

    if mode == 'replace':
        other_pins = [p for p in existing_pins if p != new_pin]
        if other_pins and not confirm_overwrite:
            return {
                'ok': False, 'need_confirm': True, 'existing_pins': existing_pins,
                'msg': '青龙现有 JD_COOKIE 属于其他账号（%s）。如确认要覆盖，请勾选确认框后再点击。' % ', '.join(other_pins),
            }
        if not envs:
            res = ql_api('/api/envs', 'POST', [{'name': 'JD_COOKIE', 'value': ck, 'remarks': 'jdlogin_web'}])
            ok = res.get('code') == 200
            return {'ok': ok, 'msg': '已新建青龙 JD_COOKIE' if ok else ('新建失败: %s' % str(res)[:150])}
        target = None
        # Prefer replacing an entry with the same pin if multiple env entries exist
        for e in envs:
            if new_pin in parse_ck_pins(e.get('value')):
                target = e
                break
        if target is None:
            target = envs[0]
        body = {
            'id': int(target['id']),
            'name': 'JD_COOKIE',
            'value': ck,
            'remarks': target.get('remarks') if isinstance(target.get('remarks'), str) else 'jdlogin_web',
        }
        res = ql_api('/api/envs', 'PUT', body)
        ok = res.get('code') == 200
        return {
            'ok': ok,
            'msg': '已更新青龙环境变量 JD_COOKIE (id=%s)' % target.get('id') if ok else ('更新失败: %s' % str(res)[:150]),
            'ql_resp': {'code': res.get('code'), 'message': res.get('message')},
        }

    # default / mode == 'append': non-destructive multi-account merge (replace same pin line, append new pin)
    if not envs:
        res = ql_api('/api/envs', 'POST', [{'name': 'JD_COOKIE', 'value': ck, 'remarks': 'jdlogin_web'}])
        ok = res.get('code') == 200
        return {'ok': ok, 'msg': '已新建青龙 JD_COOKIE' if ok else ('新建失败: %s' % str(res)[:150])}

    # merge into first JD_COOKIE env (covers standard single JD_COOKIE setup)
    first = envs[0]
    lines = [ln.strip() for ln in str(first.get('value') or '').splitlines() if ln.strip()]
    replaced = False
    out_lines = []
    for ln in lines:
        m = re.search(r'pt_pin=([^;\s]+)', ln)
        pin = urllib.parse.unquote(m.group(1)) if m else ''
        if pin == new_pin and not replaced:
            out_lines.append(ck)
            replaced = True
        else:
            out_lines.append(ln)
    if not replaced:
        out_lines.append(ck)
    new_value = '\n'.join(out_lines)
    body = {
        'id': int(first['id']),
        'name': 'JD_COOKIE',
        'value': new_value,
        'remarks': first.get('remarks') if isinstance(first.get('remarks'), str) else 'jdlogin_web',
    }
    res = ql_api('/api/envs', 'PUT', body)
    ok = res.get('code') == 200
    return {
        'ok': ok,
        'msg': ('已追加/更新到青龙 JD_COOKIE（现共 %d 个账号，原有其他账号已保留）' % len(out_lines)) if ok else ('同步失败: %s' % str(res)[:150]),
    }


# ---------------------------------------------------------------- login tasks
TASKS = {}
TASKS_LOCK = threading.Lock()
JOB_SEM = threading.BoundedSemaphore(3)


def new_task_id():
    return secrets.token_urlsafe(16)


def add_log(t, msg):
    t.setdefault('logs', []).append({'ts': int(time.time()), 'msg': str(msg)[:200]})
    t['logs'] = t['logs'][-12:]
    t['msg'] = str(msg)[:200]
    t['updated_ts'] = time.time()


def task_public(t, include_images=True):
    now = time.time()
    out = {
        'task_id': t['task_id'],
        'phone_masked': (t['phone'][:3] + '****' + t['phone'][-4:]) if len(t['phone']) >= 7 else t['phone'],
        'state': t['state'],
        'msg': t.get('msg') or '',
        'logs': t.get('logs', [])[-8:],
        'cooldown': max(0, int(60 - (now - t.get('send_ts', 0)))),
        'has_vt': bool(t.get('vt')),
        'vt_age': int(now - t.get('vt_ts', 0)) if t.get('vt_ts') else None,
    }
    if include_images and t['state'] in ('need_manual', 'solving_manual') and t.get('b1'):
        out['b1'] = t['b1']
        out['b2'] = t.get('b2') or ''
        out['w'] = 275
        out['h'] = 170
    if t['state'] == 'done' and t.get('result'):
        r = t['result']
        out['result'] = {
            'pt_key': r.get('pt_key'),
            'pt_pin': r.get('pt_pin'),
            'ck': r.get('ck'),
            'refresh_time': r.get('refresh_time'),
            'expire_time': r.get('expire_time'),
            'islogin_check': t.get('islogin_check'),
            'saved_files': t.get('saved_files') or [],
            'expire_days': round((float(r.get('expire_time') or 0) - now) / 86400.0, 1) if r.get('expire_time') else None,
        }
    return out


def get_task(tid):
    with TASKS_LOCK:
        return TASKS.get(tid or '')


def save_success(t, res):
    if t.get('is_mock'):
        t['islogin_check'] = {'ok': True, 'islogin': 'MOCK'}
        t['saved_files'] = ['MOCK 模式：未写入任何真实 Cookie 文件或环境变量']
        return
    pin = res.get('pt_pin') or t['phone']
    safe_pin = re.sub(r'[^A-Za-z0-9_.@-]', '_', str(pin))[:64]
    ck = res['ck']
    meta = {
        'pt_key': res['pt_key'], 'pt_pin': pin, 'ck': ck,
        'refresh_time': res.get('refresh_time'), 'expire_time': res.get('expire_time'),
        'saved_at': int(time.time()),
    }
    saved = []
    ap = os.path.join(ACCOUNTS_DIR, safe_pin + '.json')
    atomic_write_json(ap, meta, 0o600)
    saved.append(ap)
    tp = os.path.join(ACCOUNTS_DIR, safe_pin + '.txt')
    atomic_write_text(tp, ck, 0o600)
    saved.append(tp)
    pub_mode = bool(t.get('public_mode', AUTH_DISABLED))
    if not pub_mode:
        lp = os.path.join(DATA_DIR, 'latest_cookie.json')
        atomic_write_json(lp, meta, 0o600)

    # Link to existing islogin checker cookie.json (never touches Qinglong JD_COOKIE; skipped in public no-auth mode)
    if (not pub_mode) and os.path.isdir(ISLOGIN_DIR):
        try:
            cf = os.path.join(ISLOGIN_DIR, 'cookie.json')
            if os.path.exists(cf):
                shutil_src = open(cf, 'rb').read()
                bak = os.path.join(BACKUP_DIR, 'islogin_cookie_%d.json' % int(time.time()))
                with open(bak, 'wb') as bf:
                    bf.write(shutil_src)
            atomic_write_json(cf, meta, 0o600)
            saved.append(cf)
            sf = os.path.join(ISLOGIN_DIR, 'state.json')
            if os.path.exists(sf):
                try:
                    st = json.load(open(sf, encoding='utf-8'))
                    st['last_check_ts'] = 0
                    atomic_write_json(sf, st, 0o644)
                except Exception:
                    pass
        except Exception as e:
            t.setdefault('save_warnings', []).append('islogin cookie.json 更新失败: %s' % str(e)[:100])

    if t.get('is_mock'):
        il = {'ok': True, 'islogin': 'MOCK'}
    else:
        try:
            from jd_sms_client import check_islogin
            il = check_islogin(ck, timeout=12)
        except Exception as e:
            il = {'ok': False, 'islogin': '', 'body': str(e)[:120]}
    t['islogin_check'] = il
    t['saved_files'] = saved


def run_captcha_job(tid, mode):
    from jd_sms_client import JDSmsClient
    t = get_task(tid)
    if not t:
        return
    acquired = JOB_SEM.acquire(timeout=20)
    if not acquired:
        with t['lock']:
            t['state'] = 'error'
            add_log(t, '服务器繁忙，请稍后重试')
        return
    try:
        with t['lock']:
            t['state'] = 'solving'
            add_log(t, '正在初始化登录会话（手机号 %s）…' % t['phone_masked'])
            client = t['client']
        client.init(t['phone'])
        with t['lock']:
            add_log(t, '初始化成功，准备图形验证…')
            if mode == 'manual':
                t['state'] = 'solving_manual'
                cap = client.get_captcha_pair(refresh=False)
                if not cap.get('ok'):
                    # try one draw/refresh
                    client.draw_captcha()
                    cap = client.captcha_pair()
                t['b1'] = (client.img or {}).get('b1') or ''
                t['b2'] = (client.img or {}).get('b2') or ''
                t['state'] = 'need_manual' if t['b1'] else 'error'
                add_log(t, '请在图片上点击与提示一致的图标' if t['b1'] else '获取图形验证失败，请重新开始')
                return

        def on_ev(m):
            with t['lock']:
                add_log(t, m)

        cap = client.solve_captcha_auto(max_attempts=4, on_event=on_ev)
        with t['lock']:
            if cap.get('ok') and client.vt:
                t['vt'] = client.vt
                t['vt_ts'] = time.time()
                t['b1'] = ''
                t['b2'] = ''
                t['state'] = 'verified'
                add_log(t, '图形验证已自动通过！现在可以点击“发送短信验证码”。')
            else:
                t['b1'] = cap.get('b1') or (client.img or {}).get('b1') or ''
                t['b2'] = cap.get('b2') or (client.img or {}).get('b2') or ''
                t['state'] = 'need_manual' if t['b1'] else 'error'
                add_log(t, cap.get('msg') or '请在图片上手动点击验证')
    except Exception as e:
        with t['lock']:
            t['state'] = 'error'
            add_log(t, '处理异常: %s' % str(e)[:160])
    finally:
        JOB_SEM.release()


# ---------------------------------------------------------------- Mock mode for local UI/API testing only
class _MockClient:
    def __init__(self):
        self.vt = ''
        self.img = {}
        self.st = 'st'
        self.fp = 'fp'
        self.tp = 2

    def init(self, phone):
        return {'err_code': 0, 'has_salt': True, 'has_wx_token': True, 'jcap_sid_len': 91}

    def solve_captcha_auto(self, max_attempts=4, on_event=None):
        if on_event:
            on_event('MOCK: 模拟自动识别通过')
        self.vt = 'MOCK_VT'
        return {'ok': True, 'attempts': 1}

    def _fake_imgs(self):
        import base64
        b1svg = '<svg xmlns="http://www.w3.org/2000/svg" width="275" height="170"><rect width="275" height="170" fill="#eef2ff"/><circle cx="150" cy="80" r="28" fill="#e1251b"/></svg>'
        b2svg = '<svg xmlns="http://www.w3.org/2000/svg" width="108" height="36"><rect width="108" height="36" fill="#fff"/><circle cx="54" cy="18" r="12" fill="#e1251b"/></svg>'
        return ('data:image/svg+xml;base64,' + base64.b64encode(b1svg.encode()).decode(),
                'data:image/svg+xml;base64,' + base64.b64encode(b2svg.encode()).decode())

    def get_captcha_pair(self, refresh=False):
        b1, b2 = self._fake_imgs()
        self.img = {'b1': b1, 'b2': b2}
        return {'ok': True, 'tp': 2, 'b1': b1, 'b2': b2}

    def draw_captcha(self):
        self.get_captcha_pair()

    def captcha_pair(self):
        return {'tp': 2, 'b1': self.img.get('b1', ''), 'b2': self.img.get('b2', '')}

    def verify_xy(self, x, y):
        if int(x) > 50:
            self.vt = 'MOCK_VT'
            return {'ok': True, 'x': x, 'y': y}
        b1, b2 = self._fake_imgs()
        self.img = {'b1': b1, 'b2': b2}
        return {'ok': False, 'code': 1, 'msg': 'MOCK 未点对'}

    def refresh_captcha(self, min_interval=1.2):
        pass

    def send_login_code(self, phone, country_code='86'):
        return {'err_code': 0, 'err_msg': 'MOCK 未发送真实短信'}

    def dophonelogin(self, phone=None, auth_code='', country_code='86'):
        return {
            'err_code': 0, 'err_msg': 'MOCK', 'pt_key': 'MOCK_PT_KEY_' + secrets.token_hex(24),
            'pt_pin': 'mock_pin_' + str(phone)[-4:], 'ck': '',
            'refresh_time': int(time.time()), 'expire_time': int(time.time()) + 180 * 86400,
        }


def _make_client():
    if os.environ.get('JDLOGIN_MOCK') == '1':
        return _MockClient(), True
    from jd_sms_client import JDSmsClient
    return JDSmsClient(jdcrypto_js=CFG.get('jdcrypto_js') or os.environ.get('JDCRYPTO_JS') or ''), False


# ---------------------------------------------------------------- HTTP handler
INDEX_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>京东短信登录 - 纯协议版</title>
<style>
:root{--bg:#f4f6fa;--card:#fff;--line:#e5e9f0;--text:#1f2937;--muted:#6b7280;--brand:#e1251b;--brand2:#c81623;--green:#16a34a;--blue:#2563eb}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;line-height:1.55}
.wrap{max-width:680px;margin:24px auto;padding:0 14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin-bottom:16px;box-shadow:0 2px 10px rgba(15,23,42,.04)}
h1{font-size:21px;margin:0 0 4px}
h2{font-size:16px;margin:0 0 12px;display:flex;align-items:center;gap:8px}
.step{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:50%;background:var(--brand);color:#fff;font-size:12px}
.sub{color:var(--muted);font-size:13px;margin-bottom:12px}
label{display:block;font-size:13px;color:#374151;margin-bottom:6px;font-weight:600}
input[type=text],input[type=password],input[type=tel],input[type=number]{width:100%;padding:11px 12px;border:1px solid #d1d5db;border-radius:9px;font-size:16px;outline:none;background:#fff}
input:focus{border-color:var(--brand)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.row>*{flex:1}
button{cursor:pointer;border:none;border-radius:9px;padding:11px 16px;font-size:14px;font-weight:600;transition:opacity .15s}
button:disabled{opacity:.45;cursor:not-allowed}
.btn-brand{background:var(--brand);color:#fff}
.btn-dark{background:#1f2937;color:#fff}
.btn-light{background:#f3f4f6;color:#111827;border:1px solid #e5e7eb}
.btn-green{background:var(--green);color:#fff}
.btn-sm{padding:6px 10px;font-size:12px;border-radius:7px}
.alert{padding:10px 12px;border-radius:9px;font-size:13px;margin:10px 0;display:none;white-space:pre-wrap}
.alert.show{display:block}
.alert-info{background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe}
.alert-ok{background:#f0fdf4;color:#15803d;border:1px solid #bbf7d0}
.alert-err{background:#fef2f2;color:#b91c1c;border:1px solid #fecaca}
.logs{background:#0f172a;color:#cbd5e1;font-size:12px;border-radius:9px;padding:10px 12px;margin-top:12px;max-height:180px;overflow:auto;font-family:ui-monospace,monospace;display:none}
.logs div{margin:2px 0}
.badge{display:inline-block;padding:3px 9px;border-radius:99px;font-size:12px;font-weight:600;background:#f3f4f6;color:#374151}
.badge-ok{background:#dcfce7;color:#166534}
.badge-warn{background:#fef9c3;color:#854d0e}
.tip-wrap{margin:8px 0}
.tip-wrap img{max-width:100%;height:40px;image-rendering:auto;border-radius:4px;border:1px solid var(--line)}
.b1-box{position:relative;width:100%;max-width:550px;aspect-ratio:275/170;border-radius:10px;overflow:hidden;border:1px solid #d1d5db;background:#f9fafb;user-select:none;touch-action:manipulation}
.b1-box img{width:100%;height:100%;display:block;pointer-events:none}
.marker{position:absolute;width:26px;height:26px;margin-left:-13px;margin-top:-13px;border:2px solid #ef4444;border-radius:50%;box-shadow:0 0 0 2px rgba(255,255,255,.85);pointer-events:none}
textarea{width:100%;border:1px solid #d1d5db;border-radius:9px;padding:10px;font-size:13px;font-family:ui-monospace,monospace;resize:vertical;background:#fafafa}
.meta{font-size:13px;color:#4b5563;margin:6px 0}
.hidden{display:none!important}
.muted{color:var(--muted);font-size:12px}
hr{border:none;border-top:1px solid var(--line);margin:16px 0}
.chk{display:flex;align-items:center;gap:8px;font-weight:400;font-size:13px;color:#b91c1c;margin:8px 0}
.chk input{width:16px;height:16px}
</style>
</head>
<body>
<div class="wrap">
  <div class="card" id="authCard">
    <h1>京东短信登录</h1>
    <div class="sub">纯协议独立实现 · 服务端常驻 · 自动图形识别（支持手动点选）</div>
    <label>访问密码</label>
    <div class="row">
      <input type="password" id="passInput" placeholder="请输入访问密码" style="flex:3">
      <button class="btn-dark" style="flex:1" id="loginBtn" onclick="doAuth()">进入</button>
    </div>
    <div class="alert alert-err" id="authErr"></div>
    <div class="muted" style="margin-top:10px">密码保存在服务器 <code>config.json</code> 中，用于保护登录与 pt_key 查看接口。</div>
  </div>

  <div id="app" class="hidden">
    <div class="card">
      <h1>京东短信登录 <span class="muted" style="font-size:12px;font-weight:400">纯协议版</span></h1>
      <div class="sub">不依赖 Rabbit / 浏览器 / PyArmor · 登录服务 24 小时运行在 168 服务器上</div>

      <h2><span class="step">1</span> 输入手机号并获取图形验证</h2>
      <div class="row">
        <div style="flex:4">
          <input type="tel" id="phone" maxlength="15" placeholder="请输入京东手机号（11 位）" inputmode="numeric">
        </div>
        <div style="flex:1.4">
          <input type="text" id="cc" value="86" maxlength="4" title="国际区号" placeholder="区号86">
        </div>
      </div>
      <div class="row" style="margin-top:10px">
        <button class="btn-brand" id="startBtn" onclick="startLogin('auto')">开始登录（自动识别图形）</button>
        <button class="btn-light" id="manualBtn" onclick="startLogin('manual')" title="跳过自动识别，直接手动点击图标">手动点选模式</button>
      </div>
      <div class="alert alert-info" id="mainInfo"></div>
      <div class="alert alert-err" id="mainErr"></div>
      <div class="logs" id="logs"></div>
    </div>

    <div class="card hidden" id="capCard">
      <h2><span class="step">✓</span> 图形验证</h2>
      <div class="sub">请点击下方图片中与提示条一致的图标（点错会自动换新题，也可以点“换一张”）</div>
      <div class="tip-wrap"><div class="muted">提示图标：</div><img id="b2Img" alt="提示图标"></div>
      <div class="b1-box" id="b1Box" onclick="onCapClick(event)">
        <img id="b1Img" alt="验证图片">
        <div class="marker hidden" id="marker"></div>
      </div>
      <div class="row" style="margin-top:10px">
        <button class="btn-light" id="refBtn" onclick="refreshCap()">换一张</button>
        <button class="btn-light" id="autoRetryBtn" onclick="autoRetry()">再试一次自动识别</button>
      </div>
      <div class="alert alert-err" id="capErr"></div>
    </div>

    <div class="card" id="smsCard">
      <h2><span class="step">2</span> 接收并输入短信验证码</h2>
      <div class="sub" id="vtStatus">完成图形验证后即可发送短信验证码。发送短信完全由你点击触发。</div>
      <div class="row">
        <button class="btn-brand" id="sendBtn" disabled onclick="sendCode()">发送短信验证码</button>
      </div>
      <div class="row" style="margin-top:12px">
        <div style="flex:2"><input type="text" id="code" maxlength="8" inputmode="numeric" placeholder="6 位短信验证码"></div>
        <div style="flex:1.2"><button class="btn-green" id="loginSubmitBtn" onclick="doSmsLogin()" disabled>登录获取 pt_key</button></div>
      </div>
      <div class="alert alert-info" id="smsInfo"></div>
      <div class="alert alert-err" id="smsErr"></div>
    </div>

    <div class="card hidden" id="resCard">
      <h2>登录成功 · pt_key 获取完成</h2>
      <div class="alert alert-ok show" id="resBanner"></div>
      <div class="meta" id="resMeta"></div>
      <label>pt_pin（账号标识）</label>
      <div class="row"><input type="text" id="rPin" readonly><button class="btn-light" style="flex:0 0 90px" onclick="copyId('rPin')">复制</button></div>
      <label style="margin-top:10px">pt_key（敏感凭证，请妥善保管）</label>
      <div class="row">
        <input type="password" id="rKey" readonly>
        <button class="btn-light" style="flex:0 0 76px" onclick="toggleKey(this)">显示</button>
        <button class="btn-light" style="flex:0 0 76px" onclick="copyId('rKey')">复制</button>
      </div>
      <label style="margin-top:10px">完整 Cookie（青龙 JD_COOKIE 格式）</label>
      <textarea id="rCk" rows="2" readonly></textarea>
      <div class="row" style="margin-top:8px">
        <button class="btn-dark" onclick="copyId('rCk')">复制完整 Cookie</button>
      </div>

      <div id="qlSyncSection">
        <hr>
        <h2>同步到青龙环境变量（默认不自动改动）</h2>
        <div class="sub" id="qlEnvInfo">正在读取青龙当前 JD_COOKIE 信息…</div>
        <div class="row">
          <button class="btn-green" id="qlAppendBtn" onclick="applyQl('append')">追加/更新到 JD_COOKIE（保留其他账号）</button>
        </div>
        <div style="margin-top:14px" class="muted">如果你希望只用当前账号替换整个 JD_COOKIE（会影响其他账号农场任务）：</div>
        <label class="chk"><input type="checkbox" id="overwriteChk"> 我已知晓风险，确认覆盖青龙现有其他账号的 JD_COOKIE</label>
        <button class="btn-light" id="qlReplaceBtn" onclick="applyQl('replace')">覆盖整个 JD_COOKIE</button>
        <div class="alert alert-err" id="qlErr"></div>
        <div class="alert alert-ok" id="qlOk"></div>
      </div>
    </div>
  </div>
</div>
<script>
var BASE = (location.pathname.indexOf('/jdlogin') === 0) ? '/jdlogin/' : '/';
var AUTH_DISABLED = __AUTH_DISABLED__;
var TOKEN = localStorage.getItem('jdlogin_token') || '';
var TASK_ID = '';
var STATE = '';
var POLL_TIMER = null;
var CD_TIMER = null;

function show(id, on){ document.getElementById(id).classList.toggle('hidden', !on); }
function showAlert(id, msg, kind){
  var el = document.getElementById(id);
  if(!el) return;
  el.className = 'alert' + (kind ? ' alert-' + kind : '') + (msg ? ' show' : '');
  el.textContent = msg || '';
}
function api(path, body, method){
  var opt = {
    method: method || 'POST',
    headers: {'Content-Type': 'application/json', 'X-Auth-Token': TOKEN},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  };
  return fetch(BASE + path, opt).then(function(r){
    if(r.status === 401){
      show('authCard', true); show('app', false);
      showAlert('authErr', '登录状态已失效，请重新输入访问密码', 'err');
      throw new Error('unauthorized');
    }
    return r.json();
  });
}

function doAuth(){
  var p = document.getElementById('passInput').value;
  showAlert('authErr', '');
  api('api/auth', {password: p}).then(function(d){
    if(d && d.ok){
      TOKEN = d.token;
      localStorage.setItem('jdlogin_token', TOKEN);
      show('authCard', false); show('app', true);
    } else {
      showAlert('authErr', (d && d.msg) || '密码错误', 'err');
    }
  }).catch(function(e){ if(e.message !== 'unauthorized') showAlert('authErr', '网络错误: ' + e.message, 'err'); });
}
document.getElementById('passInput').addEventListener('keydown', function(e){ if(e.key === 'Enter') doAuth(); });

function renderStatus(d){
  STATE = d.state;
  showAlert('mainInfo', '', '');
  showAlert('mainErr', '');
  if(d.state === 'solving' || d.state === 'solving_manual'){
    showAlert('mainInfo', d.msg || '正在处理图形验证，请稍候…', 'info');
  } else if(d.state === 'need_manual'){
    showAlert('mainInfo', d.msg || '请在下方图片上手动点选验证', 'info');
  } else if(d.state === 'verified'){
    showAlert('mainInfo', d.msg || '图形验证已通过，请点击“发送短信验证码”', 'ok');
  } else if(d.state === 'code_sent'){
    showAlert('mainInfo', d.msg || '短信已发送，请输入验证码登录', 'ok');
  } else if(d.state === 'error'){
    showAlert('mainErr', d.msg || '处理失败，请重试', 'err');
  } else if(d.state === 'done'){
    showAlert('mainInfo', '登录已完成', 'ok');
  }

  var lg = document.getElementById('logs');
  if(d.logs && d.logs.length){
    lg.style.display = 'block';
    lg.innerHTML = d.logs.map(function(x){ return '<div>' + escapeHtml(x.msg) + '</div>'; }).join('');
    lg.scrollTop = lg.scrollHeight;
  }

  if(d.state === 'need_manual' && d.b1){
    show('capCard', true);
    document.getElementById('b1Img').src = d.b1;
    if(d.b2) document.getElementById('b2Img').src = d.b2;
    document.getElementById('marker').classList.add('hidden');
  } else if(d.state === 'verified' || d.state === 'code_sent' || d.state === 'done'){
    show('capCard', false);
  }

  var canSend = (d.state === 'verified' || d.state === 'code_sent') && d.cooldown === 0 && !window._sending;
  document.getElementById('sendBtn').disabled = !canSend;
  document.getElementById('loginSubmitBtn').disabled = !(d.state === 'verified' || d.state === 'code_sent');
  document.getElementById('startBtn').disabled = (d.state === 'solving' || d.state === 'solving_manual');
  document.getElementById('manualBtn').disabled = (d.state === 'solving' || d.state === 'solving_manual');
  document.getElementById('sendBtn').textContent = d.cooldown > 0 ? ('重新发送（' + d.cooldown + 's）') : (d.state === 'code_sent' ? '重新发送短信验证码' : '发送短信验证码');

  if(d.state === 'done' && d.result){
    renderResult(d.result);
  }
}
function escapeHtml(s){ return String(s).replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }

function startLogin(mode){
  var phone = document.getElementById('phone').value.replace(/\s+/g, '');
  var cc = document.getElementById('cc').value.replace(/\D/g, '') || '86';
  if(cc === '86' && !/^1\d{10}$/.test(phone)){
    showAlert('mainErr', '请输入正确的 11 位大陆手机号', 'err'); return;
  }
  showAlert('mainErr', ''); showAlert('smsErr', ''); showAlert('smsInfo', '');
  show('resCard', false);
  document.getElementById('startBtn').disabled = true;
  api('api/start', {phone: phone, country_code: cc, mode: mode}).then(function(d){
    if(!d.ok){ showAlert('mainErr', d.msg || '启动失败', 'err'); document.getElementById('startBtn').disabled = false; return; }
    TASK_ID = d.task_id;
    startPolling();
  }).catch(function(e){ showAlert('mainErr', '请求失败: ' + e.message, 'err'); document.getElementById('startBtn').disabled = false; });
}

function startPolling(){
  if(POLL_TIMER) clearInterval(POLL_TIMER);
  poll();
  POLL_TIMER = setInterval(poll, 1200);
}
function poll(){
  if(!TASK_ID) return;
  api('api/status', {task_id: TASK_ID}).then(function(d){
    if(d && d.ok) renderStatus(d);
  }).catch(function(){});
}

function onCapClick(ev){
  if(!TASK_ID) return;
  var box = document.getElementById('b1Box');
  var rect = box.getBoundingClientRect();
  var rx = (ev.clientX - rect.left) / rect.width;
  var ry = (ev.clientY - rect.top) / rect.height;
  var x = Math.round(rx * 275), y = Math.round(ry * 170);
  var mk = document.getElementById('marker');
  mk.style.left = (rx * 100) + '%'; mk.style.top = (ry * 100) + '%';
  mk.classList.remove('hidden');
  document.getElementById('refBtn').disabled = true;
  api('api/manual_verify', {task_id: TASK_ID, x: x, y: y}).then(function(d){
    document.getElementById('refBtn').disabled = false;
    if(d.ok && d.task){
      renderStatus(d.task);
      if(!d.task.ok_verify && d.task.msg){ /* handled in msg */ }
    }
  }).catch(function(e){ document.getElementById('refBtn').disabled = false; showAlert('capErr', '验证请求失败: ' + e.message, 'err'); });
}

function refreshCap(){
  if(!TASK_ID) return;
  document.getElementById('refBtn').disabled = true;
  api('api/captcha_refresh', {task_id: TASK_ID}).then(function(d){
    document.getElementById('refBtn').disabled = false;
    if(d.task) renderStatus(d.task);
    if(d.msg && !d.ok) showAlert('capErr', d.msg, 'err');
  }).catch(function(e){ document.getElementById('refBtn').disabled = false; });
}

function autoRetry(){
  if(!TASK_ID) return;
  api('api/auto_captcha', {task_id: TASK_ID}).then(function(d){
    if(d.task) renderStatus(d.task);
  }).catch(function(){});
}

function sendCode(){
  if(!TASK_ID) return;
  var phoneMask = document.getElementById('phone').value;
  if(!confirm('确认向手机号 ' + phoneMask + ' 发送京东登录短信验证码？')) return;
  window._sending = true;
  document.getElementById('sendBtn').disabled = true;
  showAlert('smsErr', ''); showAlert('smsInfo', '正在请求发送短信…', 'info');
  api('api/send_code', {task_id: TASK_ID}).then(function(d){
    window._sending = false;
    if(d.ok){
      showAlert('smsInfo', d.msg || '短信发送请求成功，请查收短信后输入验证码', 'ok');
      document.getElementById('code').focus();
    } else {
      showAlert('smsErr', d.msg || '短信发送失败', 'err');
      if(d.need_captcha) showAlert('smsInfo', '请重新完成图形验证后再发送短信', 'info');
    }
    if(d.task) renderStatus(d.task);
  }).catch(function(e){
    window._sending = false;
    showAlert('smsErr', '请求异常: ' + e.message, 'err');
  });
}

function doSmsLogin(){
  var code = document.getElementById('code').value.replace(/\s+/g, '');
  if(!/^\d{4,8}$/.test(code)){ showAlert('smsErr', '请输入正确的短信验证码', 'err'); return; }
  if(!confirm('确认使用验证码 ' + code + ' 登录该手机号？')) return;
  document.getElementById('loginSubmitBtn').disabled = true;
  showAlert('smsErr', ''); showAlert('smsInfo', '正在登录并计算 H5ST，请稍候…', 'info');
  api('api/do_login', {task_id: TASK_ID, code: code}).then(function(d){
    if(d.task) renderStatus(d.task);
    if(d.ok && d.result){
      showAlert('smsInfo', '登录成功！pt_key 已生成并保存到服务器。', 'ok');
      renderResult(d.result);
    } else {
      showAlert('smsErr', d.msg || '登录未成功', 'err');
    }
    document.getElementById('loginSubmitBtn').disabled = false;
  }).catch(function(e){
    document.getElementById('loginSubmitBtn').disabled = false;
    showAlert('smsErr', '登录请求异常: ' + e.message, 'err');
  });
}

function renderResult(r){
  show('resCard', true);
  document.getElementById('rPin').value = r.pt_pin || '';
  document.getElementById('rKey').value = r.pt_key || '';
  document.getElementById('rCk').value = r.ck || '';
  var il = r.islogin_check || {};
  var ilTxt = il.ok ? ('islogin=1 有效 ✅') : ('islogin 检测返回: ' + JSON.stringify(il).slice(0, 120));
  document.getElementById('resBanner').textContent = '登录成功！账号 ' + (r.pt_pin || '') + ' · ' + ilTxt;
  var days = r.expire_days !== null && r.expire_days !== undefined ? (' · 预计有效期约 ' + r.expire_days + ' 天') : '';
  document.getElementById('resMeta').textContent = (AUTH_DISABLED ? 'Cookie 已生成（服务器 accounts/ 已留存备份），请复制上方「完整 Cookie」自行保存使用' : '已自动保存到服务器 accounts/ 目录并联动更新 islogin 定时检查（cookie.json）') + days;
  if(!AUTH_DISABLED){ loadQlInfo(); }
}

function loadQlInfo(){
  api('api/ql_env_info', {}).then(function(d){
    if(!d.ok){ document.getElementById('qlEnvInfo').textContent = '读取青龙环境变量失败（不影响 pt_key 复制和服务器保存）'; return; }
    var txt = (d.envs || []).map(function(e){
      return 'JD_COOKIE(id=' + e.id + '): ' + (e.pins.length ? e.pins.join(', ') : '空') + '（共 ' + e.count + ' 个账号）';
    }).join('；');
    document.getElementById('qlEnvInfo').textContent = '当前青龙 ' + (txt || '暂无 JD_COOKIE 环境变量') + '。仅在你点击上方按钮时才同步，绝不自动覆盖。';
  }).catch(function(){});
}

function applyQl(mode){
  showAlert('qlErr', ''); showAlert('qlOk', '');
  if(mode === 'replace'){
    var chk = document.getElementById('overwriteChk').checked;
    if(!confirm('确认要用当前登录账号覆盖整个 JD_COOKIE 吗？（推荐用上方绿色按钮“保留其他账号”）')) return;
    api('api/apply_ql_env', {task_id: TASK_ID, mode: 'replace', confirm_overwrite: chk}).then(function(d){
      if(d.ok) showAlert('qlOk', d.msg, 'ok');
      else showAlert('qlErr', d.msg, 'err');
      loadQlInfo();
    });
    return;
  }
  api('api/apply_ql_env', {task_id: TASK_ID, mode: mode}).then(function(d){
    if(d.ok) showAlert('qlOk', d.msg, 'ok');
    else showAlert('qlErr', d.msg, 'err');
    loadQlInfo();
  }).catch(function(e){ showAlert('qlErr', '同步异常: ' + e.message, 'err'); });
}

function toggleKey(btn){
  var el = document.getElementById('rKey');
  if(el.type === 'password'){ el.type = 'text'; btn.textContent = '隐藏'; }
  else { el.type = 'password'; btn.textContent = '显示'; }
}
function copyId(id){
  var el = document.getElementById(id);
  var v = el.value;
  if(navigator.clipboard && window.isSecureContext){
    navigator.clipboard.writeText(v).then(function(){ alert('已复制到剪贴板'); });
  } else {
    el.type === 'password' && (el.type = 'text');
    el.focus(); el.select();
    try { document.execCommand('copy'); alert('已复制到剪贴板'); } catch(e){ prompt('请手动复制以下内容：', v); }
  }
}

// Restore session on load
if(AUTH_DISABLED){
  show('authCard', false); show('app', true);
  var qlSec = document.getElementById('qlSyncSection');
  if(qlSec){ qlSec.style.display = 'none'; }
} else if(TOKEN){
  api('api/ping_auth', {}).then(function(d){
    if(d && d.ok){ show('authCard', false); show('app', true); }
  }).catch(function(){});
}
</script>
</body>
</html>
'''


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'JDLoginWeb/1.0'

    def log_message(self, fmt, *args):
        pass

    def _client_ip(self):
        ip = self.client_address[0] if self.client_address else ''
        # When behind loopback proxy, X-Forwarded-For is passed by Node's req.headers untouched
        xff = self.headers.get('X-Forwarded-For')
        if xff:
            return xff.split(',')[0].strip()[:64]
        return ip

    def _send(self, status, body_bytes, ctype='application/json; charset=utf-8', extra=None):
        try:
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body_bytes)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if ctype.startswith('text/html'):
                self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'")
            self.send_header('Connection', 'close')
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body_bytes)
        except Exception:
            pass
        finally:
            self.close_connection = True

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode('utf-8'))

    def _read_json(self):
        try:
            ln = int(self.headers.get('Content-Length') or 0)
        except Exception:
            ln = 0
        if ln > 65536:
            raise ValueError('request body too large')
        raw = self.rfile.read(ln) if ln > 0 else b'{}'
        return json.loads(raw.decode('utf-8') or '{}')

    def _public_mode(self):
        if PUBLIC_VIA_HEADER:
            return (self.headers.get('X-Jdsms-Public') or '').strip() == '1'
        return AUTH_DISABLED

    def _authed(self, body=None):
        if self._public_mode():
            return True
        tok = self.headers.get('X-Auth-Token') or ((body or {}).get('token') if isinstance(body, dict) else '') or ''
        return hmac.compare_digest(str(tok), AUTH_TOKEN)

    def do_GET(self):
        self.handle_any()

    def do_POST(self):
        self.handle_any()

    def do_OPTIONS(self):
        self._send(204, b'')

    def handle_any(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path != '/' and path.endswith('/'):
            path = path.rstrip('/')

        if self.command == 'GET' and path in ('/', '/index.html'):
            html = INDEX_HTML.replace('__AUTH_DISABLED__', 'true' if self._public_mode() else 'false')
            self._send(200, html.encode('utf-8'), 'text/html; charset=utf-8')
            return
        if path == '/api/ping':
            self._json({'ok': True})
            return

        try:
            body = self._read_json() if self.command == 'POST' else {}
        except Exception:
            self._json({'ok': False, 'msg': '无效的请求体'}, 400)
            return

        ip = self._client_ip()
        if path == '/api/auth':
            if self._public_mode():
                self._json({'ok': True, 'token': AUTH_TOKEN, 'auth_disabled': True})
                return
            if not hit_rate(('auth', ip), 15, 300):
                self._json({'ok': False, 'msg': '尝试次数过多，请 5 分钟后再试'}, 429)
                return
            pw = str((body or {}).get('password') or '')
            if hmac.compare_digest(pw, CFG['password']):
                self._json({'ok': True, 'token': AUTH_TOKEN})
            else:
                time.sleep(0.3)
                self._json({'ok': False, 'msg': '访问密码错误'}, 200)
            return

        if not self._authed(body):
            self._json({'ok': False, 'msg': '未授权访问'}, 401)
            return

        try:
            self.route_api(path, body, ip)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._json({'ok': False, 'msg': '服务器内部错误: %s' % str(e)[:150]}, 500)

    def route_api(self, path, body, ip):
        if path == '/api/ping_auth':
            self._json({'ok': True})
            return

        pub = self._public_mode()
        if pub and path in ('/api/ql_env_info', '/api/apply_ql_env'):
            self._json({'ok': False, 'msg': '免密公网模式已关闭青龙环境变量读写接口。请使用「复制完整 Cookie」手动添加到青龙环境变量（带密码模式仍可使用一键合并同步）。'}, 403)
            return

        if path == '/api/start':
            s_limit = 30 if pub else 15
            if not hit_rate(('start', ip), s_limit, 600):
                self._json({'ok': False, 'msg': '操作过于频繁，请稍后再试'}, 429)
                return
            phone = re.sub(r'\D', '', str(body.get('phone') or ''))
            cc = re.sub(r'\D', '', str(body.get('country_code') or '86')) or '86'
            mode = 'manual' if body.get('mode') == 'manual' else 'auto'
            if cc == '86' and not re.match(r'^1\d{10}$', phone):
                self._json({'ok': False, 'msg': '手机号格式不正确（应为 11 位大陆手机号）'})
                return
            if len(phone) < 5 or len(phone) > 15:
                self._json({'ok': False, 'msg': '手机号长度不正确'})
                return

            # Reuse existing active task for the same phone if already verified and recent
            tid = new_task_id()
            client, is_mock = _make_client()
            masked = phone[:3] + '****' + phone[-4:] if len(phone) >= 7 else phone
            t = {
                'task_id': tid, 'phone': phone, 'country_code': cc, 'phone_masked': masked,
                'client': client, 'is_mock': is_mock, 'state': 'solving', 'msg': '正在初始化…',
                'logs': [], 'b1': '', 'b2': '', 'vt': '', 'vt_ts': 0, 'send_ts': 0,
                'created_ts': time.time(), 'updated_ts': time.time(), 'lock': threading.RLock(),
                'verify_count': 0, 'public_mode': pub,
            }
            with TASKS_LOCK:
                TASKS[tid] = t
            th = threading.Thread(target=run_captcha_job, args=(tid, mode), daemon=True)
            th.start()
            self._json({'ok': True, 'task_id': tid})
            return

        tid = body.get('task_id') or ''
        t = get_task(tid)
        if path in ('/api/status', '/api/manual_verify', '/api/captcha_refresh', '/api/auto_captcha', '/api/send_code', '/api/do_login', '/api/apply_ql_env'):
            if not t or bool(t.get('public_mode', AUTH_DISABLED)) != pub:
                self._json({'ok': False, 'msg': '登录会话不存在或已过期，请重新开始'})
                return

        if path == '/api/status':
            self._json(dict(task_public(t), ok=True))
            return

        if path == '/api/manual_verify':
            if not hit_rate(('mverify', tid), 40, 900):
                self._json({'ok': False, 'msg': '点选次数过多，请稍后重新开始'}, 429)
                return
            x = body.get('x')
            y = body.get('y')
            if x is None or y is None:
                self._json({'ok': False, 'msg': '缺少坐标'})
                return
            with t['lock']:
                if t['state'] == 'verified':
                    self._json({'ok': True, 'task': task_public(t), 'ok_verify': True})
                    return
                if t['state'] not in ('need_manual', 'error'):
                    self._json({'ok': False, 'msg': '当前状态不可手动验证，请稍候'})
                    return
                t['state'] = 'need_manual'
                vr = t['client'].verify_xy(x, y)
                if vr.get('ok') and t['client'].vt:
                    t['vt'] = t['client'].vt
                    t['vt_ts'] = time.time()
                    t['b1'] = ''
                    t['b2'] = ''
                    t['state'] = 'verified'
                    add_log(t, '手动点选验证通过！请点击“发送短信验证码”。')
                    self._json({'ok': True, 'ok_verify': True, 'task': task_public(t)})
                    return
                add_log(t, '点选未通过（%s），已准备新图，请再试一次' % (vr.get('msg') or vr.get('code')))
                cap = t['client'].get_captcha_pair(refresh=True)
                t['b1'] = cap.get('b1') or (t['client'].img or {}).get('b1') or ''
                t['b2'] = cap.get('b2') or (t['client'].img or {}).get('b2') or ''
                if not t['b1']:
                    t['b1'] = t['b1']
                t['state'] = 'need_manual'
                self._json({
                    'ok': True, 'ok_verify': False,
                    'msg': vr.get('msg') or '未点对，请重试',
                    'task': dict(task_public(t), b1=t['b1'], b2=t['b2'], w=275, h=170),
                })
            return

        if path == '/api/captcha_refresh':
            with t['lock']:
                try:
                    cap = t['client'].get_captcha_pair(refresh=True)
                    t['b1'] = cap.get('b1') or ''
                    t['b2'] = cap.get('b2') or ''
                    t['state'] = 'need_manual' if t['b1'] else 'error'
                    self._json({'ok': bool(t['b1']), 'msg': cap.get('msg') or '', 'task': dict(task_public(t), b1=t['b1'], b2=t['b2'], w=275, h=170)})
                except Exception as e:
                    self._json({'ok': False, 'msg': '换图失败: %s' % str(e)[:100], 'task': task_public(t)})
            return

        if path == '/api/auto_captcha':
            with t['lock']:
                if t['state'] == 'solving':
                    self._json({'ok': True, 'task': task_public(t)})
                    return
                t['state'] = 'solving'

            def _re_auto():
                t['client'].img = t['client'].img or {}
                # run auto solve on existing session (reuse sid/fp if still valid; re-init on failure)
                ok_cap = False
                try:
                    cap = t['client'].solve_captcha_auto(max_attempts=4, on_event=lambda m: add_log(t, m))
                    ok_cap = bool(cap.get('ok') and t['client'].vt)
                except Exception as e:
                    add_log(t, '自动识别异常: %s' % str(e)[:80])
                    cap = {}
                with t['lock']:
                    if ok_cap:
                        t['vt'] = t['client'].vt
                        t['vt_ts'] = time.time()
                        t['b1'] = ''
                        t['b2'] = ''
                        t['state'] = 'verified'
                        add_log(t, '自动识别已通过！')
                    else:
                        # sid may be stale after many failures: re-init cleanly
                        try:
                            t['client'].init(t['phone'])
                            cap2 = t['client'].solve_captcha_auto(max_attempts=3, on_event=lambda m: add_log(t, m))
                            if cap2.get('ok') and t['client'].vt:
                                t['vt'] = t['client'].vt
                                t['vt_ts'] = time.time()
                                t['b1'] = ''
                                t['b2'] = ''
                                t['state'] = 'verified'
                                add_log(t, '重新初始化后自动识别通过！')
                                return
                            t['b1'] = cap2.get('b1') or ''
                            t['b2'] = cap2.get('b2') or ''
                        except Exception:
                            t['b1'] = cap.get('b1') or ''
                            t['b2'] = cap.get('b2') or ''
                        t['state'] = 'need_manual' if t['b1'] else 'error'
                        add_log(t, '自动识别未通过，请手动点击图标')

            threading.Thread(target=_re_auto, daemon=True).start()
            self._json({'ok': True, 'task': dict(task_public(t), state='solving', msg='正在自动识别…')})
            return

        if path == '/api/send_code':
            sc_limit = 20 if pub else 10
            if not hit_rate(('sendcode', ip), sc_limit, 3600):
                self._json({'ok': False, 'msg': '发送请求过于频繁，请 1 小时后再试'}, 429)
                return
            with t['lock']:
                if t['state'] not in ('verified', 'code_sent') or not t.get('vt'):
                    self._json({'ok': False, 'need_captcha': True, 'msg': '请先完成图形验证', 'task': task_public(t)})
                    return
                if time.time() - float(t.get('vt_ts') or 0) > 480:
                    t['state'] = 'need_manual'
                    self._json({'ok': False, 'need_captcha': True, 'msg': '图形验证凭证已过期，请重新验证', 'task': task_public(t)})
                    return
                ok_s, wait_s, why = phone_sms_allowed(t['phone'])
                if not ok_s:
                    self._json({'ok': False, 'msg': why, 'wait': wait_s, 'task': task_public(t)})
                    return
                if pub:
                    try:
                        g_limit = int(CFG.get('global_send_per_hour') or 0)
                    except Exception:
                        g_limit = 0
                    if g_limit > 0 and not hit_rate('sms_global_noauth', g_limit, 3600):
                        self._json({'ok': False, 'msg': '全站短信发送已达小时上限（%d 条/小时），请稍后再试' % g_limit, 'task': task_public(t)})
                        return
                add_log(t, '正在向手机号发送短信验证码…')
                try:
                    d = t['client'].send_login_code(t['phone'], t.get('country_code') or '86')
                except Exception as e:
                    add_log(t, '发短信接口异常: %s' % str(e)[:100])
                    self._json({'ok': False, 'msg': '短信接口异常: %s' % str(e)[:120], 'task': task_public(t)})
                    return
                ec = d.get('err_code')
                emsg = d.get('err_msg') or d.get('msg') or ''
                t['last_send_resp'] = {'err_code': ec, 'err_msg': emsg, 'ts': int(time.time())}
                if ec == 0:
                    t['send_ts'] = time.time()
                    t['state'] = 'code_sent'
                    record_phone_send(t['phone'])
                    add_log(t, '短信验证码发送成功（err_code=0），请查收短信。')
                    self._json({'ok': True, 'msg': '验证码已发送！请查收短信并输入下方 6 位验证码（60 秒内不可重发）', 'raw': d, 'task': task_public(t)})
                else:
                    # Captcha token rejected? Let user re-verify without dead-ending
                    low = (str(ec) + ' ' + str(emsg)).lower()
                    need_cap = any(k in low for k in ('captcha', 'verify', 'jcap', '验证')) or str(ec) in ('4030', '20011', '20013', '20100')
                    msg = '短信发送未成功：err_code=%s %s' % (ec, emsg)
                    if need_cap:
                        t['state'] = 'need_manual'
                        t['vt'] = ''
                        try:
                            cap = t['client'].get_captcha_pair(refresh=True)
                            t['b1'] = cap.get('b1') or ''
                            t['b2'] = cap.get('b2') or ''
                            t['state'] = 'need_manual' if t['b1'] else t['state']
                        except Exception:
                            pass
                    add_log(t, msg)
                    self._json({'ok': False, 'need_captcha': need_cap, 'msg': msg, 'raw': d, 'task': task_public(t)})
            return

        if path == '/api/do_login':
            if not hit_rate(('dologin', tid), 10, 900):
                self._json({'ok': False, 'msg': '登录尝试次数过多，请重新开始登录'}, 429)
                return
            code = re.sub(r'\D', '', str(body.get('code') or ''))
            if not (4 <= len(code) <= 8):
                self._json({'ok': False, 'msg': '请输入正确的短信验证码'})
                return
            with t['lock']:
                t['state'] = 'code_sent' if t['state'] != 'verified' else 'verified'
                add_log(t, '正在提交短信验证码登录（计算 sign 与 H5ST）…')
                try:
                    res = t['client'].dophonelogin(t['phone'], code, t.get('country_code') or '86')
                except Exception as e:
                    add_log(t, '登录请求异常: %s' % str(e)[:100])
                    self._json({'ok': False, 'msg': '登录异常: %s' % str(e)[:140], 'task': task_public(t)})
                    return
                if t.get('is_mock'):
                    res['ck'] = 'pt_key=%s;pt_pin=%s;' % (res['pt_key'], res['pt_pin'])
                if res.get('pt_key') and res.get('ck'):
                    try:
                        save_success(t, res)
                    except Exception as e:
                        t['save_warnings'] = ['保存文件异常: %s' % str(e)[:100]]
                    t['result'] = res
                    t['state'] = 'done'
                    add_log(t, '登录成功！pt_key 已获取并保存到服务器。')
                    self._json({'ok': True, 'result': task_public(t)['result'], 'task': task_public(t)})
                else:
                    t['state'] = 'code_sent'
                    msg = '登录未成功：err_code=%s %s' % (res.get('err_code'), res.get('err_msg') or res.get('raw'))
                    add_log(t, msg)
                    self._json({'ok': False, 'msg': msg, 'raw': res.get('raw'), 'task': task_public(t)})
            return

        if path == '/api/ql_env_info':
            try:
                self._json(ql_cookie_overview())
            except Exception as e:
                self._json({'ok': False, 'msg': str(e)[:200]})
            return

        if path == '/api/apply_ql_env':
            if t.get('is_mock'):
                self._json({'ok': False, 'msg': 'MOCK 模拟测试模式禁止写入真实青龙环境变量'})
                return
            r = t.get('result') or {}
            if not r.get('ck'):
                self._json({'ok': False, 'msg': '该任务尚未登录成功'})
                return
            try:
                out = apply_ql_env(r['ck'], r.get('pt_pin') or t['phone'], body.get('mode') or 'append', bool(body.get('confirm_overwrite')))
                self._json(out)
            except Exception as e:
                self._json({'ok': False, 'msg': '同步青龙环境变量异常: %s' % str(e)[:180]})
            return

        self._json({'ok': False, 'msg': 'Not Found'}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def cleanup_loop():
    while True:
        time.sleep(120)
        now = time.time()
        with TASKS_LOCK:
            for tid in list(TASKS.keys()):
                t = TASKS[tid]
                if now - float(t.get('updated_ts') or 0) > 1800:
                    TASKS.pop(tid, None)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default=os.environ.get('JDLOGIN_HOST', '127.0.0.1'))
    ap.add_argument('--port', type=int, default=int(os.environ.get('JDLOGIN_PORT', '18992')))
    args = ap.parse_args()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    srv = Server((args.host, args.port), Handler)
    print('JD login web service listening on http://%s:%d (root=%s, data=%s)' % (args.host, args.port, ROOT, DATA_DIR), flush=True)
    print('Config file: %s' % CONFIG_PATH, flush=True)
    if PUBLIC_VIA_HEADER:
        print('Auth mode: split by X-Jdsms-Public header (public=1 passwordless no-QL, otherwise password protected)', flush=True)
    elif AUTH_DISABLED:
        print('Auth mode: password-free public mode (Qinglong env APIs disabled)', flush=True)
    else:
        print('Access password: %s' % CFG.get('password'), flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()
