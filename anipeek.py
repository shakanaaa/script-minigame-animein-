"""
AniPeek Auto Solver v1.3 (Windows) - FULL AUTO DETECT
-----------------------------------------------------
Bot untuk game AniPeek (teman.animein.net/games/anipeek): tebak judul anime dari
potongan poster yang diperbesar, 4 pilihan judul. Nilai 100 / 80 / 60 / 40 sesuai
jumlah klik "Peek". Secara bawaan bot TIDAK pernah Peek (--max-peeks 0); naikkan
--max-peeks bila ingin bot Peek ketika potongan belum cukup jelas.

Cara kerja (tanpa seleksi mouse):
  1. Menemukan jendela browser "AniPeek", kotak gambar, 4 tombol pilihan, dan tombol Peek.
  2. Membaca judul ke-4 pilihan dengan OCR.
  3. Mencari poster tiap judul: cache disk -> indeks judul lokal (instan, dibuat sekali dengan
     --build-db) -> pencarian live AniList/Kitsu/Jikan hanya untuk judul yang tidak ada di
     indeks. Rate limit (429) dihormati (dijeda sesuai Retry-After), judul baru ikut disimpan
     ke indeks. Paralel (opsional): identifikasi visual Gemini / SauceNAO (trace.moe: --tracemoe).
  4. Potongan dicocokkan ke tiap poster (multi-skala, coarse-to-fine, abaikan segitiga di pojok
     dan tombol Peek). Skor dikurangi penalti bila judul poster hanya 'mirip' (bukan persis).
     Satu poster jelas paling cocok -> jawab; identifikasi visual yang yakin juga bisa menjawab
     lebih dulu. Belum yakin -> (a) poster alternatif dari Kitsu/Jikan (--extra-wait) dan (b) Gemini
     dengan pilihan tertutup (4 judul jawaban; butuh GEMINI_API_KEY gratis) -> Peek (bila diizinkan)
     atau jawab terbaik / eliminasi. Gemini/SauceNAO hanya dipanggil saat poster belum yakin.
  5. Klik jawaban, tunggu soal baru, ulangi sampai game selesai.

Provider yang gagal beruntun dimatikan sementara (cooldown), bukan permanen.

Install:
    py -m pip install opencv-python pillow numpy pyautogui mss rapidocr onnxruntime
    (mss opsional tapi lebih cepat. OCR cadangan: pytesseract + Tesseract.)
    Butuh internet (AniList / Kitsu / Jikan) untuk mengambil poster.

Kunci opsional (atau isi di file .env): GEMINI_API_KEY, GEMINI_MODEL, SAUCENAO_API_KEY.

Langkah pertama (sekali saja, ~2 menit, butuh internet):
    py anipeek_auto.py --build-db   (bangun indeks judul->poster; bisa dihentikan & dilanjutkan)
    py anipeek_auto.py --selftest   (uji mandiri offline)

Run:
    py anipeek_auto.py              (full otomatis sampai game selesai)
    py anipeek_auto.py --dry        (hanya tampilkan analisis soal saat ini, tidak klik / tidak Peek)
    py anipeek_auto.py --debug      (simpan anipeek_debug.png)
    py anipeek_auto.py --loop       (setelah game selesai klik "Game Baru" dan ulangi)
    py anipeek_auto.py --max-peeks 1  (izinkan Peek)
    py anipeek_auto.py --verbose    (log detail, termasuk error yang diredam)
    py anipeek_auto.py --debug      (juga simpan anipeek_debug/qNNN.jpg: potongan vs poster + skor)

Stop darurat: gerakkan mouse ke pojok kiri atas layar, Ctrl+M/F8 (bila stop_hotkey ada),
atau Ctrl+C di console. Jangan geser/scroll halaman saat bot berjalan.
"""
import argparse
import concurrent.futures
import ctypes
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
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

logger = logging.getLogger("anipeek")
_PAG = None
HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "."
CACHE_DIR = os.path.join(HERE, "anipeek_cache")
UA = {"User-Agent": "anipeek-helper/1.0", "Accept": "application/json"}


def load_dotenv(path=None):
    """Muat KEY=VALUE dari .env di folder script (tidak menimpa env yang sudah ada)."""
    p = path or os.path.join(HERE, ".env")
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        logger.debug("tidak bisa membaca .env", exc_info=True)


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
            logger.debug("DPI awareness gagal diaktifkan", exc_info=True)


enable_dpi_awareness()


class GameError(RuntimeError):
    pass


class StaleQuestion(Exception):
    """Layar sudah berganti soal sebelum jawaban sempat diklik."""


class Breaker:
    """Provider yang gagal `limit` kali beruntun dimatikan `cooldown` detik, lalu dicoba lagi."""

    def __init__(self, limit=3, cooldown=60.0):
        self.limit, self.cooldown = limit, cooldown
        self.fails, self.until = {}, {}
        self.lock = threading.Lock()

    def ok(self, name):
        with self.lock:
            return time.time() >= self.until.get(name, 0.0)

    def success(self, name):
        with self.lock:
            self.fails[name] = 0

    def failure(self, name):
        """Catat kegagalan; return True bila provider baru saja dimatikan sementara."""
        with self.lock:
            self.fails[name] = self.fails.get(name, 0) + 1
            if self.fails[name] >= self.limit:
                self.fails[name] = 0
                self.until[name] = time.time() + self.cooldown
                return True
            return False

    def trip(self, name, secs):
        """Matikan `name` selama `secs` detik (mis. sesuai Retry-After)."""
        with self.lock:
            self.until[name] = max(self.until.get(name, 0.0), time.time() + secs)

    def remaining(self, name):
        with self.lock:
            return max(0.0, self.until.get(name, 0.0) - time.time())

    def reset(self):
        with self.lock:
            self.fails.clear()
            self.until.clear()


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
            logger.debug("mss tidak tersedia, pakai pyautogui", exc_info=True)
            self.sct = None

    def bounds(self):
        """(kiri, atas, kanan, bawah) seluruh desktop virtual; monitor sekunder bisa negatif."""
        if self.sct is not None:
            try:
                m = self.sct.monitors[0]
                return (m["left"], m["top"], m["left"] + m["width"], m["top"] + m["height"])
            except Exception:
                logger.debug("monitors[0] gagal", exc_info=True)
        w, h = pag().size()
        return (0, 0, w, h)

    def full(self):
        return np.asarray(pag().screenshot().convert("RGB"))

    def grab(self, region):
        l, t, w, h = [int(round(v)) for v in region]
        if self.sct is not None:
            try:
                shot = self.sct.grab({"left": l, "top": t, "width": w, "height": h})
                return np.ascontiguousarray(np.asarray(shot)[:, :, 2::-1])
            except Exception:
                logger.debug("mss grab gagal, beralih ke pyautogui", exc_info=True)
                self.sct = None
        return np.asarray(pag().screenshot(region=(l, t, w, h)).convert("RGB"))


def find_window(keyword="anipeek"):
    """Cari jendela browser berjudul 'AniPeek'. Return (judul, l, t, r, b) atau None."""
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
                logger.debug("callback EnumWindows gagal", exc_info=True)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        logger.debug("find_window gagal", exc_info=True)
        return None
    if not found:
        return None
    browsers = ("brave", "chrome", "edge", "firefox", "opera", "vivaldi", "browser")
    return max(found, key=lambda w: (any(b in w[0].lower() for b in browsers),
                                     (w[3] - w[1]) * (w[4] - w[2])))


# --------------------------------------------------------------------------
# Deteksi layout: kotak gambar, 4 pilihan, tombol Peek, tombol Game Baru
# --------------------------------------------------------------------------
class Layout:
    def __init__(self, box, options, peek):
        self.box = box            # (x, y, w, h) potongan poster
        self.options = options    # [(x, y, w, h)] urut baris lalu kolom
        self.peek = peek          # (x, y, w, h) atau None


def _find_options_color(img):
    """Tombol pilihan dalam keadaan normal: persegi panjang gelap kebiruan, berpasangan dalam grid."""
    H, W = img.shape[:2]
    r, g, b = cv2.split(img)
    blue = cv2.compare(cv2.subtract(b, r), 3, cv2.CMP_GT)                # b - r >= 4
    dark = cv2.compare(cv2.max(cv2.max(r, g), b), 69, cv2.CMP_LE)        # max < 70
    m = cv2.bitwise_and(blue, dark)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rects = []
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        if 120 <= w <= 0.55 * W and 28 <= h <= 90 and cv2.contourArea(c) >= 0.8 * w * h:
            rects.append((x, y, w, h))
    if len(rects) < 2:
        return []
    # kelompokkan yang ukurannya mirip; ambil kelompok terbesar
    best = []
    for r in rects:
        grp = [q for q in rects if abs(q[2] - r[2]) <= 8]
        if len(grp) > len(best):
            best = grp
    return _grid_sort(best)


def _grid_sort(rects):
    """Urut baris lalu kolom."""
    rects = sorted(rects, key=lambda q: q[1])
    rows, cur = [], [rects[0]]
    for q in rects[1:]:
        if q[1] - cur[0][1] <= 15:
            cur.append(q)
        else:
            rows.append(cur)
            cur = [q]
    rows.append(cur)
    return [q for row in rows for q in sorted(row, key=lambda t: t[0])]


def _overlap(a, b):
    """Irisan / luas rect terkecil."""
    ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return ix * iy / max(1, min(a[2] * a[3], b[2] * b[3]))


def find_options(img):
    """Tombol pilihan. Filter warna menemukan opsi normal; opsi yang disorot/terpilih/berwarna
    hijau-merah (lolos dari filter itu) ditambahkan lewat selisih terhadap warna panel di area opsi,
    supaya daftar tetap lengkap dan indeks pilihan tidak bergeser."""
    opts = _find_options_color(img)
    if len(opts) < 2:
        return opts
    H, W = img.shape[:2]
    ox0, ox1 = min(o[0] for o in opts), max(o[0] + o[2] for o in opts)
    oy0, oy1 = min(o[1] for o in opts), max(o[1] + o[3] for o in opts)
    x0, x1, y0, y1 = max(0, ox0 - 6), min(W, ox1 + 6), max(0, oy0 - 6), min(H, oy1 + 6)
    px, py = max(3, ox0 - 18), min(H - 4, max(3, (oy0 + oy1) // 2))
    panel = np.round(np.median(img[py - 3:py + 3, px - 3:px + 3].reshape(-1, 3), axis=0)).astype(np.uint8)
    sub = np.ascontiguousarray(img[y0:y1, x0:x1])
    d0, d1, d2 = cv2.split(cv2.absdiff(sub, np.full(sub.shape, panel, np.uint8)))
    m = cv2.compare(cv2.max(cv2.max(d0, d1), d2), 3, cv2.CMP_GT)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    wmed = float(np.median([o[2] for o in opts]))
    added = []
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        if abs(w - wmed) > 10 or not (28 <= h <= 90) or cv2.contourArea(c) < 0.8 * w * h:
            continue
        r = (x + x0, y + y0, w, h)
        if any(_overlap(r, o) > 0.3 for o in opts + added):
            continue
        added.append(r)
    return _grid_sort(opts + added) if added else opts


def find_box(img, options):
    """Kotak potongan poster = blok non-latar terbesar tepat di atas pilihan."""
    H, W = img.shape[:2]
    ox0 = min(o[0] for o in options)
    ox1 = max(o[0] + o[2] for o in options)
    oy0 = min(o[1] for o in options)
    px = max(3, ox0 - 18)
    py = max(3, oy0 - 8)
    # warna panel = median patch kecil (bukan satu piksel yang bisa kena noise/hover)
    patch = img[py - 3:py + 3, px - 3:px + 3].reshape(-1, 3)
    panel = np.round(np.median(patch, axis=0)).astype(np.uint8)
    x0, x1 = max(0, ox0 - 5), min(W, ox1 + 5)
    sub = np.ascontiguousarray(img[:max(1, oy0 - 3), x0:x1])
    d = cv2.absdiff(sub, np.full(sub.shape, panel, np.uint8))
    d0, d1, d2 = cv2.split(d)
    m = cv2.compare(cv2.max(cv2.max(d0, d1), d2), 14, cv2.CMP_GT)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best, area = None, 0
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        a = cv2.contourArea(c)
        if w >= 100 and h >= 120 and a >= 0.7 * w * h and a > area:
            best, area = (x + x0, y, w, h), a
    return best


def find_peek(img, box):
    """Tombol Peek (biru muda) di dalam kotak gambar."""
    x, y, w, h = box
    hsv = cv2.cvtColor(img[y:y + h, x:x + w], cv2.COLOR_RGB2HSV)
    mk = ((hsv[:, :, 0] >= 92) & (hsv[:, :, 0] <= 108) & (hsv[:, :, 1] > 130)
          & (hsv[:, :, 2] > 170)).astype(np.uint8) * 255
    mk = cv2.morphologyEx(mk, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cn, _ = cv2.findContours(mk, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cn:
        bx, by, bw, bh = cv2.boundingRect(c)
        if 40 <= bw <= 140 and 24 <= bh <= 70 and cv2.contourArea(c) >= 0.6 * bw * bh:
            if best is None or bw * bh > best[2] * best[3]:
                best = (bx + x, by + y, bw, bh)
    return best


def detect_layout(img):
    opts = find_options(img)
    if len(opts) < 2:
        return None
    box = find_box(img, opts)
    if box is None:
        return None
    return Layout(box, opts, find_peek(img, box))


def find_new_game(img):
    """Tombol oranye 'Game Baru'."""
    m = cv2.inRange(img, (201, 71, 0), (255, 139, 89))     # R>200, 70<G<140, B<90
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cn, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cn:
        x, y, w, h = cv2.boundingRect(c)
        if w >= 150 and 28 <= h <= 80 and cv2.contourArea(c) >= 0.6 * w * h:
            if best is None or w * h > best[2] * best[3]:
                best = (x, y, w, h)
    return best


def center(r):
    return (r[0] + r[2] // 2, r[1] + r[3] // 2)


def fragment(img, box, inset=3):
    x, y, w, h = box
    return img[y + inset:y + h - inset, x + inset:x + w - inset]


def frag_sig(img, box):
    f = cv2.cvtColor(fragment(img, box), cv2.COLOR_RGB2GRAY)
    return cv2.resize(f, (24, 36), interpolation=cv2.INTER_AREA).astype(np.float32)


def opt_sig(img, r):
    """Tanda tangan teks sebuah pilihan, dinormalisasi: latar dikurangi dan kontras diskalakan, sehingga
    sorotan hover / pilihan (yang hanya mengubah warna latar) tidak dianggap soal baru."""
    x, y, w, h = r
    g = cv2.cvtColor(img[y + 4:y + h - 4, x + 4:x + w - 4], cv2.COLOR_RGB2GRAY)
    g = cv2.resize(g, (40, 8), interpolation=cv2.INTER_AREA).astype(np.float32)
    g -= float(np.median(g))
    return g * (100.0 / max(float(np.abs(g).max()), 20.0))


# --------------------------------------------------------------------------
# OCR judul pilihan
# --------------------------------------------------------------------------
def line_crops(img, r, heights=(48,)):
    """Potong teks pilihan per baris, kembalikan {tinggi: [gambar baris, ...]}."""
    x, y, w, h = r
    c = img[y + 4:y + h - 4, x + 4:x + w - 4]
    g = cv2.cvtColor(c, cv2.COLOR_RGB2GRAY).astype(np.float32)
    mask = np.abs(g - np.median(g)) > 40
    rows = mask.any(axis=1)
    bands, start = [], None
    for i, v in enumerate(list(rows) + [False]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            bands.append((start, i))
            start = None
    merged = []
    for b in bands:        # gabung band yang berdekatan (titik/huruf melengkung)
        if merged and b[0] - merged[-1][1] <= 2:
            merged[-1] = (merged[-1][0], b[1])
        else:
            merged.append(b)
    merged = [b for b in merged if b[1] - b[0] >= 6]
    out = {hh: [] for hh in heights}
    for (y0, y1) in merged:
        cols = np.where(mask[y0:y1].any(axis=0))[0]
        x0, x1 = max(0, cols.min() - 4), min(g.shape[1], cols.max() + 5)
        t = cv2.cvtColor(c[max(0, y0 - 4):y1 + 4, x0:x1], cv2.COLOR_RGB2GRAY)
        t = cv2.normalize(t, None, 0, 255, cv2.NORM_MINMAX)
        if np.median(t) < 128:
            t = 255 - t
        for hh in heights:
            tt = cv2.resize(t, None, fx=hh / t.shape[0], fy=hh / t.shape[0],
                            interpolation=cv2.INTER_CUBIC)
            tt = cv2.copyMakeBorder(tt, 6, 6, 10, 10, cv2.BORDER_REPLICATE)
            out[hh].append(cv2.cvtColor(tt, cv2.COLOR_GRAY2RGB))
    return out


class OCR:
    """rapidocr (utama) -> pytesseract (cadangan) -> None."""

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
            pass
        try:
            from rapidocr_onnxruntime import RapidOCR
            self.eng = RapidOCR()
            self.kind = "rapidocr_old"
            return
        except Exception:
            pass
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            self.eng = pytesseract
            self.kind = "tesseract"
        except Exception:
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
        """Kandidat judul [(teks, skor)], terbaik dulu. Baris ganda digabung."""
        cands = {}
        for hs in ((48,), (32, 64)):
            if cands and max(cands.values()) >= 0.9:
                break                      # sudah yakin, hemat waktu
            self._read_heights(img, rect, hs, cands)
        return sorted(cands.items(), key=lambda kv: -kv[1])

    def _read_heights(self, img, rect, hs, cands):
        crops = line_crops(img, rect, hs)
        for hh, lines in crops.items():
            parts, sc = [], []
            for im in lines:
                r = self._one(im)
                if not r or not r[0].strip():
                    parts = None
                    break
                parts.append(r[0].strip())
                sc.append(r[1])
            if parts:
                t = " ".join(parts)
                cands[t] = max(cands.get(t, 0.0), sum(sc) / len(sc))


# --------------------------------------------------------------------------
# Judul & poster (AniList + Jikan, cache disk)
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


def _cost(a, b):
    """Jarak 0..1; judul yang hanya beda subjudul ('Judul: Subjudul') dianggap hampir sama."""
    if not a or not b:
        return 1.0
    c = lev(a, b) / max(len(a), len(b))
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 8 and long_.startswith(short):
        c = min(c, 0.05 + 0.3 * (1 - len(short) / len(long_)))
    return c


def title_cost(cands, names):
    """Jarak terkecil (0..1) antara kandidat OCR dan daftar nama resmi."""
    best = 1.0
    for text, _s in cands:
        for ta in {text, text.split(":")[0]}:
            a = norm(ta)
            for n in names:
                for tb in {n, n.split(":")[0]}:
                    best = min(best, _cost(a, norm(tb)))
    return best


class RateLimited(Exception):
    """Server membalas 429; `wait` = detik yang diminta (Retry-After)."""

    def __init__(self, wait):
        super().__init__(f"429 rate limit (tunggu {wait:.0f} dtk)")
        self.wait = wait


def http_get(url, data=None, headers=None, timeout=4):
    hd = dict(UA)
    hd.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hd)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                w = float(e.headers.get("Retry-After") or 30)
            except (TypeError, ValueError):
                w = 30.0
            raise RateLimited(min(max(w, 1.0), 120.0)) from None
        raise


def http_json(url, data=None, headers=None, timeout=8):
    return json.loads(http_get(url, data, headers, timeout).decode("utf-8"))


def decode_image(raw):
    arr = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    return None if arr is None else cv2.cvtColor(arr, cv2.COLOR_BGR2RGB)


def anilist_posters(term):
    """[(nama-nama, url_poster)] dari AniList."""
    q = ("query($s:String){Page(page:1,perPage:8){media(search:$s,type:ANIME,sort:SEARCH_MATCH)"
         "{title{romaji english native} synonyms coverImage{extraLarge large}}}}")
    d = http_json("https://graphql.anilist.co",
                  json.dumps({"query": q, "variables": {"s": term}}).encode(),
                  {"Content-Type": "application/json"})
    out = []
    for m in d["data"]["Page"]["media"]:
        ci = m.get("coverImage") or {}
        url = ci.get("extraLarge") or ci.get("large")
        names = [m["title"].get(k) for k in ("romaji", "english", "native")] + list(m.get("synonyms") or [])
        if url:
            out.append(([n for n in names if n], url))
    return out


def kitsu_posters(term):
    """[(nama-nama, url_poster)] dari Kitsu (JSON:API, tanpa API key)."""
    q = ("https://kitsu.io/api/edge/anime?" + urllib.parse.urlencode({
        "filter[text]": term, "page[limit]": "8",
        "fields[anime]": "titles,posterImage"}))
    d = http_json(q, headers={"Accept": "application/vnd.api+json"})
    out = []
    for m in d.get("data", []):
        a = m.get("attributes") or {}
        pi = a.get("posterImage") or {}
        url = pi.get("large") or pi.get("original") or (pi.get("meta") or {}).get("download_url")
        t = a.get("titles") or {}
        names = [t.get("en"), t.get("ja"), t.get("canonical")] + list(a.get("synonyms") or [])
        if url:
            out.append(([n for n in names if n], url))
    return out


def jikan_posters(term):
    d = http_json("https://api.jikan.moe/v4/anime?q=" + urllib.parse.quote(term) + "&limit=8", timeout=5)
    out = []
    for a in d.get("data", []):
        im = (a.get("images") or {}).get("jpg") or {}
        url = im.get("large_image_url") or im.get("image_url")
        names = [a.get("title"), a.get("title_english")] + list(a.get("title_synonyms") or []) + \
                [x.get("title") for x in a.get("titles", [])]
        if url:
            out.append(([n for n in names if n], url))
    return out


def queries_for(text):
    """Variasi kata kunci pencarian: penuh, sebelum ':', 4 kata pertama."""
    out = [text.strip()]
    if ":" in text:
        out.append(text.split(":")[0].strip())
    w = re.sub(r"[^\w\s]", " ", text).split()
    if len(w) > 4:
        out.append(" ".join(w[:4]))
    seen, res = set(), []
    for q in out:
        if q and q.lower() not in seen:
            seen.add(q.lower())
            res.append(q)
    return res


DB_PATH = os.path.join(CACHE_DIR, "titles.json")


def _bigrams(s):
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}


class TitleDB:
    """Indeks lokal judul -> URL poster (dibuat sekali dari AniList dengan `--build-db`).
    Pencarian di sini instan, tanpa internet dan tanpa rate limit; hanya unduh gambar yang
    dibutuhkan. Judul baru yang ditemukan lewat pencarian live ikut ditambahkan otomatis."""

    def __init__(self, path=DB_PATH):
        self.path = path
        self.items = []                     # [{"n": [nama...], "u": url}]
        self.next_page = 1
        self.lock = threading.Lock()
        self.dirty = False
        self._urls = set()
        self._rows = []                     # [(norm_nama, idx, bigram)]
        self._exact = {}
        self.load()

    def __len__(self):
        return len(self.items)

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            items = d.get("items", [])
            self.next_page = int(d.get("next_page", 1))
        except (OSError, ValueError, AttributeError, TypeError):
            return
        self.items, self._urls, self._rows, self._exact = [], set(), [], {}
        for it in items:
            if isinstance(it, dict) and it.get("u") and it.get("n"):
                self._index(it)

    def _index(self, it):
        if it["u"] in self._urls:
            return False
        self._urls.add(it["u"])
        idx = len(self.items)
        self.items.append(it)
        seen = set()
        for n in it["n"]:
            for v in {n, n.split(":")[0]}:
                a = norm(v)
                if len(a) >= 2 and a not in seen:
                    seen.add(a)
                    self._rows.append((a, idx, _bigrams(a)))
                    self._exact.setdefault(a, []).append(idx)
        return True

    def add(self, names, url):
        names = [n for n in names if n]
        if not names or not url:
            return
        with self.lock:
            if self._index({"n": names[:8], "u": url}):
                self.dirty = True

    def save(self, force=False):
        with self.lock:
            if not (self.dirty or force):
                return
            snap = {"version": 1, "next_page": self.next_page, "items": list(self.items)}
            self.dirty = False
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            logger.debug("gagal menyimpan titles.json", exc_info=True)

    def lookup(self, cands, k=3):
        """[(biaya, url, nama)] terbaik untuk kandidat OCR; biaya 0..1 (0 = identik)."""
        best = {}
        with self.lock:
            rows, exact, items = self._rows, self._exact, self.items
            for text, _s in cands[:3]:
                for ta in {text, text.split(":")[0]}:
                    a = norm(ta)
                    if len(a) < 3:
                        continue
                    for i in exact.get(a, ()):
                        best[i] = 0.0
                    ab = _bigrams(a)
                    for nn, i, bg in rows:
                        if abs(len(nn) - len(a)) > max(len(a), len(nn)) * 0.7 and not (
                                nn.startswith(a) or a.startswith(nn)):
                            continue
                        if len(ab & bg) < 0.4 * min(len(ab), len(bg)):
                            continue
                        c = _cost(a, nn)
                        if c < best.get(i, 1.0):
                            best[i] = c
            out = sorted((c, items[i]["u"], items[i]["n"][0]) for i, c in best.items())
        return out[:k]


def build_title_db(size=4000, log=print, db=None):
    """Isi TitleDB dari AniList (populer lebih dulu), patuh rate limit, bisa dilanjutkan."""
    db = db or TitleDB()
    q = ("query($p:Int){Page(page:$p,perPage:50){pageInfo{hasNextPage}"
         "media(type:ANIME,sort:POPULARITY_DESC){title{romaji english native} synonyms "
         "coverImage{extraLarge large}}}}")
    last_page = max(1, (size + 49) // 50)
    page, errs = db.next_page, 0
    while page <= last_page:
        check_stop()
        try:
            d = http_json("https://graphql.anilist.co",
                          json.dumps({"query": q, "variables": {"p": page}}).encode(),
                          {"Content-Type": "application/json"}, timeout=15)["data"]["Page"]
        except RateLimited as e:
            log(f"  rate limit AniList, tunggu {e.wait:.0f} dtk ...")
            time.sleep(e.wait + 1)
            continue
        except Exception as e:
            errs += 1
            log(f"  ! halaman {page}: {type(e).__name__}: {e} ({errs}/4)")
            if errs >= 4:
                log("  Berhenti; jalankan lagi --build-db untuk melanjutkan.")
                break
            time.sleep(3 * errs)
            continue
        errs = 0
        for m in d["media"]:
            ci = m.get("coverImage") or {}
            url = ci.get("extraLarge") or ci.get("large")
            t = m.get("title") or {}
            names = [t.get(x) for x in ("romaji", "english", "native")] + list(m.get("synonyms") or [])
            db.add(names, url)
        page += 1
        db.next_page = page
        if page % 5 == 0 or not d["pageInfo"].get("hasNextPage"):
            db.save(force=True)
            log(f"  {len(db)} judul (halaman {page - 1}/{last_page})")
        if not d["pageInfo"].get("hasNextPage"):
            break
        time.sleep(0.75)
    db.save(force=True)
    log(f"Selesai: {len(db)} judul di {db.path}")
    return db


class Posters:
    """Poster per judul pilihan. Urutan: cache disk -> indeks lokal (instan) -> pencarian
    live AniList/Kitsu/Jikan (hanya bila indeks tidak punya). Hasil: [(gambar RGB, biaya_judul)].
    Biaya judul dipakai sebagai penalti skor, jadi poster 'mirip tapi bukan' tidak menang
    atas poster yang judulnya persis. Rate limit (429) dihormati: sumber itu dijeda sesuai
    Retry-After, bukan dihujani ulang."""
    EXACT = 0.12       # sedekat ini -> cukup 1 poster
    LOOSE = 0.55       # batas kandidat yang masih dipakai
    DB_OK = 0.25       # indeks lokal cukup bila biaya terbaik <= ini (tanpa pencarian live)
    AL_GAP = 0.7       # jeda minimum antar-request AniList (batas 90/menit)

    def __init__(self, use_api=True, log=print, db=None):
        self.use_api = use_api
        self.log = log
        self.db = db if db is not None else TitleDB()
        self.mem = {}
        self.neg = {}                       # key -> waktu kedaluwarsa "memang tidak ada"
        self.used = {}                      # key -> url poster yang sudah dipakai
        self.breaker = Breaker(limit=3, cooldown=60.0)
        self.lock = threading.Lock()
        self.jk_lock = threading.Lock()
        self.al_lock = threading.Lock()
        self.al_last = 0.0
        self.jk_last = 0.0
        self.transient = 0                  # jumlah galat sementara (429/timeout) sejak take_errors()
        os.makedirs(CACHE_DIR, exist_ok=True)

    # --- util
    def take_errors(self):
        with self.lock:
            n, self.transient = self.transient, 0
        return n

    def cooldown_left(self):
        """Detik sampai semua sumber yang sedang dijeda aktif lagi (0 bila tak ada yang dijeda)."""
        return max([self.breaker.remaining(t) for t in ("al", "kt", "jk")] + [0.0])

    def _load_disk(self, key):
        import glob
        out = []
        for p in sorted(glob.glob(os.path.join(CACHE_DIR, glob.escape(key) + "_*.jpg"))):
            im = cv2.imread(p)
            if im is not None:
                out.append(cv2.cvtColor(im, cv2.COLOR_BGR2RGB))
        return out

    def _image(self, url):
        """Gambar poster dari cache disk (kunci = hash URL) atau unduh."""
        import hashlib
        p = os.path.join(CACHE_DIR, "u_" + hashlib.sha1(url.encode()).hexdigest()[:16] + ".jpg")
        im = cv2.imread(p) if os.path.exists(p) else None
        if im is not None:
            return cv2.cvtColor(im, cv2.COLOR_BGR2RGB)
        try:
            im = decode_image(http_get(url, timeout=10))
        except RateLimited as e:
            self.breaker.trip("img", e.wait)
            with self.lock:
                self.transient += 1
            return None
        except Exception as e:
            self.log(f"   ! unduh poster gagal: {type(e).__name__}")
            with self.lock:
                self.transient += 1
            return None
        if im is None or im.shape[0] <= 40:
            return None
        try:
            cv2.imwrite(p, cv2.cvtColor(im, cv2.COLOR_RGB2BGR))
        except Exception:
            logger.debug("gagal menyimpan cache poster", exc_info=True)
        return im

    # --- pencarian live
    def _call(self, tag, fn, q):
        """Satu request ke sumber `tag`; None bila gagal. 429 -> sumber dijeda sesuai Retry-After."""
        if not self.breaker.ok(tag):
            return None
        try:
            if tag == "al":
                with self.al_lock:
                    gap = self.AL_GAP - (time.time() - self.al_last)
                    if gap > 0:
                        time.sleep(gap)
                    try:
                        return self._done(tag, fn(q))
                    finally:
                        self.al_last = time.time()
            if tag == "jk":
                with self.jk_lock:                       # hanya jeda antar-request; request-nya paralel
                    gap = 0.4 - (time.time() - self.jk_last)
                    if gap > 0:
                        time.sleep(gap)
                    self.jk_last = time.time()
                return self._done(tag, fn(q))
            return self._done(tag, fn(q))
        except RateLimited as e:
            self.breaker.trip(tag, e.wait)
            with self.lock:
                self.transient += 1
            self.log(f"   ! {tag}: kena rate limit, dijeda {e.wait:.0f} dtk")
        except Exception as e:
            with self.lock:
                self.transient += 1
            self.log(f"   ! {tag}: {type(e).__name__}: {e}")
            if tag == "jk" and "timed out" in str(e):
                self.breaker.trip("jk", 600.0)          # Jikan sering macet: jangan menahan soal-soal berikutnya
                return None
            if self.breaker.failure(tag):
                self.log(f"   ! {tag} dimatikan sementara (gagal beruntun; dicoba lagi nanti)")
        return None

    def _done(self, tag, res):
        self.breaker.success(tag)
        return res

    def _search(self, tag, cands):
        """Daftar [(biaya, url, nama)] terurut dari satu sumber; hasil ikut masuk indeks lokal."""
        fn = {"al": anilist_posters, "kt": kitsu_posters, "jk": jikan_posters}[tag]
        seen, res_all = set(), []
        best = 1.0
        nq = 2 if tag == "jk" else 3
        for t, _s in cands[:3]:
            for q in queries_for(t)[:nq]:
                res = self._call(tag, fn, q)
                if res is None:
                    if not self.breaker.ok(tag):
                        return sorted(res_all)
                    continue
                for names, url in res:
                    if url in seen:
                        continue
                    seen.add(url)
                    self.db.add(names, url)
                    c = title_cost(cands, names)
                    best = min(best, c)
                    res_all.append((c, url, names[0] if names else "?"))
                if best <= self.EXACT:
                    return sorted(res_all)
        return sorted(res_all)

    def _pick(self, res):
        res = [r for r in res if r[0] <= self.LOOSE]
        if not res:
            return []
        if res[0][0] <= self.EXACT:
            return res[:1]
        return [r for r in res if r[0] <= res[0][0] + 0.2][:3]

    def get(self, cands):
        """cands = kandidat OCR. Return [(RGB, biaya_judul)] -- bisa kosong."""
        if not cands:
            return []
        key = norm(cands[0][0])[:60]
        with self.lock:
            if key in self.mem:
                return self.mem[key]
            if self.neg.get(key, 0) > time.time():
                return []
        for t, _s in cands:
            k = norm(t)[:60]
            im = self._load_disk(k) if k else []
            if im:
                out = [(i, 0.10) for i in im]
                with self.lock:
                    self.mem[key] = out
                return out
        memo = {}

        def srch(tag):
            if tag not in memo:
                memo[tag] = self._search(tag, cands)
            return memo[tag]

        picked = self._pick(self.db.lookup(cands)) if len(self.db) else []
        if picked and picked[0][0] > self.DB_OK:
            self.log(f"   ~ indeks lokal ragu untuk '{cands[0][0]}' ({picked[0][2]} {picked[0][0]:.2f})")
        if self.use_api and (not picked or picked[0][0] > self.DB_OK):
            live = []
            for tag in ("al", "kt"):
                live = self._pick(srch(tag))
                if live:
                    break
            if live and (not picked or live[0][0] < picked[0][0]):
                if live[0][0] > self.EXACT:
                    self.log(f"   ~ '{cands[0][0]}' kurang pas, pakai {len(live)} kandidat: "
                             + "; ".join(f"{r[2]} ({r[0]:.2f})" for r in live))
                picked = live
            self.db.save()
        if self.use_api:
            # sumber kedua di putaran pertama: game bisa memakai gambar yang beda dari cover AniList
            kt = [r for r in self._pick(srch("kt")) if r[1] not in {x[1] for x in picked}][:2]
            picked = list(picked) + kt
        if not picked:
            with self.lock:
                if not self.transient:                   # memang tidak ada (bukan galat jaringan)
                    self.neg[key] = time.time() + 120
            self.log(f"   ? poster tidak ditemukan untuk '{cands[0][0]}'")
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(picked)) as ex:
            imgs = list(ex.map(lambda r: self._image(r[1]), picked))
        posters = [(im, r[0]) for im, r in zip(imgs, picked) if im is not None]
        if posters:
            with self.lock:
                self.mem[key] = posters
                self.used[key] = {r[1] for im, r in zip(imgs, picked) if im is not None}
        else:
            self.log(f"   ? unduh poster gagal untuk '{cands[0][0]}'")
        return posters

    def extra(self, cands, n=2):
        """Poster ALTERNATIF (versi gambar lain dari sumber lain: Kitsu, lalu Jikan/MAL) untuk judul
        yang sama. Dipakai saat poster pertama tidak cocok: game bisa memakai gambar yang beda
        dari cover AniList. Return [(RGB, biaya_judul)] (tanpa yang sudah dipakai)."""
        if not cands or not self.use_api:
            return []
        key = norm(cands[0][0])[:60]
        with self.lock:
            seen = set(self.used.get(key, ()))
        out = []
        for tag in ("kt", "jk"):
            res = [r for r in self._search(tag, cands) if r[0] <= self.LOOSE and r[1] not in seen]
            if not res:
                continue
            res = [r for r in res if r[0] <= res[0][0] + 0.15][:n]
            for r in res:
                im = self._image(r[1])
                if im is not None:
                    seen.add(r[1])
                    out.append((im, r[0]))
            if out:
                break
        if out:
            with self.lock:
                self.used.setdefault(key, set()).update(seen)
        return out


# --------------------------------------------------------------------------
# Pencocokan potongan <-> poster
# --------------------------------------------------------------------------
TW = 56      # lebar template kerja (piksel); potongan sudah sangat blur
CHW = (0.5, 0.25, 0.25)      # bobot kanal L, a, b


def make_template(img, box, peek):
    """Potongan layar -> template Lab float32. Segitiga & tombol Peek di-mask lalu
    di-inpaint, jadi pencocokan memakai korelasi biasa (tanpa mask) yang didukung semua versi OpenCV."""
    f = fragment(img, box)
    fh, fw = f.shape[:2]
    th = max(8, int(round(TW * fh / fw)))
    small = cv2.resize(cv2.GaussianBlur(f, (0, 0), 1.5), (TW, th), interpolation=cv2.INTER_AREA)
    mask = np.ones((th, TW), np.uint8)
    leg = int(round(0.30 * TW))                    # segitiga pojok kiri atas
    for yy in range(leg + 1):
        mask[yy, :max(0, leg - yy + 1)] = 0
    if peek is not None:                            # tombol Peek (+ margin)
        bx, by, bw, bh = peek
        sx, sy = TW / fw, th / fh
        x0 = int((bx - box[0] - 3 - 8) * sx)
        x1 = int(np.ceil((bx - box[0] - 3 + bw + 8) * sx))
        y0 = int((by - box[1] - 3 - 8) * sy)
        y1 = int(np.ceil((by - box[1] - 3 + bh + 8) * sy))
        mask[max(0, y0):max(0, y1), max(0, x0):max(0, x1)] = 0
    mask[:2, :2] = 0; mask[:2, -2:] = 0; mask[-2:, :2] = 0; mask[-2:, -2:] = 0   # sudut membulat
    bgr = cv2.cvtColor(small, cv2.COLOR_RGB2BGR)
    fixed = cv2.inpaint(bgr, ((1 - mask) * 255).astype(np.uint8), 3, cv2.INPAINT_TELEA)
    return cv2.cvtColor(cv2.cvtColor(fixed, cv2.COLOR_BGR2RGB), cv2.COLOR_RGB2LAB).astype(np.float32)


def clean_fragment(img, box, peek, width=480):
    """Potongan untuk dikirim ke API identifikasi: upscale + inpaint segitiga & tombol Peek."""
    f = fragment(img, box)
    fh, fw = f.shape[:2]
    if fw < 8 or fh < 8:
        return None
    scale = width / fw
    fh2 = max(8, int(round(fh * scale)))
    up = cv2.resize(f, (width, fh2), interpolation=cv2.INTER_CUBIC)
    mask = np.zeros((fh2, width), np.uint8)
    leg = int(round(0.30 * width))                    # segitiga pojok kiri atas
    for yy in range(leg + 1):
        mask[yy, :max(0, leg - yy + 1)] = 255
    if peek is not None:                              # tombol Peek (+ margin)
        bx, by, bw, bh = peek
        sx, sy = width / fw, fh2 / fh
        x0 = int((bx - box[0] - 3 - 10) * sx)
        x1 = int(np.ceil((bx - box[0] - 3 + bw + 10) * sx))
        y0 = int((by - box[1] - 3 - 10) * sy)
        y1 = int(np.ceil((by - box[1] - 3 + bh + 10) * sy))
        mask[max(0, y0):min(fh2, y1), max(0, x0):min(width, x1)] = 255
    mask[:4, :4] = 255; mask[:4, -4:] = 255; mask[-4:, :4] = 255; mask[-4:, -4:] = 255
    bgr = cv2.cvtColor(up, cv2.COLOR_RGB2BGR)
    fixed = cv2.inpaint(bgr, mask, 5, cv2.INPAINT_TELEA)
    return cv2.cvtColor(fixed, cv2.COLOR_BGR2RGB)


def tm_names(res):
    """Nama judul dari satu hasil trace.moe (field anilist bisa int atau objek)."""
    an = res.get("anilist")
    names = []
    if isinstance(an, dict):
        t = an.get("title")
        if isinstance(t, dict):
            names = [t.get("english"), t.get("romaji"), t.get("native")]
        elif isinstance(t, str):
            names = [t]
    return [n for n in names if n]


def _mime(b):
    return "image/jpeg" if b[:2] == b"\xff\xd8" else "image/png"


GEMINI_FALLBACK = ("gemini-flash-latest", "gemini-2.5-flash", "gemini-2.0-flash")
_GEMINI_STATE = {"model": None, "nothink": set()}


def _gemini_post(body, key, model, timeout):
    """POST ke Gemini; bila model tidak ada (404) coba model cadangan, ingat yang berhasil.
    Model 'thinking' dimatikan (cepat); bila ditolak (400) diulang tanpa itu."""
    order = []
    for m in (_GEMINI_STATE["model"], model, *GEMINI_FALLBACK):
        if m and m not in order:
            order.append(m)
    last = None
    retried = False
    for m in order:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
        for think_off in ((False,) if m in _GEMINI_STATE["nothink"] else (True, False, False)):
            b = json.loads(json.dumps(body))
            if think_off:
                b["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
            req = urllib.request.Request(url, data=json.dumps(b).encode(),
                                         headers={"Content-Type": "application/json",
                                                  "x-goog-api-key": key})   # kunci di header, bukan di URL
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    d = json.loads(r.read().decode("utf-8"))
                _GEMINI_STATE["model"] = m
                return d["candidates"][0]["content"]["parts"][0]["text"]
            except urllib.error.HTTPError as e:
                last = e
                if e.code == 400 and think_off:
                    _GEMINI_STATE["nothink"].add(m)
                    continue                      # model tanpa thinkingConfig
                if e.code == 404:
                    break                         # model tidak ada -> model berikutnya
                if e.code in (429, 500, 503) and not retried:
                    retried = True                # server sibuk: coba sekali lagi sebentar
                    time.sleep(0.8)
                    continue
                raise
    if last is not None:
        raise last
    raise RuntimeError("tidak ada model Gemini yang bisa dipakai")


def gemini_titles(png_bytes, key, model="gemini-flash-latest", timeout=12):
    """Google Gemini Vision: identifikasi anime dari potongan poster. Return list judul."""
    import base64
    b64 = base64.b64encode(png_bytes).decode()
    body = {
        "contents": [{"parts": [
            {"text": ("This is a cropped fragment of an anime poster or key visual. "
                      "Identify the anime series. Reply with ONLY a JSON array of up to 5 "
                      "possible official titles (English or romaji), most likely first.")},
            {"inline_data": {"mime_type": _mime(png_bytes), "data": b64}},
        ]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 300},
    }
    text = _gemini_post(body, key, model, timeout)
    m = re.search(r"\[.*\]", text, re.S)
    try:
        titles = json.loads(m.group(0)) if m else [text.strip()]
    except Exception:
        titles = [text.strip()]
    return [str(t).strip() for t in titles if str(t).strip()]


def gemini_choose(png_bytes, key, model, titles, timeout=12):
    """Gemini Vision dengan pilihan tertutup: dari `titles` (4 judul jawaban), mana yang paling
    mungkin pemilik potongan poster ini. Jauh lebih akurat daripada menebak judul bebas.
    Return (urutan_indeks_0based, keyakinan_0_1)."""
    import base64
    b64 = base64.b64encode(png_bytes).decode()
    lst = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(titles))
    body = {
        "contents": [{"parts": [
            {"text": ("The image is a zoomed, blurred fragment of the poster / key visual of ONE of these "
                      "anime:\n" + lst + "\nLook at characters, hair/eye colours, costumes, art style, "
                      "setting and genre, and decide which anime it most likely belongs to. Reply ONLY with "
                      'JSON: {"ranking":[numbers, most likely first, all of them],"confidence":0.0-1.0}')},
            {"inline_data": {"mime_type": _mime(png_bytes), "data": b64}},
        ]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 300,
                             "responseMimeType": "application/json"},
    }
    text = _gemini_post(body, key, model, timeout)
    m = re.search(r"\{.*\}", text, re.S)
    obj = json.loads(m.group(0)) if m else {}
    order = []
    for v in obj.get("ranking", []):
        try:
            i = int(v) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= i < len(titles) and i not in order:
            order.append(i)
    try:
        conf = float(obj.get("confidence", 0.5))
    except (TypeError, ValueError):
        conf = 0.5
    return order, max(0.0, min(1.0, conf))


SAUCE_TITLE_KEYS = ("source", "title", "eng_name", "jp_name", "material")


def saucenao_titles(png_bytes, key, timeout=12):
    """SauceNAO reverse image search. Return list (similarity_0_1, judul).

    Format respons: {"header": {"status": 0, ...}, "results": [{"header": {"similarity": "91.2"},
    "data": {"title"/"source"/"eng_name"/"jp_name"/"material": ...}}]} (kolom judul tergantung indeks)."""
    boundary = "----anipeekboundary7f3a"
    fields = {"api_key": key, "output_type": "2", "numres": "6"}
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                 f"filename=\"frag.png\"\r\nContent-Type: image/png\r\n\r\n".encode() + png_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request("https://saucenao.com/search.php", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                          "User-Agent": UA["User-Agent"]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8"))
    hdr = d.get("header") or {}
    try:
        status = int(hdr.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status < 0:                                   # kesalahan sisi klien (key salah, kuota habis, ...)
        raise RuntimeError(f"SauceNAO status {status}: {hdr.get('message', '')}".strip())
    out = []
    for res in d.get("results", []):
        rh = res.get("header") or {}
        data = res.get("data") or {}
        try:
            sim = float(rh.get("similarity", res.get("similarity")) or 0) / 100.0
        except (TypeError, ValueError):
            sim = 0.0
        seen = set()
        for k in SAUCE_TITLE_KEYS:
            v = data.get(k, res.get(k))
            for t in (v if isinstance(v, list) else [v]):
                for piece in str(t or "").split(","):
                    piece = piece.strip()
                    if piece and piece.lower() not in seen:
                        seen.add(piece.lower())
                        out.append((sim, piece))
    return out


def _ncc(lab, t):
    """Peta korelasi ternormalisasi gabungan kanal L/a/b."""
    res = None
    for c in range(3):
        tc = np.ascontiguousarray(t[:, :, c])
        if float(tc.std()) < 0.8:                 # kanal polos: abaikan
            continue
        r = cv2.matchTemplate(np.ascontiguousarray(lab[:, :, c]), tc, cv2.TM_CCOEFF_NORMED)
        r = np.nan_to_num(r, nan=0.0, posinf=0.0, neginf=0.0)
        res = r * CHW[c] if res is None else res + r * CHW[c]
    if res is None:
        return None
    return res / sum(w for w, c in zip(CHW, range(3)) if float(t[:, :, c].std()) >= 0.8)


class PosterPyr:
    """Poster + cache piramida Lab per ukuran. Dibuat sekali per soal lalu dipakai ulang
    di setiap Peek / penilaian ulang, sehingga resize + konversi Lab tidak diulang."""

    def __init__(self, poster):
        self.ph, self.pw = poster.shape[:2]
        self.blur = cv2.GaussianBlur(poster, (0, 0), max(0.6, self.pw / 700.0))
        self._lab = {}
        self._lock = threading.Lock()

    def lab(self, W, Hs):
        key = (W, Hs)
        v = self._lab.get(key)
        if v is None:
            rs = cv2.resize(self.blur, (W, Hs), interpolation=cv2.INTER_AREA)
            v = cv2.cvtColor(rs, cv2.COLOR_RGB2LAB).astype(np.float32)
            with self._lock:
                self._lab[key] = v
        return v


def _eval_scale(pyr, tmpl, s, ay=1.0, shrink=1):
    """Korelasi terbaik template pada satu skala. shrink=2 -> versi kasar (jauh lebih murah)."""
    th, tw = tmpl.shape[:2]
    ph, pw = pyr.ph, pyr.pw
    W = int(round(tw / s))
    Hs = int(round(W * ph / pw))
    cth = int(round(th * ay))
    if Hs < cth and Hs >= 0.85 * cth:
        cth = Hs                                  # poster sedikit lebih pendek: tekan templat
    if W < tw or Hs < cth or W > 4000 or cth < 8:
        return None
    if shrink > 1:
        t2 = cv2.resize(tmpl, (max(8, tw // shrink), max(4, cth // shrink)), interpolation=cv2.INTER_AREA)
        W2 = max(t2.shape[1] + 1, int(round(W / shrink)))
        H2 = max(t2.shape[0] + 1, int(round(W2 * ph / pw)))
        lab, W, Hs = pyr.lab(W2, H2), W2, H2
    else:
        t2 = tmpl if cth == th else cv2.resize(tmpl, (tw, cth), interpolation=cv2.INTER_AREA)
        lab = pyr.lab(W, Hs)
    res = _ncc(lab, t2)
    if res is None:
        return None
    _mn, mx, _l, loc = cv2.minMaxLoc(res)
    return float(mx), (float(s), loc[0] / W, loc[1] / Hs)


def match_poster(tmpl, poster, scales=None, ays=(1.0,), fast=True):
    """Skor korelasi (0..1) terbaik untuk menempatkan template di poster pada berbagai zoom.
    `poster` = PosterPyr (disarankan) atau array RGB. Return (skor, (s, x, y)).
    fast=True: coarse-to-fine -- semua skala dinilai dulu pada resolusi setengah (murah), lalu
    hanya skala terbaik (dan tetangganya) dinilai ulang penuh; variasi rasio aspek (`ays`)
    hanya dicoba pada skala terbaik. Hasilnya sama dengan fast=False tapi jauh lebih cepat."""
    th, tw = tmpl.shape[:2]
    if float(tmpl[:, :, 0].std()) < 4.0:           # hampir polos -> tidak bisa dikenali
        return 0.0, None
    pyr = poster if isinstance(poster, PosterPyr) else PosterPyr(poster)
    ph, pw = pyr.ph, pyr.pw
    if scales is None:
        scales = np.geomspace(0.10, 1.0, 20)
        s_fit = min(1.0, tw * ph / (th * pw))      # potongan = seluruh tinggi poster (cover)
        scales = np.unique(np.append(scales, [s_fit, min(1.0, s_fit * 0.97), min(1.0, s_fit * 0.94),
                                              min(1.0, s_fit * 0.91), min(1.0, s_fit * 0.88)]))
    scales = [float(s) for s in scales]
    best = (-1.0, None)

    def take(r):
        nonlocal best
        if r is not None and r[0] > best[0]:
            best = r

    if not fast:
        for s in scales:
            for ay in ays:
                take(_eval_scale(pyr, tmpl, s, ay))
        return max(0.0, best[0]), best[1]
    coarse = []
    for i, s in enumerate(scales):
        r = _eval_scale(pyr, tmpl, s, 1.0, shrink=2)
        if r is not None:
            coarse.append((r[0], i))
    if not coarse:
        return 0.0, None
    coarse.sort(reverse=True)
    todo = set()
    for _c, i in coarse[:2]:
        todo.update(j for j in (i - 1, i, i + 1) if 0 <= j < len(scales))
    for j in sorted(todo):
        take(_eval_scale(pyr, tmpl, scales[j]))
    if best[1] is not None:
        top = [i for _c, i in coarse[:2]]
        for ay in ays:
            if ay != 1.0:
                for i in top:
                    take(_eval_scale(pyr, tmpl, scales[i], ay))
    return max(0.0, best[0]), best[1]


TITLE_PENALTY = 0.30       # pengurang skor per biaya judul (poster 'mirip judul' harus lebih cocok secara visual)
TITLE_FREE = 0.05          # biaya judul sekecil ini tidak dihukum


def score_options(img, lay, pyrs, hi=0.78):
    """pyrs: per pilihan, list (PosterPyr, biaya_judul). Return list skor (None = tak ada poster).
    Paralel; variasi rasio aspek hanya dicoba bila belum ada yang cocok jelas (< hi)."""
    tmpl = make_template(img, lay.box, lay.peek)
    jobs = [(i, p, c) for i, pl in enumerate(pyrs) for p, c in pl]
    out = [None if not pl else 0.0 for pl in pyrs]
    if not jobs:
        return out

    def adj(raw, c):
        return raw - TITLE_PENALTY * max(0.0, c - TITLE_FREE)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
        raw = list(ex.map(lambda j: match_poster(tmpl, j[1])[0], jobs))
        if max(adj(r, j[2]) for r, j in zip(raw, jobs)) < hi:
            raw2 = list(ex.map(lambda j: match_poster(tmpl, j[1], ays=(1.0, 0.94, 1.06))[0], jobs))
            raw = [max(a, b) for a, b in zip(raw, raw2)]
    for (i, _p, c), r in zip(jobs, raw):
        out[i] = max(out[i], adj(r, c))
    return out


def decide(scores, peeks_done, can_peek, hi, margin, max_peeks, final=False, elim=0.65):
    """Return ('answer'|'peek'|'wait', idx, alasan). 'wait' = belum yakin, cari lagi."""
    have = [(s, i) for i, s in enumerate(scores) if s is not None]
    missing = [i for i, s in enumerate(scores) if s is None]
    have.sort(reverse=True)
    if have:
        best, bi = have[0]
        second = have[1][0] if len(have) > 1 else 0.0
        if best >= hi and best - second >= margin:
            return "answer", bi, f"yakin ({best:.2f} vs {second:.2f})"
    if not final:
        if can_peek and peeks_done < max_peeks:
            return "peek", None, "belum yakin"
        return "wait", None, "belum yakin - cari lagi"
    # Batas waktu habis: jawab terbaik yang ada (tetap tebakan terakhir)
    if have:
        best, bi = have[0]
        if len(missing) == 1 and len(have) >= 3 and best < elim:
            return "answer", missing[0], "eliminasi terakhir"
        return "answer", bi, f"terakhir ({best:.2f})"
    return "answer", 0, "tanpa data poster (paksa #1)"


# --------------------------------------------------------------------------
# Game loop
# --------------------------------------------------------------------------
class Bot:
    MAX_REFETCH = 3          # berapa kali mencari ulang poster yang belum ketemu
    RANK_PENALTY = 0.04      # tambahan biaya per peringkat tebakan vision (tebakan ke-5 harus lebih pas)

    def __init__(self, args):
        self.args = args
        self.g = Grabber()
        self.ocr = OCR()
        self.posters = Posters(not args.no_api, self.log)
        self.origin = (0, 0)
        self.region = None
        self.answered = 0
        self.last_peek = None
        self.vbreak = Breaker(limit=3, cooldown=90.0)
        self.gemini_key = getattr(args, "gemini_key", None) or os.environ.get("GEMINI_API_KEY")
        self.gemini_model = (getattr(args, "gemini_model", None) or os.environ.get("GEMINI_MODEL")
                             or "gemini-flash-latest")
        self.saucenao_key = getattr(args, "saucenao_key", None) or os.environ.get("SAUCENAO_API_KEY")
        self.use_sauce = bool(self.saucenao_key and getattr(args, "saucenao", False))

    def log(self, *a):
        line = " ".join(str(x) for x in (time.strftime("[%H:%M:%S]"),) + a)
        print(line, flush=True)
        try:
            with open(os.path.join(HERE, "anipeek_log.txt"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            logger.debug("gagal menulis anipeek_log.txt", exc_info=True)

    def detect(self, img):
        lay = detect_layout(img)
        if lay is not None:
            if lay.peek is not None:
                self.last_peek = lay.peek
            elif self.last_peek is not None and abs(self.last_peek[0] - lay.box[0]) < 600:
                lay.peek = self.last_peek      # tombol tertutup gambar -> pakai posisi terakhir
        return lay

    # --- layar
    def locate(self):
        w = find_window(self.args.keyword)
        region = None
        if w:
            _t, l, t, r, b = w
            bl, bt, br, bb = self.g.bounds()
            l, t, r, b = max(bl, l), max(bt, t), min(br, r), min(bb, b)
            if r - l > 100 and b - t > 100:
                region = (l, t, r - l, b - t)
        if region is None:
            sc = pag().size()
            region = (0, 0, sc[0], sc[1])
            self.log("! jendela 'AniPeek' tidak ditemukan, pakai seluruh layar")
        self.region = region
        self.origin = (region[0], region[1])

    def shot(self):
        return self.g.grab(self.region)

    def click(self, pt):
        x, y = self.origin[0] + pt[0], self.origin[1] + pt[1]
        p = pag()
        p.moveTo(x, y, duration=0.06)
        nap(0.04)
        p.click()

    def stable_shot(self, tries=12):
        """Tunggu sampai potongan gambar berhenti berubah (animasi/transisi) dan opsi lengkap."""
        want = getattr(self.args, "options", 0)
        prev, img = None, self.shot()
        for _ in range(tries):
            check_stop()
            lay = self.detect(img)
            if lay is None:
                return img, None
            sig = frag_sig(img, lay.box)
            complete = not want or len(lay.options) >= want
            if prev is not None and float(np.abs(sig - prev).mean()) < 1.5 and complete:
                return img, lay
            prev = sig
            nap(0.12)
            img = self.shot()
        return img, self.detect(img)

    # --- pembacaan soal
    def read_options(self, img, lay):
        out = []
        for r in lay.options:
            cands = self.ocr.read(img, r)
            out.append(cands)
        return out

    def prepare(self, img, lay):
        cands = self.read_options(img, lay)
        titles = [c[0][0] if c else "?" for c in cands]
        self.log("   pilihan:", " | ".join(titles))
        if self.ocr.kind is None:
            raise GameError("OCR tidak tersedia. Install: py -m pip install rapidocr onnxruntime")
        return cands

    def has_vision(self):
        return bool(self.gemini_key or self.use_sauce or getattr(self.args, "tracemoe", False))

    def fetch_posters(self, cands, wait=None):
        """Poster semua pilihan, paralel. Yang belum selesai dalam `wait` detik dilewati (hasilnya
        tetap masuk cache bila kelak selesai) -- satu sumber yang lambat tidak menahan semuanya."""
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cands)))
        futs = [ex.submit(self.posters.get, c) if c else None for c in cands]
        t_end = None if wait is None else time.time() + wait
        posters = []
        for f in futs:
            if f is None:
                posters.append([])
                continue
            try:
                posters.append(f.result(timeout=None if t_end is None else max(0.05, t_end - time.time())))
            except concurrent.futures.TimeoutError:
                posters.append([])
                with self.posters.lock:
                    self.posters.transient += 1
            except Exception as e:
                logger.debug("poster gagal", exc_info=True)
                self.log(f"   ! poster: {type(e).__name__}: {e}")
                posters.append([])
        ex.shutdown(wait=False, cancel_futures=True)
        self.log("   poster :", " ".join("ok" if p else "--" for p in posters))
        return posters

    # --- identifikasi via Vision AI / reverse image search
    def _frag_png(self, img, lay):
        frag = clean_fragment(img, lay.box, lay.peek)
        if frag is None:
            return None
        ok, buf = cv2.imencode(".png", cv2.cvtColor(frag, cv2.COLOR_RGB2BGR))
        return buf.tobytes() if ok else None

    def _provider(self, name, fn, *args):
        """Panggil provider identifikasi; return hasilnya atau [] bila gagal / sedang dimatikan."""
        if not self.vbreak.ok(name):
            return []
        try:
            out = fn(*args)
            self.vbreak.success(name)
            return out
        except Exception as e:
            self.log(f"   ! {name}: {type(e).__name__}: {e}")
            if self.vbreak.failure(name):
                self.log(f"   ! {name} dimatikan sementara 90 dtk (gagal beruntun)")
            return []

    def _tracemoe_entries(self, png):
        d = self._provider("tm", self._tm_post, png)
        results = d if isinstance(d, list) else (d.get("results") or []) if isinstance(d, dict) else []
        entries = []
        for res in results[:8]:
            if not isinstance(res, dict):
                continue
            try:
                sim = float(res.get("similarity") or 0.0)
            except (TypeError, ValueError):
                continue
            names = tm_names(res)
            if sim >= 0.45 and names:
                entries.append((sim, names, res.get("filename", "?"), len(entries)))
        return entries

    def _tm_post(self, png):
        req = urllib.request.Request(
            "https://api.trace.moe/search?anilistInfo=1&cutBorders=1",
            data=png, headers={"Content-Type": "image/png", "User-Agent": UA["User-Agent"]})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))

    @staticmethod
    def _small_jpeg(png):
        """PNG besar -> JPEG 320 px (upload jauh lebih cepat di koneksi lambat)."""
        try:
            im = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
            if im is None:
                return png
            h, w = im.shape[:2]
            if w > 320:
                im = cv2.resize(im, (320, max(1, int(h * 320 / w))), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, 88])
            return buf.tobytes() if ok else png
        except Exception:
            return png

    def _gemini_entries(self, png, cands=None):
        if not self.gemini_key:
            return []
        png = self._small_jpeg(png)
        if cands and all(cands):
            titles = [c[0][0] for c in cands]
            res = self._provider("gemini", gemini_choose, png, self.gemini_key, self.gemini_model, titles)
            if not res:
                return []
            order, conf = res
            return [(conf, [titles[i]], "gemini", rank) for rank, i in enumerate(order)]
        titles = self._provider("gemini", gemini_titles, png, self.gemini_key, self.gemini_model)
        return [(0.80 - 0.04 * i, [t], "gemini", i) for i, t in enumerate(titles[:5])]

    def _saucenao_entries(self, png):
        if not self.saucenao_key:
            return []
        res = self._provider("saucenao", saucenao_titles, png, self.saucenao_key)
        return [(sim, [t], "saucenao", i) for i, (sim, t) in enumerate(res)]

    def _pick_from_entries(self, entries, cands, quiet=False):
        """entries: [(score, names, label, rank)]. Cocokkan ke pilihan OCR; tebakan berperingkat
        rendah kena penalti biaya. Return (idx, cost, score, nama, label) atau None."""
        n = len(cands)
        cost = [1.0] * n
        for i, oc in enumerate(cands):
            for _s, names, _lb, rank in entries:
                cost[i] = min(cost[i], title_cost(oc, names) + self.RANK_PENALTY * rank)
        order = sorted(range(n), key=lambda i: cost[i])
        bi = order[0]
        second = cost[order[1]] if n > 1 else 1.0
        top = max(entries, key=lambda e: e[0])
        # yakin: judul cocok dekat + keyakinan visual tinggi + menang jelas
        if cost[bi] <= 0.22 and top[0] >= 0.50 and (cost[bi] <= 0.10 or second - cost[bi] >= 0.08):
            return bi, cost[bi], top[0], top[1][0], top[2]
        if not quiet:
            self.log("   vision: ragu (" + "; ".join(
                f"#{i + 1}={cost[i]:.2f}" for i in order[:3]) + f") {top[2]}={top[0]:.2f}")
        return None

    def vision_guess(self, img, lay, cands, budget=8.0):
        """Jalankan provider identifikasi (gemini / saucenao / trace.moe) PARALEL dengan batas
        waktu `budget` detik; jawab begitu ada yang yakin. Return tuple atau None."""
        png = self._frag_png(img, lay)
        if png is None:
            return None
        jobs = []
        if self.gemini_key:
            jobs.append(("gemini", lambda png: self._gemini_entries(png, cands)))
        if self.use_sauce:
            jobs.append(("saucenao", self._saucenao_entries))
        if getattr(self.args, "tracemoe", False):
            jobs.append(("tm", self._tracemoe_entries))
        if not jobs:
            return None
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs))
        futs = {ex.submit(fn, png): label for label, fn in jobs}
        entries = []
        try:
            for fut in concurrent.futures.as_completed(futs, timeout=budget):
                label = futs[fut]
                try:
                    got = fut.result()
                except Exception as e:
                    logger.debug("provider %s error", label, exc_info=True)
                    self.log(f"   ! {label}: {type(e).__name__}: {e}")
                    got = []
                self.log(f"   {label}: {len(got)} kandidat" if got else f"   {label}: kosong")
                if got:
                    entries.extend(got)
                    pick = self._pick_from_entries(entries, cands, quiet=True)
                    if pick:
                        return pick                 # sudah ada jawaban yakin -> tidak perlu menunggu sisanya
        except concurrent.futures.TimeoutError:
            self.log(f"   vision: batas waktu {budget:.0f} dtk habis")
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        if not entries:
            self.log("   vision: tidak ada hasil dari provider manapun")
            return None
        return self._pick_from_entries(entries, cands)

    def _ensure_fresh(self, sig0):
        """Game bisa maju sendiri (waktu habis) selagi bot menganalisis. Sebelum klik jawaban,
        pastikan teks pilihan di layar masih sama dengan yang dianalisis; kalau tidak, batalkan."""
        img = self.shot()
        lay = self.detect(img)
        if lay is None:
            raise StaleQuestion("soal hilang dari layar")
        cur = [opt_sig(img, r) for r in lay.options]
        if len(cur) != len(sig0):
            raise StaleQuestion(f"jumlah pilihan {len(sig0)} -> {len(cur)}")
        if max(float(np.abs(a - b).mean()) for a, b in zip(sig0, cur)) > 4.0:
            raise StaleQuestion("teks pilihan berubah")

    def _click_answer(self, lay, idx, sig0):
        self._ensure_fresh(sig0)
        self.click(center(lay.options[idx]))

    def question_sig(self, img, lay):
        return ([opt_sig(img, r) for r in lay.options], frag_sig(img, lay.box))

    @staticmethod
    def changed(a, b):
        if len(a[0]) != len(b[0]):
            return True
        od = max(float(np.abs(x - y).mean()) for x, y in zip(a[0], b[0]))
        fd = float(np.abs(a[1] - b[1]).mean())
        return od > 4.0 or fd > 6.0

    def save_debug(self, img, lay, scores, path="anipeek_debug.png"):
        d = cv2.cvtColor(img.copy(), cv2.COLOR_RGB2BGR)
        x, y, w, h = lay.box
        cv2.rectangle(d, (x, y), (x + w, y + h), (0, 255, 0), 2)
        if lay.peek:
            px, py, pw, ph = lay.peek
            cv2.rectangle(d, (px, py), (px + pw, py + ph), (255, 200, 0), 2)
        for i, r in enumerate(lay.options):
            cv2.rectangle(d, (r[0], r[1]), (r[0] + r[2], r[1] + r[3]), (0, 128, 255), 2)
            s = scores[i] if scores and i < len(scores) else None
            cv2.putText(d, "n/a" if s is None else f"{s:.2f}", (r[0] + 6, r[1] + 14),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1, cv2.LINE_AA)
        cv2.imwrite(path, d)

    def save_montage(self, img, lay, posters, scores, cands):
        """Debug: potongan layar + poster tiap pilihan + skor -> anipeek_debug/qNNN.jpg."""
        try:
            hh = 260

            def fit(im):
                h, w = im.shape[:2]
                return cv2.resize(im, (max(1, int(w * hh / h)), hh), interpolation=cv2.INTER_AREA)

            def tile(im, label):
                t = cv2.copyMakeBorder(fit(im), 22, 0, 0, 0, cv2.BORDER_CONSTANT, value=(20, 20, 20))
                cv2.putText(t, label, (3, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)
                return t

            tiles = [tile(fragment(img, lay.box), "potongan")]
            for i, pl in enumerate(posters):
                sc = scores[i]
                name = cands[i][0][0][:20] if cands[i] else "?"
                im = pl[0][0] if pl else np.zeros((hh, 120, 3), np.uint8)
                tiles.append(tile(im, f"#{i + 1} {'--' if sc is None else f'{sc:.2f}'} {name}"))
            out = os.path.join(HERE, "anipeek_debug")
            os.makedirs(out, exist_ok=True)
            cv2.imwrite(os.path.join(out, f"q{self.answered:03d}.jpg"),
                        cv2.cvtColor(np.hstack(tiles), cv2.COLOR_RGB2BGR))
        except Exception:
            logger.debug("save_montage gagal", exc_info=True)

    # --- satu soal
    def _bg(self, fn, *args):
        """Jalankan fn di thread latar; hasilnya lewat Future."""
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(fn, *args)
        ex.shutdown(wait=False)
        return fut

    def _announce_vision(self, vm):
        bi, tc, ts, tn, src = vm
        self.log(f"   {src}: {'answer' if not self.args.dry else 'kandidat'} #{bi + 1} "
                 f"({tn} | cost {tc:.2f} score {ts:.2f})")
        return bi

    def fetch_extra(self, cands, wait):
        """Poster alternatif untuk semua pilihan, paralel, maksimal `wait` detik."""
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(cands))
        futs = [ex.submit(lambda c: self.posters.extra(c) if c else [], c) for c in cands]
        out = []
        t_end = time.time() + wait
        for f in futs:
            try:
                out.append(f.result(timeout=max(0.1, t_end - time.time())))
            except Exception:
                out.append([])
        ex.shutdown(wait=False, cancel_futures=True)
        return out

    def solve_one(self, img, lay, t0=None):
        a = self.args
        t0 = t0 or time.time()
        cands = self.prepare(img, lay)
        sig0 = [opt_sig(img, r) for r in lay.options]          # untuk memastikan soal belum berganti saat klik
        deadline = t0 + a.time_limit - 0.8
        try:
            posters = self.fetch_posters(cands, max(1.0, min(a.poster_wait, deadline - time.time() - 1.0)))
        except StopRequested:
            raise
        except Exception as e:
            logger.debug("fetch_posters gagal", exc_info=True)
            self.log(f"   ! poster: {type(e).__name__}: {e}")
            posters = [[] for _ in cands]
        for _ in range(4):                  # gambar belum termuat/polos -> ambil ulang, bukan Peek
            if float(make_template(img, lay.box, lay.peek)[:, :, 0].std()) >= 4.0:
                break
            self.log("   gambar masih polos/belum termuat, ambil ulang")
            nap(0.4)
            img2, lay2 = self.stable_shot()
            if lay2 is None:
                break
            img, lay = img2, lay2
        pyrs = [[(PosterPyr(p), c) for p, c in pl] for pl in posters]
        peeks = 0
        q0 = t0
        refetch_tries = 0
        escalated = a.extra_wait <= 0 or a.no_api
        vis_job = None
        vis_tried = not self.has_vision()
        dirty, scores = True, None
        while True:
            check_stop()
            now = time.time()
            final = now >= deadline
            fresh = dirty
            if dirty:                                   # hitung ulang hanya bila gambar/poster berubah
                scores = score_options(img, lay, pyrs, a.hi)
                dirty = False
            late = now - q0 > a.time_limit - 5.5        # waktu hampir habis -> jangan Peek lagi
            have_n = sum(1 for x in scores if x is not None)
            # Peek (mengurangi poin) adalah jalan TERAKHIR: setelah poster alternatif & vision dicoba,
            # dan hanya bila minimal 3 poster ada (kalau tidak, Peek tak menolong).
            can_peek = (lay.peek is not None and not late and escalated and vis_job is None
                        and vis_tried and have_n >= 3)
            act, idx, why = decide(scores, peeks, can_peek, a.hi, a.margin, a.max_peeks, final, a.elim)
            missing = [i for i, s in enumerate(scores) if s is None]
            if act == "wait" and not final:
                # belum yakin -> eskalasi: (1) identifikasi visual dimulai (hanya saat dibutuhkan,
                # hemat kuota API) dan (2) poster alternatif dari sumber lain.
                if fresh:
                    self.log("   skor   :", " ".join("--" if s is None else f"{s:.2f}" for s in scores),
                             f"| peek={peeks} -> belum yakin")
                if not vis_tried:
                    vis_tried = True
                    budget = min(a.vision_timeout, max(1.0, deadline - now - 1.0))
                    vis_job = self._bg(self.vision_guess, img, lay, cands, budget)
                if not escalated:
                    escalated = True
                    wait = min(a.extra_wait, max(1.0, deadline - time.time() - 2.0))
                    extra = self.fetch_extra(cands, wait)
                    got = 0
                    for i, pl in enumerate(extra):
                        if pl:
                            got += len(pl)
                            pyrs[i] = pyrs[i] + [(PosterPyr(p), c) for p, c in pl]
                            posters[i] = list(posters[i]) + list(pl)
                            dirty = True
                    self.log(f"   + {got} poster alternatif (Kitsu/Jikan)")
                    continue                            # nilai ulang; baru setelah ini Peek dipertimbangkan
                if vis_job is not None:
                    try:
                        vm = vis_job.result(timeout=max(0.2, min(a.vision_timeout, deadline - time.time() - 0.5)))
                    except concurrent.futures.TimeoutError:
                        vm = None
                    except Exception:
                        logger.debug("vision gagal", exc_info=True)
                        vm = None
                    vis_job = None
                    if vm is not None:
                        bi = self._announce_vision(vm)
                        if not a.dry:
                            self._click_answer(lay, bi, sig0)
                            return bi
                        return None
                    continue
            retry = bool(missing) and refetch_tries < self.MAX_REFETCH and self.posters.transient
            if act == "wait" and retry:
                rem = self.posters.cooldown_left()
                if rem > deadline - now - 1.5:
                    retry = False                       # cooldown lebih lama dari sisa waktu
            if act == "wait" and not retry:
                # tidak ada lagi yang bisa ditunggu: tentukan sekarang
                act, idx, why = decide(scores, peeks, False, a.hi, a.margin, a.max_peeks, True, a.elim)
                why += "; tidak ada yang bisa ditunggu"
            if act != "wait" or fresh:
                self.log("   skor   :", " ".join("--" if s is None else f"{s:.2f}" for s in scores),
                         f"| peek={peeks} -> {act}" + (f" #{idx + 1}" if idx is not None else "") + f" ({why})")
            if a.debug and fresh:
                self.save_debug(img, lay, scores)
                self.save_montage(img, lay, posters, scores, cands)
            if a.dry:
                return None
            if act == "answer":
                idx = min(max(idx, 0), len(lay.options) - 1)
                self._click_answer(lay, idx, sig0)
                return idx
            if act == "peek":
                before = frag_sig(img, lay.box)
                self.click(center(lay.peek))
                peeks += 1
                pt0 = time.time()
                while time.time() - pt0 < 2.5:      # tunggu potongan berubah lalu stabil
                    check_stop()
                    nap(0.15)
                    im2, l2 = self.stable_shot()
                    if l2 is not None and float(np.abs(frag_sig(im2, l2.box) - before).mean()) > 2.0:
                        img, lay = im2, l2
                        break
                else:
                    self.log("   ! Peek tidak mengubah gambar")
                    img2, l2 = self.stable_shot()
                    if l2 is not None:
                        img, lay = img2, l2
                    lay = Layout(lay.box, lay.options, None)    # anggap tidak bisa Peek lagi
                dirty = True
                continue
            # act == "wait" dengan retry: poster yang gagal diunduh karena galat sementara
            rem = self.posters.cooldown_left()
            if rem > 0:
                nap(min(rem + 0.2, 1.0))
                continue
            refetch_tries += 1
            self.posters.take_errors()
            self.log(f"   ... cari ulang poster untuk {len(missing)} pilihan "
                     f"({refetch_tries}/{self.MAX_REFETCH})")
            try:
                newp = self.fetch_posters([cands[i] for i in missing])
            except Exception as e:
                logger.debug("fetch_posters ulang gagal", exc_info=True)
                self.log(f"   ! poster: {type(e).__name__}: {e}")
                newp = [[] for _ in missing]
            for i, pl in zip(missing, newp):
                if pl:
                    pyrs[i] = [(PosterPyr(p), c) for p, c in pl]
                    posters[i] = pl
                    dirty = True

    def wait_next(self, sig, timeout=6.0):
        t0 = time.time()
        while time.time() - t0 < timeout:
            check_stop()
            nap(0.2)
            img = self.shot()
            lay = self.detect(img)
            if lay is None:
                return img, None, True
            cur = self.question_sig(img, lay)
            if len(cur[0]) != len(sig[0]) or max(float(np.abs(x - y).mean())
                                                  for x, y in zip(sig[0], cur[0])) > 4.0:
                return img, lay, True
            # teks pilihan sama: game masih menampilkan soal yang sama (mis. gambar dibuka setelah
            # dijawab) -> BUKAN soal baru; jangan dianalisis ulang.
            if self.args.debug and self.changed(sig, cur) and not getattr(self, "_rv", None) == sig:
                self._rv = sig
                try:
                    out = os.path.join(HERE, "anipeek_debug")
                    os.makedirs(out, exist_ok=True)
                    cv2.imwrite(os.path.join(out, f"reveal_q{self.answered:03d}.png"),
                                cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
                except Exception:
                    logger.debug("simpan reveal gagal", exc_info=True)
        return None, None, False

    def run(self):
        a = self.args
        if _IMPORT_ERROR:
            raise GameError(f"Library belum terpasang: {_IMPORT_ERROR}")
        if not a.no_api and len(self.posters.db) < 500:
            self.log("Indeks judul lokal kosong/kecil -> membangun otomatis (sekali saja, ±30 dtk; "
                     "untuk lebih lengkap: --build-db) ...")
            try:
                build_title_db(1500, self.log, self.posters.db)
            except StopRequested:
                raise
            except Exception as e:
                self.log(f"! gagal membangun indeks: {type(e).__name__}: {e}")
        self.log(f"Indeks judul: {len(self.posters.db)} anime")
        self.locate()
        self.log(f"Area: {self.region}  OCR: {self.ocr.kind}")
        img, lay = self.stable_shot()
        if lay is None:
            ng = find_new_game(img)
            if ng and not a.dry:
                self.log("Soal belum muncul -> klik Game Baru")
                self.click(center(ng))
                nap(1.5)
                img, lay = self.stable_shot()
        if lay is None:
            raise GameError("Soal AniPeek tidak terdeteksi. Pastikan halaman game terlihat "
                            "(scroll sampai gambar dan 4 pilihan tampak) lalu jalankan lagi.")
        fails = 0
        while True:
            check_stop()
            self.answered += 1
            self.log(f"Soal {self.answered}")
            qstart = time.time() - 0.4
            sig = self.question_sig(img, lay)
            try:
                self.solve_one(img, lay, qstart)
            except (KeyboardInterrupt, GameError, StopRequested):
                raise
            except StaleQuestion as e:
                self.log(f"! soal sudah berganti sebelum dijawab ({e}) -> analisis soal baru")
                self.answered -= 1
                img, lay = self.stable_shot()
                if lay is not None:
                    continue
            except Exception:
                import traceback
                self.log("! ERROR di soal ini (dilewati, jawab pilihan 1):\n" + traceback.format_exc())
                if not a.dry:
                    self.click(center(lay.options[0]))
            if a.dry:
                return
            _n, nlay, ok = self.wait_next(sig)
            if ok and nlay is not None:
                fails = 0
                img, lay = self.stable_shot()
                if lay is not None:
                    continue
            elif not ok:
                fails += 1
                self.log("! soal tidak berganti setelah menjawab")
                if fails >= 3:
                    raise GameError("Soal tidak berganti 3x berturut-turut, berhenti.")
                img, lay = self.stable_shot()
                if lay is not None:
                    continue
            # soal hilang -> game selesai?
            nap(1.0)
            img = self.shot()
            lay = self.detect(img)
            if lay is not None:
                continue
            self.log("Game selesai.")
            if not a.loop:
                return
            ng = find_new_game(img)
            if not ng:
                self.log("Tombol Game Baru tidak ditemukan.")
                return
            self.click(center(ng))
            nap(1.5)
            img, lay = self.stable_shot()
            if lay is None:
                self.log("Game baru tidak terdeteksi.")
                return
            self.answered = 0


def selftest():
    """Uji mandiri offline: pencocokan poster, indeks judul, keputusan. Return kode keluar."""
    import tempfile
    ok_all = True

    def check(name, cond, info=""):
        nonlocal ok_all
        ok_all &= bool(cond)
        print(f"  [{'OK' if cond else 'GAGAL'}] {name} {info}")


    def poster(seed):
        r = np.random.RandomState(seed)
        base = r.randint(0, 255, (14, 9, 3)).astype(np.uint8)
        im = cv2.resize(base, (360, 540), interpolation=cv2.INTER_CUBIC)
        for _ in range(25):
            c = tuple(int(x) for x in r.randint(0, 255, 3))
            cv2.circle(im, (int(r.randint(0, 360)), int(r.randint(0, 540))), int(r.randint(15, 70)), c, -1)
        return cv2.GaussianBlur(im, (0, 0), 2)

    P = [poster(i) for i in range(4)]
    crop = P[0][60:300, 40:270]
    th = int(round(TW * crop.shape[0] / crop.shape[1]))
    t = cv2.cvtColor(cv2.resize(cv2.GaussianBlur(crop, (0, 0), 1.5), (TW, th), interpolation=cv2.INTER_AREA),
                     cv2.COLOR_RGB2LAB).astype(np.float32)
    t0 = time.time()
    sc = [match_poster(t, PosterPyr(q))[0] for q in P]
    dt = time.time() - t0
    check("potongan cocok dengan poster aslinya", sc[0] > 0.9 and sc[0] - max(sc[1:]) > 0.3,
          f"(skor {sc[0]:.2f} vs {max(sc[1:]):.2f}, {dt:.2f} dtk)")
    sf = [match_poster(t, PosterPyr(q), fast=False)[0] for q in P]
    check("mode cepat == mode penuh", abs(sf[0] - sc[0]) < 0.03, f"({sc[0]:.3f} vs {sf[0]:.3f})")

    tmp = os.path.join(tempfile.mkdtemp(), "t.json")
    db = TitleDB(tmp)
    db.add(["Kyoukai no Rinne", "Kyoukai no Rinne (TV) 3rd Season"], "u1")
    db.add(["Sayounara Ryuusei, Konnichiwa Jinsei", "Goodbye Shooting Star"], "u2")
    db.add(["Boku no Hero Academia", "My Hero Academia"], "u3")
    db.save(force=True)
    db2 = TitleDB(tmp)
    r1 = db2.lookup([("Kyoukai no Rinne (TV) 3rd Season", 0.9)])
    r2 = db2.lookup([("Sayonara Ryuusei Konnichiwa Jinsei", 0.9)])
    r3 = db2.lookup([("Boku no Hero Acade", 0.9)])
    r4 = db2.lookup([("Tidak Ada Judul Ini Sama Sekali", 0.9)])
    check("indeks: judul persis", r1 and r1[0][1] == "u1" and r1[0][0] < 0.12)
    check("indeks: ejaan beda (Sayonara)", r2 and r2[0][1] == "u2" and r2[0][0] < 0.2)
    check("indeks: OCR terpotong", r3 and r3[0][1] == "u3" and r3[0][0] < 0.3)
    check("indeks: judul asing ditolak", not r4 or r4[0][0] > Posters.LOOSE)

    d1 = decide([0.9, 0.4, 0.3, 0.2], 0, False, 0.78, 0.12, 0)
    d2 = decide([0.45, 0.4, 0.3, None], 0, False, 0.78, 0.12, 0, final=True)
    d3 = decide([0.6, 0.55, None, 0.1], 0, False, 0.78, 0.12, 0)
    check("keputusan: yakin -> jawab", d1[0] == "answer" and d1[1] == 0)
    check("keputusan: waktu habis, 1 poster hilang -> eliminasi", d2[0] == "answer" and d2[1] == 3)
    check("keputusan: belum yakin -> tunggu", d3[0] == "wait")
    print("SELFTEST " + ("LULUS" if ok_all else "ADA YANG GAGAL"))
    return 0 if ok_all else 1


def main():
    ap = argparse.ArgumentParser(description="AniPeek auto solver")
    ap.add_argument("--dry", action="store_true", help="analisis saja, tidak klik")
    ap.add_argument("--debug", action="store_true", help="simpan anipeek_debug.png")
    ap.add_argument("--loop", action="store_true", help="mulai Game Baru setelah selesai")
    ap.add_argument("--no-api", action="store_true", help="hanya pakai cache poster di disk")
    ap.add_argument("--max-peeks", type=int, default=0, help="0 = jangan pernah Peek (default)")
    ap.add_argument("--hi", type=float, default=0.78, help="skor minimum untuk menjawab tanpa Peek")
    ap.add_argument("--margin", type=float, default=0.12, help="selisih minimum dari poster kedua")
    ap.add_argument("--time-limit", type=float, default=15.0, help="batas waktu per soal (detik)")
    ap.add_argument("--options", type=int, default=4,
                    help="jumlah pilihan jawaban per soal; bot menunggu sampai semuanya terdeteksi (0 = otomatis)")
    ap.add_argument("--vision-timeout", type=float, default=8.0,
                    help="batas waktu identifikasi visual (Gemini/SauceNAO/trace.moe) per soal, detik")
    ap.add_argument("--tracemoe", action="store_true",
                    help="aktifkan trace.moe (untuk tangkapan adegan; jarang cocok dengan potongan poster)")
    ap.add_argument("--saucenao", action="store_true",
                    help="aktifkan SauceNAO (jarang berguna untuk potongan buram; bawaan mati)")
    ap.add_argument("--poster-wait", type=float, default=6.0,
                    help="detik maks menunggu poster pertama; yang belum selesai dilewati dulu (tetap diunduh di latar)")
    ap.add_argument("--extra-wait", type=float, default=7.0,
                    help="detik maks untuk mencari poster alternatif (Kitsu/Jikan) saat poster pertama tidak cocok; 0 = matikan")
    ap.add_argument("--elim", type=float, default=0.65,
                    help="saat waktu habis & 1 poster hilang: jawab pilihan itu bila skor terbaik < nilai ini")
    ap.add_argument("--build-db", action="store_true",
                    help="bangun indeks judul->poster lokal dari AniList (sekali saja, bisa dilanjutkan) lalu keluar")
    ap.add_argument("--db-size", type=int, default=4000, help="jumlah anime populer untuk --build-db")
    ap.add_argument("--selftest", action="store_true", help="uji mandiri offline (tanpa layar/internet) lalu keluar")
    ap.add_argument("--verbose", action="store_true", help="log detail (termasuk error yang diredam)")
    ap.add_argument("--keyword", default="anipeek", help="kata kunci judul jendela")
    ap.add_argument("--gemini-model", default=None,
                    help="nama model Gemini (atau env GEMINI_MODEL; default gemini-2.0-flash)")
    ap.add_argument("--gemini-key", default=None,
                    help="API key Gemini (atau env GEMINI_API_KEY) untuk identifikasi poster")
    ap.add_argument("--saucenao-key", default=None,
                    help="API key SauceNAO (atau env SAUCENAO_API_KEY) untuk reverse image search")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    load_dotenv()
    if args.selftest:
        sys.exit(selftest())
    if args.build_db:
        try:
            build_title_db(args.db_size)
        except (KeyboardInterrupt, StopRequested):
            print("Dihentikan; progres tersimpan, jalankan lagi untuk melanjutkan.")
        return
    bot = Bot(args)
    try:
        active = start_hotkey_listener()
        if active is None:
            print("Stop darurat: mouse ke pojok kiri atas layar / Ctrl+C.")
        else:
            print(">>> Tekan Ctrl+M (atau F8) kapan saja untuk MENGHENTIKAN. <<<")
        bot.run()
    except StopRequested:
        print("\nDihentikan (Ctrl+M).")
    except KeyboardInterrupt:
        print("Dihentikan.")
    except GameError as e:
        print("ERROR:", e)
        sys.exit(1)


if __name__ == "__main__":
    main()