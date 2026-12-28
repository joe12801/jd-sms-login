"""Pure-Python implementation of JD jcap parameter encryption (f / d).

Implements the XXTEA-derived block cipher used by the wxapp jcap SDK
(tdat_version=99992) with the standard public key string embedded in the
wxapp mini-program jcap bundle. Uses only Python's standard library.
"""
import base64
import struct

M32 = 0xFFFFFFFF
KEY_STR = 'E736B80A35290F193C2034A8021CC63B'


def i32(x):
    x &= M32
    return x - 0x100000000 if x >= 0x80000000 else x


def urshift(x, n):
    return (x & M32) >> n


def _make_cfg(version):
    c = version - 25700
    if (c & -65536) != 65536:
        return (False, 0, 0, 0, 0)
    return (True, c & 7, (c >> 12) & 7, (c >> 8) & 7, (c >> 4) & 7)


def _wn(t, e, r, cfg):
    on, u, dd, g, bb = cfg
    if not on:
        return 0
    sh = urshift(7 - u, 1)
    a = urshift(i32(t + e), sh) ^ urshift(r, bb)
    return i32((63 & a) + i32(i32(t << g) ^ urshift(e, dd)))


def _mix(s, y, z, idx, e, k, version=99992):
    cfg = _make_cfg(version)
    ki = (e ^ idx) & 3
    kw = k[ki]
    mx1 = i32(i32(kw ^ z) + i32(y ^ s))
    mx2 = i32(i32(i32(y << 2) ^ urshift(z, 5)) + i32(i32(z << 4) ^ urshift(y, 3)))
    return i32(mx1 ^ _wn(z, y, s, cfg) ^ mx2)


def b_py(s, include_len=True):
    bs = s.encode('utf-8') if isinstance(s, str) else bytes(s)
    out = []
    bsp = bs + b'\x00' * ((-len(bs)) % 4)
    for i in range(0, len(bsp), 4):
        out.append(struct.unpack('<i', bsp[i:i + 4])[0])
    if include_len:
        out.append(len(bs))
    return out


def k_py(key_str=KEY_STR):
    return b_py(key_str, False)


def encrypt_v(v_in, k, version=99992):
    v = list(v_in)
    n = len(v)
    if n < 2:
        return v
    rounds = 6 + (52 // n)
    s = 0
    for _ in range(rounds):
        s = i32(s + 2654435769)
        e = urshift(s, 2) & 3
        z = v[n - 1]
        for p in range(n - 1):
            y = v[p + 1]
            v[p] = i32(_mix(s, y, z, p, e, k, version) + v[p])
            z = v[p]
        p = n - 1
        y = v[0]
        v[n - 1] = i32(_mix(s, y, z, p, e, k, version) + v[n - 1])
    return v


def decrypt_v(v_in, k, version=99992):
    v = list(v_in)
    n = len(v)
    if n < 2:
        return v
    rounds = 6 + (52 // n)
    s = 0
    for _ in range(rounds):
        s = i32(s + 2654435769)
    for _ in range(rounds):
        e = urshift(s, 2) & 3
        for p in range(n - 1, -1, -1):
            z = v[p - 1] if p > 0 else v[n - 1]
            y = v[(p + 1) % n]
            v[p] = i32(v[p] - _mix(s, y, z, p, e, k, version))
        s = i32(s - 2654435769)
    return v


def u_py(raw_bytes):
    return base64.b64encode(raw_bytes).decode().replace('+', '-').replace('/', '_').rstrip('=')


def f_py(plain_str, key_str=KEY_STR, version=99992):
    v = b_py(plain_str, True)
    enc = encrypt_v(v, k_py(key_str), version)
    raw = b''.join(struct.pack('<I', x & M32) for x in enc)
    return u_py(raw)


def decrypt_f_full(b64url, key_str=KEY_STR, version=99992):
    pad = '=' * ((-len(b64url)) % 4)
    raw = base64.urlsafe_b64decode(b64url + pad)
    arr = list(struct.unpack('<' + 'i' * (len(raw) // 4), raw))
    dec = decrypt_v(arr, k_py(key_str), version)
    orig_len = dec[-1]
    dec_bytes = b''.join(struct.pack('<I', x & M32) for x in dec)
    return dec_bytes[:orig_len], orig_len, len(dec_bytes)
