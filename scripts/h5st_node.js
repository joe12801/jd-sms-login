// Standalone H5ST 3.1 signer using open-source jdCrypto.js (no Rabbit dependency).
// Usage: echo '<json>' | node h5st_node.js
// Input JSON: { body: {...}, _stk: [...] | "a,b,...", ua: "...", pin: "asdf",
//               appId: "84a79", version: "3.1", functionId: "dophonelogin" }
// Env JDCRYPTO_JS (or JD_CRYPTO_PATH) can point directly to jdCrypto.js.

const fs = require('fs');
const path = require('path');

function findJdCrypto() {
  const cands = [];
  if (process.env.JDCRYPTO_JS) cands.push(process.env.JDCRYPTO_JS);
  if (process.env.JD_CRYPTO_PATH) cands.push(process.env.JD_CRYPTO_PATH);
  cands.push(path.join(__dirname, 'jdCrypto.js'));
  cands.push(path.join(__dirname, 'lib', 'jdCrypto.js'));
  for (const root of ['/ql/data/scripts', '/ql/scripts', '/scripts', '/ql/data/repo']) {
    try {
      for (const d of fs.readdirSync(root)) {
        cands.push(path.join(root, d, 'function', 'jdCrypto.js'));
        cands.push(path.join(root, d, 'utils', 'jdCrypto.js'));
      }
    } catch (e) {}
  }
  for (const p of cands) {
    try {
      if (p && fs.existsSync(p)) return p;
    } catch (e) {}
  }
  return null;
}

let raw = '';
process.stdin.on('data', c => { raw += c; });
process.stdin.on('end', async () => {
  try {
    const input = JSON.parse(raw || '{}');
    const modPath = findJdCrypto();
    if (!modPath) {
      throw new Error('jdCrypto.js not found. Set JDCRYPTO_JS=/path/to/jdCrypto.js (from open-source shufflewzc_faker4 / similar Qinglong script repo)');
    }
    const jdc = require(modPath);
    const h = jdc.H5st;
    if (!h) throw new Error('H5st export missing in ' + modPath);

    const body = input.body || {};
    let stk = input._stk || input.stk || Object.keys(body).sort();
    if (typeof stk === 'string') stk = stk ? stk.split(',') : [];
    const stkObj = {};
    for (const k of stk) {
      stkObj[k] = body[k] !== undefined && body[k] !== null ? String(body[k]) : '';
    }
    let version = input.version || '3.1';
    if (version === '3.1.0') version = '3.1';

    const origMakeSign = h._makeSign;
    h._makeSign = function (a, token, algoFn, w4) {
      return origMakeSign.call(this, stkObj, token, algoFn, w4);
    };
    try {
      const r = await h.getH5st({
        appId: input.appId || '84a79',
        appid: body.appid || input.appid || '3000',
        version: version,
        body: stkObj,
        _stk: stk,
        ua: input.ua || '',
        pin: input.pin || 'asdf',
        functionId: input.functionId || 'dophonelogin'
      });
      process.stdout.write(JSON.stringify({ h5st: (r && r.h5st) || '' }));
    } finally {
      h._makeSign = origMakeSign;
    }
  } catch (e) {
    process.stdout.write(JSON.stringify({ h5st: '', error: String((e && e.message) || e) }));
    process.exitCode = 2;
  }
});
