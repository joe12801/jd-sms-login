#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-shot installer for the standalone JD SMS login Web service inside a Qinglong container.

Run INSIDE the Qinglong container (as root, via SSH / docker exec / Qinglong script runner):

  python3 deploy_qinglong.py --ql-pass 'QinglongAdminPassword'
  # or let it read QL_ADMIN_PASS from env, or omit if you only need the web page (no JD_COOKIE sync)

What it does (idempotent):
  1. Copies service scripts into --dir (default /ql/data/jd_login_web).
  2. Ensures Python deps (curl_cffi in <dir>/pylibs; numpy + Pillow available).
  3. Creates config.json (0600) with a random access password (or --password).
  4. Mounts /jdlogin reverse proxy in Qinglong's Express app (before body-parser/JWT)
     and restarts `qinglong` via pm2 only when express.js actually changed.
  5. Starts watchdog.sh immediately and registers a Qinglong database cron job
     (`jd_login_web_watchdog`, */2 * * * *) so the service survives container restarts,
     process crashes, and `ql update` overwriting express.js.

Exit code: 0 on success, non-zero on failure.
"""
import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = [
    'jd_sms_client.py',
    'jcap_crypto.py',
    'icon_detect.py',
    'h5st_node.js',
    'jdlogin_server.py',
    'apply_proxy_patch.py',
    'watchdog.sh',
]

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url, method='GET', body=None, token=None, timeout=15):
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as r:
            raw = r.read().decode('utf-8', 'ignore')
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, {'raw': raw[:200]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', 'ignore')
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {'raw': raw[:200]}


def atomic_write_json(path, obj, mode=0o600):
    tmp = path + '.tmp.%d' % os.getpid()
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def find_ql_password(args, cfg):
    if args.ql_pass:
        return args.ql_pass
    env_p = os.environ.get('QL_ADMIN_PASS') or ''
    if env_p:
        return env_p
    if cfg.get('ql_admin_pass'):
        return str(cfg['ql_admin_pass'])
    for p in (args.ql_pass_file, '/ql/data/pw_node/watchdog.sh'):
        if not p or not os.path.isfile(p):
            continue
        try:
            s = open(p, encoding='utf-8', errors='ignore').read()
            m = re.search(r'QL_ADMIN_PASS\s*=\s*([^\s]+)', s)
            if m:
                return m.group(1).strip('\'"')
        except Exception:
            pass
    return ''


def ensure_deps(target_dir):
    pylibs = os.path.join(target_dir, 'pylibs')
    os.makedirs(pylibs, exist_ok=True)
    if pylibs not in sys.path:
        sys.path.insert(0, pylibs)

    def can_import(mod, extra_path=None):
        code = 'import sys; sys.path.insert(0, %r); import %s' % (extra_path or pylibs, mod)
        r = subprocess.run([sys.executable, '-c', code], capture_output=True)
        return r.returncode == 0

    missing = []
    for mod, pkg, path in (
        ('curl_cffi', 'curl_cffi', pylibs),
        ('numpy', 'numpy', None),
        ('PIL', 'pillow', None),
    ):
        if can_import(mod, path):
            continue
        print('[deps] installing %s into %s ...' % (pkg, pylibs if path else 'pylibs (fallback)'))
        dest = pylibs  # install everything missing into pylibs to avoid mutating system site-packages
        r = subprocess.run(
            [sys.executable, '-m', 'pip', 'install', '--target', dest, pkg],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode != 0:
            print(r.stdout[-1500:])
            print(r.stderr[-1500:])
            missing.append(pkg)
    if missing:
        raise RuntimeError('Failed to install Python packages: %s (install manually with pip3)' % ', '.join(missing))
    print('[deps] curl_cffi / numpy / Pillow OK')


def ensure_cron(ql_pass, ql_user, target_dir, schedule):
    command = 'sh %s/watchdog.sh' % target_dir
    name = 'jd_login_web_watchdog'
    if not ql_pass:
        print('[cron] No Qinglong admin password available -> skipped QL database cron registration.')
        print('       Add `sh %s` manually in Qinglong panel scheduled tasks, otherwise the service' % command)
        print('       will NOT auto-start after a container reboot.')
        return False
    st, res = http_json('http://127.0.0.1:5700/api/user/login', 'POST', {'username': ql_user, 'password': ql_pass})
    tok = ((res.get('data') or {}).get('token')) if isinstance(res, dict) else None
    if not tok:
        print('[cron] Qinglong login failed (HTTP %s): %s -> skipped cron registration' % (st, str(res)[:200]))
        return False

    st, res = http_json('http://127.0.0.1:5700/api/crons?searchValue=' + name, 'GET', token=tok)
    data = res.get('data') if isinstance(res, dict) else None
    crons = (data.get('data') or data.get('list') or []) if isinstance(data, dict) else (data or [])
    existing = [c for c in crons if isinstance(c, dict) and (c.get('name') == name or c.get('command') == command)]
    if existing:
        c0 = existing[0]
        cid = c0.get('id')
        if c0.get('isDisabled'):
            http_json('http://127.0.0.1:5700/api/crons/enable', 'PUT', [cid], token=tok)
        if c0.get('schedule') != schedule or c0.get('command') != command:
            body = dict(c0, schedule=schedule, command=command)
            http_json('http://127.0.0.1:5700/api/crons', 'PUT', body, token=tok)
        print('[cron] Watchdog cron already present (id=%s), ensured enabled & correct.' % cid)
    else:
        st, res = http_json('http://127.0.0.1:5700/api/crons', 'POST', {
            'name': name, 'command': command, 'schedule': schedule,
        }, token=tok)
        cid = (res.get('data') or {}).get('id') if isinstance(res, dict) and isinstance(res.get('data'), dict) else None
        if not cid:
            print('[cron] Failed to create QL cron: %s' % str(res)[:200])
            return False
        print('[cron] Created Qinglong cron id=%s (%s)' % (cid, schedule))
    return True


def find_jdcrypto():
    env_p = os.environ.get('JDCRYPTO_JS') or os.environ.get('JD_CRYPTO_PATH')
    if env_p and os.path.isfile(env_p):
        return env_p
    for root in ('/ql/data/scripts', '/ql/scripts', '/scripts', '/ql/data/repo'):
        try:
            for d in os.listdir(root):
                for sub in ('function', 'utils'):
                    p = os.path.join(root, d, sub, 'jdCrypto.js')
                    if os.path.isfile(p):
                        return p
        except Exception:
            pass
    return ''


def main():
    ap = argparse.ArgumentParser(description='Install standalone JD SMS login web service into Qinglong')
    ap.add_argument('--dir', default='/ql/data/jd_login_web', help='Install directory inside container')
    ap.add_argument('--password', default='', help='Web access password (default: auto-generated & saved in config.json)')
    ap.add_argument('--ql-pass', default='', help='Qinglong admin password (for cron registration and JD_COOKIE sync)')
    ap.add_argument('--ql-user', default='admin', help='Qinglong admin username (default: admin)')
    ap.add_argument('--ql-pass-file', default='/ql/data/pw_node/watchdog.sh', help='Optional script file containing QL_ADMIN_PASS=')
    ap.add_argument('--cron', default='*/2 * * * *', help='Watchdog cron schedule (default: */2 * * * *)')
    ap.add_argument('--no-cron', action='store_true', help='Do not create/update the Qinglong cron watchdog task')
    args = ap.parse_args()

    target_dir = os.path.abspath(args.dir)
    os.makedirs(target_dir, exist_ok=True)
    os.makedirs(os.path.join(target_dir, 'accounts'), exist_ok=True)
    os.makedirs(os.path.join(target_dir, 'backups'), exist_ok=True)
    try:
        os.chmod(target_dir, 0o700)
    except Exception:
        pass

    # 1. Copy assets
    for fn in ASSETS:
        src = os.path.join(HERE, fn)
        dst = os.path.join(target_dir, fn)
        if not os.path.isfile(src):
            raise SystemExit('Missing asset next to deploy script: %s' % fn)
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.copy2(src, dst)
        if fn.endswith('.sh'):
            os.chmod(dst, 0o755)
    print('[copy] Assets ready in %s' % target_dir)

    # 2. Deps
    ensure_deps(target_dir)

    # 3. Config
    cfg_path = os.path.join(target_dir, 'config.json')
    cfg = {}
    if os.path.isfile(cfg_path):
        try:
            cfg = json.load(open(cfg_path, encoding='utf-8'))
        except Exception:
            cfg = {}
    if args.password:
        cfg['password'] = args.password
    if not cfg.get('password'):
        cfg['password'] = secrets.token_urlsafe(9)
    if not cfg.get('secret'):
        cfg['secret'] = secrets.token_hex(32)
    ql_pass = find_ql_password(args, cfg)
    if ql_pass and not cfg.get('ql_admin_pass'):
        cfg['ql_admin_pass'] = ql_pass
    jdcr = cfg.get('jdcrypto_js') or find_jdcrypto()
    if jdcr:
        cfg['jdcrypto_js'] = jdcr
    atomic_write_json(cfg_path, cfg, 0o600)
    print('[config] config.json written (0600)')

    # 4. Express reverse proxy mount
    p = subprocess.run([sys.executable, os.path.join(target_dir, 'apply_proxy_patch.py')], capture_output=True, text=True)
    print('[proxy] ' + (p.stdout or p.stderr).strip())
    if p.returncode == 10:
        print('[proxy] express.js updated -> pm2 restart qinglong')
        subprocess.run(['pm2', 'restart', 'qinglong'], capture_output=True, timeout=90)
        deadline = time.time() + 60
        while time.time() < deadline:
            time.sleep(2)
            try:
                with OPENER.open('http://127.0.0.1:5700/', timeout=4):
                    break
            except urllib.error.HTTPError:
                break  # any HTTP response means Express is back up
            except Exception:
                continue
    elif p.returncode not in (0,):
        raise SystemExit('apply_proxy_patch.py failed with rc=%s: %s' % (p.returncode, p.stderr))

    # 5. Start service via watchdog
    subprocess.run(['sh', os.path.join(target_dir, 'watchdog.sh')], timeout=60)
    time.sleep(2)

    # 6. Cron watchdog
    cron_ok = False
    if not args.no_cron:
        cron_ok = ensure_cron(ql_pass, args.ql_user, target_dir, args.cron)

    # 7. Verify
    st1, b1 = http_json('http://127.0.0.1:18992/api/ping')
    st2, b2 = http_json('http://127.0.0.1:5700/jdlogin/api/ping')
    ok = (st1 == 200 and b1.get('ok') and st2 == 200 and b2.get('ok'))
    print('')
    print('============================================================')
    print('安装目录: %s' % target_dir)
    print('本机直连: http://127.0.0.1:18992/')
    print('公网入口: http://<服务器IP>:5700/jdlogin/')
    print('访问密码: %s' % cfg['password'])
    print('H5ST jdCrypto.js: %s' % (jdcr or '自动搜索脚本仓库，或设置 config.json 的 jdcrypto_js'))
    print('看门狗 cron : %s' % ('已启用 (%s)' % args.cron if cron_ok else '未配置（重启容器后需手动运行 watchdog.sh）'))
    print('服务健康检查: 18992=%s, /jdlogin/=%s' % (b1, b2))
    print('============================================================')
    if not ok:
        print('WARNING: health check failed, check logs under %s' % target_dir)
        return 1
    print('安全提示：网页不会自动发送短信；短信验证码必须由本人在网页点击触发。')
    print('同步到青龙 JD_COOKIE 默认使用合并模式，不会覆盖其他已有账号。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
