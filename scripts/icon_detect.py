"""Locate the target icon from tip strip b2 inside main image b1 (jcap tp=2).

Pure NumPy + Pillow implementation (no OpenCV / native deps required).
Uses multi-patch normalized cross-correlation voting (TM_CCOEFF_NORMED computed
via FFT cross-correlation and summed-area integral images) with scale search.
"""
import base64
import io

import numpy as np
from numpy.fft import irfft2, rfft2
from PIL import Image

_FFT_H = 384
_FFT_W = 576


def _decode_rgb(data):
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
    else:
        s = str(data)
        if s.startswith('data:image'):
            s = s.split(',', 1)[1]
        raw = base64.b64decode(s)
    im = Image.open(io.BytesIO(raw)).convert('RGB')
    return np.asarray(im, dtype=np.float32)


def _resize_bilinear(arr, th, tw):
    """Resize HxWx3 float32 array to (th, tw) using PIL bilinear for exactness and speed."""
    u8 = np.clip(arr, 0, 255).astype(np.uint8)
    im = Image.fromarray(u8).resize((tw, th), Image.BILINEAR)
    return np.asarray(im, dtype=np.float32)


class _NCCMatcher:
    def __init__(self, img):
        self.img = img
        self.H, self.W, _ = img.shape
        s = img.cumsum(axis=0, dtype=np.float64).cumsum(axis=1, dtype=np.float64)
        self.integ = np.zeros((self.H + 1, self.W + 1, 3), dtype=np.float64)
        self.integ[1:, 1:] = s
        s2 = (img.astype(np.float64) ** 2).sum(axis=2).cumsum(axis=0).cumsum(axis=1)
        self.integ2 = np.zeros((self.H + 1, self.W + 1), dtype=np.float64)
        self.integ2[1:, 1:] = s2
        self.a_fft = rfft2(img, s=(_FFT_H, _FFT_W), axes=(0, 1))

    def match(self, tpl):
        th, tw = tpl.shape[:2]
        Hp, Wp = self.H - th + 1, self.W - tw + 1
        if Hp <= 0 or Wp <= 0:
            return None
        N = th * tw
        t_fft = rfft2(tpl, s=(_FFT_H, _FFT_W), axes=(0, 1))
        prod = (self.a_fft * np.conj(t_fft)).sum(axis=2)
        corr_full = irfft2(prod, s=(_FFT_H, _FFT_W))
        s_ti = corr_full[:Hp, :Wp]

        I = self.integ
        ws = I[th:th + Hp, tw:tw + Wp] - I[0:Hp, tw:tw + Wp] - I[th:th + Hp, 0:Wp] + I[0:Hp, 0:Wp]
        I2 = self.integ2
        ws2 = I2[th:th + Hp, tw:tw + Wp] - I2[0:Hp, tw:tw + Wp] - I2[th:th + Hp, 0:Wp] + I2[0:Hp, 0:Wp]
        mean_t = tpl.mean(axis=(0, 1))
        num = s_ti - (ws * mean_t[None, None, :]).sum(axis=2)
        sum_t2_center = float(((tpl - mean_t) ** 2).sum())
        var_win = np.maximum(ws2 - (ws ** 2).sum(axis=2) / N, 0.0)
        den = np.sqrt(var_win * sum_t2_center)
        return num / np.maximum(den, 1e-9)


def _top_peaks(res, n=6, radius=15, min_val=0.5):
    if res is None:
        return []
    r = res.copy()
    peaks = []
    H, W = r.shape
    for _ in range(n * 3):
        if len(peaks) >= n:
            break
        idx = int(np.argmax(r))
        y, x = divmod(idx, W)
        v = float(r[y, x])
        if v < min_val:
            break
        peaks.append((x, y, v))
        r[max(0, y - radius):min(H, y + radius + 1), max(0, x - radius):min(W, x + radius + 1)] = -1
    return peaks


def _collect_votes(a, b, scales, patch_positions, sizes, max_patches=12):
    H2, W2 = b.shape[:2]
    patches = []
    for cx, cy in patch_positions:
        for sz in sizes:
            y0 = cy - sz // 2
            x0 = cx - sz // 2
            if y0 < 0 or x0 < 0 or y0 + sz > H2 or x0 + sz > W2:
                continue
            t = b[y0:y0 + sz, x0:x0 + sz]
            if t.std() < 18:
                continue
            bg = a[y0:y0 + sz, x0:x0 + sz]
            bgdiff = float(np.abs(t - bg).mean())
            patches.append((x0, y0, sz, bgdiff))
    patches.sort(key=lambda item: -item[3])
    patches = patches[:max_patches]

    matcher = _NCCMatcher(a)
    votes = []
    for x0, y0, sz, bgdiff in patches:
        t0 = b[y0:y0 + sz, x0:x0 + sz]
        for scale in scales:
            tw, th = int(round(sz * scale)), int(round(sz * scale))
            if tw < 6 or th < 6 or tw >= a.shape[1] or th >= a.shape[0]:
                continue
            t = _resize_bilinear(t0, th, tw)
            res = matcher.match(t)
            for mx, my, maxv in _top_peaks(res, n=6, radius=15, min_val=0.5):
                gx = mx + tw / 2.0
                gy = my + th / 2.0
                if abs(mx - x0 * scale) < 10 and abs(my - y0 * scale) < 10:
                    continue
                votes.append((gx, gy, maxv, bgdiff))
    return votes


def _cluster_votes(votes, img_w, img_h, top_n=2):
    candidates = []
    if votes:
        vs = np.array(votes)
        rough = []
        for bx in range(15, img_w - 10, 5):
            for by in range(15, img_h - 10, 5):
                d = np.hypot(vs[:, 0] - bx, vs[:, 1] - by)
                sel = d < 14
                if sel.sum() < 3:
                    continue
                w = (vs[sel, 2] ** 4) * np.minimum(vs[sel, 3], 60)
                rough.append((float(w.sum()), bx, by))
        rough.sort(key=lambda item: -item[0])
        chosen = []
        for sc, bx, by in rough:
            if all(np.hypot(bx - c[0], by - c[1]) > 24 for c in chosen):
                chosen.append((bx, by, sc))
            if len(chosen) >= top_n:
                break
        for bx, by, sc in chosen:
            d = np.hypot(vs[:, 0] - bx, vs[:, 1] - by)
            sel = d < 14
            if sel.sum() == 0:
                continue
            w = (vs[sel, 2] ** 4) * np.minimum(vs[sel, 3], 60)
            mx = float(np.average(vs[sel, 0], weights=w))
            my = float(np.average(vs[sel, 1], weights=w))
            mc = float(vs[sel, 2].max())
            candidates.append((int(round(mx)), int(round(my)), round(mc, 4), int(sel.sum())))
    return candidates


def detect_xy(b1_data, b2_data, top_n=2):
    """Return list of (x, y, max_corr, n_votes) candidate click positions (best first)."""
    a = _decode_rgb(b1_data)
    b = _decode_rgb(b2_data)
    pos1 = [(cx, cy) for cy in (14, 19, 24) for cx in (44, 52, 60, 68)]
    votes = _collect_votes(a, b, np.linspace(0.6, 1.9, 14), pos1, (18, 24), max_patches=12)
    cands = _cluster_votes(votes, a.shape[1], a.shape[0], top_n=top_n)
    if not cands:
        cands.append((55, 20, 0.0, 0))
    return cands[:top_n]
