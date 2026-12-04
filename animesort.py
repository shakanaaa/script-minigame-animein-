"""
AniSort Auto Solver v3.1 (Windows)
----------------------------------
Bot untuk game AniSort (teman.animein.net/games/anisort). Dua jenis soal:
  * "susun judul"           -> kata/potongan judul acak, urutkan kiri ke kanan.
  * "susun potongan gambar" -> strip gambar acak, urutkan kiri ke kanan.

Cara kerja (tanpa seleksi mouse):
  1. Menemukan jendela browser "AniSort", kotak jawaban, nampan potongan, dan
     tombol Jawab secara otomatis.
  2. Soal gambar : mode dideteksi dari mayoritas potongan; urutan dicari dengan
                   warna Lab, gradien, dan pencarian jalur top-k (Held-Karp).
     Soal judul  : OCR tiap kartu, dicocokkan ke cache / AniList / Jikan
                   (+ MyAnimeList bila MAL_CLIENT_ID diset) / daftar bawaan.
  3. Memindahkan potongan satu per satu (klik; otomatis pindah ke drag bila
     klik tidak memindahkan), membaca layar lagi tiap langkah, lalu klik Jawab.
  4. Lanjut ke soal berikutnya; setelah game selesai klik "Main Lagi"/"Game Baru".

Perubahan v3.1:
  * Layar hasil (kartu 'Jawaban benar' di antara kotak) tidak lagi dianggap soal baru.
  * find_new_game memakai tangkapan jendela (koordinat benar) dan OCR bersama.
  * Susunan gambar ambigu -> tetap dijawab (coba top-k bila ditolak); --strict-image untuk berhenti.
  * Top-k jalur kini benar-benar top-k; kode pencarian jalur digabung.
  * Biaya sambungan: konversi Lab dihitung sekali per strip (jauh lebih cepat).
  * Verifikasi sesudah Jawab memakai polling, bukan satu cuplikan 0,3 detik.
  * Permutasi acak dihapus; ada batas gagal beruntun agar tidak berputar terus.
  * MyAnimeList hanya aktif bila env MAL_CLIENT_ID ada (API butuh client id).
  * Cache hanya menyimpan kecocokan yang sangat yakin.
  * Error yang tadinya ditelan diam-diam kini dicatat (--verbose).
  * stop_hotkey bersifat opsional (ada cadangan bila modulnya tidak ada).

Install:
    py -m pip install opencv-python pillow numpy pyautogui mss rapidocr onnxruntime

Run:
    py anisort_auto_v3.py                full otomatis, ulang game (default)
    py anisort_auto_v3.py --no-loop      berhenti setelah satu game
    py anisort_auto_v3.py --dry          tampilkan solusi saat ini, tanpa klik
    py anisort_auto_v3.py --debug        simpan anisort_debug.png
    py anisort_auto_v3.py --strict-image berhenti bila susunan gambar ambigu
    py anisort_auto_v3.py --verbose      log detail

Stop darurat: mouse ke pojok kiri atas layar, Ctrl+M/F8 (bila stop_hotkey ada),
atau Ctrl+C. Jangan geser/scroll halaman saat bot berjalan.
"""

import argparse
import concurrent.futures
import ctypes
import itertools
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request

try:
    from stop_hotkey import StopRequested, check_stop, nap, start_hotkey_listener
except ImportError:                      # cadangan bila modul hotkey tidak ada
    class StopRequested(Exception):
        pass

    def check_stop():
        return None

    def nap(sec):
        time.sleep(sec)

    def start_hotkey_listener():
        return None

try:
    import cv2
    import numpy as np
except Exception as _e:  # memungkinkan modul diimpor tanpa library
    cv2 = np = None
    _IMPORT_ERROR = _e
else:
    _IMPORT_ERROR = None

log = logging.getLogger("anisort")

_PAG = None
HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "."
CACHE_PATH = os.path.join(HERE, "anisort_cache.json")
UA = {"User-Agent": "anisort-helper/1.0", "Accept": "application/json"}
API_TIMEOUT = 2.5        # batas waktu tiap request API judul (detik)

# ---- konstanta layout & deteksi (satu tempat agar mudah disetel)
JAWAB_DX, JAWAB_DY = 41, 30      # posisi tombol Jawab relatif ke kiri-bawah nampan
RESET_DX = 131                   # posisi tombol Reset (x relatif ke kiri nampan)
UNIFORM_MIN = 0.52               # keseragaman latar minimum agar dianggap kartu teks
EDGE_DENSITY_MAX = 0.115         # kepadatan tepi maksimum kartu teks
SAME_SIG = 8.0                   # ambang "soal sama" (jarak tanda tangan)
DP_MAX_N = 12                    # batas Held-Karp; di atasnya beam search
BEAM_WIDTH = 700
CACHE_MEAN_MAX = 0.10            # syarat menyimpan judul ke cache
CACHE_MAX_MAX = 0.30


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
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            log.debug("DPI awareness gagal diaktifkan", exc_info=True)


enable_dpi_awareness()


class GameError(RuntimeError):
    pass


class Stale(RuntimeError):
    """Soal berubah di tengah pengerjaan (waktu habis / soal baru)."""


# --------------------------------------------------------------------------
# Screen capture & window
# --------------------------------------------------------------------------
class Grabber:
    def __init__(self):
        self.sct = None
        try:
            import mss
            self.sct = mss.MSS()
        except Exception:
            log.debug("mss tidak tersedia, pakai pyautogui", exc_info=True)
            self.sct = None

    def full(self):
        return np.asarray(pag().screenshot().convert("RGB"))

    def grab(self, region):
        l, t, w, h = [int(round(v)) for v in region]
        if self.sct is not None:
            try:
                shot = self.sct.grab({"left": l, "top": t, "width": w, "height": h})
                return np.ascontiguousarray(np.asarray(shot)[:, :, 2::-1])
            except Exception:
                log.debug("mss grab gagal, beralih ke pyautogui", exc_info=True)
                self.sct = None
        return np.asarray(pag().screenshot(region=(l, t, w, h)).convert("RGB"))


def find_window(keyword="anisort"):
    """Cari jendela browser berjudul 'AniSort'. Return (judul, l, t, r, b) atau None."""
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
                log.debug("callback EnumWindows gagal", exc_info=True)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        log.debug("find_window gagal", exc_info=True)
        return None
    if not found:
        return None
    browsers = ("brave", "chrome", "edge", "firefox", "opera", "vivaldi", "browser")
    return max(found, key=lambda w: (any(b in w[0].lower() for b in browsers),
                                     (w[3] - w[1]) * (w[4] - w[2])))


# --------------------------------------------------------------------------
# Deteksi layout: kotak jawaban, nampan, potongan, tombol
# --------------------------------------------------------------------------
def box_chains(img):
    """Kelompok kotak gelap kebiruan yang lebar dan bertumpuk (urut dari atas)."""
    r, g, b = cv2.split(img)
    blue = cv2.compare(cv2.subtract(b, r), 4, cv2.CMP_GT)                # b - r >= 5
    dark = cv2.compare(cv2.max(cv2.max(r, g), b), 69, cv2.CMP_LE)        # max < 70
    m = cv2.bitwise_and(blue, dark)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rects = []
    for c in cnts:
        x, y, w, h = cv2.boundingRect(c)
        if w >= 250 and h >= 60 and cv2.contourArea(c) >= 0.8 * w * h:
            rects.append((x, y, w, h))
    rects.sort(key=lambda r: r[1])
    chains, cur = [], []
    for r in rects:
        if cur and abs(cur[-1][0] - r[0]) <= 6 and abs(cur[-1][2] - r[2]) <= 6 \
                and 0 <= r[1] - (cur[-1][1] + cur[-1][3]) <= 60:
            cur.append(r)
        else:
            if cur:
                chains.append(cur)
            cur = [r]
    if cur:
        chains.append(cur)
    return chains


def find_boxes(img):
    """(kotak jawaban, nampan) = dua kotak bertumpuk. Tiga kotak bertumpuk berarti layar
    hasil ("Jawaban benar" muncul di antara keduanya): itu bukan soal, jadi return None."""
    chains = box_chains(img)
    if any(len(c) >= 3 for c in chains):
        return None
    for c in chains:
        if len(c) == 2:
            return c[0], c[1]
    return None


def is_reveal(img):
    """True bila layar sedang menampilkan kartu 'Jawaban benar' (tiga kotak bertumpuk)."""
    return any(len(c) >= 3 for c in box_chains(img))


def box_bg(img, box):
    x, y, w, h = box
    patches = [img[y + 6:y + 10, x + 6:x + 10], img[y + 6:y + 10, x + w - 10:x + w - 6],
               img[y + h - 10:y + h - 6, x + 6:x + 10], img[y + h - 10:y + h - 6, x + w - 10:x + w - 6]]
    return np.median(np.stack([p.reshape(-1, 3).mean(0) for p in patches]), axis=0)


def find_pieces(img, box, inset=4):
    """Potongan di dalam kotak, urut baris lalu kiri-ke-kanan."""
    x, y, w, h = box
    sub = img[y + inset:y + h - inset, x + inset:x + w - inset]
    bg = box_bg(img, box)
    diff = np.abs(sub.astype(np.int16) - bg.astype(np.int16)).max(axis=2)
    m = ((diff > 10) * 255).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for c in cnts:
        px, py, pw, ph = cv2.boundingRect(c)
        if pw < 18 or ph < 18 or pw / ph > 12 or ph / pw > 12:
            continue
        out.append((x + inset + px, y + inset + py, pw, ph))
    if out:
        mh = max(1.0, 0.6 * float(np.median([r[3] for r in out])))
        out.sort(key=lambda r: (round((r[1] + r[3] / 2) / mh), r[0]))
    return out


def piece_kind(img, r):
    """Klasifikasi satu potongan dari keseragaman latar dan kepadatan tepi."""
    x, y, w, h = r
    c = img[y + 3:y + h - 3, x + 3:x + w - 3]
    if c.size == 0 or c.shape[0] < 4 or c.shape[1] < 4:
        return "image"
    flat = c.reshape(-1, 3).astype(np.int16)
    med = np.median(flat, axis=0)
    uniform = float((np.abs(flat - med).max(axis=1) < 14).mean())
    gray = cv2.cvtColor(c, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 55, 135)
    edge_density = float(np.count_nonzero(edges)) / max(1, edges.size)
    return "chip" if uniform >= UNIFORM_MIN and edge_density <= EDGE_DENSITY_MAX else "image"


def classify_pieces(img, rects):
    """Mayoritas potongan menentukan mode, bukan strip pertama saja."""
    if not rects:
        return None
    votes = [piece_kind(img, r) for r in rects]
    return "chip" if votes.count("chip") > len(votes) / 2 else "image"


def sig(img, r):
    x, y, w, h = r
    c = img[y + 3:y + h - 3, x + 3:x + w - 3]
    return cv2.resize(c, (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32)


def sig_dist(a, b):
    return float(np.mean(np.abs(a - b)))


class Layout:
    def __init__(self, img, ans, tray):
        self.ans, self.tray = ans, tray
        self._img = img
        self.tray_pieces = find_pieces(img, tray)
        self._ans_pieces = None
        self._kind, self._kind_done = None, False
        x0, y1 = tray[0], tray[1] + tray[3]
        self.jawab = (x0 + JAWAB_DX, y1 + JAWAB_DY)
        self.reset = (x0 + RESET_DX, y1 + JAWAB_DY)

    @property
    def ans_pieces(self):
        if self._ans_pieces is None:
            self._ans_pieces = find_pieces(self._img, self.ans)
        return self._ans_pieces

    @property
    def kind(self):
        if not self._kind_done:
            self._kind, self._kind_done = classify_pieces(self._img, self.tray_pieces), True
        return self._kind

    @kind.setter
    def kind(self, value):
        self._kind, self._kind_done = value, True


def detect_layout(img):
    bx = find_boxes(img)
    return Layout(img, *bx) if bx else None


def find_new_game(img, ocr=None):
    """Cari tombol 'Main Lagi' / 'Game Baru' pada `img` (koordinat relatif jendela).

    Return (x, y) tengah tombol atau None."""
    # Metode 1: filter warna tombol (oranye/kuning)
    hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV)
    m = ((hsv[:, :, 0] >= 3) & (hsv[:, :, 0] <= 30) & (hsv[:, :, 1] > 100)
         & (hsv[:, :, 2] > 150)).astype(np.uint8) * 255
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rs = [cv2.boundingRect(c) for c in cnts]
    rs = [q for q in rs if q[2] >= 300 and 20 <= q[3] <= 80]
    if rs:
        return (rs[0][0] + rs[0][2] // 2, rs[0][1] + rs[0][3] // 2)

    # Metode 2: OCR bersama (read_full memberi pusat kotak teks)
    if ocr is not None and ocr.kind is not None:
        for text, _score, cx, cy in ocr.read_full(img):
            low = text.lower()
            if cx is not None and ("main lagi" in low or "game baru" in low):
                return (int(cx), int(cy))
    return None


# --------------------------------------------------------------------------
# Soal gambar: urutkan strip lewat kesinambungan tepi
# --------------------------------------------------------------------------
def strip_arrays(img, rects, ix=3, iy=9):
    """Ambil isi strip tanpa bingkai kartu; hasil tetap dalam RGB."""
    out = []
    for x, y, w, h in rects:
        x0, x1 = x + ix, x + w - ix
        y0, y1 = y + iy, y + h - iy
        crop = img[max(0, y0):max(0, y1), max(0, x0):max(0, x1)]
        if crop.size:
            out.append(crop.astype(np.uint8))
    return out


def _robust_mean(values, trim=0.08):
    """Rata-rata tahan-noise agar beberapa piksel ekstrem tidak mendominasi."""
    a = np.asarray(values, dtype=np.float32).reshape(-1)
    if a.size == 0:
        return 0.0
    cap = float(np.quantile(a, 1.0 - trim)) if a.size > 8 else float(a.max())
    return float(np.minimum(a, cap).mean())


def _lab_strip(strip, target_h=None):
    """Smoothing ringan dan konversi ke Lab agar beda warna lebih stabil."""
    a = np.asarray(strip)
    if a.ndim != 3 or a.shape[2] < 3 or a.shape[0] < 2 or a.shape[1] < 3:
        raise ValueError("Format strip gambar tidak valid")
    a = np.clip(a[:, :, :3], 0, 255).astype(np.uint8)
    if target_h and a.shape[0] != target_h:
        nw = max(3, int(round(a.shape[1] * target_h / a.shape[0])))
        mode = cv2.INTER_AREA if target_h < a.shape[0] else cv2.INTER_CUBIC
        a = cv2.resize(a, (nw, target_h), interpolation=mode)
    smooth = cv2.GaussianBlur(a, (3, 3), 0.55)
    return cv2.cvtColor(smooth, cv2.COLOR_RGB2LAB).astype(np.float32)


def lab_strips(arrs):
    """Konversi Lab sekali per strip, dengan tinggi seragam."""
    h = min(a.shape[0] for a in arrs)
    return [_lab_strip(a, h) for a in arrs]


def edge_cost_lab(l, r):
    """Biaya menyambungkan strip l -> r (sudah Lab); lebih kecil = lebih cocok.

    Mengukur kesinambungan gradien warna di sambungan, perubahan gradien
    horizontal, dan kesinambungan garis/tekstur vertikal."""
    if l.shape[0] < 3 or l.shape[1] < 3 or r.shape[1] < 3:
        return float("inf")
    left = l[:, -1, :]
    right = r[:, 0, :]
    jump = right - left
    grad_l = left - l[:, -2, :]
    grad_r = r[:, 1, :] - right

    seam_l = np.abs(jump - grad_l)
    seam_r = np.abs(jump - grad_r)
    seam = 0.5 * (_robust_mean(seam_l) + _robust_mean(seam_r))
    horizontal = _robust_mean(np.abs(grad_l - grad_r))

    gy_l = np.diff(left, axis=0)
    gy_r = np.diff(right, axis=0)
    vertical = _robust_mean(np.abs(gy_l - gy_r))
    color_jump = _robust_mean(np.abs(jump))

    # Bobot warna langsung rendah supaya garis tegas pada gambar anime tidak
    # otomatis dianggap sambungan yang salah.
    return float(0.48 * seam + 0.22 * horizontal + 0.20 * vertical + 0.10 * color_jump)


def cost_matrix(arrs):
    labs = lab_strips(arrs)
    n = len(labs)
    return [[0.0 if i == j else edge_cost_lab(labs[i], labs[j]) for j in range(n)]
            for i in range(n)]


def _push_topk(bucket, item, k):
    """Simpan k kandidat termurah (terurut menaik) pada satu state DP."""
    if len(bucket) >= k and item[0] >= bucket[-1][0]:
        return
    i = len(bucket)
    while i > 0 and bucket[i - 1][0] > item[0]:
        i -= 1
    bucket.insert(i, item)
    del bucket[k:]


def top_paths(C, k=3):
    """k jalur Hamilton terbuka termurah. Return (daftar urutan, daftar biaya)."""
    n = len(C)
    if n == 0:
        return [[]], [0.0]
    if n == 1:
        return [[0]], [0.0]
    k = max(1, k)

    if n <= DP_MAX_N:                       # Held-Karp top-k
        size = 1 << n
        dp = [[[] for _ in range(n)] for _ in range(size)]
        for i in range(n):
            dp[1 << i][i] = [(0.0, -1, -1)]
        for mask in range(1, size):
            row = dp[mask]
            for last in range(n):
                for rank, entry in enumerate(row[last]):
                    cur = entry[0]
                    for nxt in range(n):
                        bit = 1 << nxt
                        if mask & bit:
                            continue
                        _push_topk(dp[mask | bit][nxt],
                                   (cur + float(C[last][nxt]), last, rank), k)
        full = size - 1
        finals = [(entry[0], last, rank)
                  for last in range(n) for rank, entry in enumerate(dp[full][last])]
        finals.sort(key=lambda x: x[0])

        def rebuild(last, rank):
            mask, order = full, []
            while last >= 0:
                order.append(last)
                _cost, prev, prev_rank = dp[mask][last][rank]
                mask ^= (1 << last)
                last, rank = prev, prev_rank
            return order[::-1]

        top = finals[:k]
        return [rebuild(l, r) for _c, l, r in top], [c for c, _l, _r in top]

    beam = [(0.0, (i,), 1 << i) for i in range(n)]      # beam search untuk n besar
    for _depth in range(1, n):
        expanded = []
        for cost, path, mask in beam:
            last = path[-1]
            for nxt in range(n):
                bit = 1 << nxt
                if not mask & bit:
                    expanded.append((cost + float(C[last][nxt]), path + (nxt,), mask | bit))
        expanded.sort(key=lambda item: item[0])
        beam = expanded[:BEAM_WIDTH]
        if not beam:
            break
    if not beam:
        return [list(range(n))], [float("inf")]
    top = beam[:k]
    return [list(p) for _c, p, _m in top], [c for c, _p, _m in top]


def order_strips(arrs, top_k=3):
    """Return (orders, costs, C): k urutan terbaik, biayanya, dan matriks biaya."""
    if not arrs:
        return [[]], [0.0], []
    C = cost_matrix(arrs) if len(arrs) > 1 else [[0.0]]
    orders, costs = top_paths(C, top_k)
    return orders, costs, C


# --------------------------------------------------------------------------
# OCR kartu judul
# --------------------------------------------------------------------------
def tight_text(img, r, height=48, margin=4):
    """Potong rapat di sekitar teks lalu skala ke tinggi tetap (jauh lebih akurat untuk OCR)."""
    x, y, w, h = r
    c = img[y + 4:y + h - 4, x + 4:x + w - 4]
    g = cv2.cvtColor(c, cv2.COLOR_RGB2GRAY).astype(np.float32)
    mask = np.abs(g - np.median(g)) > 40
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return None
    x0, x1 = max(0, xs.min() - margin), min(g.shape[1], xs.max() + margin + 1)
    y0, y1 = max(0, ys.min() - margin), min(g.shape[0], ys.max() + margin + 1)
    t = cv2.cvtColor(c[y0:y1, x0:x1], cv2.COLOR_RGB2GRAY)
    t = cv2.normalize(t, None, 0, 255, cv2.NORM_MINMAX)
    if np.median(t) < 128:
        t = 255 - t                         # teks gelap di latar terang
    t = cv2.resize(t, None, fx=height / t.shape[0], fy=height / t.shape[0],
                   interpolation=cv2.INTER_CUBIC)
    t = cv2.copyMakeBorder(t, 6, 6, 10, 10, cv2.BORDER_REPLICATE)
    return cv2.cvtColor(t, cv2.COLOR_GRAY2RGB)


class OCR:
    """rapidocr (utama) -> rapidocr_onnxruntime -> pytesseract -> None."""

    def __init__(self):
        self.kind, self.eng = None, None
        logging.getLogger("RapidOCR").setLevel(logging.CRITICAL)
        try:
            from rapidocr import RapidOCR
            self.eng = RapidOCR()
            self.kind = "rapidocr"
            logging.getLogger("RapidOCR").setLevel(logging.CRITICAL)
            return
        except Exception:
            log.debug("rapidocr baru tidak tersedia", exc_info=True)
        try:
            from rapidocr_onnxruntime import RapidOCR
            self.eng = RapidOCR()
            self.kind = "rapidocr_old"
            return
        except Exception:
            log.debug("rapidocr_onnxruntime tidak tersedia", exc_info=True)
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            self.eng = pytesseract
            self.kind = "tesseract"
        except Exception:
            log.debug("pytesseract tidak tersedia", exc_info=True)
            self.kind = None

    def _one(self, im):
        if self.kind == "rapidocr":
            o = self.eng(im, use_det=False, use_cls=False, use_rec=True)
            if o is not None and getattr(o, "txts", None):
                return str(o.txts[0]), float(o.scores[0])
        elif self.kind == "rapidocr_old":
            res, _ = self.eng(im, use_det=False, use_cls=False, use_rec=True)
            if res:
                return str(res[0][0]), float(res[0][1])
        elif self.kind == "tesseract":
            txt = self.eng.image_to_string(im, config="--psm 7").strip()
            if txt:
                return txt, 0.5
        return None

    def read(self, img, rect):
        """Beberapa kandidat (teks, skor) dari berbagai ukuran, skor terbaik dulu.

        Berhenti lebih awal bila hasilnya sudah sangat yakin."""
        out = {}
        for hgt in (48, 32, 64):
            im = tight_text(img, rect, hgt)
            if im is None:
                continue
            r = self._one(im)
            if r and r[0].strip():
                t = r[0].strip()
                out[t] = max(out.get(t, 0.0), r[1])
                if r[1] >= 0.82:
                    break
        return sorted(out.items(), key=lambda kv: -kv[1])

    def read_full(self, im):
        """OCR bebas lokasi (deteksi + pengenalan). Return list (teks, skor, cx, cy)."""
        try:
            if self.kind == "rapidocr":
                o = self.eng(im)
                if o is not None and getattr(o, "txts", None):
                    boxes = getattr(o, "boxes", None)
                    boxes = [] if boxes is None else list(boxes)
                    out = []
                    for i, t in enumerate(o.txts):
                        cx = cy = None
                        if i < len(boxes) and boxes[i] is not None:
                            xs = [float(p[0]) for p in boxes[i]]
                            ys = [float(p[1]) for p in boxes[i]]
                            cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
                        out.append((str(t), float(o.scores[i]), cx, cy))
                    return out
            elif self.kind == "rapidocr_old":
                res, _ = self.eng(im)
                out = []
                for item in (res or []):
                    bx, t, s = item[0], item[1], item[2]
                    xs = [float(p[0]) for p in bx]
                    ys = [float(p[1]) for p in bx]
                    out.append((str(t), float(s), (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2))
                return out
            elif self.kind == "tesseract":
                txt = self.eng.image_to_string(im, config="--psm 6").strip()
                return [(txt, 0.5, None, None)] if txt else []
        except Exception:
            log.debug("read_full gagal", exc_info=True)
            return []
        return []


def parse_benar(items):
    """Dari hasil OCR bebas lokasi, ambil judul sesudah kata 'benar'
    (mis. "Jawaban benar: Dogulwang" -> "Dogulwang"). Return string atau None."""
    if not items:
        return None
    have_xy = all(it[2] is not None for it in items)
    if have_xy:
        lines = []
        for it in sorted(items, key=lambda it: (it[3], it[2])):
            for ln in lines:
                if abs(ln[0] - it[3]) <= 14:
                    ln[1].append((it[2], it[0]))
                    break
            else:
                lines.append([it[3], [(it[2], it[0])]])
        texts = [" ".join(t for _x, t in sorted(ln[1])) for ln in lines]
    else:
        texts = [" ".join(it[0] for it in items)]
    for idx, line in enumerate(texts):
        m = re.search(r"benar\b\s*[:\-]?\s*(.*)$", line, re.I)
        if not m:
            continue
        rest = re.sub(r"\s+", " ", m.group(1)).strip(" .:;|-")
        if rest:
            return rest
        if idx + 1 < len(texts):                     # label sendirian -> judul di baris berikutnya
            nxt = re.sub(r"\s+", " ", texts[idx + 1]).strip(" .:;|-")
            if nxt and not re.search(r"benar", nxt, re.I):
                return nxt
    return None


# --------------------------------------------------------------------------
# Pengurutan judul
# --------------------------------------------------------------------------
CONF = str.maketrans({"l": "i", "1": "i", "|": "i", "0": "o"})


def norm(s):
    return re.sub(r"[\W_]+", "", s.lower(), flags=re.UNICODE).translate(CONF)


def lev(a, b):
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def tok_cost(cands, token):
    nt = norm(token)
    best = 1.0
    for text, _score in cands:
        nc = norm(text)
        d = lev(nc, nt) / max(1, len(nc), len(nt))
        best = min(best, d)
    return best


def assign(chips, tokens):
    """Cocokkan kartu ke token judul dengan biaya minimum (DP himpunan bagian).

    Return (biaya per kartu, posisi token per kartu)."""
    n = len(chips)
    cost = [[tok_cost(chips[i], tokens[j]) for j in range(n)] for i in range(n)]
    if n > 12:                                   # terlalu besar untuk DP: serakah
        best, used = [], set()
        for i in range(n):
            j = min((j for j in range(n) if j not in used), key=lambda j: cost[i][j])
            used.add(j)
            best.append(j)
        return [cost[i][best[i]] for i in range(n)], best
    INF = float("inf")
    dp = [INF] * (1 << n)
    par = [None] * (1 << n)
    dp[0] = 0.0
    for mask in range(1 << n):
        if dp[mask] == INF:
            continue
        i = bin(mask).count("1")                 # kartu ke-i dicocokkan berikutnya
        if i >= n:
            continue
        for j in range(n):
            if mask & (1 << j):
                continue
            nm = mask | (1 << j)
            c = dp[mask] + cost[i][j]
            if c < dp[nm]:
                dp[nm] = c
                par[nm] = (mask, j)
    best = [0] * n
    mask = (1 << n) - 1
    for i in range(n - 1, -1, -1):
        mask, j = par[mask]
        best[i] = j
    return [cost[i][best[i]] for i in range(n)], best


def segment(target, parts, node_cap=200_000):
    """Cocokkan judul yang dipecah jadi potongan huruf (bukan per kata).

    Contoh: judul "Dogulwang" dengan kartu OCR "an lw g gu Do" -> urutan Do gu lw an g.
    target: teks judul; parts: teks kartu SUDAH dinormalisasi, urut sesuai indeks kartu.
    Return (biaya per kartu, posisi awal tiap kartu di target) atau None."""
    n = len(parts)
    if n < 2 or n > 10:
        return None
    T = norm(target)
    total = len(T)
    if total == 0 or any(not p for p in parts):
        return None
    best = None          # (total biaya, urutan penempatan [(indeks kartu, posisi awal)])
    nodes = [0]

    def rec(p, mask, cost, placed):
        nonlocal best
        if best is not None and cost >= best[0]:
            return
        nodes[0] += 1
        if nodes[0] > node_cap:
            return
        if mask == (1 << n) - 1:
            if p == total:
                best = (cost, placed[:])
            return
        cands = []
        for i in range(n):
            if mask & (1 << i):
                continue
            L = len(parts[i])
            if p + L > total:
                continue
            c = lev(T[p:p + L], parts[i]) / L
            if c <= 0.6:
                cands.append((c, -L, i))
        for c, _nl, i in sorted(cands):        # yang pas persis dicoba lebih dulu
            rec(p + len(parts[i]), mask | (1 << i), cost + c, placed + [(i, p)])

    rec(0, 0, 0.0, [])
    if best is None:
        return None
    costs, starts = [0.0] * n, [0] * n
    for i, s in best[1]:
        costs[i] = lev(T[s:s + len(parts[i])], parts[i]) / max(1, len(parts[i]))
        starts[i] = s
    return costs, starts


def acceptable(costs, chips, toks):
    """Terima kecocokan hanya bila meyakinkan.

    * ketat   : salah baca kecil saja (rata-rata <= 0.2, tiap kartu <= 0.4)
    * longgar : tepat SATU kartu jelek, hanya bila kartu itu memang pantas salah baca
                (keyakinan OCR rendah atau kata sangat pendek) dan semua kartu
                lain nyaris sempurna."""
    n = len(costs)
    if sum(costs) / n <= 0.2 and max(costs) <= 0.4:
        return True
    bad = [i for i, c in enumerate(costs) if c > 0.4]
    if n >= 2 and len(bad) == 1:
        i = bad[0]
        conf = chips[i][0][1] if chips[i] else 0.0
        short = (not chips[i]) or len(norm(chips[i][0][0])) <= 3
        others = [c for k, c in enumerate(costs) if k != i]
        return (conf < 0.6 or short) and all(c <= 0.05 for c in others)
    return False


NUMERAL = re.compile(r"^(i{1,3}|iv|vi{0,3}|ix|x{1,3}|\d+)$", re.I)
TAILS = {"season", "part", "final", "movie", "ova", "oad", "special", "specials", "film", "tv", "cour"}
PARTICLES = {"no", "wa", "ga", "to", "ni", "wo", "o", "de", "ha", "mo", "e", "na", "ka", "ya"}
HEADS = {"the", "a", "an"}


def heuristic_order(words):
    """Cadangan terakhir bila judul tidak ditemukan di mana pun: aturan bahasa sederhana."""
    n = len(words)
    low = [re.sub(r"[^\w]", "", w.lower()) for w in words]

    def score(perm):
        s = 0.0
        for pos, k in enumerate(perm):
            t = low[k]
            if NUMERAL.match(t) or t in TAILS:
                s += pos
            if t in PARTICLES and (pos == 0 or pos == n - 1):
                s -= 6
            if t in HEADS:
                s -= pos
            if words[k].endswith(":") and pos == n - 1:
                s -= 4
        return s
    if n > 7:
        tail = [i for i in range(n) if NUMERAL.match(low[i]) or low[i] in TAILS]
        return [i for i in range(n) if i not in tail] + tail
    return list(max(itertools.permutations(range(n)), key=score))


SEED_TITLES = """
Shingeki no Kyojin|Boku no Hero Academia|Kimetsu no Yaiba|Sword Art Online|Tokyo Ghoul|One Punch Man
Fullmetal Alchemist: Brotherhood|Hunter x Hunter|My Hero Academia|Attack on Titan|Demon Slayer|Death Note
Steins;Gate|Kono Subarashii Sekai ni Shukufuku wo!|Kaguya-sama wa Kokurasetai|Spy x Family|Chainsaw Man
Cowboy Bebop|Neon Genesis Evangelion|Dragon Ball Z|Dragon Ball Super|Black Clover|Fairy Tail|Blue Lock
Tokyo Revengers|Vinland Saga|Mob Psycho 100|Violet Evergarden|Kimi no Na wa.|Tenki no Ko|Koe no Katachi
Sen to Chihiro no Kamikakushi|Tonari no Totoro|Mononoke Hime|Howl's Moving Castle|Spirited Away
Overlord IV|Overlord III|Overlord II|Re:Zero kara Hajimeru Isekai Seikatsu|Isekai Shokudou
Tensei shitara Slime Datta Ken|That Time I Got Reincarnated as a Slime|Mushoku Tensei: Isekai Ittara Honki Dasu
Konosuba: God's Blessing on This Wonderful World!|No Game No Life|Date A Live|Toradora!|Clannad: After Story
Angel Beats!|Anohana: The Flower We Saw That Day|Your Lie in April|Shigatsu wa Kimi no Uso|Sora no Aosa wo Shiru Hito yo
Kyoukai no Kanata|Beyond the Boundary|Nisekoi: False Love|Ouran High School Host Club|Fruits Basket
Natsume Yuujinchou|Mushishi Zoku Shou|Samurai Champloo|Trigun Stampede|Code Geass: Lelouch of the Rebellion
Gurren Lagann|Tengen Toppa Gurren Lagann|Kill la Kill|Fate/Zero|Fate/stay night: Unlimited Blade Works
Fate/Grand Order|Akame ga Kill!|Seven Deadly Sins|Nanatsu no Taizai|Fire Force|Enen no Shouboutai
Dr. Stone|Dorohedoro|Made in Abyss|Ranking of Kings|Ousama Ranking|Mairimashita! Iruma-kun|Welcome to Demon School! Iruma-kun
Bocchi the Rock!|Lycoris Recoil|Oshi no Ko|Frieren: Beyond Journey's End|Sousou no Frieren|Kaiju No. 8
Dandadan|Solo Leveling|Ore dake Level Up na Ken|The Apothecary Diaries|Kusuriya no Hitorigoto|Jigokuraku
Hell's Paradise|Mashle: Magic and Muscles|Spy Classroom|Horimiya|Komi Can't Communicate|Komi-san wa Komyushou Desu
Rent-a-Girlfriend|Kanojo Okarishimasu|Quintessential Quintuplets|Go-Toubun no Hanayome|Love Is War
My Dress-Up Darling|Sono Bisque Doll wa Koi wo Suru|The Eminence in Shadow|Kage no Jitsuryokusha ni Naritakute!
Classroom of the Elite|Youkoso Jitsuryoku Shijou Shugi no Kyoushitsu e|Haikyuu!! To the Top|Kuroko no Basket
Slam Dunk|Free! Iwatobi Swim Club|Yuri!!! on Ice|Run with the Wind|Ping Pong the Animation
Ghost in the Shell|Psycho-Pass|Paranoia Agent|Serial Experiments Lain|Texhnolyze|Monster|Pluto|Berserk of Gluttony
The Rising of the Shield Hero|Tate no Yuusha no Nariagari|The Devil is a Part-Timer!|Hataraku Maou-sama!
A Certain Magical Index|Toaru Majutsu no Index|A Certain Scientific Railgun|Toaru Kagaku no Railgun
Black Butler|Kuroshitsuji|Soul Eater|Blue Exorcist|Ao no Exorcist|D.Gray-man|Bleach: Thousand-Year Blood War
Naruto Shippuden|Boruto: Naruto Next Generations|One Piece Film Red|Jujutsu Kaisen 0|Gintama: The Final
Gintama|Assassination Classroom|Ansatsu Kyoushitsu|Wotakoi: Love is Hard for Otaku|Gakuen Babysitters
The Promised Neverland|Yakusoku no Neverland|Erased|Boku dake ga Inai Machi|Another|Higurashi no Naku Koro ni
Hyouka|Death Parade|Odd Taxi|Great Teacher Onizuka|Detective Conan|Meitantei Conan|Lupin the Third
Ascendance of a Bookworm|Honzuki no Gekokujou|Is It Wrong to Try to Pick Up Girls in a Dungeon?|Dungeon ni Deai wo Motomeru no wa Machigatteiru Darou ka
Log Horizon|Sword Art Online: Alicization|Accel World|The Irregular at Magic High School|Mahouka Koukou no Rettousei
Shokugeki no Soma|Food Wars!|Space Brothers|Uchuu Kyoudai|Planetes|Aria the Animation|Yuru Camp|Laid-Back Camp
K-On!|Hibike! Euphonium|Sound! Euphonium|Girls und Panzer|Love Live! School Idol Project|The Idolmaster|Uma Musume: Pretty Derby
""".strip().replace("\n", "|")


SEED_LIST = [(t, 0) for t in SEED_TITLES.split("|")]
SEED_TRUST_MAX = 0.10            # biaya maks kartu agar daftar bawaan dipercaya tanpa API


def http_json(url, data=None, headers=None, timeout=None):
    hd = dict(UA)
    hd.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hd)
    with urllib.request.urlopen(req, timeout=timeout or API_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def anilist_titles(term):
    q = ("query($s:String){Page(page:1,perPage:50){media(search:$s,type:ANIME,sort:SEARCH_MATCH)"
         "{title{romaji english} synonyms popularity}}}")
    d = http_json("https://graphql.anilist.co",
                  json.dumps({"query": q, "variables": {"s": term}}).encode(),
                  {"Content-Type": "application/json"})
    out = []
    for m in d["data"]["Page"]["media"]:
        pop = m.get("popularity") or 0
        names = [m["title"].get("romaji"), m["title"].get("english")] + list(m.get("synonyms") or [])
        out.extend((t, pop) for t in names if t)
    return out


def jikan_titles(term):
    d = http_json("https://api.jikan.moe/v4/anime?q=" + urllib.parse.quote(term) +
                  "&limit=25&order_by=popularity&sort=asc")
    out = []
    for a in d.get("data", []):
        pop = 1_000_000 - (a.get("popularity") or 1_000_000)
        names = ([a.get("title"), a.get("title_english")] + list(a.get("title_synonyms") or [])
                 + [x.get("title") for x in a.get("titles", [])])
        out.extend((t, pop) for t in names if t)
    return out


def myanimelist_titles(term):
    """MyAnimeList API v2. Wajib env MAL_CLIENT_ID; error dilempar agar provider bisa dimatikan."""
    cid = os.environ.get("MAL_CLIENT_ID", "").strip()
    if not cid:
        raise RuntimeError("MAL_CLIENT_ID belum diset")
    d = http_json("https://api.myanimelist.net/v2/anime?q=" + urllib.parse.quote(term) +
                  "&limit=25&fields=alternative_titles,popularity",
                  headers={"X-MAL-CLIENT-ID": cid})
    out = []
    for a in d.get("data", []):
        node = a.get("node", {})
        pop = 1_000_000 - (node.get("popularity") or 1_000_000)
        alt = node.get("alternative_titles", {}) or {}
        names = [node.get("title"), alt.get("en")] + list(alt.get("synonyms") or [])
        out.extend((t, pop) for t in names if t)
    return out


class TitleSolver:
    def __init__(self, args):
        self.args = args
        self.learned = []
        self.api_ok = not args.no_api
        self.api_dead = set()          # provider yang gagal; tidak ditanya lagi sisa sesi
        self.providers = [anilist_titles, jikan_titles]
        if os.environ.get("MAL_CLIENT_ID", "").strip():
            self.providers.append(myanimelist_titles)
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                self.learned = [t for t in json.load(f).get("titles", []) if isinstance(t, list)]
        except FileNotFoundError:
            self.learned = []
        except Exception:
            log.warning("cache rusak/tidak terbaca: %s", CACHE_PATH, exc_info=True)
            self.learned = []

    @staticmethod
    def _confident(m):
        """Hanya kecocokan sangat yakin yang boleh masuk cache (cegah salah-cocok terulang)."""
        return m[2] <= CACHE_MEAN_MAX and m[3] <= CACHE_MAX_MAX

    def _save(self, tokens):
        if tokens in self.learned:
            return
        self.learned.append(tokens)
        try:
            with open(CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump({"titles": self.learned}, f, ensure_ascii=False, indent=1)
        except Exception:
            log.warning("gagal menyimpan cache", exc_info=True)

    def learn(self, tokens):
        """Simpan judul yang DIYAKINI BENAR (dibaca dari teks 'Jawaban benar' di layar)."""
        toks = [t for t in (tokens or []) if isinstance(t, str) and t.strip()]
        if not toks or len(toks) > 12:
            return False
        if toks not in self.learned:
            self._save(toks)
        return True

    def _match(self, chips, titles):
        """Dari daftar (judul, popularitas) cari yang paling cocok dengan kartu.

        Return (tokens, order, biaya-rata, biaya-maks) atau None. Dua cara: per kata
        (kartu = kata judul) dan per potongan huruf lewat segment()."""
        n = len(chips)
        best = None
        seen = set()
        chip_norms = None              # False = ada kartu tanpa teks; list = siap untuk segment()
        for title, pop in titles:
            toks = title.split()
            key = tuple(toks)
            if key in seen or not toks:
                continue
            seen.add(key)
            if len(toks) == n:
                costs, pos = assign(chips, toks)
            else:
                if chip_norms is None:
                    chip_norms = []
                    for c in chips:
                        cn = norm(c[0][0]) if c else ""
                        if not cn:
                            chip_norms = False
                            break
                        chip_norms.append(cn)
                if not chip_norms:
                    continue
                r = segment(" ".join(toks), chip_norms)
                if r is None:
                    continue
                costs, pos = r
            if not acceptable(costs, chips, toks):
                continue
            score = (sum(costs), -pop)
            if best is None or score < best[0]:
                best = (score, toks, pos, sum(costs) / n, max(costs))
        if best is None:
            return None
        order = sorted(range(n), key=lambda i: best[2][i])
        return best[1], order, best[3], best[4]

    def _try_api(self, chips, terms):
        """Tanya semua provider paralel (semua istilah sekaligus) agar tidak menunggu bergantian."""
        fns = [f for f in self.providers if f.__name__ not in self.api_dead]
        if not fns or not terms:
            return None
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(fns) * len(terms))
        futs = {ex.submit(f, t): f for f in fns for t in terms}
        fails = {}
        try:
            try:
                for fut in concurrent.futures.as_completed(futs, timeout=API_TIMEOUT + 0.5):
                    f = futs[fut]
                    try:
                        found = fut.result()
                    except Exception as e:
                        fails[f.__name__] = fails.get(f.__name__, 0) + 1
                        if fails[f.__name__] >= len(terms):
                            self.api_dead.add(f.__name__)
                            print(f"  ({f.__name__} tidak bisa dijangkau: {type(e).__name__}; dilewati sisa sesi)")
                        continue
                    m = self._match(chips, found)
                    if m:
                        for other in futs:
                            other.cancel()
                        if self._confident(m):
                            self._save(m[0])
                        return m[1], f.__name__.split("_")[0], m[3]
            except concurrent.futures.TimeoutError:
                log.debug("timeout menunggu API judul")
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        return None

    def solve(self, chips):
        """chips = list kandidat OCR per kartu. Return (urutan indeks kartu, sumber, biaya maksimum)."""
        n = len(chips)
        if n == 1:
            return [0], "satu kartu", 0.0
        words = [c[0][0] if c else "?" for c in chips]
        local = [(" ".join(t), 10 ** 9) for t in self.learned]
        m = self._match(chips, local)
        if m:
            return m[1], "cache", m[3]
        seed = self._match(chips, SEED_LIST)
        if seed and seed[3] <= SEED_TRUST_MAX:         # cocok nyaris sempurna: tidak perlu menunggu API
            return seed[1], "daftar bawaan", seed[3]
        if self.api_ok:                                # selain itu API lebih akurat daripada daftar bawaan
            terms = sorted({c[0][0] for c in chips if c and len(norm(c[0][0])) >= 2 and c[0][1] >= 0.3},
                           key=lambda t: -len(norm(t)))[:3]
            r = self._try_api(chips, terms)
            if r:
                return r
        if seed:
            if self._confident(seed):
                self._save(seed[0])
            return seed[1], "daftar bawaan", seed[3]
        return heuristic_order(words), "tebakan", 1.0


# --------------------------------------------------------------------------
# Aksi pada halaman
# --------------------------------------------------------------------------
class Page:
    def __init__(self, grabber, args):
        self.grabber, self.args = grabber, args
        self.ox = self.oy = 0
        self.area = None

    def refresh_window(self):
        scr = self.grabber.full()
        H, W = scr.shape[:2]
        win = find_window(self.args.window)
        if win:
            _t, l, t, r, b = win
            l, t, r, b = max(0, l), max(0, t), min(W, r), min(H, b)
            if r - l > 300 and b - t > 300:
                self.area = (l, t, r - l, b - t)
                self.ox, self.oy = l, t
                return
        self.area = (0, 0, W, H)
        self.ox = self.oy = 0

    def snap(self):
        if self.area is None:
            self.refresh_window()
        return self.grabber.grab(self.area)

    def layout(self):
        img = self.snap()
        return img, detect_layout(img)

    def click(self, x, y):
        pag().click(self.ox + x, self.oy + y)

    def drag(self, a, b):
        p = pag()
        p.moveTo(self.ox + a[0], self.oy + a[1])
        p.mouseDown()
        p.moveTo(self.ox + a[0] + 10, self.oy + a[1] + 6, duration=0.05)
        p.moveTo(self.ox + b[0], self.oy + b[1], duration=0.15)
        p.mouseUp()


def center(r):
    return r[0] + r[2] / 2, r[1] + r[3] / 2


def same_question(a, b):
    return a is not None and b is not None and len(a) == len(b) and \
        all(sig_dist(x, y) < SAME_SIG for x, y in zip(a, b))


class Solver:
    def __init__(self, page, ocr, titles, args):
        self.page, self.ocr, self.titles, self.args = page, ocr, titles, args
        self.mode = None            # 'click' atau 'drag' (dipelajari saat jalan)
        self.last_lay = None        # layout soal terakhir (untuk membaca "Jawaban benar")
        self.last_chips = None      # kandidat OCR soal judul terakhir
        self.last_uncertain = False  # True bila jawaban tadi kurang yakin
        self.image_margin = 1.0
        self.image_edge_ratio = 1.0
        self.image_loop_ratio = float("inf")
        self.image_ambiguous = False
        self.image_candidates = []  # [(urutan, biaya)] untuk percobaan ulang

    # ---- membaca soal
    def read_question(self, first=None):
        """Tunggu potongan tampil stabil, lalu kembalikan (img, layout).

        `first` = (img, layout) yang sudah dibaca pemanggil; dipakai sebagai bingkai
        pembanding pertama sehingga cukup satu bingkai baru untuk memastikan stabil."""
        prev = None
        if first and first[1] and first[1].tray_pieces:
            prev = [sig(first[0], r) for r in first[1].tray_pieces]
        t0 = time.time()
        while time.time() - t0 < 4.0:
            img, lay = self.page.layout()
            if lay and lay.tray_pieces:
                cur = [sig(img, r) for r in lay.tray_pieces]
                if prev is not None and len(prev) == len(cur) and \
                        all(sig_dist(a, b) < 3.0 for a, b in zip(prev, cur)):
                    return img, lay
                prev = cur
            else:
                prev = None
            time.sleep(0.01)
        return None, None

    def plan(self, img, lay):
        """Hitung urutan potongan pada nampan; return (urutan, keterangan)."""
        rects = lay.tray_pieces
        self.last_lay = lay

        if lay.kind == "chip":
            if self.ocr.kind is None:
                raise GameError("OCR belum terpasang. Jalankan: py -m pip install rapidocr onnxruntime")
            chips = [self.ocr.read(img, r) for r in rects]
            readable = sum(bool(c) and len(norm(c[0][0])) >= 1 and c[0][1] >= 0.25 for c in chips)
            required = max(1, int(np.ceil(len(chips) * 0.40)))
            if readable >= required:
                words = [c[0][0] if c else "?" for c in chips]
                order, src, mcost = self.titles.solve(chips)
                self.last_chips = chips
                self.last_uncertain = src == "tebakan" or mcost > 0.15
                return order, f"judul [{src}]: " + " ".join(words[i] for i in order) + \
                    f"   (terbaca: {', '.join(words)})"
            print(f"  deteksi teks meragukan ({readable}/{len(chips)} terbaca) -> perlakukan sebagai gambar")
            lay.kind = "image"

        self.last_chips = None
        self.last_uncertain = False
        arrs = strip_arrays(img, rects)
        if len(arrs) != len(rects):
            raise GameError("Ada potongan gambar yang gagal dipotong.")
        orders, costs, C = order_strips(arrs, top_k=max(1, self.args.image_retries))
        order, best = orders[0], costs[0]
        second = costs[1] if len(costs) > 1 else float("inf")
        margin = ((second - best) / max(abs(second), 1e-6)) if np.isfinite(second) else 1.0
        joins = [C[order[i]][order[i + 1]] for i in range(len(order) - 1)]
        med_join = float(np.median(joins)) if joins else 0.0
        worst_join = max(joins, default=0.0)
        edge_ratio = worst_join / max(med_join, 0.5)
        closure = C[order[-1]][order[0]] if len(order) > 1 else float("inf")
        loop_ratio = closure / max(med_join, 0.5) if np.isfinite(closure) else float("inf")
        self.image_margin = margin
        self.image_edge_ratio = edge_ratio
        self.image_loop_ratio = loop_ratio
        self.image_ambiguous = (
            margin < self.args.image_min_margin
            or edge_ratio > self.args.image_max_edge_ratio
            or loop_ratio < self.args.image_loop_ratio
        )
        self.image_candidates = list(zip(orders, costs))
        detail = (f"biaya {best:.2f}; runner-up {second:.2f}; "
                  f"jarak {margin * 100:.1f}%; loncatan terburuk x{edge_ratio:.1f}; "
                  f"sambungan ujung x{loop_ratio:.1f}")
        return order, f"gambar: urutan {order} ({detail})"

    # ---- memindahkan potongan
    def tray_state(self):
        return self.page.layout()

    def move(self, want_sig, tray_count):
        """Pindahkan potongan yang tampilannya paling mirip want_sig dari nampan ke kotak jawaban."""
        for _attempt in range(3):
            img, lay = self.tray_state()
            if lay is None or not lay.tray_pieces:
                return                          # nampan kosong / layar berganti: soal sudah selesai
            if len(lay.tray_pieces) == tray_count:
                break
            time.sleep(0.05)
        else:
            raise Stale("jumlah potongan di nampan tidak sesuai harapan")

        sigs = [sig(img, r) for r in lay.tray_pieces]
        d = [sig_dist(s, want_sig) for s in sigs]
        k = int(np.argmin(d))
        if d[k] > 40:
            raise Stale("potongan yang dicari tidak ada (soal berganti?)")
        src = center(lay.tray_pieces[k])
        if lay.ans_pieces:
            last = lay.ans_pieces[-1]
            dst = (min(lay.ans[0] + lay.ans[2] - 12, last[0] + last[2] + 24), center(last)[1])
        else:
            dst = (lay.ans[0] + lay.ans[2] / 2, lay.ans[1] + lay.ans[3] / 2)

        def moved():
            t0 = time.time()
            gone = 0
            while time.time() - t0 < 0.55:
                _img, l2 = self.tray_state()
                if l2 is None or not l2.tray_pieces:
                    gone += 1                   # dua frame berturut-turut kosong = benar-benar pindah
                    if gone >= 2:
                        return True
                else:
                    gone = 0
                    if len(l2.tray_pieces) < tray_count:
                        return True
                time.sleep(0.01)
            return False

        modes = [self.mode] if self.mode else ["click", "drag"]
        for mode in modes + [m for m in ("click", "drag") if m not in modes]:
            if mode == "click":
                self.page.click(*src)
            else:
                self.page.drag(src, dst)
            if moved():
                self.mode = mode
                return
        raise GameError("Potongan tidak bisa dipindahkan (klik maupun drag tidak berhasil).")

    def verify_answer(self, want):
        """Return (ok, layout). ok=False hanya bila jumlahnya cocok TETAPI urutannya jelas salah
        (selain itu dianggap benar). layout dipakai ulang untuk posisi tombol Jawab."""
        img, lay = self.tray_state()
        if not lay or len(lay.ans_pieces) != len(want):
            return True, lay                      # tidak bisa memverifikasi; jangan memicu ulang
        got = [sig(img, r) for r in lay.ans_pieces]
        for j, g in enumerate(got):
            if sig_dist(g, want[j]) > min(sig_dist(g, w) for w in want) + 3.0:
                return False, lay
        return True, lay

    def wait_after_submit(self, old_sigs):
        """Polling setelah Jawab. Return False hanya bila potongan lama kembali ke nampan
        (jawaban jelas tidak diterima); layar kosong/berganti dianggap diterima."""
        t0 = time.time()
        while time.time() - t0 < self.args.accept_wait:
            check_stop()
            img, lay = self.tray_state()
            if lay is None:
                return True
            if lay.tray_pieces:
                cur = [sig(img, r) for r in lay.tray_pieces]
                return not same_question(cur, old_sigs)
            time.sleep(0.02)
        return True

    def answer(self, img, lay, order):
        want = [sig(img, lay.tray_pieces[k]) for k in order]
        old_sigs = [sig(img, r) for r in lay.tray_pieces]
        total = len(want)

        for attempt in range(5):               # susun ulang dengan Reset bila verifikasi gagal
            for step, w in enumerate(want):
                self.move(w, total - step)
            ok, l2 = self.verify_answer(want)
            if ok:
                break
            print(f"  urutan di kotak jawaban tidak sesuai (percobaan {attempt + 1}/5) -> Reset & ulangi")
            _img, l2 = self.tray_state()
            if l2:
                self.page.click(*l2.reset)
            nap(0.2)
            if attempt == 4:
                raise GameError("Susunan gagal diverifikasi 5x.")

        if l2 is None:                          # layar sempat berganti; coba sekali lagi
            nap(0.2)
            _img, l2 = self.tray_state()
        jawab = l2.jawab if l2 else lay.jawab
        self.page.click(*jawab)

        if not self.wait_after_submit(old_sigs):
            print("  jawaban tidak diterima (potongan kembali ke nampan) -> Reset")
            _img, l3 = self.tray_state()
            if l3:
                self.page.click(*l3.reset)
            nap(0.3)
            raise GameError("Jawaban tidak diterima game.")

        if self.last_uncertain and self.last_chips and self.args.learn_wait > 0:
            self.learn_reveal(self.last_chips, old_sigs=old_sigs)

    def learn_reveal(self, chips=None, budget=None, old_sigs=None):
        """Baca teks 'Jawaban benar: ...' yang tampil di layar lalu simpan judulnya ke cache.

        Menunggu layar hasil muncul (maks `budget` detik), lalu OCR begitu tampil. Berhenti
        lebih awal bila soal berikutnya sudah muncul tanpa layar hasil. Murni penambah
        pengetahuan: gagal tidak pernah mengganggu alur utama."""
        if not chips or self.ocr.kind is None:
            return False
        wait = self.args.learn_wait if budget is None else budget
        if not wait or wait <= 0:
            return False
        lay = self.last_lay
        if lay is None:
            return False
        ax, ay, aw, ah = lay.ans
        tx, ty, tw, th = lay.tray
        t0 = time.time()
        tried = set()
        seen_reveal = False
        rounds = 0
        while time.time() - t0 < wait:
            try:
                check_stop()
                img = self.page.snap()
                if not seen_reveal:
                    seen_reveal = is_reveal(img)
                if not seen_reveal:
                    if old_sigs is not None:
                        l2 = detect_layout(img)
                        if l2 and l2.tray_pieces and \
                                not same_question([sig(img, r) for r in l2.tray_pieces], old_sigs):
                            return False            # soal baru sudah tampil tanpa layar hasil
                    if time.time() - t0 < 0.6 * wait:
                        time.sleep(0.04)
                        continue                    # layar hasil belum muncul; tunggu
                rounds += 1
                h, w = img.shape[:2]
                x0, x1 = max(0, ax - 30), min(w, ax + aw + 30)
                strips = []
                if ay >= 10:
                    strips.append(img[max(0, ay - 170):ay - 4, x0:x1])      # baris "Jawaban benar: ..." di atas
                strips.append(img[ty:min(h, ty + th), x0:x1])               # kartu hasil (menempati posisi nampan lama)
                if ah > 16:
                    strips.append(img[ay + 5:ay + ah - 5, max(0, ax - 4):min(w, ax + aw + 4)])
                strips.append(img[min(h, ty + th):min(h, ty + th + 90), x0:x1])
                for st in strips:
                    if st.size == 0 or st.shape[0] < 10 or st.shape[1] < 30:
                        continue
                    title = parse_benar(self.ocr.read_full(st))
                    if title and title not in tried:
                        tried.add(title)
                        if self.titles.learn(title.split()):
                            print(f"  dipelajari dari layar: {title}")
                            return True
                if rounds >= 3:
                    return False
            except StopRequested:
                raise
            except Exception:
                log.debug("learn_reveal gagal", exc_info=True)
                return False
            time.sleep(0.1)
        return False

    def reset_if_dirty(self):
        _img, lay = self.tray_state()
        if lay and lay.ans_pieces:
            print("  kotak jawaban berisi sisa potongan -> Reset")
            self.page.click(*lay.reset)
            time.sleep(0.15)


def save_debug(img, lay, order, path="anisort_debug.png"):
    dbg = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
    for r in (lay.ans, lay.tray):
        cv2.rectangle(dbg, (r[0], r[1]), (r[0] + r[2], r[1] + r[3]), (0, 255, 0), 2)
    rank = {k: n + 1 for n, k in enumerate(order)}
    for i, (x, y, w, h) in enumerate(lay.tray_pieces):
        cv2.rectangle(dbg, (x, y), (x + w, y + h), (0, 165, 255), 2)
        cv2.putText(dbg, str(rank.get(i, "?")), (x + 4, y + 22), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4)
        cv2.putText(dbg, str(rank.get(i, "?")), (x + 4, y + 22), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    cv2.circle(dbg, lay.jawab, 6, (0, 0, 255), -1)
    cv2.imwrite(path, dbg)
    print(f"Gambar debug disimpan: {path} (angka = urutan yang akan dipakai)")


def run(args):
    grabber = Grabber()
    page = Page(grabber, args)
    ocr = OCR()
    titles = TitleSolver(args)
    solver = Solver(page, ocr, titles, args)
    print(f"OCR: {ocr.kind or 'TIDAK ADA (soal judul tidak bisa dikerjakan)'}")
    print(f"Mulai dalam {args.delay:.0f} detik...")
    nap(args.delay)

    solved = 0
    last_sigs = None
    idle_since = None
    games = 0
    fail_streak = 0
    while True:
        check_stop()
        if args.questions and solved >= args.questions:
            print(f"\nBatas {args.questions} soal tercapai.")
            return
        if fail_streak >= args.max_fail:
            print(f"\nGagal {fail_streak}x beruntun pada soal yang sama -> berhenti agar tidak berputar.")
            return

        img, lay = page.layout()
        if lay is None or not lay.tray_pieces:
            last_sigs = None
            idle_since = idle_since or time.time()
            if time.time() - idle_since > args.idle:
                if solver.last_chips is not None:      # baca "Jawaban benar" soal terakhir utk cache
                    solver.learn_reveal(solver.last_chips, budget=max(1.5, args.learn_wait))
                    solver.last_chips = None

                if args.loop and games < args.max_games:
                    pos = None
                    for retry in range(3):
                        pos = find_new_game(img, ocr)
                        if pos:
                            break
                        nap(0.3)
                        img = page.snap()              # koordinat relatif jendela, sama dgn click()
                    if not pos:
                        print("\nTombol 'Main Lagi' tidak ditemukan.")
                        return
                    games += 1
                    print(f"\nGame selesai -> klik 'Game Baru' (game ke-{games + 1})")
                    page.click(*pos)
                    idle_since = None
                    nap(1.0)
                    continue

                print("\nTidak ada soal baru; game dianggap selesai.")
                return
            nap(0.15)
            continue

        idle_since = None
        if same_question([sig(img, r) for r in lay.tray_pieces], last_sigs):
            nap(0.05)
            continue

        t0 = time.time()
        try:
            img, lay = solver.read_question((img, lay))
            if lay is None:
                continue
            if lay.ans_pieces:                      # sisa jawaban lama -> bersihkan dulu
                solver.reset_if_dirty()
                img, lay = solver.read_question()
                if lay is None:
                    continue

            order, info = solver.plan(img, lay)
            print(f"\nSoal {solved + 1}: {len(order)} potongan | {info}")
            if args.debug:
                save_debug(img, lay, order)
            if args.dry:
                return

            if lay.kind == "image" and solver.image_ambiguous:
                if args.strict_image:
                    print("  Susunan gambar ambigu -> berhenti sebelum klik (--strict-image).")
                    return
                print("  Susunan gambar kurang yakin -> tetap dijawab, kandidat lain dicoba bila ditolak.")

            last_sigs = [sig(img, r) for r in lay.tray_pieces]

            # Gambar: coba top-k urutan bila jawaban ditolak. Judul: satu urutan saja.
            candidates = solver.image_candidates if lay.kind == "image" and solver.image_candidates \
                else [(order, 0.0)]

            solved_question = False
            for cand_idx, (cand_order, cand_cost) in enumerate(candidates):
                if cand_idx > 0:
                    print(f"  Coba urutan alternatif #{cand_idx + 1} (biaya {cand_cost:.2f})...")
                    _img, l2 = solver.tray_state()
                    if l2:
                        solver.page.click(*l2.reset)
                        nap(0.3)
                    img, lay = solver.read_question()
                    if lay is None:
                        break
                try:
                    solver.answer(img, lay, cand_order)
                    solved_question = True
                    break
                except GameError as e:
                    print(f"  Urutan #{cand_idx + 1} gagal: {e}")

            if not solved_question:
                print("  Semua urutan kandidat gagal -> Reset & ulangi")
                fail_streak += 1
                last_sigs = None
                _img, l2 = solver.tray_state()
                if l2:
                    solver.page.click(*l2.reset)
                    nap(0.5)
                continue

            solved += 1
            fail_streak = 0
            print(f"  terjawab dalam {time.time() - t0:.1f} detik")

            t1 = time.time()                        # tunggu soal baru
            while time.time() - t1 < args.next_timeout:
                check_stop()
                i2, l2 = page.layout()
                if l2 is None or not l2.tray_pieces or \
                        not same_question([sig(i2, r) for r in l2.tray_pieces], last_sigs):
                    break
                nap(0.05)

        except Stale as e:
            print(f"  soal berubah di tengah jalan ({e}) -> baca ulang")
            last_sigs = None
        except GameError as e:
            print(f"  gagal: {e}")
            fail_streak += 1
            last_sigs = None
            solver.reset_if_dirty()
            nap(0.2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="tampilkan solusi soal saat ini saja, tidak klik")
    ap.add_argument("--debug", action="store_true", help="simpan anisort_debug.png")
    ap.add_argument("--verbose", action="store_true", help="log detail (termasuk error yang diredam)")
    ap.add_argument("--image-min-margin", type=float, default=0.005,
                    help="margin minimum solusi gambar (0.005 = 0.5%%); di bawahnya dianggap ambigu")
    ap.add_argument("--image-max-edge-ratio", type=float, default=3.0,
                    help="batas loncatan tepi terburuk dibanding median; lebih tinggi dianggap ambigu")
    ap.add_argument("--image-loop-ratio", type=float, default=0.70,
                    help="anggap loop hanya jika sambungan akhir-awal lebih baik dari sambungan normal")
    ap.add_argument("--image-retries", type=int, default=3,
                    help="jumlah urutan gambar terbaik yang dicoba bila jawaban ditolak")
    ap.add_argument("--strict-image", action="store_true",
                    help="berhenti sebelum klik bila susunan gambar ambigu (default: tetap jawab)")
    ap.add_argument("--force-image", action="store_true", help=argparse.SUPPRESS)  # lama; kini default
    ap.add_argument("--loop", action="store_true", default=True,
                    help="klik 'Game Baru' setelah game selesai dan ulangi (default ON)")
    ap.add_argument("--no-loop", action="store_false", dest="loop", help="matikan auto-restart setelah game selesai")
    ap.add_argument("--max-games", type=int, default=50, help="batas jumlah game dengan --loop")
    ap.add_argument("--max-fail", type=int, default=3, help="berhenti setelah N kegagalan beruntun")
    ap.add_argument("--questions", type=int, default=0, help="berhenti setelah N soal (0 = sampai game selesai)")
    ap.add_argument("--no-api", action="store_true", help="jangan pakai AniList/Jikan/MAL")
    ap.add_argument("--learn-wait", type=float, default=1.5,
                    help="detik maks menunggu & membaca teks 'Jawaban benar' utk cache (0 = matikan)")
    ap.add_argument("--accept-wait", type=float, default=1.5,
                    help="detik maks menunggu respons game setelah klik Jawab")
    ap.add_argument("--delay", type=float, default=0.5, help="jeda sebelum mulai (detik)")
    ap.add_argument("--idle", type=float, default=10.0, help="detik tanpa soal baru = game selesai")
    ap.add_argument("--next-timeout", type=float, default=8.0, help="tunggu soal berikutnya (detik)")
    ap.add_argument("--window", default="anisort", help="kata kunci judul jendela")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")

    if _IMPORT_ERROR is not None:
        raise RuntimeError(f"Library belum lengkap: {_IMPORT_ERROR}\n"
                           "Jalankan: py -m pip install opencv-python pillow numpy pyautogui mss "
                           "rapidocr onnxruntime")
    pag()
    active = start_hotkey_listener()
    if active is None:
        print("Stop darurat: mouse ke pojok kiri atas layar / Ctrl+C.")
    else:
        print(">>> Tekan Ctrl+M (atau F8) kapan saja untuk MENGHENTIKAN. <<<")
    print("=" * 56)
    print("AniSort Auto Solver v3.1 - Windows")
    print("=" * 56)
    print("Buka halaman AniSort sampai soal pertama tampil.")
    run(args)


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