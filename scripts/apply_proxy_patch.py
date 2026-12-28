#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mount /jdlogin reverse proxy inside Qinglong's Express app (idempotent).

Patches /ql/static/build/loaders/express.js right after cors() (before body-parser
and JWT auth) so raw request bodies are piped straight to 127.0.0.1:18992.

Usage:
  python3 apply_proxy_patch.py            # ensure patch installed; exit 10 if newly changed
  python3 apply_proxy_patch.py --remove   # remove patch; exit 10 if removed
  python3 apply_proxy_patch.py --check    # exit 0 if installed, exit 1 if not

Exit code 10 means the file changed and Qinglong needs `pm2 restart qinglong`.
"""
import os
import sys
import time

EXPRESS_JS = os.environ.get('QL_EXPRESS_JS', '/ql/static/build/loaders/express.js')
BACKUP_DIR = os.environ.get('JDLOGIN_BACKUP_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
MARK_BEGIN = '// JD_LOGIN_PROXY_MOUNT_V1'
MARK_END = '// END_JD_LOGIN_PROXY_MOUNT_V1'
ANCHOR = '    app.use((0, cors_1.default)());'

SNIPPET = ANCHOR + '''
    ''' + MARK_BEGIN + '''
    try {
        const httpMod = require('http');
        app.use('/jdlogin', (req, res) => {
            // Only preserve explicit '1' from an upstream reverse proxy; everything else is forced to '0'.
            // Spoofing '1' only puts the caller into the MORE restricted public mode (no QL APIs, no QL file writes).
            const headers = Object.assign({}, req.headers, {
                host: '127.0.0.1:18992',
                'x-jdsms-public': (req.headers['x-jdsms-public'] === '1' ? '1' : '0')
            });
            const preq = httpMod.request({
                hostname: '127.0.0.1',
                port: 18992,
                path: req.url || '/',
                method: req.method,
                headers: headers,
                timeout: 90000,
            }, (pres) => {
                const rh = {};
                for (const k of Object.keys(pres.headers || {})) {
                    const lk = k.toLowerCase();
                    if (lk === 'connection' || lk === 'transfer-encoding' || lk === 'keep-alive') continue;
                    rh[k] = pres.headers[k];
                }
                res.writeHead(pres.statusCode || 502, rh);
                pres.pipe(res);
            });
            preq.on('timeout', () => { preq.destroy(); });
            preq.on('error', () => {
                if (!res.headersSent) res.writeHead(502, { 'Content-Type': 'application/json; charset=utf-8' });
                res.end(JSON.stringify({ ok: false, error: '登录服务未启动或正在重启，请稍后重试' }));
            });
            req.on('error', () => { preq.destroy(); });
            req.pipe(preq);
        });
    } catch (e) {}
    ''' + MARK_END


def clean_remove(text):
    # SNIPPET replaced ANCHOR once, and begins with ANCHOR + '\n    ' + MARK_BEGIN.
    # So removing from MARK_BEGIN line start through MARK_END inclusive restores ANCHOR exactly.
    full_marker = ANCHOR + '\n    ' + MARK_BEGIN
    if full_marker not in text:
        return text, False
    i = text.index(full_marker)
    j = text.index(MARK_END, i) + len(MARK_END)
    # keep ANCHOR and its trailing newline
    new_text = text[:i + len(ANCHOR)] + '\n' + text[j:].lstrip('\r\n')
    return new_text, True


def atomic_write(path, content):
    tmp = path + '.tmp_jdlogin'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else 'install'
    with open(EXPRESS_JS, encoding='utf-8') as f:
        text = f.read()

    if mode == '--check':
        ok = (SNIPPET in text)
        print('patched' if ok else ('outdated_patch' if MARK_BEGIN in text else 'not_patched'))
        sys.exit(0 if ok else 1)

    if mode == '--remove':
        new_text, changed = clean_remove(text)
        if changed:
            atomic_write(EXPRESS_JS, new_text)
            print('removed proxy mount from express.js')
            sys.exit(10)
        print('proxy mount not present, nothing to remove')
        sys.exit(0)

    # install / upgrade
    if SNIPPET in text:
        print('already patched')
        sys.exit(0)
    if MARK_BEGIN in text:
        cleaned, ok_rm = clean_remove(text)
        if not ok_rm or ANCHOR not in cleaned:
            print('ERROR: existing patch markers found but could not cleanly upgrade; aborting')
            sys.exit(2)
        text = cleaned
        print('upgrading existing proxy mount patch to latest snippet')
    if ANCHOR not in text:
        print('ERROR: anchor not found in express.js; aborting without changes')
        sys.exit(2)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    bak = os.path.join(BACKUP_DIR, 'express.js.orig')
    if not os.path.exists(bak):
        with open(bak, 'w', encoding='utf-8') as bf:
            bf.write(text)
        os.chmod(bak, 0o644)
    new_text = text.replace(ANCHOR, SNIPPET, 1)
    atomic_write(EXPRESS_JS, new_text)
    print('patched express.js at %s (backup: %s)' % (time.strftime('%F %T'), bak))
    sys.exit(10)


if __name__ == '__main__':
    main()
