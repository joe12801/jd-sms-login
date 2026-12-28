"""Standalone pure-protocol JD wxapp SMS login client (no Rabbit / no PyArmor / no browser).

Pure protocol flow:
  1. stone eid_token (custom base64 alphabet, URL-quoted JSON)
  2. wxapplogin v2/login init -> salt, wx_token, phonelogin_jcap_sid, guid
  3. jcap wxapp fp / check / refresh / verify (tp=2 icon click) using pure-Python f() crypto
     - ct plaintext: rnd[len = ts % 19] + f"{len(sid):04d}" + sid + compact_json + str(ts)
     - tk plaintext: str(ts) + f"{len(sid):04d}" + sid + f"{len(st):04d}" + st + f"{len(t):06d}" + t + h_json + rnd[len = ts % 41]
     - ct and tk in the same request share the exact same ts (int(time.time()) * 1000)
     - using phonelogin_jcap_sid yields tp=2 (275x170 b1 + 108x36 b2 icon match puzzle)
     - icon matching via pure NumPy + Pillow (icon_detect.py)
  4. wxapplogin v2/sendlogincode -> sign = md5(f"{appid}{wxappid}{client_ver}{ts}{cc}{phone}3410{salt}")
  5. wxapplogin v2/dophonelogin -> same sign + H5ST 3.1 via open-source jdCrypto.js (node h5st_node.js)

Transport: curl_cffi (chrome131_android TLS fingerprint), explicit cookies per request.
"""
import base64
import hashlib
import json
import os
import random
import re
import string
import subprocess
import time
from urllib.parse import quote

import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYLIBS = os.path.join(_HERE, 'pylibs')
for _p in (_PYLIBS, _HERE):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from curl_cffi import requests as creq
from jcap_crypto import f_py

WXAPPID = 'wx73247c7819d61796'
PAPPID = 'wxefe655223916819e'
APPID = '3000'
CLIENT_VER = '2.0.2'
GSALT = 'sb2cwlYyaCSN1KUv5RHG3tmqxfEb8NKN'
RETURNURL = '/pages/login/web-view/web-view'
AGREEMENT = (
    '[{"tip":"用户协议","url":"/pages/login/wv-common/wv-common?h5_url=https%3A%2F%2Fstatic.jdl.com%2Fapp-static%2Findex.html%3Fsource%3Djdexp%23%2Fpolicy%3Ftype%3D1&noLogin=1"},'
    '{"tip":"隐私政策","url":"/pages/login/wv-common/wv-common?h5_url=https%3A%2F%2Fkd.jd.com%2Fexpress%2Fprotocol.html%3Ftype%3Dregister&noLogin=1"}]'
)
STK_DOPHONE = [
    'appid', 'auth_code', 'client_ver', 'country_code', 'pappid', 'phone',
    'returnurl', 'sign', 'ts', 'wx_token', 'wxappid',
]

LOGIN_BASE = 'https://wxapplogin.m.jd.com'
JCAP_BASE = LOGIN_BASE + '/jcap/cgi-bin/wxapp'
STONE_URL = (
    'https://we.jd.com/stone/1/'
    'L64RTJ562VJEYNEQN67XMUWSR4UFLOIQHJYZ3MWERRIKJGP24SDSBDS4I4AMVU24Y3Y7A4UPDICN2'
)
ISLOGIN_URL = 'https://plogin.m.jd.com/cgi-bin/ml/islogin'

STONE_ALPHA = '23IL<N01c7KvwZO56RSTAfghiFyzWJqVabGH4PQdopUrsCuX*xeBjkltDEmn89.-'
STD_ALPHA = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
_ALPHA_MAP = {STD_ALPHA[i]: STONE_ALPHA[i] for i in range(64)}

JCAP_REFERER = 'https://servicewechat.com/wx91d27dbf599dff74/748/page-frame.html'
LOGIN_REFERER = 'https://servicewechat.com/wx73247c7819d61796/813/page-frame.html'

H5ST_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/132.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI '
    'MiniProgramEnv/Windows WindowsWechat/WMPF WindowsWechat(0x63090a13) '
    'UnifiedPCWindowsWechat(0xf2541411) XWEB/16965'
)

DEFAULT_UA = (
    'Mozilla/5.0 (Linux; Android 14; Mi 10T Build/PKQ1151127.032; wv) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/134.0.6998.108 '
    'Mobile Safari/537.36 XWEB/1300473 MMWEBSDK/20241202 MMWEBID/5016 '
    'MicroMessenger/8.0.56.2800(0x28003833) WeChat/arm64 Weixin NetType/WIFI '
    'Language/zh_CN ABI/arm64 MiniProgramEnv/android'
)


def md5_hex(s):
    return hashlib.md5(s.encode('utf-8')).hexdigest()


def rand_str(n):
    return ''.join(random.choices(string.ascii_lowercase + string.digits, k=n))


def calc_sign(ts, country_code=None, phone=None, salt=''):
    base = f'{APPID}{WXAPPID}{CLIENT_VER}{int(ts)}'
    if country_code is None:
        return md5_hex(f'{base}345{GSALT}')
    return md5_hex(f'{base}{country_code}{phone}3410{salt or ""}')


def stone_encode(obj):
    js = json.dumps(obj, separators=(',', ':'), ensure_ascii=False)
    q = quote(js, safe='/')
    b64 = base64.b64encode(q.encode('utf-8')).decode().rstrip('=')
    return ''.join(_ALPHA_MAP[c] for c in b64 if c in _ALPHA_MAP) + '/'


def build_ct(sid, capfp, ts):
    rnd = rand_str(ts % 19)
    obj = {
        'account': '', 'ccode': '', 'pr': 1.5, 'scr': '414x780,414x716',
        'pt': 'windows', 'lan': 'zh_CN', 'cpu': '', 'dnm': 'microsoft',
        'dbn': 'microsoft', 'dmd': 'microsoft', 'anm': WXAPPID, 'avs': '4.143.3',
        'os': 'Windows', 'osv': 'Unknown', 'capfp': capfp if capfp else {},
        'mem': 65368, 'sdv': '2.0.2',
    }
    plain = f'{rnd}{len(sid):04d}{sid}' + json.dumps(obj, separators=(',', ':'), ensure_ascii=False) + str(ts)
    return f_py(plain)


def build_tk(sid, st, ts, t='', h_json='{}'):
    tail = rand_str(ts % 41)
    plain = f'{ts}{len(sid):04d}{sid}{len(st):04d}{st}{len(t):06d}{t}{h_json}{tail}'
    return f_py(plain)


def build_se(st, sid):
    nonce = ''.join(random.choices(string.ascii_lowercase, k=16))
    return f_py(json.dumps({'nonce': nonce, 'token': st, 'sid': sid}, separators=(',', ':'), ensure_ascii=False))


def _parse_img(d):
    im = d.get('img')
    if isinstance(im, str) and im:
        try:
            im = json.loads(im)
        except Exception:
            im = {}
    return im if isinstance(im, dict) else {}


class JDSmsClient:
    def __init__(self, jdcrypto_js=None, h5st_script=None, ua=None, timeout=10):
        self.sess = creq.Session()
        self.ua = ua or DEFAULT_UA
        self.timeout = timeout
        self.jdcrypto_js = jdcrypto_js or os.environ.get('JDCRYPTO_JS') or ''
        self.h5st_script = h5st_script or os.path.join(_HERE, 'h5st_node.js')

        self.cookies = {
            'guid': hashlib.sha256(os.urandom(32)).hexdigest(),
            'pt_pin': '',
            'pt_key': '',
            'pt_token': '',
        }
        self.guid = self.cookies['guid']
        self.eid_token = ''
        self.eid_ts = 0.0
        self.salt = ''
        self.wx_token = ''
        self.jcap_sid = ''          # phonelogin_jcap_sid
        self.login_jcap_sid = ''
        self.st = ''
        self.fp = ''
        self.tp = 0
        self.img = {}
        self.vt = ''
        self.phone = ''
        self.last_refresh_ts = 0.0

    # ---------- headers / transport ----------
    def _login_headers(self):
        return {
            'user-agent': self.ua,
            'Referer': LOGIN_REFERER,
            'Host': 'wxapplogin.m.jd.com',
            'Content-Type': 'application/x-www-form-urlencoded',
        }

    def _login_common_headers(self):
        return {
            'content-type': 'application/x-www-form-urlencoded',
            'referer': LOGIN_REFERER,
            'user-agent': self.ua,
        }

    def _jcap_headers(self):
        return {
            'content-type': 'application/x-www-form-urlencoded;charset=UTF-8',
            'referer': JCAP_REFERER,
            'user-agent': self.ua,
        }

    def _jcap_post(self, path, data_str):
        r = self.sess.post(
            JCAP_BASE + '/' + path.lstrip('/'),
            data=data_str,
            headers=self._jcap_headers(),
            cookies=self.cookies,
            timeout=7,
            allow_redirects=True,
            params=None,
            proxies=None,
            impersonate='chrome131_android',
        )
        return r.json()

    # ---------- eid_token & init ----------
    def get_eid_token(self, force=False):
        now = time.time()
        if not force and self.eid_token and now - self.eid_ts < 480:
            return self.eid_token
        now_ms = int(now * 1000)
        sp = {
            'sv': '1.0.3.4', 'clist': now_ms - 364, 'vlv': '3.13.2', 've': '4.1.4.17',
            'fs': 15, 'la': 'zh_CN', 'br': 'microsoft', 'mo': 'microsoft', 'pr': 1.5,
            'pl': 'windows', 'sh': 736, 'sw': 414, 'sbh': 20, 'sy': 'Windows Unknown x64',
            'wh': 672, 'ww': 414, 'bl': -1, 'hh': 1, 'sbr': 0.5, 'vid': WXAPPID,
            'nt': 'wifi', 'bk': 'bce044c839bb9eb811aad5af18a629e199da4e13', 'cliet': now_ms,
        }
        sr = self.sess.post(
            STONE_URL,
            data=stone_encode(sp).encode('utf-8'),
            headers=self._login_common_headers(),
            impersonate='chrome131_android',
            proxies=None,
            timeout=self.timeout,
        )
        d = sr.json()
        if d.get('code') != 0 or not (d.get('data') or {}).get('tk'):
            raise RuntimeError(f'stone eid_token failed: {str(d)[:200]}')
        self.eid_token = d['data']['tk']
        self.eid_ts = now
        return self.eid_token

    def init(self, phone):
        self.phone = str(phone)
        self.get_eid_token()
        ts_sec = int(time.time())
        sign = calc_sign(ts_sec)
        idata = (
            f'eid_token={self.eid_token}&returnurl={RETURNURL}&wxappid={WXAPPID}'
            f'&pappid={PAPPID}&appid={APPID}&client_ver={CLIENT_VER}&ts={ts_sec}&sign={sign}'
        )
        ir = self.sess.post(
            LOGIN_BASE + '/cgi-bin/v2/login',
            data=idata,
            cookies=self.cookies,
            headers=self._login_common_headers(),
            impersonate='chrome131_android',
            proxies=None,
            timeout=self.timeout,
        )
        d = ir.json()
        if d.get('err_code') != 0:
            raise RuntimeError(f"init failed: err_code={d.get('err_code')} err_msg={d.get('err_msg') or d.get('msg')} raw={ir.text[:240]}")
        # IMPORTANT: keep cookies['guid'] identical to the one sent in init;
        # overwriting it with init's returned guid breaks subsequent jcap fp binding.
        self.init_resp_guid = d.get('guid') or ''
        self.salt = d.get('salt') or ''
        self.wx_token = d.get('wx_token') or ''
        self.login_jcap_sid = d.get('login_jcap_sid') or ''
        self.jcap_sid = d.get('phonelogin_jcap_sid') or self.login_jcap_sid
        if not self.jcap_sid:
            raise RuntimeError('init response missing phonelogin_jcap_sid / login_jcap_sid')
        self.st = ''
        self.fp = ''
        self.tp = 0
        self.img = {}
        self.vt = ''
        return {
            'err_code': d.get('err_code'),
            'phonelogin_need_captcha': d.get('phonelogin_need_captcha'),
            'has_salt': bool(self.salt),
            'has_wx_token': bool(self.wx_token),
            'jcap_sid_len': len(self.jcap_sid),
        }

    # ---------- jcap captcha ----------
    def req_fp(self):
        sid = self.jcap_sid
        ts = int(time.time()) * 1000
        ct = build_ct(sid, {}, ts)
        d = self._jcap_post('fp', f'si={sid}&ct={ct}&version=2&lang=1&client=wxapp')
        if d.get('st'):
            self.st = d['st']
        if d.get('fp'):
            self.fp = d['fp']
            self.cookies['jcap_dvzw_fp'] = self.fp
        self.tp = d.get('tp') or 0
        return d

    def draw_captcha(self):
        sid = self.jcap_sid
        ts = int(time.time()) * 1000
        tk = build_tk(sid, self.st or '', ts)
        ct = build_ct(sid, self.fp or '', ts)
        d = self._jcap_post('check', f'si={sid}&lang=1&tk={tk}&ct={ct}&version=2&client=wxapp')
        if d.get('st'):
            self.st = d['st']
        self.tp = d.get('tp') or 0
        im = _parse_img(d)
        if im:
            self.img = im
        self.last_refresh_ts = time.time()
        return d

    def refresh_captcha(self, min_interval=1.15):
        wait = min_interval - (time.time() - self.last_refresh_ts)
        if wait > 0:
            time.sleep(wait)
        sid = self.jcap_sid
        se = build_se(self.st or '', sid)
        d = self._jcap_post('refresh', f'si={sid}&version=1&se={se}&lang=1&client=wxapp&type=0')
        self.last_refresh_ts = time.time()
        if d.get('st'):
            self.st = d['st']
        self.tp = d.get('tp') or 0
        im = _parse_img(d)
        if im:
            self.img = im
        return d

    def captcha_pair(self):
        return {
            'tp': self.tp,
            'b1': (self.img or {}).get('b1') or '',
            'b2': (self.img or {}).get('b2') or '',
            'w': 275,
            'h': 170,
        }

    def ensure_tp2(self, max_try=5):
        if not self.st or not self.fp:
            self.req_fp()
        for _ in range(max_try):
            if self.tp == 2 and self.img.get('b1') and self.img.get('b2'):
                return True
            try:
                self.draw_captcha()
            except Exception:
                pass
            if self.tp == 2 and self.img.get('b1') and self.img.get('b2'):
                return True
            try:
                self.refresh_captcha(min_interval=1.2)
            except Exception:
                time.sleep(1.2)
        return self.tp == 2 and bool(self.img.get('b1')) and bool(self.img.get('b2'))

    def get_captcha_pair(self, refresh=False):
        try:
            if refresh or not self.img.get('b1'):
                if not self.st or not self.fp:
                    self.req_fp()
                if refresh:
                    d = self.refresh_captcha(min_interval=1.2)
                    if d.get('code') not in (0, None):
                        self.draw_captcha()
                else:
                    self.ensure_tp2()
            if self.tp != 2 or not self.img.get('b1'):
                self.ensure_tp2()
        except Exception as e:
            return {'ok': False, 'tp': self.tp, 'msg': f'获取验证码失败: {str(e)[:120]}'}
        pair = self.captcha_pair()
        if pair['tp'] == 2 and pair['b1'] and pair['b2']:
            return dict(pair, ok=True)
        return {'ok': False, 'tp': self.tp, 'msg': '未能获取图标点选验证码(tp=2)，请重试', **pair}

    def verify_xy(self, x, y):
        x = max(0, min(275, int(round(float(x)))))
        y = max(0, min(170, int(round(float(y)))))
        t_json = json.dumps({'ht': 170.15, 'wt': 275.15, 'x': x, 'y': y}, separators=(',', ':'))
        sid = self.jcap_sid
        ts = int(time.time()) * 1000
        ct = build_ct(sid, self.fp or '', ts)
        tk = build_tk(sid, self.st or '', ts, t=t_json, h_json='{}')
        d = self._jcap_post('check', f'si={sid}&lang=1&tk={tk}&ct={ct}&version=1&client=wxapp')
        if d.get('st'):
            self.st = d['st']
        im = _parse_img(d)
        old_b1 = (self.img or {}).get('b1')
        if im:
            merged = dict(self.img or {})
            merged.update(im)
            self.img = merged
            self.tp = d.get('tp') or self.tp
        if d.get('code') == 0 and d.get('vt'):
            self.vt = d['vt']
            return {'ok': True, 'code': d.get('code'), 'msg': d.get('msg') or '', 'x': x, 'y': y}
        return {
            'ok': False,
            'code': d.get('code'),
            's_code': d.get('s_code'),
            'msg': d.get('msg') or d.get('s_msg') or '',
            'img_changed': bool(im and im.get('b1') and im.get('b1') != old_b1),
            'has_img': bool((self.img or {}).get('b1')),
        }

    def solve_captcha_auto(self, max_attempts=5, on_event=None):
        from icon_detect import detect_xy
        if not self.st or not self.fp:
            fp_d = self.req_fp()
            if fp_d.get('code') not in (0, None):
                return {'ok': False, 'need_manual': False, 'msg': f"fp 失败: code={fp_d.get('code')} {fp_d.get('msg')}"}
        last_msg = ''
        tried_log = []
        for attempt in range(1, max_attempts + 1):
            if on_event:
                on_event(f'正在自动识别图形验证（第 {attempt}/{max_attempts} 次）…')
            try:
                if attempt == 1:
                    if not self.img.get('b1'):
                        self.draw_captcha()
                else:
                    self.refresh_captcha(min_interval=1.2)
                if self.tp != 2 or not self.img.get('b1'):
                    self.ensure_tp2(max_try=3)
            except Exception as e:
                last_msg = str(e)[:100]
                continue

            pair = self.captcha_pair()
            if not pair['b1'] or not pair['b2']:
                continue
            try:
                cands = detect_xy(pair['b1'], pair['b2'], top_n=2)
            except Exception as e:
                last_msg = f'识别异常: {str(e)[:80]}'
                continue
            if not cands:
                continue
            x, y, mc, nv = cands[0]
            vr = self.verify_xy(x, y)
            tried_log.append({'attempt': attempt, 'x': x, 'y': y, 'corr': mc, 'code': vr.get('code'), 's_code': vr.get('s_code')})
            if vr.get('ok'):
                return {'ok': True, 'attempts': attempt, 'coord': [x, y], 'corr': mc, 'tried': tried_log}
            last_msg = vr.get('msg') or f"code={vr.get('code')}"
            # If server already issued a new puzzle image in the failed response, try once on it next loop via draw/refresh

        # Exhausted auto attempts: leave a fresh tp=2 puzzle ready for manual click
        cap = self.get_captcha_pair(refresh=True)
        if not cap.get('ok'):
            cap = self.get_captcha_pair(refresh=False)
        cap.update({
            'ok': False,
            'need_manual': bool(cap.get('b1') and cap.get('b2')),
            'msg': f'自动识别暂未通过（{last_msg}），请在图片上手动点击与提示一致的图标',
            'tried': tried_log,
        })
        return cap

    # ---------- SMS send & login ----------
    def send_login_code(self, phone=None, country_code='86'):
        phone = str(phone or self.phone)
        country_code = str(country_code)
        if not self.vt:
            raise RuntimeError('缺少 verify_token（请先完成图形验证）')
        if not phone:
            raise RuntimeError('缺少手机号')
        ts = int(time.time())
        data = {
            'jcap_sid': self.jcap_sid,
            'verify_token': self.vt,
            'phone': phone,
            'country_code': country_code,
            'wx_token': self.wx_token,
            'wxappid': WXAPPID,
            'pappid': PAPPID,
            'appid': APPID,
            'client_ver': CLIENT_VER,
            'ts': ts,
            'sign': calc_sign(ts, country_code, phone, self.salt),
        }
        r = self.sess.post(
            LOGIN_BASE + '/cgi-bin/v2/sendlogincode',
            data=data,
            headers=self._login_headers(),
            cookies=self.cookies,
            timeout=7,
            allow_redirects=True,
            params=None,
            proxies=None,
            impersonate='chrome131_android',
        )
        try:
            d = r.json()
        except Exception:
            d = {'raw': r.text[:300]}
        if not isinstance(d, dict):
            d = {'raw': str(d)[:300]}
        d['_http_status'] = r.status_code
        return d

    def compute_h5st(self, body_dict, ua=None):
        stk = list(STK_DOPHONE)
        payload = {
            'appId': '84a79',
            'version': '3.1.0',
            'ua': ua or H5ST_UA,
            'pin': 'asdf',
            'stk': stk,
            '_stk': stk,
            'body': body_dict,
            'functionId': 'dophonelogin',
        }
        env = dict(os.environ)
        for k in ('http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY'):
            env.pop(k, None)
        if self.jdcrypto_js:
            env['JDCRYPTO_JS'] = self.jdcrypto_js
        p = subprocess.run(
            ['node', self.h5st_script],
            input=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            capture_output=True,
            timeout=30,
            env=env,
        )
        out = p.stdout.decode('utf-8', 'ignore').strip()
        d = json.loads(out) if out else {}
        h5st = d.get('h5st') or ''
        if not h5st:
            raise RuntimeError(f"h5st 计算失败: {d.get('error') or p.stderr.decode('utf-8', 'ignore')[:200]}")
        return h5st

    def dophonelogin(self, phone=None, auth_code='', country_code='86'):
        phone = str(phone or self.phone)
        country_code = str(country_code)
        auth_code = str(auth_code).strip()
        ts = int(time.time())
        body = {
            'auth_code': auth_code,
            'phone': phone,
            'country_code': country_code,
            'agreement': AGREEMENT,
            'returnurl': RETURNURL,
            'wx_token': self.wx_token,
            'wxappid': WXAPPID,
            'pappid': PAPPID,
            'appid': APPID,
            'client_ver': CLIENT_VER,
            'ts': ts,
            'sign': calc_sign(ts, country_code, phone, self.salt),
        }
        h5st = self.compute_h5st(body)
        form = dict(body)
        form['_stk'] = ','.join(STK_DOPHONE)
        form['h5st'] = h5st
        r = self.sess.post(
            LOGIN_BASE + '/cgi-bin/v2/dophonelogin',
            data=form,
            headers=self._login_headers(),
            cookies=self.cookies,
            timeout=7,
            allow_redirects=True,
            params=None,
            proxies=None,
            impersonate='chrome131_android',
        )
        try:
            d = r.json()
        except Exception:
            d = {}
        if not isinstance(d, dict):
            d = {}

        def _find_key(obj, key):
            if not isinstance(obj, dict):
                return ''
            v = obj.get(key)
            if isinstance(v, str) and v:
                return v
            for sub in ('data', 'result', 'dataValue'):
                if isinstance(obj.get(sub), dict):
                    sv = obj[sub].get(key)
                    if isinstance(sv, str) and sv:
                        return sv
            return ''

        pt_key = _find_key(d, 'pt_key')
        pt_pin = _find_key(d, 'pt_pin')
        if not pt_key:
            for jar in (r.cookies, self.sess.cookies):
                try:
                    v = jar.get('pt_key') or ''
                    if v:
                        pt_key = v
                        break
                except Exception:
                    pass
        if not pt_pin:
            for jar in (r.cookies, self.sess.cookies):
                try:
                    v = jar.get('pt_pin') or ''
                    if v:
                        pt_pin = v
                        break
                except Exception:
                    pass

        # Set-Cookie headers and raw text fallback
        sc_text = ''
        try:
            for k, v in r.headers.items():
                if k.lower() == 'set-cookie':
                    sc_text += str(v) + '\n'
        except Exception:
            sc_text = str(r.headers)
        blob = sc_text + '\n' + (r.text or '')
        if not pt_key:
            m = re.search(r'pt_key=([A-Za-z0-9_\-]+)', blob)
            if m:
                pt_key = m.group(1)
        if not pt_pin:
            m = re.search(r'pt_pin=([^;\s"\',]+)', blob)
            if m:
                from urllib.parse import unquote
                pt_pin = unquote(m.group(1))

        now = time.time()
        refresh_time = d.get('refresh_time') or int(now)
        expire_time = d.get('expire_time') or 0
        ck = f'pt_key={pt_key};pt_pin={pt_pin};' if pt_key else ''
        raw_safe = dict(d)
        if 'pt_key' in raw_safe and raw_safe['pt_key']:
            raw_safe['pt_key'] = str(raw_safe['pt_key'])[:10] + '...'
        return {
            'err_code': d.get('err_code'),
            'err_msg': d.get('err_msg') or d.get('msg') or '',
            'pt_key': pt_key,
            'pt_pin': pt_pin,
            'ck': ck,
            'refresh_time': refresh_time,
            'expire_time': expire_time,
            'http_status': r.status_code,
            'raw': raw_safe,
        }


def check_islogin(ck, timeout=15):
    import urllib.request
    req = urllib.request.Request(
        ISLOGIN_URL,
        headers={
            'Cookie': ck,
            'User-Agent': 'Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36',
            'Referer': 'https://m.jd.com/',
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', 'ignore')
            status = resp.status
    except Exception as e:
        return {'ok': False, 'islogin': '', 'http_status': 0, 'body': str(e)[:200]}
    try:
        d = json.loads(body)
    except Exception:
        d = {}
    islogin = str(d.get('islogin', ''))
    return {'ok': status == 200 and islogin == '1', 'islogin': islogin, 'http_status': status, 'body': body[:200]}
