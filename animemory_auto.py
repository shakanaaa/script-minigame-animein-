"""
AniMemory Auto Solver v1 (Windows) - FULL AUTO DETECT
-----------------------------------------------------
Bot untuk game kartu memory (teman.animein.net/games/animemory).
Tanpa seleksi mouse. Program otomatis:
  1. Mencari jendela browser "AniMemory" dan menemukan grid kartu
     (jumlah baris/kolom ikut menyesuaikan tiap level).
  2. Membuka kartu dengan strategi memori sempurna: setiap wajah yang pernah
     terlihat diingat, jadi pasangan yang sudah diketahui langsung diklik.
  3. Membaca layar setelah SETIAP klik (closed loop), jadi klik yang meleset,
     animasi lambat, atau kartu yang belum menutup kembali tidak merusak alur.
  4. Lanjut otomatis ke level berikutnya (grid makin besar) sampai dihentikan.

Syarat: seluruh kartu terlihat di jendela (scroll dulu bila perlu) dan tidak
tertutup jendela lain. Jangan geser/scroll halaman saat bot berjalan.

Install:
    py -m pip install opencv-python pillow numpy pyautogui mss
    (mss opsional, tapi membuat pembacaan layar jauh lebih cepat)

Run:
    py animemory_auto.py                  (full otomatis, lanjut level terus)
    py animemory_auto.py --once           (hanya satu level)
    py animemory_auto.py --levels 5       (maksimal 5 level)
    py animemory_auto.py --detect-only    (hanya tes deteksi, tidak mengklik)
    py animemory_auto.py --debug          (simpan animemory_debug.png)

Stop darurat: gerakkan mouse ke pojok kiri atas layar, atau Ctrl+C di console.
"""
import argparse
import collections
import ctypes
import sys
import time

from stop_hotkey import STOP, StopRequested, check_stop, nap, start_hotkey_listener

try:
    import cv2
    import numpy as np
except Exception as _e:  # memungkinkan modul diimpor tanpa library
    cv2 = np = None
    _IMPORT_ERROR = _e
else:
    _IMPORT_ERROR = None

DOWN_T = 12.0          # jarak ke template punggung kartu: di bawah ini = tertutup
SAME_D = 11.0          # selisih rata-rata piksel: di bawah ini = wajah yang sama
SAME_C = 0.80          # korelasi minimum (grayscale) untuk wajah yang sama

_PAG = None


def pag():
    """pyautogui dimuat saat dibutuhkan."""
    global _PAG
    if _PAG is None:
        import pyautogui
        pyautogui.FAILSAFE = True   # mouse ke pojok kiri atas = stop darurat
        pyautogui.PAUSE = 0.0
        _PAG = pyautogui
    return _PAG


def enable_dpi_awareness():
    """Samakan koordinat screenshot dan klik pada layar ber-scaling."""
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


class DetectError(RuntimeError):
    pass


class GameError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Screen capture
# --------------------------------------------------------------------------
class Grabber:
    """Tangkap layar: mss bila ada (cepat), jika tidak pyautogui."""

    def __init__(self):
        self.sct = None
        try:
            import mss
            self.sct = mss.MSS()
        except Exception:
            self.sct = None

    def full(self):
        img = pag().screenshot()
        return np.asarray(img.convert("RGB"))

    def grab(self, region):
        l, t, w, h = [int(round(v)) for v in region]
        if self.sct is not None:
            try:
                shot = self.sct.grab({"left": l, "top": t, "width": w, "height": h})
                return np.ascontiguousarray(np.asarray(shot)[:, :, 2::-1])
            except Exception:
                self.sct = None
        img = pag().screenshot(region=(l, t, w, h))
        return np.asarray(img.convert("RGB"))


def find_window(keyword="animemory"):
    """Cari jendela browser berjudul 'AniMemory'. Return (judul, l, t, r, b) atau None."""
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

    def key(w):
        return (any(b in w[0].lower() for b in browsers), (w[3] - w[1]) * (w[4] - w[2]))

    return max(found, key=key)


# --------------------------------------------------------------------------
# Grid detection (tanpa seleksi manual)
# --------------------------------------------------------------------------
def dominant_colors(img, k=4):
    sub = img[::3, ::3].reshape(-1, 3).astype(np.int32)
    key = (sub[:, 0] << 16) | (sub[:, 1] << 8) | sub[:, 2]
    vals, counts = np.unique(key, return_counts=True)
    order = np.argsort(-counts)[:k]
    return [np.array([(int(vals[i]) >> 16) & 255, (int(vals[i]) >> 8) & 255, int(vals[i]) & 255],
                     np.int16) for i in order]


def cluster(vals, tol):
    vals = sorted(vals)
    groups = [[vals[0]]]
    for v in vals[1:]:
        if v - float(np.mean(groups[-1])) <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [float(np.mean(g)) for g in groups]


def lattice_from_rects(rects):
    """Dari kotak-kotak persegi sejenis, bentuk kisi baris x kolom yang rapi."""
    best = []
    for (_x, _y, w0, h0) in rects:
        grp = [r for r in rects if abs(r[2] - w0) <= 0.1 * w0 and abs(r[3] - h0) <= 0.1 * h0]
        if len(grp) > len(best):
            best = grp
    if len(best) < 4:
        return None
    w = int(np.median([r[2] for r in best]))
    h = int(np.median([r[3] for r in best]))
    cols = cluster([r[0] + r[2] / 2 for r in best], 0.4 * w)
    rows = cluster([r[1] + r[3] / 2 for r in best], 0.4 * h)
    if len(cols) < 2 or len(rows) < 2 or len(best) < 0.7 * len(cols) * len(rows):
        return None
    return dict(rows=rows, cols=cols, w=w, h=h, count=len(best))


def detect_grid(img):
    """Cari kisi kartu pada gambar. Kartu terbuka maupun tertutup sama-sama ketemu,
    karena dipisahkan dari latar panel lewat selisih warna."""
    H, W = img.shape[:2]
    best = None
    seen = []
    for bg in dominant_colors(img, 12):
        if any(int(np.abs(bg - o).max()) <= 2 for o in seen):
            continue                      # warna nyaris sama sudah dicoba
        seen.append(bg)
        diff = np.abs(img.astype(np.int16) - bg).max(axis=2)
        m = ((diff > 7) * 255).astype(np.uint8)
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        rects = []
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if w < 48 or h < 48 or w > 0.6 * W or h > 0.6 * H or not 0.85 <= w / h <= 1.18:
                continue
            if cv2.contourArea(c) < 0.75 * w * h:
                continue
            rects.append((x, y, w, h))
        res = lattice_from_rects(rects)
        if res and (best is None or res["count"] > best["count"]):
            best = res
    return best


class Grid:
    """Kisi kartu dalam koordinat layar."""

    def __init__(self, rows, cols, w, h, ox, oy, screen):
        self.nr, self.nc, self.w, self.h = len(rows), len(cols), w, h
        self.rects = [(int(round(ox + cols[c] - w / 2)), int(round(oy + rows[r] - h / 2)), w, h)
                      for r in range(self.nr) for c in range(self.nc)]
        self.n = len(self.rects)
        x0 = min(r[0] for r in self.rects)
        y0 = min(r[1] for r in self.rects)
        x1 = max(r[0] + r[2] for r in self.rects)
        y1 = max(r[1] + r[3] for r in self.rects)
        m = 16
        L, T = max(0, x0 - m), max(0, y0 - m)
        R, B = min(screen[0], x1 + m), min(screen[1], y1 + m)
        self.region = (L, T, R - L, B - T)
        self.neutral = (max(6, x0 - 45), int(self.rects[0][1] + h / 2))

    def center(self, i):
        x, y, w, h = self.rects[i]
        return x + w / 2, y + h / 2

    def same_as(self, other, tol=4):
        return (self.nr, self.nc) == (other.nr, other.nc) and all(
            abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol
            for a, b in zip(self.rects, other.rects))


def locate(grabber, args):
    """Cari grid di jendela AniMemory (cadangan: seluruh layar)."""
    screen = grabber.full()
    H, W = screen.shape[:2]
    areas = []
    win = find_window(args.window)
    if win:
        title, l, t, r, b = win
        l, t, r, b = max(0, l), max(0, t), min(W, r), min(H, b)
        if r - l > 300 and b - t > 300:
            areas.append((f"jendela '{title[:40]}'", (l, t, r, b)))
    areas.append(("seluruh layar", (0, 0, W, H)))
    for label, (l, t, r, b) in areas:
        res = detect_grid(screen[t:b, l:r])
        if res is None:
            continue
        g = Grid(res["rows"], res["cols"], res["w"], res["h"], l, t, (W, H))
        g.area = (l, t, r, b)
        g.label = label
        return g
    raise DetectError("Grid kartu tidak ditemukan. Pastikan semua kartu terlihat di jendela "
                      "dan tidak tertutup jendela lain.")


# --------------------------------------------------------------------------
# Membaca papan
# --------------------------------------------------------------------------
def orange_frac(small):
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
    m = (hsv[:, :, 0] >= 3) & (hsv[:, :, 0] <= 20) & (hsv[:, :, 1] > 130) & (hsv[:, :, 2] > 140)
    return float(m.mean())


def face_dist(a, b):
    """Selisih rata-rata piksel + korelasi grayscale antara dua wajah (32x32)."""
    d = float(np.mean(np.abs(a - b)))
    ga, gb = a.mean(axis=2), b.mean(axis=2)
    sa, sb = ga.std(), gb.std()
    if sa < 1.0 or sb < 1.0:
        c = 1.0 if d < SAME_D else 0.0
    else:
        c = float(np.mean((ga - ga.mean()) * (gb - gb.mean())) / (sa * sb))
    return d, c


class Board:
    def __init__(self, grid, grabber, back=None):
        self.grid, self.grabber, self.back = grid, grabber, back
        self.pyscreen = None

    def frame(self):
        return self.grabber.grab(self.grid.region)

    def crop(self, frame, i, inset):
        x, y, w, h = self.grid.rects[i]
        x -= self.grid.region[0]
        y -= self.grid.region[1]
        ix, iy = int(w * inset), int(h * inset)
        return frame[max(0, y + iy):y + h - iy, max(0, x + ix):x + w - ix]

    def small(self, frame, i, inset=0.12):
        return cv2.resize(self.crop(frame, i, inset), (40, 40), interpolation=cv2.INTER_AREA)

    def corner_lum(self, frame, i):
        c = self.crop(frame, i, 0.03)
        p = [c[:8, :8], c[:8, -8:], c[-8:, :8], c[-8:, -8:]]
        return float(np.mean([cv2.cvtColor(q, cv2.COLOR_RGB2GRAY).mean() for q in p]))

    def build_back(self, frame):
        """Template punggung kartu = median kartu bertanda logo oranye di latar gelap."""
        cands = []
        for i in range(self.grid.n):
            s = self.small(frame, i)
            if orange_frac(s) > 0.015 and self.corner_lum(frame, i) < 75:
                cands.append(cv2.cvtColor(s, cv2.COLOR_RGB2LAB).astype(np.float32))
        if cands:
            self.back = np.median(np.stack(cands), axis=0)
        elif self.back is None:
            raise DetectError("Tidak ada kartu tertutup yang bisa dijadikan acuan. "
                              "Mulai bot saat ada kartu yang masih tertutup.")
        return self.back

    def dists(self, frame):
        out = np.zeros(self.grid.n, np.float32)
        for i in range(self.grid.n):
            s = cv2.cvtColor(self.small(frame, i), cv2.COLOR_RGB2LAB).astype(np.float32)
            out[i] = float(np.mean(np.abs(s - self.back)))
        return out

    def face(self, frame, i):
        f = cv2.resize(self.crop(frame, i, 0.08), (32, 32), interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(f, (3, 3), 0).astype(np.float32)

    @staticmethod
    def _gray_small(frame):
        s = cv2.resize(frame, (0, 0), fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(s, cv2.COLOR_RGB2GRAY).astype(np.int16)

    def _blocks(self, ignore):
        rx, ry = self.grid.region[0], self.grid.region[1]
        out = []
        for i, (x, y, w, h) in enumerate(self.grid.rects):
            if i in ignore:
                continue
            out.append((max(0, (y - ry) // 4), (y - ry + h) // 4, max(0, (x - rx) // 4), (x - rx + w) // 4))
        return out

    def settle(self, ignore=(), min_wait=0.08, timeout=1.3, thr=2.0):
        """Tunggu semua kartu (selain `ignore`) diam, mis. animasi flip selesai.
        Diukur PER KARTU, jadi satu kartu kecil yang masih berputar tetap terdeteksi
        walau grid besar. Return frame terakhir."""
        t0 = time.time()
        nap(min_wait)
        cur = self.frame()
        prev = self._gray_small(cur)
        stable = 0
        while time.time() - t0 < timeout:
            check_stop()
            nap(0.04)
            cur = self.frame()
            g = self._gray_small(cur)
            diff = np.abs(g - prev)
            worst = max((float(diff[y0:y1, x0:x1].mean()) for y0, y1, x0, x1 in self._blocks(ignore)),
                        default=0.0)
            stable = stable + 1 if worst < thr else 0
            prev = g
            if stable >= 2:
                break
        return cur

    def wait_up(self, idxs, timeout=0.9):
        """Tunggu sampai semua kartu di idxs mulai terbuka. True bila terbuka."""
        t0 = time.time()
        while True:
            check_stop()
            d = self.dists(self.frame())
            if all(d[i] > DOWN_T for i in idxs):
                return True
            if time.time() - t0 > timeout:
                return False
            nap(0.03)

    def wait_down(self, idxs, timeout=4.0):
        """Tunggu sampai semua kartu di idxs menutup kembali. Return (berhasil, frame terakhir)."""
        t0 = time.time()
        while True:
            check_stop()
            fr = self.frame()
            d = self.dists(fr)
            if all(d[i] < DOWN_T for i in idxs):
                return True, fr
            if time.time() - t0 > timeout:
                return False, None
            nap(0.05)


# --------------------------------------------------------------------------
# Strategi permainan
# --------------------------------------------------------------------------
class Level:
    def __init__(self, board, args, grabber):
        self.b, self.args, self.grabber = board, args, grabber
        self.n = board.grid.n
        self.matched = set()
        self.pid = {}                              # kartu -> id wajah
        self.id_feat = {}                          # id -> fitur wajah
        self.id_pos = collections.defaultdict(set)  # id -> posisi kartu
        self.next_id = 0
        self.flips = 0
        self.cannot = set()                        # pasangan kartu yang terbukti BUKAN kembar
        self.pick_rot = 0                          # rotasi pemilihan kartu agar tidak selalu index terkecil
        self.click_fail = collections.Counter()    # kartu -> jumlah klik yang gagal membuka

    # ---- identitas wajah
    def assign(self, i, feat):
        best = None
        for j, f in self.id_feat.items():
            pos = self.id_pos[j]
            if i not in pos and len(pos) >= 2:
                continue
            if any(frozenset((i, k)) in self.cannot for k in pos):
                continue
            d, c = face_dist(feat, f)
            if d < SAME_D and c > SAME_C and (best is None or d < best[0]):
                best = (d, j)
        if best is None:
            j = self.next_id
            self.next_id += 1
            self.id_feat[j] = feat
        else:
            j = best[1]
        self.pid[i] = j
        self.id_pos[j].add(i)

    def forget(self, i):
        j = self.pid.pop(i, None)
        if j is not None:
            self.id_pos[j].discard(i)
            if not self.id_pos[j]:
                self.id_feat.pop(j, None)

    def merge(self, a, b):
        ja, jb = self.pid[a], self.pid[b]
        if ja == jb:
            return
        self.id_pos[ja] |= self.id_pos[jb]
        for k in self.id_pos[jb]:
            self.pid[k] = ja
        self.id_pos.pop(jb, None)
        self.id_feat.pop(jb, None)

    # ---- aksi
    def click(self, i):
        x, y = self.b.grid.center(i)
        p = pag()
        p.click(x, y)
        p.moveTo(*self.b.grid.neutral)  # jauhkan kursor agar efek hover tidak mengganggu
        self.flips += 1

    def pick_unknown(self, down, exclude=()):
        pool = [i for i in range(self.n) if down[i] and i not in self.matched and i not in exclude
                and self.click_fail[i] < 3]
        if not pool:                               # semua pernah gagal -> abaikan hitungan, coba lagi
            pool = [i for i in range(self.n) if down[i] and i not in self.matched and i not in exclude]
        if not pool:
            raise GameError("Tidak ada kartu tertutup yang bisa diklik.")
        fresh = [i for i in pool if i not in self.pid]
        cands = fresh or pool
        # rotasi supaya tidak selalu kartu index terkecil (anti-loop)
        self.pick_rot += 1
        return cands[self.pick_rot % len(cands)]

    def known_pair(self, down):
        for j, pos in self.id_pos.items():
            cand = [k for k in sorted(pos) if down[k] and k not in self.matched]
            for x in range(len(cand)):
                for y in range(x + 1, len(cand)):
                    if frozenset((cand[x], cand[y])) not in self.cannot:
                        return cand[x], cand[y]
        return None

    def note_closed(self, ups):
        """Kartu-kartu `ups` baru saja tertutup tanpa cocok -> pasangan mereka BUKAN kembar.
        Pid yang menampung >2 kartu (merge keliru) dipecah supaya tidak dipaksa salah lagi."""
        for x in range(len(ups)):
            for y in range(x + 1, len(ups)):
                self.cannot.add(frozenset((ups[x], ups[y])))
        for i in ups:
            j = self.pid.get(i)
            if j is not None and len(self.id_pos.get(j, ())) > 2:
                self.forget(i)                      # akan di-assign ulang saat terbuka lagi

    def check_layout(self):
        """Pastikan halaman tidak bergeser/ter-scroll; sesuaikan posisi bila perlu."""
        try:
            l, t, r, b = self.b.grid.area
            scr = self.grabber.full()
            res = detect_grid(scr[t:b, l:r])
        except Exception:
            return True
        if res is None:
            return True  # mungkin sedang animasi/overlay; jangan panik
        g = self.b.grid
        ng = Grid(res["rows"], res["cols"], res["w"], res["h"], l, t, (scr.shape[1], scr.shape[0]))
        if (ng.nr, ng.nc) != (g.nr, g.nc):
            return False
        if not ng.same_as(g, 3):
            ng.area, ng.label = g.area, g.label
            self.b.grid = ng
        return True

    def report(self, reported):
        now = len(self.matched) // 2
        if now != reported:
            print(f"  pasangan {now}/{self.n // 2}  (klik: {self.flips})")
        return now

    def run(self):
        t0 = time.time()
        n = self.n
        last_down = None
        stall = 0
        steps = 0
        reported = 0
        layout_bad = 0
        frame = None                     # frame siap pakai (mis. dari wait_down)
        while True:
            steps += 1
            check_stop()
            if steps > 60 * n:
                raise GameError("Terlalu banyak langkah tanpa selesai; berhenti demi keamanan.")
            if frame is None:
                frame = self.b.settle(ignore=self.matched)
                if steps % 10 == 0:      # cek halaman tidak bergeser (hanya saat layar diam)
                    layout_bad = 0 if self.check_layout() else layout_bad + 1
                    if layout_bad >= 2:
                        raise GameError("Tata letak kartu berubah (level baru / halaman bergeser).")
                    frame = self.b.frame()
            cur = frame
            frame = None
            dd = self.b.dists(cur)
            down = dd < DOWN_T

            # kartu yang dianggap cocok tetapi tertutup lagi -> koreksi diri
            wrong = [i for i in self.matched if down[i]]
            if wrong:
                pairs = {frozenset((i, k)) for i in wrong for k in self.id_pos.get(self.pid.get(i), ())
                         if k != i}
                self.cannot |= pairs
            for i in wrong:
                self.matched.discard(i)
                self.forget(i)

            ups = [i for i in range(n) if not down[i] and i not in self.matched]
            for i in ups:
                if i not in self.pid:
                    self.assign(i, self.b.face(cur, i))

            # dua kartu terbuka dengan wajah sama = pasangan cocok
            by = collections.defaultdict(list)
            for i in ups:
                by[self.pid[i]].append(i)
            found = []
            for lst in by.values():
                if len(lst) >= 2:
                    found.extend(sorted(lst)[:2])   # pid >2 = merge keliru; ambil 2 saja
            if found:
                self.matched.update(found)
                reported = self.report(reported)
                if len(self.matched) >= n - (n % 2):
                    return time.time() - t0     # pasangan terakhir: pasti cocok (eliminasi)
                ups = [i for i in ups if i not in self.matched]
                last_down = None
            if len(self.matched) >= n - (n % 2):
                return time.time() - t0

            # tidak ada perubahan setelah klik -> hitung sebagai macet
            sig = tuple(bool(v) for v in down)
            stall = stall + 1 if sig == last_down else 0
            last_down = sig
            if stall >= 4:
                raise GameError("Game tidak merespons klik (waktu habis / game berakhir / "
                                "jendela tertutup?).")

            if len(ups) >= 2:
                ok, _ = self.b.wait_down(ups, timeout=4.0)
                frame = None             # tunggu layar benar-benar diam sebelum klik lagi
                if not ok:
                    if len(ups) == 2:    # tetap terbuka -> sebenarnya cocok (id salah pisah)
                        self.merge(ups[0], ups[1])
                        self.matched.update(ups)
                        reported = self.report(reported)
                        if len(self.matched) >= n - (n % 2):
                            return time.time() - t0
                        frame = None
                    else:
                        raise GameError("Lebih dari dua kartu terbuka dan tidak menutup.")
                else:
                    self.note_closed(ups)  # kartu tutup tanpa cocok -> pasangan ini BUKAN kembar
                last_down = None
                continue

            if len(ups) == 1:
                a = ups[0]
                partner = [k for k in sorted(self.id_pos[self.pid[a]])
                           if k != a and k not in self.matched and down[k]
                           and frozenset((a, k)) not in self.cannot]
                target = partner[0] if partner else self.pick_unknown(down, exclude={a})
                self.click(target)
                if not self.b.wait_up([target]):
                    self.click_fail[target] += 1      # klik meleset; pick_unknown akan menghindarinya
                continue

            pair = self.known_pair(down)
            if pair:
                self.click(pair[0])
                time.sleep(0.06)
                self.click(pair[1])
                self.b.wait_up(list(pair))
            else:
                t = self.pick_unknown(down)
                self.click(t)
                if not self.b.wait_up([t]):
                    self.click_fail[t] += 1


# --------------------------------------------------------------------------
# Alur utama
# --------------------------------------------------------------------------
def save_debug(grid, board, path="animemory_debug.png"):
    shot = cv2.cvtColor(board.grabber.full(), cv2.COLOR_RGB2BGR)
    frame = board.frame()
    d = board.dists(frame)
    for i, (x, y, w, h) in enumerate(grid.rects):
        col = (0, 255, 0) if d[i] < DOWN_T else (0, 165, 255)
        cv2.rectangle(shot, (x, y), (x + w, y + h), col, 3)
        cv2.putText(shot, str(i), (x + 8, y + 28), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 4)
        cv2.putText(shot, str(i), (x + 8, y + 28), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    cv2.imwrite(path, shot)
    print(f"Gambar debug disimpan: {path} (hijau = tertutup, oranye = terbuka)")


def start_board(grabber, args, cache):
    grid = locate(grabber, args)
    board = Board(grid, grabber, cache.get("back"))
    board.build_back(board.frame())
    cache["back"] = board.back
    return grid, board


def wait_next_level(grabber, args, cache, timeout):
    """Tunggu sampai level baru muncul (kartu tertutup semua), lalu kembalikan board."""
    nap(args.next_delay)
    t0 = time.time()
    seen = 0
    misses = 0
    while time.time() - t0 < timeout:
        check_stop()
        try:
            grid = locate(grabber, args)
            board = Board(grid, grabber, cache.get("back"))
            frame = board.frame()
            d = board.dists(frame) if board.back is not None else None
            if d is not None and float(np.mean(d < DOWN_T)) >= 0.95:
                seen += 1
                if seen >= 2:               # konfirmasi dua kali agar bukan transisi
                    board.build_back(board.frame())
                    cache["back"] = board.back
                    return grid, board
            else:
                seen = 0
                misses += 1
                # back template kadang tidak cocok di level baru -> bangun ulang dari frame ini
                if misses >= 4 and board.back is not None:
                    try:
                        board.back = None
                        board.build_back(frame)
                        cache["back"] = board.back
                        misses = 0
                    except DetectError:
                        pass
        except DetectError:
            seen = 0
        nap(0.35)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="hanya satu level")
    ap.add_argument("--levels", type=int, default=0, help="maksimal jumlah level (0 = tanpa batas)")
    ap.add_argument("--detect-only", action="store_true", help="hanya tes deteksi, tidak mengklik")
    ap.add_argument("--debug", action="store_true", help="simpan animemory_debug.png")
    ap.add_argument("--delay", type=float, default=1.0, help="jeda sebelum mulai (detik)")
    ap.add_argument("--next-delay", type=float, default=1.0,
                    help="jeda setelah level selesai sebelum mencari level baru")
    ap.add_argument("--next-timeout", type=float, default=40.0,
                    help="batas tunggu level berikutnya (detik)")
    ap.add_argument("--window", default="animemory", help="kata kunci judul jendela")
    args = ap.parse_args()

    if _IMPORT_ERROR is not None:
        raise RuntimeError(f"Library belum lengkap: {_IMPORT_ERROR}\n"
                           "Jalankan: py -m pip install opencv-python pillow numpy pyautogui mss")
    pag()
    grabber = Grabber()
    print("=" * 56)
    print("AniMemory Auto Solver v1 - Windows (auto detect)")
    print("=" * 56)
    print("Buka halaman AniMemory; semua kartu harus terlihat di jendela.")
    active = start_hotkey_listener()
    if active is None:
        print("Stop darurat: mouse ke pojok kiri atas layar / Ctrl+C.")
    else:
        print(">>> Tekan Ctrl+M (atau F8) kapan saja untuk MENGHENTIKAN. <<<")

    cache = {}
    grid, board = start_board(grabber, args, cache)
    print(f"Terdeteksi di {grid.label}: {grid.nr} baris x {grid.nc} kolom = {grid.n} kartu")
    if args.debug or args.detect_only:
        try:
            save_debug(grid, board)
        except Exception as e:
            print(f"(debug gagal: {e})")
    if args.detect_only:
        return
    print(f"Mulai dalam {args.delay:.0f} detik...")
    nap(args.delay)

    level_no = 0
    while True:
        level_no += 1
        print(f"\n=== Level {level_no}: {grid.nr}x{grid.nc} ({grid.n} kartu) ===")
        lv = Level(board, args, grabber)
        try:
            secs = lv.run()
            print(f"Level selesai: {lv.flips} klik, {secs:.1f} detik.")
            ok = True
        except GameError as e:
            print(f"\nBerhenti: {e}")
            ok = False
        if ok and (args.once or (args.levels and level_no >= args.levels)):
            break
        if ok:
            print("Menunggu level berikutnya...")
            nxt = wait_next_level(grabber, args, cache, args.next_timeout)
            if nxt is not None:
                grid, board = nxt
                continue
            print("Level baru tidak terdeteksi dalam batas waktu; coba deteksi ulang otomatis...")
            nap(1.0)
            try:
                grid, board = start_board(grabber, args, cache)
                continue
            except DetectError as e:
                print(e)
                break
        ans = prompt_key("[Enter]=deteksi ulang & lanjut | q=keluar: ")
        if ans == "q":
            break
        try:
            grid, board = start_board(grabber, args, cache)
        except DetectError as e:
            print(e)
            break


def prompt_key(msg):
    """Seperti input() tapi sadar Ctrl+M (msvcrt, Windows)."""
    print(msg, end="", flush=True)
    try:
        import msvcrt
        while True:
            check_stop()
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    print()
                    return ""
                if ch.lower() == "q":
                    print()
                    return "q"
            time.sleep(0.05)
    except ImportError:
        return input().strip().lower()


if __name__ == "__main__":
    try:
        main()
    except StopRequested:
        print("\nDihentikan (Ctrl+M).")
    except KeyboardInterrupt:
        print("\nDihentikan pengguna.")
    except Exception as e:
        if type(e).__name__ == "FailSafeException":
            print("\nStop darurat (mouse di pojok kiri atas).")
        else:
            print(f"\nERROR: {e}", file=sys.stderr)
        sys.exit(1)