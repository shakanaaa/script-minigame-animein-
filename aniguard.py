"""
AniGuard Auto Defender v1 (Windows) - FULL AUTO DETECT
------------------------------------------------------
Bot untuk game AniGuard (teman.animein.net/games/aniguard): gambar garis mana di depan
monster supaya terpental, bertahan selama mungkin, jangan boros mana.

Cara kerja (tanpa seleksi mouse):
  1. Menemukan jendela browser "AniGuard" dan area arena (kotak game pixel-art) otomatis.
  2. Setiap frame: cari karakter (tengah arena) dan semua monster (sprite gelap), lacak
     tiap monster antar frame -> jarak, arah, dan kecepatan mendekat.
  3. Taktik pertahanan:
       * garis dibuat TEGAK LURUS arah datang monster, tepat di depan monster (di antara
         monster dan karakter), cukup lebar untuk menutup badannya;
       * hanya digambar ketika monster sudah dekat / waktu tabrakan < batas -> hemat mana;
       * monster yang sudah terpental (menjauh) tidak digaris lagi, monster yang sudah
         "tertutup" garis yang masih aktif tidak digaris dobel;
       * beberapa monster searah digabung jadi SATU garis lebih lebar;
       * prioritas monster yang paling cepat menabrak; satu goresan per ~0.1 detik;
       * membaca bar mana: mana rendah -> garis dipendekkan / hanya untuk ancaman kritis;
       * belajar: kalau garis sering tidak memantulkan, garis otomatis diperlebar / dimajukan.
  4. Berjalan terus sampai game selesai (arena membeku/hilang) atau Ctrl+C.

Install:
    py -m pip install opencv-python pillow numpy pyautogui mss

Run:
    py aniguard_auto.py             (full otomatis)
    py aniguard_auto.py --dry       (hanya amati: simpan aniguard_debug.png, tidak menggambar)
    py aniguard_auto.py --debug     (simpan aniguard_debug.png tiap 5 detik saat bermain)
    py aniguard_auto.py --loop      (setelah selesai klik "Game Baru" dan main lagi)

Stop darurat: gerakkan mouse ke pojok kiri atas layar, atau Ctrl+C di console.
Jangan geser/scroll halaman saat bot berjalan. Log tersimpan di aniguard_log.txt.
"""
import argparse
import collections
import ctypes
import math
import os
import sys
import time

from stop_hotkey import StopRequested, check_stop, nap, start_hotkey_listener

try:
    import cv2
    import numpy as np
except Exception as _e:
    cv2 = np = None
    _IMPORT_ERROR = _e
else:
    _IMPORT_ERROR = None

_PAG = None
HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "."


def pag():
    global _PAG
    if _PAG is None:
        import pyautogui
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.0
        try:
            pyautogui.MINIMUM_DURATION = 0.0
        except Exception:
            pass
        _PAG = pyautogui
    return _PAG


def enable_dpi_awareness():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


enable_dpi_awareness()


class GameError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Layar & jendela
# --------------------------------------------------------------------------
class Grabber:
    def __init__(self):
        self.sct = None
        try:
            import mss
            self.sct = mss.mss()
        except Exception:
            self.sct = None

    def grab(self, region):
        l, t, w, h = [int(round(v)) for v in region]
        if self.sct is not None:
            try:
                shot = self.sct.grab({"left": l, "top": t, "width": w, "height": h})
                return np.ascontiguousarray(np.asarray(shot)[:, :, 2::-1])
            except Exception:
                self.sct = None
        return np.asarray(pag().screenshot(region=(l, t, w, h)).convert("RGB"))


def find_window(keyword="aniguard"):
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        found = []

        def cb(hwnd, _lparam):
            try:
                if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                    n = user32.GetWindowTextLengthW(hwnd)
                    if n:
                        buf = ctypes.create_unicode_buffer(n + 1)
                        user32.GetWindowTextW(hwnd, buf, n + 1)
                        title = buf.value
                        low = title.lower()
                        if keyword in low and ".py" not in low and "visual studio" not in low \
                                and "powershell" not in low and "command prompt" not in low:
                            rc = wintypes.RECT()
                            user32.GetWindowRect(hwnd, ctypes.byref(rc))
                            found.append((title, rc.left, rc.top, rc.right, rc.bottom))
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        return None
    if not found:
        return None
    browsers = ("brave", "chrome", "edge", "firefox", "opera", "vivaldi", "browser")
    return max(found, key=lambda w: (any(b in w[0].lower() for b in browsers),
                                     (w[3] - w[1]) * (w[4] - w[2])))


# --------------------------------------------------------------------------
# Deteksi arena, mana, monster
# --------------------------------------------------------------------------
def find_mana_bar(img, y_hint=None):
    """Bar mana hijau (x, y, w, h) atau None."""
    hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV)       # bar bisa hijau / kuning / merah sesuai sisa mana
    m = ((hsv[:, :, 1] > 110) & (hsv[:, :, 2] > 140)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 9), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        if y_hint is not None:
            if abs(y - y_hint) > 12 or not (3 <= h <= 24) or w < 6 or y + h > y_hint + 22:
                continue                       # dekat posisi bar yang sudah dikenal: boleh sangat pendek (mana tipis)
        elif not (w >= 150 and 5 <= h <= 30 and w >= 8 * h):
            continue
        if best is None or w > best[2]:
            best = (x, y, w, h)
    return best


def _span(row, panel, page, cx, tol=7, gap=14):
    """Rentang non-UI terpanjang yang memuat x=cx pada satu baris (celah kecil diabaikan)."""
    r = row.astype(np.int16)
    ui = (np.abs(r - panel).max(axis=1) <= tol) | (np.abs(r - page).max(axis=1) <= tol)
    non = (~ui).astype(np.uint8)[None, :] * 255
    k = np.ones((1, gap), np.uint8)
    non = cv2.erode(cv2.dilate(non, k), k)[0] > 0
    if not non[cx]:
        return None
    l = cx
    while l > 0 and non[l - 1]:
        l -= 1
    r_ = cx
    while r_ < len(non) - 1 and non[r_ + 1]:
        r_ += 1
    return l, r_ + 1


def find_arena(img, full_w=None):
    """Kotak game: tepat di bawah bar mana, dibatasi warna panel gelap; tidak bergantung tema/warna."""
    bar = find_mana_bar(img)
    H, W = img.shape[:2]
    if bar is not None:
        bx, by, bw, bh = bar
        cx = bx + min(bw // 2, 120)
        panel = img[min(H - 1, by + bh + 7), cx].astype(np.int16)
        page = np.array([17, 17, 17], np.int16)
        ytop = None
        for yy in range(by + bh + 2, min(H, by + bh + 80)):
            if np.abs(img[yy, cx].astype(np.int16) - panel).max() > 12 and \
                    np.abs(img[yy, cx + 40].astype(np.int16) - panel).max() > 12:
                ytop = yy
                break
        if ytop is not None:
            spans = []
            for dy in (60, 140, 220, 300):
                yy = min(H - 1, ytop + dy)
                sp = _span(img[yy], panel, page, cx)
                if sp is not None and sp[1] - sp[0] >= 250:
                    spans.append(sp)
            # perkiraan dari tata letak (bar mana : arena = 517 : 620, bar mulai 45px setelah tepi kiri)
            fw_ = max(bw, full_w or 0)
            pw = int(round(fw_ * 620.0 / 517.0))
            px0 = int(round(bx - 45.0 * fw_ / 517.0))
            def outside_ok(x0_, w_):
                if x0_ < 5 or x0_ + w_ + 5 >= W:
                    return False
                good = 0
                for dy in (60, 140, 220, 300):
                    yy = min(H - 1, ytop + dy)
                    for xx in (x0_ - 4, x0_ + w_ + 3):
                        if np.abs(img[yy, xx].astype(np.int16) - panel).max() <= 8:
                            good += 1
                return good >= 6
            if spans:
                x0 = int(np.median([q[0] for q in spans]))
                x1 = int(np.median([q[1] for q in spans]))
                w = x1 - x0
                if 250 <= w <= H and abs(w - pw) <= 14:
                    return (x0, int(ytop), w, int(min(w, H - ytop)))
            if 250 <= pw <= H and outside_ok(px0, pw):
                return (px0, int(ytop), pw, int(min(pw, H - ytop)))
            if spans:
                x0 = int(np.median([q[0] for q in spans]))
                x1 = int(np.median([q[1] for q in spans]))
                if 250 <= x1 - x0 <= H:
                    return (x0, int(ytop), x1 - x0, int(min(x1 - x0, H - ytop)))
    # cadangan: blok besar berwarna jenuh (tema berwarna)
    hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV)
    m = ((hsv[:, :, 1] > 55) & (hsv[:, :, 2] > 40)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        if w >= 250 and h >= 250 and 0.8 < w / h < 1.25 and cv2.contourArea(c) >= 0.55 * w * h:
            if best is None or w * h > best[2] * best[3]:
                best = (x, y, w, h)
    return best


def find_new_game(img):
    """Tombol oranye 'Game Baru'."""
    im = img.astype(np.int16)
    m = ((im[:, :, 0] > 200) & (im[:, :, 1] > 70) & (im[:, :, 1] < 140)
         & (im[:, :, 2] < 90)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        if w >= 150 and 28 <= h <= 80 and cv2.contourArea(c) >= 0.6 * w * h:
            if best is None or w * h > best[2] * best[3]:
                best = (x, y, w, h)
    return best


def find_end_button(img, arena):
    """Tombol oranye di tengah arena (layar akhir: 'Main Lagi'). Return (x, y, w, h) atau None."""
    x, y, w, h = arena
    sub = img[y:y + h, x:x + w].astype(np.int16)
    m = ((sub[:, :, 0] > 200) & (sub[:, :, 1] > 70) & (sub[:, :, 1] < 150)
         & (sub[:, :, 2] < 100)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for c in cn:
        bx, by, bw, bh = cv2.boundingRect(c)
        if 70 <= bw <= 300 and 24 <= bh <= 80 and cv2.contourArea(c) >= 0.65 * bw * bh \
                and abs(bx + bw / 2 - w / 2) < 0.12 * w and abs(by + bh / 2 - h / 2) < 0.30 * h:
            return (x + bx, y + by, bw, bh)
    return None


def read_mana(img, arena, full_hint=None):
    """Return (fraksi 0..1 atau None, lebar_penuh). Bar warna (hijau/kuning/merah) di atas arena."""
    bar = find_mana_bar(img, arena[1] - 27)
    if bar is None or bar[1] > arena[1]:
        return (0.0 if full_hint else None), full_hint
    full = max(full_hint or 0, bar[2])
    return min(1.0, bar[2] / float(full)), full


class Enemy:
    __slots__ = ("front", "d", "u", "center", "area", "perp", "box", "dc")

    def __init__(self, front, d, u, center, area, perp, box, dc):
        self.front, self.d, self.u, self.center = front, d, u, center
        self.area, self.perp, self.box, self.dc = area, perp, box, dc


class Motion:
    """Deteksi monster dari GERAKAN (selisih frame) -> tidak bergantung pada tema / warna sprite.
    Gerakan 0,3 detik terakhir digabung jadi gumpalan; karakter, garis buatan bot, dan perubahan
    layar total (flash/guncangan) diabaikan."""
    HALF = 0.5

    def __init__(self, args):
        self.a = args
        self.hist = collections.deque(maxlen=40)     # (t, gray)
        self.masks = collections.deque(maxlen=12)    # (t, mask)

    def update(self, A, now, segs, player):
        a = self.a
        sc = A.shape[1] / 620.0
        hs = self.HALF
        small = cv2.resize(A, None, fx=hs, fy=hs, interpolation=cv2.INTER_AREA)
        g = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), (0, 0), 1.2).astype(np.int16)
        if self.hist and self.hist[-1][1].shape != g.shape:
            self.hist.clear()
            self.masks.clear()
        self.hist.append((now, g))
        ref = None
        for (t, gg) in self.hist:
            if now - t >= a.motion_dt:
                ref = gg
            else:
                break
        if ref is None:
            return []
        diff = (np.abs(g - ref) > a.motion_thr).astype(np.uint8) * 255
        if diff.mean() > 255 * 0.25:                  # seluruh layar berubah -> abaikan frame ini
            self.masks.clear()
            return []
        self.masks.append((now, diff))
        while self.masks and now - self.masks[0][0] > a.motion_win:
            self.masks.popleft()
        acc = np.zeros_like(diff)
        for _t, mk in self.masks:
            acc = cv2.bitwise_or(acc, mk)
        # buang area karakter & garis buatan bot yang baru
        excl = np.zeros_like(acc)
        cv2.circle(excl, (int(player[0] * hs), int(player[1] * hs)), int(a.player_r * sc * hs), 255, -1)
        for sg in segs:
            if now - sg.t < a.motion_win + 0.25 or sg.state == 'alive':
                cv2.line(excl, (int(sg.p1[0] * hs), int(sg.p1[1] * hs)), (int(sg.p2[0] * hs), int(sg.p2[1] * hs)),
                         255, max(3, int(30 * sc * hs)))
        acc[excl > 0] = 0
        acc = cv2.morphologyEx(acc, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        acc = cv2.morphologyEx(acc, cv2.MORPH_CLOSE, np.ones((int(18 * sc * hs) | 1,) * 2, np.uint8))
        cn, _ = cv2.findContours(acc, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        pl = np.array(player, np.float32)
        for c in cn:
            area = cv2.contourArea(c) / (hs * hs)
            x, y, w, h = [v / hs for v in cv2.boundingRect(c)]
            if area < a.min_blob * sc * sc or w < 18 * sc or h < 18 * sc:
                continue
            pts = c.reshape(-1, 2).astype(np.float32) / hs
            dv = pts - pl
            dist = np.hypot(dv[:, 0], dv[:, 1])
            k = int(np.argmin(dist))
            d = float(dist[k])
            if d < 1:
                continue
            u = (float(dv[k, 0] / d), float(dv[k, 1] / d))
            p = (-u[1], u[0])
            near = dist < d + 50 * sc
            proj = dv[near, 0] * p[0] + dv[near, 1] * p[1]
            perp = (float(proj.min()), float(proj.max()))
            M = cv2.moments(c)
            cx = M["m10"] / M["m00"] / hs if M["m00"] else x + w / 2
            cy = M["m01"] / M["m00"] / hs if M["m00"] else y + h / 2
            dc = math.hypot(cx - pl[0], cy - pl[1])
            out.append(Enemy((float(pts[k, 0]), float(pts[k, 1])), d, u, (float(cx), float(cy)),
                             float(area), perp, (int(x), int(y), int(w), int(h)), dc))
        return out


# --------------------------------------------------------------------------
# Pelacak monster
# --------------------------------------------------------------------------
class Track:
    _n = 0

    def __init__(self, e, t):
        Track._n += 1
        self.id = Track._n
        self.hist = collections.deque(maxlen=12)
        self.update(e, t)
        self.last_draw = -9.0
        self.draw_d = None
        self.draw_t = None
        self.hold_until = -9.0
        self.min_dc = e.dc
        self.bounced = False

    def update(self, e, t):
        self.e = e
        self.t = t
        self.hist.append((t, e.dc, e.center))
        if hasattr(self, 'min_dc'):
            self.min_dc = min(self.min_dc, e.dc)

    def v_in(self, now, win=0.20):
        """Kecepatan mendekat (px/detik); positif = mendekati karakter. None jika belum cukup data."""
        old = None
        for (t, d, _c) in self.hist:
            if now - t <= win:
                old = (t, d)
                break
        if old is None or now - old[0] < 0.06:
            return None
        return (old[1] - self.e.dc) / (now - old[0])


class Tracker:
    def __init__(self, gate=70.0):
        self.tracks = []
        self.gate = gate

    def step(self, enemies, now):
        used = set()
        for tr in self.tracks:
            best, bd = None, self.gate
            for i, e in enumerate(enemies):
                if i in used:
                    continue
                dd = math.hypot(e.center[0] - tr.e.center[0], e.center[1] - tr.e.center[1])
                if dd < bd:
                    best, bd = i, dd
            if best is not None:
                used.add(best)
                tr.update(enemies[best], now)
        alive = [tr for tr in self.tracks if now - tr.t < 0.45]
        for i, e in enumerate(enemies):
            if i not in used:
                alive.append(Track(e, now))
        self.tracks = alive
        return [tr for tr in self.tracks if tr.t == now]


# --------------------------------------------------------------------------
# Pertahanan
# --------------------------------------------------------------------------
class Seg:
    """Satu garis pelindung yang pernah digambar + pemantau apakah garis itu masih tampak di layar."""

    def __init__(self, t, p1, p2, A, mana0):
        self.t, self.p1, self.p2 = t, p1, p2
        self.len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        k = max(6, int(self.len / 12))
        self.pts = [(int(p1[0] + (p2[0] - p1[0]) * i / (k - 1)), int(p1[1] + (p2[1] - p1[1]) * i / (k - 1)))
                    for i in range(k)]
        self.base = self._colors(A)
        self.state = None            # None = belum diverifikasi, 'alive', 'dead'
        self.seen = False
        self.miss = 0
        self.mana0 = mana0
        self.cost_done = False
        self.used = False             # sudah memantulkan monster (mungkin retak/pecah)

    def _colors(self, A):
        H, W = A.shape[:2]
        out = []
        for (x, y) in self.pts:
            x0, x1 = max(0, x - 1), min(W, x + 2)
            y0, y1 = max(0, y - 1), min(H, y + 2)
            out.append(A[y0:y1, x0:x1].reshape(-1, 3).mean(axis=0))
        return np.array(out, np.float32)

    def present(self, A):
        cur = self._colors(A)
        return float((np.abs(cur - self.base).max(axis=1) > 40).mean())


class Defender:
    """Otak pertahanan. Selain menggambar garis, ia BELAJAR dari layar:
       umur garis (kapan garis hilang/pecah), biaya mana per px, laju isi ulang mana, dan panjang
       garis terpendek yang masih memantulkan monster. Semua dipakai untuk hemat mana."""

    def __init__(self, args, arena_w, log):
        self.a = args
        self.sc = arena_w / 620.0
        self.log = log
        self.segs = []                              # daftar Seg
        self.stats = collections.deque(maxlen=8)    # hasil pantulan terakhir (True/False)
        self.len_scale = 1.0                        # pengali panjang garis (belajar: sependek mungkin)
        self.streak = 0
        self.ring_boost = 0.0
        self.gap = args.gap * self.sc
        self.pending = []                           # (track, due, d_at_draw)
        self.n_lines = 0
        self.n_ok = 0
        self.n_reuse = 0                            # monster yang tertahan garis lama (hemat 1 garis)
        self.n_defer = 0                            # garis ditunda karena mana tipis
        self.last_stroke = -9.0
        self.life_samples = collections.deque(maxlen=8)
        self.cost_samples = collections.deque(maxlen=8)    # fraksi mana per px
        self.regen = None                           # fraksi mana per detik
        self.mana_hist = collections.deque(maxlen=120)
        self.live_checks = 0                        # berapa garis berhasil terlihat hidup
        self.live_seen = 0
        self.live_ok = True
        self.safe = not args.eco
        self.f = 1.0 if self.safe else 0.0           # tingkat 'aman': 1 = maksimal, 0 = hemat

    ECO = dict(ring=95.0, lead=0.45, trigger=230.0, min_half=26.0, body_frac=0.55, margin=6.0, cooldown=0.7)

    def mix(self, name):
        """Nilai parameter antara pengaturan HEMAT dan AMAN sesuai tingkat aman saat ini."""
        eco = self.ECO[name]
        return eco + (getattr(self.a, name) - eco) * self.f

    @property
    def safe_now(self):
        return self.safe and self.f >= 0.5

    def _calc_f(self, mana):
        if not self.safe:
            return 0.0
        if mana is None or self.a.no_fade:
            return 1.0
        return max(0.0, min(1.0, (mana - 0.12) / 0.40))   # mana > ~52% = penuh aman; < 12% = hemat total

    # ---- pengamatan garis & mana
    def life(self):
        if self.live_ok and len(self.life_samples) >= 3:
            v = sorted(self.life_samples)[len(self.life_samples) // 2]
            return max(0.3, min(10.0, v))
        return self.a.life

    def cost_px(self):
        if len(self.cost_samples) >= 2:
            return sorted(self.cost_samples)[len(self.cost_samples) // 2]
        return None

    def observe(self, A, now, mana):
        self.f = self._calc_f(mana)
        # laju isi ulang: kemiringan mana saat tidak ada goresan 1 detik terakhir
        if mana is not None:
            self.mana_hist.append((now, mana, now - self.last_stroke))
            idle = [(t, m) for (t, m, since) in self.mana_hist if since > 1.0 and now - t < 4.0]
            if len(idle) >= 15 and idle[-1][0] - idle[0][0] > 1.5 and idle[-1][1] < 0.98:
                r = (idle[-1][1] - idle[0][1]) / (idle[-1][0] - idle[0][0])
                if 0 <= r < 0.5:
                    self.regen = r if self.regen is None else 0.8 * self.regen + 0.2 * r
        keep = []
        for sg in self.segs:
            age = now - sg.t
            if sg.state != "dead" and age >= 0.12:
                alive = sg.present(A) >= 0.40
                if alive:
                    sg.seen, sg.miss, sg.state = True, 0, "alive"
                elif sg.seen:
                    sg.miss += 1
                    if sg.miss >= 3:
                        sg.state = "dead"
                        self.life_samples.append(age)
                        self.live_checks += 1
                        self.live_seen += 1
                elif age > 0.7:
                    sg.state = "dead"
                    self.live_checks += 1
                    if self.live_checks >= 4 and self.live_seen == 0 and self.live_ok:
                        self.live_ok = False
                        self.log("  (garis buatan tidak terlihat jelas di layar -> pakai perkiraan umur tetap)")
            # biaya mana per px: bandingkan mana sebelum & sesudah goresan
            if not sg.cost_done and age >= 0.30 and mana is not None and sg.mana0 is not None and sg.len > 10:
                sg.cost_done = True
                since_other = all(abs(o.t - sg.t) > 0.5 for o in self.segs if o is not sg)
                if since_other:
                    drop = sg.mana0 - mana + (self.regen or 0.0) * age
                    if drop > 0.002:
                        self.cost_samples.append(drop / sg.len)
            if sg.state == "dead" and age > 1.0:
                continue
            if age > 20.0:
                continue
            keep.append(sg)
        self.segs = keep

    def active_segs(self, now):
        out = []
        for sg in self.segs:
            if sg.state == "dead":
                continue
            age = now - sg.t
            if self.live_ok:
                if sg.state is None and age > 0.5:
                    continue
            elif age > self.a.life:
                continue
            out.append(sg)
        return out

    # ---- belajar dari hasil garis sebelumnya
    def feedback(self, tracks, now):
        """Hasil nyata tiap garis: sukses = monster menjauh dari titik terdekat; gagal = monster sampai
        ke karakter (kena). Tak ada yang terjadi dalam jendela waktu -> abaikan (tidak menyimpulkan)."""
        keep = []
        for (tr, due, start_dc) in self.pending:
            verdict = None
            if tr.t != now and now - tr.t > 0.5:
                verdict = True                                   # menghilang setelah garis (terpental jauh)
            elif tr.t == now:
                if tr.e.dc >= tr.min_dc + 12 * self.sc and tr.min_dc <= start_dc - 5 * self.sc:
                    verdict = True
                elif tr.e.d <= self.a.contact * self.sc:
                    verdict = False
            if verdict is None:
                if now < due:
                    keep.append((tr, due, start_dc))
                continue
            self.stats.append(verdict)
            self.n_ok += int(verdict)
            if verdict:
                self.streak += 1
                if not self.safe_now and self.streak >= 5 and self.len_scale > 0.56:
                    self.len_scale = max(0.55, self.len_scale * 0.90)       # coba garis lebih pendek
                    self.streak = 0
                    self.log(f"  (garis berhasil terus -> coba lebih pendek: skala {self.len_scale:.2f})")
            else:
                self.streak = 0
                self.len_scale = min(1.6, self.len_scale * 1.15)
                if self.stats.count(False) >= 2 and self.ring_boost < 40 * self.sc:
                    self.ring_boost += 10 * self.sc
                self.log(f"  (monster tembus -> skala panjang {self.len_scale:.2f}, cincin +{self.ring_boost:.0f}px)")
        self.pending = keep

    def covered(self, tr, player, now):
        """Apakah monster ini akan tertahan garis lama yang masih hidup (tidak perlu garis baru)?
        Mode aman: garis harus belum pernah memantulkan (bisa retak) dan cukup lebar menutup badan monster."""
        e = tr.e
        r = (e.front[0] - player[0], e.front[1] - player[1])
        for sg in self.active_segs(now):
            if self.safe_now and sg.used:
                continue
            s_ = (sg.p2[0] - sg.p1[0], sg.p2[1] - sg.p1[1])
            den = r[0] * s_[1] - r[1] * s_[0]
            if abs(den) < 1e-6:
                continue
            q = (sg.p1[0] - player[0], sg.p1[1] - player[1])
            tt = (q[0] * s_[1] - q[1] * s_[0]) / den
            uu = (q[0] * r[1] - q[1] * r[0]) / den
            if not (0.0 <= uu <= 1.0 and 0.05 <= tt <= 1.15):
                continue
            if self.safe_now:
                L = math.hypot(*s_) or 1.0
                body = max(18 * self.sc, 0.35 * (e.perp[1] - e.perp[0]))
                if uu * L < body or (1.0 - uu) * L < body:
                    continue                       # titik tabrak terlalu dekat ujung garis
            return True
        return False

    def mark_used(self, tr, now):
        """Monster baru saja terpental: garis terdekat dianggap sudah dipakai (mode aman: gambar ulang)."""
        e = tr.e
        best, bd = None, 80 * self.sc
        for sg in self.active_segs(now):
            mx, my = (sg.p1[0] + sg.p2[0]) / 2, (sg.p1[1] + sg.p2[1]) / 2
            dd = math.hypot(mx - e.center[0], my - e.center[1])
            if dd < bd:
                best, bd = sg, dd
        if best is not None:
            best.used = True

    def ring(self):
        return self.mix('ring') * self.sc + self.ring_boost * self.f

    def choose(self, tracks, player, now, mana):
        a, sc = self.a, self.sc
        dl = self.ring()
        danger = a.danger * sc
        cands = []
        for tr in tracks:
            e = tr.e
            v = tr.v_in(now)
            if v is not None and v < -15 * sc:                  # sedang menjauh/terpental
                if not tr.bounced and self.safe_now:
                    self.mark_used(tr, now)
                tr.bounced = True
                continue
            if v is None or v >= 0:
                tr.bounced = False
            near = e.d <= danger
            if near and self.safe_now:
                # ZONA BAHAYA: monster sudah dekat -> garis darurat sekarang, abaikan jeda, ulangi sampai mundur
                since = now - getattr(tr, "danger_t", -9.0)
                if since >= a.danger_gap and (since >= a.danger_wait or e.d <= (a.contact + 20) * sc):
                    cands.append((0.0, tr))            # tunggu sebentar agar garis sebelumnya sempat memantulkan
                continue
            if now < tr.hold_until:
                continue
            if e.d > self.mix('trigger') * sc:
                continue
            if v is not None and v < 8 * sc and e.d > (danger + 40 * sc if self.safe_now else dl + 40 * sc):
                continue                                         # diam / tidak mendekat -> abaikan
            vv = max(v if v is not None else a.speed_guess * sc, 25 * sc)
            ttc = max(0.0, (e.d - dl) / vv)                     # waktu sampai menembus cincin garis
            if ttc > self.mix('lead'):
                continue
            if self.covered(tr, player, now):
                if not getattr(tr, "reuse_counted", False):
                    tr.reuse_counted = True
                    self.n_reuse += 1
                continue
            tr.reuse_counted = False
            cands.append((ttc, tr))
        if not cands:
            return None
        cands.sort(key=lambda t: t[0])
        ttc, first = cands[0]
        group = [first]
        for _t, tr in cands[1:]:
            ang = math.acos(max(-1.0, min(1.0, first.e.u[0] * tr.e.u[0] + first.e.u[1] * tr.e.u[1])))
            if ang < math.radians(a.merge_deg) and abs(tr.e.d - first.e.d) < 90 * sc:
                group.append(tr)
        return group, ttc

    def min_half(self):
        return self.mix('min_half') * self.sc * min(1.0, self.len_scale)

    def build_segment(self, group, player, arena_wh, mana, ttc):
        """Return (p1, p2) atau None kalau sebaiknya ditunda (mana tipis & belum darurat)."""
        a, sc = self.a, self.sc
        us = [tr.e.u for tr in group]
        ux = sum(u[0] for u in us); uy = sum(u[1] for u in us)
        n = math.hypot(ux, uy) or 1.0
        u = (ux / n, uy / n)
        p = (-u[1], u[0])
        dmin = min(tr.e.d for tr in group)
        dl = self.ring()
        emergency = dmin <= dl - 6 * sc or ttc <= 0.2
        dc = dl if dmin > dl - 6 * sc else max(a.rmin * sc, dmin - self.gap)
        lo, hi = 1e9, -1e9
        for tr in group:
            fp = (tr.e.front[0] - player[0]) * p[0] + (tr.e.front[1] - player[1]) * p[1]
            lo = min(lo, fp + tr.e.perp[0])
            hi = max(hi, fp + tr.e.perp[1])
        mid = (lo + hi) / 2
        base = self.mix('body_frac') * (hi - lo) / 2 + self.mix('margin') * sc
        half = max(self.min_half(), min(a.max_half * sc * (1.4 if len(group) > 1 else 1.0),
                                        base * self.len_scale))
        # --- ekonomi mana: sesuaikan panjang dengan sisa mana yang dipunya
        cpx = self.cost_px()
        if self.safe_now:
            pass                                                  # mode aman: keselamatan di atas hemat mana
        elif mana is not None and cpx:
            reserve = 0.0 if emergency else a.reserve
            afford = (mana - reserve) / cpx                       # panjang maksimum yang masih "murah"
            if 2 * half > afford:
                half = max(self.min_half(), afford / 2.0)
                if 2 * half > afford and not emergency:
                    self.n_defer += 1
                    return None                                   # tunggu mana terisi / sampai darurat
        elif mana is not None and mana < a.min_mana and not emergency:
            self.n_defer += 1
            return None
        if (not self.safe_now) and mana is not None and mana < 0.30:
            half = max(self.min_half(), half * 0.85)              # makin tipis mana, makin pendek
        c = (player[0] + u[0] * dc + p[0] * mid, player[1] + u[1] * dc + p[1] * mid)
        W, H = arena_wh
        m = 6
        p1 = (c[0] - p[0] * half, c[1] - p[1] * half)
        p2 = (c[0] + p[0] * half, c[1] + p[1] * half)
        clamp = lambda q: (min(W - m, max(m, q[0])), min(H - m, max(m, q[1])))
        return clamp(p1), clamp(p2)


# --------------------------------------------------------------------------
# Game
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, args):
        self.args = args
        self.g = Grabber()
        self.region = None
        self.origin = (0, 0)
        self.full = None
        self.t_start = time.time()

    def log(self, *a):
        line = " ".join(str(x) for x in (time.strftime("[%H:%M:%S]"),) + a)
        print(line, flush=True)
        try:
            with open(os.path.join(HERE, "aniguard_log.txt"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def locate(self):
        w = find_window(self.args.keyword)
        sc = pag().size()
        if w:
            _t, l, t, r, b = w
            l, t, r, b = max(0, l), max(0, t), min(sc[0], r), min(sc[1], b)
            self.region = (l, t, r - l, b - t)
        else:
            self.region = (0, 0, sc[0], sc[1])
            self.log("! jendela 'AniGuard' tidak ditemukan, pakai seluruh layar")
        self.origin = (self.region[0], self.region[1])

    def shot(self):
        return self.g.grab(self.region)

    def stroke(self, p1, p2, arena):
        """Tarik mouse dari p1 ke p2 (koordinat arena)."""
        ax, ay = arena[0] + self.origin[0], arena[1] + self.origin[1]
        P = pag()
        x1, y1, x2, y2 = ax + p1[0], ay + p1[1], ax + p2[0], ay + p2[1]
        P.moveTo(x1, y1)
        P.mouseDown()
        n = 4
        for i in range(1, n + 1):
            check_stop()
            P.moveTo(x1 + (x2 - x1) * i / n, y1 + (y2 - y1) * i / n)
            time.sleep(0.004)
        P.mouseUp()

    def save_debug(self, img, arena, player, tracks, segs, mana, path="aniguard_debug.png"):
        d = cv2.cvtColor(img.copy(), cv2.COLOR_RGB2BGR)
        x, y, w, h = arena
        cv2.rectangle(d, (x, y), (x + w, y + h), (0, 255, 0), 2)
        cv2.circle(d, (int(x + player[0]), int(y + player[1])), int(self.args.player_r), (255, 0, 255), 2)
        for tr in tracks:
            e = tr.e
            bx, by, bw, bh = e.box
            cv2.rectangle(d, (x + bx, y + by), (x + bx + bw, y + by + bh), (0, 128, 255), 2)
            cv2.circle(d, (int(x + e.front[0]), int(y + e.front[1])), 4, (0, 0, 255), -1)
            cv2.putText(d, f"#{tr.id} d={e.d:.0f}", (x + bx, y + by - 4), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5, (0, 255, 255), 1, cv2.LINE_AA)
        for sg in segs:
            cv2.line(d, (int(x + sg.p1[0]), int(y + sg.p1[1])), (int(x + sg.p2[0]), int(y + sg.p2[1])),
                     (255, 255, 0) if sg.state != 'dead' else (128, 128, 128), 2)
        if mana is not None:
            cv2.putText(d, f"mana {mana * 100:.0f}%", (x + 6, y + 18), cv2.FONT_HERSHEY_SIMPLEX,
                        0.6, (0, 255, 0), 2, cv2.LINE_AA)
        cv2.imwrite(os.path.join(HERE, path), d)

    def run(self):
        a = self.args
        if _IMPORT_ERROR:
            raise GameError(f"Library belum terpasang: {_IMPORT_ERROR}")
        self.locate()
        img = self.shot()
        arena = find_arena(img)
        if arena is None:
            raise GameError("Arena AniGuard tidak terdeteksi. Pastikan halaman game terlihat penuh "
                            "(scroll sampai kotak game dan bar mana tampak) lalu jalankan lagi.")
        self.log(f"Area jendela: {self.region}  arena: {arena}")
        x, y, w, h = arena
        player = (w / 2.0, h / 2.0 + 0.01 * h)
        tracker = Tracker(gate=90.0 * w / 620.0)
        motion = Motion(a)
        dfn = Defender(a, w, self.log)
        mana, full_w = None, None
        t0 = time.time()
        last_dbg = 0.0
        last_change = time.time()
        prev_small = None
        frames = 0
        fps_t = time.time()
        strokes = 0
        arena_fail = 0
        end_hits = 0
        self.restart = None
        while True:
            check_stop()
            now = time.time()
            if a.duration and now - t0 > a.duration:
                self.log("Durasi selesai.")
                break
            img = self.shot()
            # arena bisa bergeser sedikit kalau halaman berubah -> cek ulang tiap 2 detik
            if frames % 60 == 59:
                ar = find_arena(img, full_w)
                if ar is not None and abs(ar[0] - x) + abs(ar[1] - y) <= 40 and abs(ar[2] - w) <= 30:
                    arena = (ar[0], ar[1], w, h)          # ukuran tetap, hanya geser
                    x, y = ar[0], ar[1]
                    arena_fail = 0
                elif ar is None:
                    arena_fail += 1
                    if arena_fail >= 3:
                        self.log("Arena hilang -> game selesai.")
                        break
            A = img[y:y + h, x:x + w]
            if A.shape[0] < 50:
                break
            if frames % 12 == 5:
                eb = find_end_button(img, arena)
                end_hits = end_hits + 1 if eb else 0
                if end_hits >= 2:
                    self.restart = (eb[0] + eb[2] // 2, eb[1] + eb[3] // 2)
                    self.log("Layar akhir terdeteksi (tombol 'Main Lagi') -> game selesai.")
                    break
            m, fw = read_mana(img, arena, full_w)
            if m is not None:
                mana, full_w = m, fw
            small = cv2.resize(A, (62, 62), interpolation=cv2.INTER_AREA).astype(np.int16)
            if prev_small is not None and np.abs(small - prev_small).mean() > 0.6:
                last_change = now
            prev_small = small
            if now - last_change > 12.0:
                self.log("Arena tidak berubah 12 detik -> game selesai / berhenti.")
                break
            enemies = motion.update(A, now, dfn.segs, player)
            tracks = tracker.step(enemies, now)
            dfn.observe(A, now, mana)
            dfn.feedback(tracks, now)
            pick = dfn.choose(tracks, player, now, mana)
            seg_pts = dfn.build_segment(pick[0], player, (w, h), mana, pick[1]) if pick else None
            if pick and seg_pts and now - dfn.last_stroke >= a.stroke_gap:
                group, ttc = pick
                p1, p2 = seg_pts
                if not a.dry:
                    self.stroke(p1, p2, arena)
                dfn.last_stroke = time.time()
                dfn.segs.append(Seg(dfn.last_stroke, p1, p2, A, mana))
                for tr in group:
                    tr.draw_t = dfn.last_stroke
                    tr.draw_d = tr.e.d
                    tr.min_dc = tr.e.dc
                    tr.hold_until = dfn.last_stroke + ttc + dfn.mix('cooldown')
                    tr.danger_t = dfn.last_stroke
                    dfn.pending.append((tr, dfn.last_stroke + ttc + 2.5, tr.e.dc))
                dfn.n_lines += 1
                strokes += 1
                self.log(f"garis #{strokes}: {len(group)} monster, d={min(t.e.d for t in group):.0f}px "
                         f"ttc={ttc:.2f}s mana={'?' if mana is None else f'{mana * 100:.0f}%'} "
                         f"panjang={math.hypot(p2[0] - p1[0], p2[1] - p1[1]):.0f}px")
            frames += 1
            if (a.debug and now - last_dbg > 5.0) or (a.dry and now - t0 > 3.0):
                self.save_debug(img, arena, player, tracks, dfn.segs, mana)
                last_dbg = now
                if a.dry:
                    self.log(f"[dry] monster terdeteksi: {len(tracks)} "
                             + ", ".join(f"d={t.e.d:.0f}" for t in tracks) + " -> aniguard_debug.png")
                    if not a.observe:
                        break
            if now - fps_t > 10.0:
                cp = dfn.cost_px()
                self.log(f"... {frames / (now - fps_t):.0f} fps, monster={len(tracks)}, "
                         f"garis={dfn.n_lines}, pantulan sukses={dfn.n_ok}, hemat(garis lama dipakai)={dfn.n_reuse}, "
                         f"ditunda={dfn.n_defer}, mana={'?' if mana is None else f'{mana * 100:.0f}%'}")
                self.log(f"    belajar: umur garis={dfn.life():.1f}s{'' if dfn.live_ok else ' (tetap)'}, "
                         f"biaya={'?' if cp is None else f'{cp * 100 * 100:.1f}%/100px'}, "
                         f"isi ulang={'?' if dfn.regen is None else f'{dfn.regen * 100:.1f}%/s'}, "
                         f"skala panjang={dfn.len_scale:.2f}, tingkat aman={dfn.f:.2f}")
                frames, fps_t = 0, now
            nap(a.tick)
        self.log(f"Selesai. total garis={dfn.n_lines}, pantulan terdeteksi={dfn.n_ok}, "
                 f"durasi={time.time() - t0:.0f}s")


def main():
    ap = argparse.ArgumentParser(description="AniGuard auto defender")
    ap.add_argument("--dry", action="store_true", help="amati 3 detik saja (tanpa menggambar), simpan aniguard_debug.png")
    ap.add_argument("--observe", action="store_true", help="dengan --dry: terus mengamati")
    ap.add_argument("--debug", action="store_true", help="simpan aniguard_debug.png tiap 5 detik")
    ap.add_argument("--loop", action="store_true", help="mulai Game Baru setelah selesai")
    ap.add_argument("--keyword", default="aniguard")
    ap.add_argument("--duration", type=float, default=0.0, help="batas durasi bot (0 = sampai selesai)")
    # taktik (satuan px pada arena 620px; otomatis diskalakan)
    ap.add_argument("--trigger", type=float, default=175.0, help="jarak mulai mempertimbangkan garis")
    ap.add_argument("--hard", type=float, default=95.0, help="jarak kritis: garis sekarang juga")
    ap.add_argument("--ring", type=float, default=95.0, help="jarak garis dari karakter (px, arena 620)")
    ap.add_argument("--lead", type=float, default=0.45, help="garis dibuat bila monster akan menembus cincin dalam < ini (dtk)")
    ap.add_argument("--contact", type=float, default=42.0, help="jarak dianggap menabrak karakter")
    ap.add_argument("--gap", type=float, default=16.0, help="jarak garis di depan monster")
    ap.add_argument("--rmin", type=float, default=48.0, help="garis tidak lebih dekat dari ini ke karakter")
    ap.add_argument("--margin", type=float, default=6.0, help="kelebihan lebar garis tiap sisi")
    ap.add_argument("--body-frac", type=float, default=0.55, help="porsi lebar badan monster yang ditutup garis")
    ap.add_argument("--min-half", type=float, default=26.0)
    ap.add_argument("--max-half", type=float, default=62.0)
    ap.add_argument("--merge-deg", type=float, default=28.0)
    ap.add_argument("--cooldown", type=float, default=0.7, help="jeda setelah garis untuk monster yang sama (dtk)")
    ap.add_argument("--life", type=float, default=1.2, help="perkiraan umur garis (dtk)")
    ap.add_argument("--no-fade", action="store_true", help="mode aman penuh walau mana tipis (tidak beralih hemat)")
    ap.add_argument("--eco", action="store_true", help="mode hemat mana (kurang aman); default = mode AMAN")
    ap.add_argument("--danger", type=float, default=135.0, help="zona bahaya: monster sedekat ini digaris darurat berulang")
    ap.add_argument("--danger-wait", type=float, default=0.40, help="tunggu garis sebelumnya memantulkan sebelum garis darurat berikutnya")
    ap.add_argument("--danger-gap", type=float, default=0.12, help="jeda antar garis darurat untuk monster yang sama")
    ap.add_argument("--min-mana", type=float, default=0.06, help="batas mana sebelum biaya garis diketahui")
    ap.add_argument("--reserve", type=float, default=0.10, help="cadangan mana (fraksi) untuk keadaan darurat")
    ap.add_argument("--speed-guess", type=float, default=90.0)
    ap.add_argument("--stroke-gap", type=float, default=0.10)
    ap.add_argument("--motion-thr", type=int, default=12, help="ambang selisih gelap-terang antar frame")
    ap.add_argument("--motion-dt", type=float, default=0.08, help="jarak waktu antar frame pembanding (dtk)")
    ap.add_argument("--motion-win", type=float, default=0.30, help="jendela gabungan gerakan (dtk)")
    ap.add_argument("--min-blob", type=float, default=700.0, help="luas minimal gumpalan gerak (px)")
    ap.add_argument("--player-r", type=float, default=42.0)
    ap.add_argument("--tick", type=float, default=0.005)
    pre, _ = ap.parse_known_args()
    if not pre.eco:                      # mode AMAN: tahan monster lebih jauh, garis lebih lebar, abaikan hemat
        ap.set_defaults(ring=125.0, lead=0.9, trigger=320.0, min_half=30.0, body_frac=0.8, margin=10.0,
                        max_half=85.0, cooldown=0.35, reserve=0.0, stroke_gap=0.05)
    args = ap.parse_args()
    bot = Bot(args)
    try:
        active = start_hotkey_listener()
        if active is None:
            print("Stop darurat: mouse ke pojok kiri atas layar / Ctrl+C.")
        else:
            print(">>> Tekan Ctrl+M (atau F8) kapan saja untuk MENGHENTIKAN. <<<")
        while True:
            check_stop()
            bot.run()
            if not args.loop or args.dry:
                break
            pt = bot.restart
            if pt is None:
                ng = find_new_game(bot.shot())
                if ng is None:
                    bot.log("Tombol Main Lagi / Game Baru tidak ditemukan.")
                    break
                pt = (ng[0] + ng[2] // 2, ng[1] + ng[3] // 2)
            pag().click(bot.origin[0] + pt[0], bot.origin[1] + pt[1])
            bot.log("Game Baru dimulai")
            nap(2.0)
    except StopRequested:
        print("\nDihentikan (Ctrl+M).")
    except KeyboardInterrupt:
        print("Dihentikan.")
    except GameError as e:
        print("ERROR:", e)
        sys.exit(1)


if __name__ == "__main__":
    main()