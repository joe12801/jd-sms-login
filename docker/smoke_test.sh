#!/usr/bin/env bash
# Offline-friendly smoke test for the built image.
# NEVER triggers real JD network login or real SMS: Mock mode is local-only and H5ST signing is pure local crypto.
set -euo pipefail

IMAGE="${1:-jd-sms-login:ci}"
WORK="$(mktemp -d)"
C1="jdsms-smoke-auth-$$"
C2="jdsms-smoke-mock-$$"
C3="jdsms-smoke-override-$$"

cleanup() {
  docker rm -f "$C1" "$C2" "$C3" >/dev/null 2>&1 || true
  # Container runs as root and writes 0600 files into bind-mounted dirs; clean via container
  docker run --rm -v "$WORK:/w" --entrypoint sh "$IMAGE" -c 'rm -rf /w/* /w/.[!.]* 2>/dev/null || true' >/dev/null 2>&1 || true
  rm -rf "$WORK" >/dev/null 2>&1 || true
}
trap cleanup EXIT

port_of() {
  docker port "$1" 18992/tcp | head -n1 | sed 's/.*://'
}

echo "[smoke] 1/5 password mode + JDLOGIN_DATA_DIR persistence"
docker run -d --name "$C1" -p 127.0.0.1::18992 \
  -e JDLOGIN_PASS=ci-secret-pass -e JDLOGIN_DATA_DIR=/data \
  -v "$WORK/data:/data" "$IMAGE" >/dev/null
P1="$(port_of "$C1")"

python3 - "$P1" <<'PY'
import json, sys, time, urllib.request, urllib.error

port = sys.argv[1]
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def call(path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {'Content-Type': 'application/json'}
    if token:
        h['X-Auth-Token'] = token
    r = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, headers=h,
                               method='POST' if data is not None else 'GET')
    try:
        with op.open(r, timeout=10) as resp:
            return resp.status, resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')

for _ in range(40):
    try:
        st, _ = call('/api/ping')
        if st == 200:
            break
    except Exception:
        pass
    time.sleep(0.5)
else:
    raise SystemExit('container failed to become healthy on /api/ping')

st, html = call('/')
assert st == 200 and 'var AUTH_DISABLED = false' in html, 'expected password-protected HTML'

st, b = call('/api/auth', {'password': 'wrong-password'})
assert json.loads(b)['ok'] is False, 'wrong password must fail'
st, b = call('/api/auth', {'password': 'ci-secret-pass'})
d = json.loads(b)
assert d['ok'] and d.get('token'), d
tok = d['token']

st, b = call('/api/ping_auth', {}, token=tok)
assert st == 200 and json.loads(b)['ok'] is True, (st, b)

st, b = call('/api/ql_env_info', {})
assert st == 401, f'unauthenticated QL API must be 401, got {st}'
print('  password auth & QL auth guard OK')
PY

python3 - "$WORK/data/config.json" <<'PY'
import os, sys
assert os.path.isfile(sys.argv[1]), 'config.json not created on host bind mount'
print('  config.json file exists on host bind mount OK')
PY
docker exec "$C1" python3 -c "import json; c=json.load(open('/data/config.json')); assert c.get('password')=='ci-secret-pass', c; print('  config.json content inside container OK')"

echo "[smoke] 2/5 offline H5ST signing + Python deps inside container"
docker exec -i "$C1" python3 - <<'PY'
import os, sys
sys.path.insert(0, '/app')
import curl_cffi, numpy, PIL
from jd_sms_client import JDSmsClient, STK_DOPHONE

jdcr = os.environ.get('JDCRYPTO_JS') or '/app/lib/jdCrypto.js'
assert os.path.isfile(jdcr), jdcr
assert os.path.isfile(os.path.join(os.path.dirname(jdcr), 'jdCommon.js'))
body = {k: '1' for k in STK_DOPHONE}
body.update({'appid': '3000', 'country_code': '86'})
h = JDSmsClient().compute_h5st(body)
assert h and h.count(';') == 7, h
print(f'  H5ST 8-part OK ({len(h)} chars); curl_cffi={curl_cffi.__version__} numpy={numpy.__version__} Pillow={PIL.__version__}')
PY

echo "[smoke] 3/5 JDLOGIN_PASS env overrides persisted config.json"
docker rm -f "$C1" >/dev/null
docker run -d --name "$C3" -p 127.0.0.1::18992 \
  -e JDLOGIN_PASS=ci-new-pass -e JDLOGIN_DATA_DIR=/data \
  -v "$WORK/data:/data" "$IMAGE" >/dev/null
P3="$(port_of "$C3")"

python3 - "$P3" <<'PY'
import json, sys, time, urllib.request
port = sys.argv[1]
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def auth(pw):
    r = urllib.request.Request(f'http://127.0.0.1:{port}/api/auth',
                               data=json.dumps({'password': pw}).encode(),
                               headers={'Content-Type': 'application/json'}, method='POST')
    return json.loads(op.open(r, timeout=10).read().decode())

for _ in range(30):
    try:
        if auth('ci-new-pass').get('ok'):
            break
    except Exception:
        pass
    time.sleep(0.5)
else:
    raise SystemExit('new env password did not take effect')

assert not auth('ci-secret-pass').get('ok'), 'old password should no longer work'
print('  env password override OK')
PY

echo "[smoke] 4/5 Mock full flow (zero real SMS, zero real JD requests, zero cookie writes)"
docker run -d --name "$C2" -p 127.0.0.1::18992 \
  -e JDLOGIN_MOCK=1 -e JDLOGIN_PASS=ci-mock-pass -e JDLOGIN_DATA_DIR=/data \
  -v "$WORK/mockdata:/data" "$IMAGE" >/dev/null
P2="$(port_of "$C2")"

python3 - "$P2" <<'PY'
import json, sys, time, urllib.request
port = sys.argv[1]
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def post(path, body, token=None):
    h = {'Content-Type': 'application/json'}
    if token:
        h['X-Auth-Token'] = token
    r = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=json.dumps(body).encode(), headers=h, method='POST')
    return json.loads(op.open(r, timeout=15).read().decode('utf-8', 'replace'))

for _ in range(30):
    try:
        r = urllib.request.Request(f'http://127.0.0.1:{port}/api/ping')
        if json.loads(op.open(r, timeout=5).read().decode()).get('ok'):
            break
    except Exception:
        pass
    time.sleep(0.5)

tok = post('/api/auth', {'password': 'ci-mock-pass'})['token']
s = post('/api/start', {'phone': '13800000000', 'mode': 'auto'}, tok)
assert s.get('ok') and s.get('task_id'), s
tid = s['task_id']

state = ''
for _ in range(40):
    st = post('/api/status', {'task_id': tid}, tok)
    state = st.get('state')
    if state in ('verified', 'done'):
        break
    time.sleep(0.25)
assert state == 'verified', f'expected verified, got {state}'

sc = post('/api/send_code', {'task_id': tid}, tok)
assert sc.get('ok') and sc.get('raw', {}).get('err_code') == 0, sc

dl = post('/api/do_login', {'task_id': tid, 'code': '123456'}, tok)
assert dl.get('ok') and dl.get('result', {}).get('pt_key', '').startswith('MOCK_PT_KEY_'), dl

ql = post('/api/apply_ql_env', {'task_id': tid, 'mode': 'append'}, tok)
assert ql.get('ok') is False, 'Mock mode must never write Qinglong env'
print('  Mock verified -> send_code -> do_login flow OK, QL write blocked OK')
PY

python3 - "$WORK/mockdata" <<'PY'
import os, sys
root = sys.argv[1]
assert not os.path.exists(os.path.join(root, 'latest_cookie.json'))
adir = os.path.join(root, 'accounts')
assert (not os.path.isdir(adir)) or (not os.listdir(adir)), 'Mock mode must not save account cookies'
print('  Mock zero cookie side-effect check OK')
PY

echo "[smoke] 5/5 container HEALTHCHECK status"
docker inspect --format '{{json .State.Health}}' "$C2"
echo "[smoke] ALL PASSED"
