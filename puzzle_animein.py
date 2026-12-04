"""
AniPuzzle Auto Solver v5 (Windows) - FULL AUTO + hotkey Ctrl+M
-----------------------------------------------------
Tanpa seleksi mouse. Program otomatis:
  1. Mencari jendela browser "AniPuzzle" (mis. yang di sisi kiri layar).
  2. Menemukan papan puzzle + gambar referensi ("Gambar lengkap") di jendela itu.
  3. Menebak ukuran grid (3x3, 4x4, ...) dari pencocokan gambar.
  4. Menyelesaikan puzzle dengan klik otomatis, dicek ulang setiap langkah.

Perubahan v4 (perbaikan untuk gambar gelap):
  - Kotak kosong dicari lewat pencocokan gambar (beberapa kandidat), bukan
    sekadar "tile paling gelap".
  - Deteksi blok gambar lebih sensitif untuk area gelap (dua tahap).
  - Mode --manual: ukuran grid boleh dikosongkan (ditebak otomatis) dan
    input seperti "6x6" diterima.
  - Deteksi "puzzle selesai" saat papan menampilkan gambar penuh.

Syarat: papan DAN gambar lengkap harus terlihat bersamaan di jendela
(scroll dulu bila perlu), dan jendela tidak tertutup jendela lain.

Install:
    py -m pip install opencv-python pillow numpy scipy pyautogui

Run:
    py puzzle_animein.py              (full otomatis)
    py puzzle_animein.py --dry        (hanya tampilkan solusi, tidak klik)
    py puzzle_animein.py --confirm    (selalu tampilkan preview sebelum klik)
    py puzzle_animein.py --n 6        (paksa ukuran grid)
    py puzzle_animein.py --debug      (simpan anipuzzle_debug.png hasil deteksi)
    py puzzle_animein.py --manual     (pilih area dengan mouse)

Stop darurat: gerakkan mouse ke pojok kiri atas layar, atau Ctrl+C di console.
"""
import argparse
import bisect
import collections
import ctypes
import heapq
import itertools
import math
import re
import sys
import threading
import time

try:
    import cv2
    import numpy as np
    from scipy.optimize import linear_sum_assignment
except Exception as _e:  # memungkinkan solver diuji tanpa library GUI
    cv2 = np = linear_sum_assignment = None
    _IMPORT_ERROR = _e
else:
    _IMPORT_ERROR = None

_PAG = None


def pag():
    """pyautogui dimuat saat dibutuhkan (agar modul bisa diimpor tanpa layar)."""
    global _PAG
    if _PAG is None:
        import pyautogui
        pyautogui.FAILSAFE = True  # mouse ke pojok kiri atas = stop darurat
        pyautogui.PAUSE = 0.02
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


# --------------------------------------------------------------------------
# Hotkey berhenti (Ctrl+M, global di Windows)
# --------------------------------------------------------------------------
STOP = threading.Event()


class StopRequested(Exception):
    pass


def check_stop():
    if STOP.is_set():
        raise StopRequested()


def nap(sec):
    """sleep yang bisa dihentikan Ctrl+M kapan saja."""
    end = time.time() + sec
    while True:
        check_stop()
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(0.05, left))


def start_hotkey_listener():
    """Pantau Ctrl+M di seluruh sistem (tanpa perlu fokus ke terminal). True bila aktif."""
    if sys.platform != "win32":
        return False

    def loop():
        try:
            user32 = ctypes.windll.user32
            user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            while not STOP.is_set():
                ctrl = user32.GetAsyncKeyState(0x11) & 0x8000   # VK_CONTROL
                m = user32.GetAsyncKeyState(0x4D) & 0x8000      # tombol M
                if ctrl and m:
                    STOP.set()
                    break
                time.sleep(0.02)
        except Exception:
            pass

    threading.Thread(target=loop, daemon=True).start()
    return True


INF = float("inf")
MAX_REPLAN = 6
MIN_AUTO_SCORE = 0.25      # skor kecocokan rata-rata minimum agar deteksi dipercaya
CONFIRM_BELOW = -0.05      # skor terendah per tile di bawah ini -> minta konfirmasi
                           # (tile polos gelap wajar bernilai rendah; salah baca dijaga
                           #  oleh cek solvable + verifikasi tiap langkah)
BLANK_MAX_STD = 30.0       # kotak kosong harus cukup polos (std abu-abu)


class DetectError(RuntimeError):
    pass


class BlankNotFound(RuntimeError):
    def __init__(self):
        super().__init__("Kotak kosong tidak terdeteksi dengan yakin.")


def parse_n(text):
    """Ambil ukuran grid dari teks seperti '6', '6x6', 'n=6'. None bila tidak ada angka."""
    m = re.search(r"\d+", str(text))
    return int(m.group()) if m else None


# --------------------------------------------------------------------------
# Screen helpers
# --------------------------------------------------------------------------
def grab(region=None):
    if region is not None:
        region = tuple(int(v) for v in region)
    img = pag().screenshot(region=region)
    return np.asarray(img.convert("RGB"))


def find_browser_window(keyword="anipuzzle"):
    """Cari jendela yang judulnya mengandung 'AniPuzzle'. Return (judul, l, t, r, b)."""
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
                        # lewati editor / terminal yang kebetulan memuat kata itu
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
        is_browser = any(b in w[0].lower() for b in browsers)
        return (is_browser, (w[3] - w[1]) * (w[4] - w[2]))

    return max(found, key=key)


def choose_roi(screen, title):
    """Pilih persegi dengan mouse (mode --manual / cadangan)."""
    print(f"\nPilih area: {title}  (drag, lalu tekan ENTER/SPACE)")
    h, w = screen.shape[:2]
    scale = min(1.0, 1400 / w, 820 / h)
    view = screen
    if scale < 1.0:
        view = cv2.resize(screen, (int(w * scale), int(h * scale)),
                          interpolation=cv2.INTER_AREA)
    bgr = cv2.cvtColor(view, cv2.COLOR_RGB2BGR)
    x, y, rw, rh = cv2.selectROI(title, bgr, showCrosshair=False, fromCenter=False)
    cv2.destroyAllWindows()
    if rw < 30 or rh < 30:
        raise RuntimeError("Area tidak dipilih / terlalu kecil.")
    return (int(x / scale), int(y / scale), int(rw / scale), int(rh / scale))


def crop(arr, roi):
    x, y, w, h = roi
    return arr[y:y + h, x:x + w]


def split_grid(img, n, trim=0.08):
    h, w = img.shape[:2]
    cells = []
    for r in range(n):
        for c in range(n):
            x1, x2 = round(c * w / n), round((c + 1) * w / n)
            y1, y2 = round(r * h / n), round((r + 1) * h / n)
            px = max(1, int((x2 - x1) * trim))
            py = max(1, int((y2 - y1) * trim))
            tile = img[y1 + py:y2 - py, x1 + px:x2 - px]
            cells.append(cv2.resize(tile, (48, 48), interpolation=cv2.INTER_AREA))
    return cells


# --------------------------------------------------------------------------
# Auto detection of board + reference image
# --------------------------------------------------------------------------
def dominant_color(img):
    q = (img[::2, ::2] >> 4).reshape(-1, 3).astype(np.int32)
    key = q[:, 0] * 256 + q[:, 1] * 16 + q[:, 2]
    vals, counts = np.unique(key, return_counts=True)
    k = int(vals[np.argmax(counts)])
    return np.array([k // 256, (k // 16) % 16, k % 16], dtype=np.int16) * 16 + 8


def flat_colors(img, min_frac=0.03, max_colors=4):
    """Warna latar datar (halaman, kartu): warna persis yang menutupi >= min_frac piksel."""
    px = img.reshape(-1, 3).astype(np.int32)
    key = (px[:, 0] << 16) | (px[:, 1] << 8) | px[:, 2]
    vals, counts = np.unique(key, return_counts=True)
    out = []
    for i in np.argsort(-counts)[:max_colors]:
        if counts[i] >= min_frac * key.size:
            v = int(vals[i])
            out.append(np.array([(v >> 16) & 255, (v >> 8) & 255, v & 255], dtype=np.int16))
    return out


def tighten_box(img, box, max_trim=8):
    """Majukan tiap sisi ke dalam selama barisnya masih polos sewarna latar di luarnya."""
    x, y, w, h = box
    H, W = img.shape[:2]

    def flat(line, ref):
        return float(np.mean(np.abs(line.astype(np.int16) - ref).max(axis=1) <= 4)) > 0.97

    for _ in range(max_trim):
        if y < 1 or h <= 60 or not flat(img[y, x:x + w], np.median(img[y - 1, x:x + w], axis=0)):
            break
        y, h = y + 1, h - 1
    for _ in range(max_trim):
        if y + h >= H or h <= 60 or not flat(img[y + h - 1, x:x + w], np.median(img[y + h, x:x + w], axis=0)):
            break
        h -= 1
    for _ in range(max_trim):
        if x < 1 or w <= 60 or not flat(img[y:y + h, x], np.median(img[y:y + h, x - 1], axis=0)):
            break
        x, w = x + 1, w - 1
    for _ in range(max_trim):
        if x + w >= W or w <= 60 or not flat(img[y:y + h, x + w - 1], np.median(img[y:y + h, x + w], axis=0)):
            break
        w -= 1
    return x, y, w, h


def _iou(a, b):
    ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = ix * iy
    return inter / float(a[2] * a[3] + b[2] * b[3] - inter)


def _blocks_pass(img, bgs, diff_thr, grad_thr, std_thr):
    """Satu tahap pencarian blok gambar besar dengan ambang tertentu."""
    H, W = img.shape[:2]
    # jarak ke warna latar terdekat (halaman ATAU kartu), bukan hanya satu warna
    diff = None
    for bg in bgs:
        d = np.abs(img.astype(np.int16) - bg).max(axis=2)
        diff = d if diff is None else np.minimum(diff, d)
    gray = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_RGB2GRAY), (3, 3), 0)
    grad = cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3),
                         cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    mask = (diff > diff_thr) | (grad > grad_thr)
    if std_thr:
        # Latar halaman benar-benar polos (std 0); gambar, sekelam apa pun, punya variasi.
        g = gray.astype(np.float32)
        mu = cv2.blur(g, (5, 5))
        var = cv2.blur(g * g, (5, 5)) - mu * mu
        mask |= np.sqrt(np.maximum(var, 0)) > std_thr
    raw = mask.astype(np.uint8) * 255
    m = cv2.morphologyEx(raw, cv2.MORPH_CLOSE,
                         cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))    # tutup garis antar tile
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN,
                         cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15)))  # buang teks/garis tipis
    # CCOMP: komponen terluar + lubangnya. Lubang (mis. kotak gelap di papan) dihitung
    # untuk rasio isi; komponen berbentuk bingkai (lubang besar) otomatis ditolak.
    contours, hier = cv2.findContours(m, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    holes = collections.defaultdict(float)
    if hier is not None:
        for i, c in enumerate(contours):
            if hier[0][i][3] >= 0:
                holes[hier[0][i][3]] += cv2.contourArea(c)
    blocks = []
    for i, c in enumerate(contours):
        if hier is not None and hier[0][i][3] >= 0:
            continue                                   # ini lubang, bukan blok
        x, y, w, h = cv2.boundingRect(c)
        if w < 100 or h < 100 or w * h < 0.02 * W * H:
            continue
        if (cv2.contourArea(c) - holes[i]) / float(w * h) < 0.45:
            continue
        x, y, w, h = tighten_box(img, (x, y, w, h))
        if w < 100 or h < 100:
            continue
        if not 0.35 <= w / h <= 3.2:
            continue
        blocks.append((x, y, w, h))
    return blocks


def find_blocks(img):
    """Cari blok gambar besar (papan & referensi) pada screenshot jendela."""
    bgs = flat_colors(img) or [dominant_color(img)]
    blocks = []
    # Tiga tahap dari ketat ke sensitif (area gelap polos di tepi gambar hanya tertangkap
    # tahap sensitif). Varian ukuran berbeda sengaja DISIMPAN; pemenangnya dipilih lewat
    # kecocokan gambar di detect_in_image, bukan lewat tebakan ukuran.
    for diff_thr, grad_thr, std_thr in ((24, 24, 0.0), (12, 16, 0.8), (4, 10, 0.3)):
        for b in _blocks_pass(img, bgs, diff_thr, grad_thr, std_thr):
            for i, old in enumerate(blocks):
                if _iou(b, old) > 0.97:
                    if b[2] * b[3] > old[2] * old[3]:
                        blocks[i] = b
                    break
            else:
                blocks.append(b)
    return blocks


def _overlap(a, b):
    return not (a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0] or
                a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1])


def _rank(mean_sim, min_sim):
    """Kunci pemeringkatan: tile yang sangat salah (min rendah) ikut menghukum."""
    return 0.7 * mean_sim + 0.3 * min_sim


def detect_in_image(img, n_hint=None):
    """Return (n, board_box, target_box, mean_sim, min_sim) atau None."""
    blocks = sorted(find_blocks(img), key=lambda b: b[2] * b[3], reverse=True)[:14]
    if len(blocks) < 2:
        return None
    ns = [n_hint] if n_hint else list(range(2, 7))
    tcache = {}
    best = None
    for a, b in itertools.permutations(blocks, 2):  # a = papan, b = referensi
        if abs(math.log((a[2] / a[3]) / (b[2] / b[3]))) > 0.10 or _overlap(a, b):
            continue
        board = crop(img, a)
        for n in ns:
            key = (b, n)
            if key not in tcache:
                tcache[key] = [prep_tile(t) for t in split_grid(crop(img, b), n)]
            try:
                _, min_sim, mean_sim = identify_state(board, tcache[key], n)
            except (BlankNotFound, RuntimeError):
                continue
            if best is None or _rank(mean_sim, min_sim) > _rank(best[3], best[4]):
                best = (n, a, b, mean_sim, min_sim)
    if best is None or best[3] < MIN_AUTO_SCORE:
        return None
    return best


def estimate_n(board_img, target_img, ns=range(2, 7)):
    """Tebak ukuran grid dari dua gambar (papan & referensi) yang sudah dipotong."""
    best = None
    for n in ns:
        target = [prep_tile(t) for t in split_grid(target_img, n)]
        try:
            _, min_sim, mean_sim = identify_state(board_img, target, n)
        except (BlankNotFound, RuntimeError):
            continue
        if best is None or _rank(mean_sim, min_sim) > best[0]:
            best = (_rank(mean_sim, min_sim), n)
    return best[1] if best else None


def auto_locate(args):
    screen = grab()
    H, W = screen.shape[:2]
    areas = []
    win = find_browser_window()
    if win:
        title, l, t, r, b = win
        l, t, r, b = max(0, l), max(0, t), min(W, r), min(H, b)
        if r - l > 300 and b - t > 300:
            areas.append((f"jendela '{title[:45]}'", (l, t, r, b)))
    areas.append(("seluruh layar", (0, 0, W, H)))

    dbg = cv2.cvtColor(screen, cv2.COLOR_RGB2BGR) if args.debug else None
    for label, (l, t, r, b) in areas:
        sub = screen[t:b, l:r]
        res = detect_in_image(sub, args.n)
        if res is None:
            print(f"Tidak ketemu papan di {label}.")
            if dbg is not None:  # tampilkan blok kandidat (kuning) untuk diagnosa
                for (x, y, w, h) in find_blocks(sub):
                    cv2.rectangle(dbg, (x + l, y + t), (x + l + w, y + t + h), (0, 255, 255), 2)
            continue
        n, bb, tb, mean_sim, min_sim = res
        board_roi = (bb[0] + l, bb[1] + t, bb[2], bb[3])
        target_roi = (tb[0] + l, tb[1] + t, tb[2], tb[3])
        print(f"Terdeteksi di {label}: grid {n}x{n} | papan {board_roi} | "
              f"referensi {target_roi} | skor {mean_sim:.2f}")
        if dbg is not None:
            for roi, col in ((board_roi, (0, 255, 0)), (target_roi, (255, 0, 0))):
                cv2.rectangle(dbg, (roi[0], roi[1]), (roi[0] + roi[2], roi[1] + roi[3]), col, 3)
            cv2.imwrite("anipuzzle_debug.png", dbg)
            print("Gambar debug disimpan: anipuzzle_debug.png")
        return n, board_roi, target_roi
    if dbg is not None:
        cv2.imwrite("anipuzzle_debug.png", dbg)
        print("Gambar debug (kotak kuning = blok kandidat) disimpan: anipuzzle_debug.png")
    raise DetectError(
        "Papan/gambar referensi tidak ditemukan otomatis. Pastikan papan DAN 'Gambar lengkap' "
        "terlihat bersamaan di jendela dan tidak tertutup.")


def manual_locate(args, cache):
    n = args.n
    if "rois" not in cache:
        if n is None:
            raw = input("Ukuran grid N (mis. 6 atau 6x6; Enter = tebak otomatis): ").strip()
            n = parse_n(raw) if raw else None
            if raw and n is None:
                print("Input tidak dikenali, ukuran grid akan ditebak otomatis.")
        screen = grab()
        cache["rois"] = (choose_roi(screen, "Pilih SELURUH papan puzzle"),
                         choose_roi(screen, "Pilih gambar lengkap / target"))
    board_roi, target_roi = cache["rois"]
    if n is None:
        screen = grab()
        n = estimate_n(crop(screen, board_roi), crop(screen, target_roi))
        if n is None:
            raise RuntimeError("Ukuran grid tidak bisa ditebak; jalankan dengan --n 6 (contoh).")
        print(f"Ukuran grid ditebak: {n}x{n}")
    if not 2 <= n <= 6:
        raise RuntimeError("Ukuran yang didukung: 2 sampai 6.")
    cache["n"] = n
    return n, board_roi, target_roi


# --------------------------------------------------------------------------
# Image recognition
# --------------------------------------------------------------------------
def prep_tile(tile):
    t = cv2.GaussianBlur(tile, (3, 3), 0)
    lab = cv2.cvtColor(t, cv2.COLOR_RGB2LAB).astype(np.float32)
    mean = lab.reshape(-1, 3).mean(0)
    chans = []
    for ch in range(3):
        x = lab[:, :, ch]
        chans.append(((x - x.mean()) / (x.std() + 1.0)).ravel())
    small = cv2.resize(lab, (12, 12), interpolation=cv2.INTER_AREA).ravel()   # untuk selisih piksel
    return chans, mean, small


def sim_matrix(cur, tgt):
    """Matriks kemiripan (len(cur) x len(tgt)) antara dua daftar tile hasil prep_tile."""
    wts = (0.5, 0.25, 0.25)
    S = None
    for k, w in enumerate(wts):
        A = np.stack([c[0][k] for c in cur])
        B = np.stack([t[0][k] for t in tgt])
        part = w * (A @ B.T) / A.shape[1]
        S = part if S is None else S + part
    M1 = np.stack([c[1] for c in cur])
    M2 = np.stack([t[1] for t in tgt])
    dist = np.linalg.norm(M1[:, None, :] - M2[None, :, :], axis=2) / 100.0
    # Tile polos/pucat: korelasi tidak informatif, selisih piksel langsung yang membedakan.
    R1 = np.stack([c[2] for c in cur])
    R2 = np.stack([t[2] for t in tgt])
    l1 = np.abs(R1[:, None, :] - R2[None, :, :]).mean(axis=2)
    return (S - 0.35 * dist - 0.02 * l1).astype(np.float32)


def blank_candidates(board, n, k=4):
    """Kandidat kotak kosong: tile paling polos (std rendah). Keputusan akhir lewat pencocokan."""
    tiles = split_grid(board, n, trim=0.12)
    stats = []
    for t in tiles:
        g = cv2.cvtColor(t, cv2.COLOR_RGB2GRAY).astype(np.float32)
        stats.append((float(g.mean()), float(g.std())))
    order = sorted(range(len(stats)), key=lambda i: stats[i][1] + 0.05 * stats[i][0])
    return [i for i in order[:k] if stats[i][1] < BLANK_MAX_STD]


def find_blank(board, n):
    c = blank_candidates(board, n, 1)
    return c[0] if c else None


def identify_state(board, target_prepped, n, forced_blank=None):
    """Return (state, min_sim, mean_sim). Kotak kosong dipilih dari kandidat yang
    memberi kecocokan terbaik (tile sisanya harus cocok dengan 35 potongan referensi)."""
    cands = [forced_blank] if forced_blank is not None else blank_candidates(board, n)
    if not cands:
        raise BlankNotFound()
    total = n * n
    current = [prep_tile(t) for t in split_grid(board, n)]
    cols = list(range(total - 1))
    sims = sim_matrix(current, [target_prepped[j] for j in cols])
    best = None
    for blank in cands:
        rows = [i for i in range(total) if i != blank]
        sub = sims[rows]
        rr, cc = linear_sum_assignment(-sub)
        state = [None] * total
        state[blank] = 0
        vals = []
        for ri, cj in zip(rr, cc):
            state[rows[ri]] = cols[cj] + 1
            vals.append(float(sub[ri, cj]))
        mean, mn = sum(vals) / len(vals), min(vals)
        score = _rank(mean, mn) + (0.0 if solvable(tuple(state), n) else -0.5)
        if best is None or score > best[0]:
            best = (score, tuple(state), mn, mean)
    _, state, mn, mean = best
    if sorted(state) != list(range(total)):
        raise RuntimeError("Deteksi tile tidak valid (area papan/target salah?).")
    return state, mn, mean


def looks_solved(board, target_prepped, n):
    """True bila papan menampilkan gambar lengkap (tiap tile cocok dengan posisinya)."""
    cur = [prep_tile(t) for t in split_grid(board, n)]
    S = sim_matrix(cur, target_prepped)
    d = np.diag(S)
    hits = int((S.argmax(axis=1) == np.arange(len(cur))).sum())   # tile i paling mirip tile target i
    return float(d.mean()) > 0.45 and hits >= 0.9 * len(cur)


# --------------------------------------------------------------------------
# Solver
# --------------------------------------------------------------------------
def goal_state(n):
    return tuple(list(range(1, n * n)) + [0])


def neighbors(n):
    nb = []
    for i in range(n * n):
        r, c = divmod(i, n)
        lst = []
        if r > 0:
            lst.append(i - n)
        if r < n - 1:
            lst.append(i + n)
        if c > 0:
            lst.append(i - 1)
        if c < n - 1:
            lst.append(i + 1)
        nb.append(lst)
    return nb


def lis_len(seq):
    best = []
    for x in seq:
        i = bisect.bisect_left(best, x)
        if i == len(best):
            best.append(x)
        else:
            best[i] = x
    return len(best)


def heuristic(state, n):
    """Manhattan + linear conflict (versi admissible via LIS)."""
    h = 0
    for i, v in enumerate(state):
        if v:
            g = v - 1
            h += abs(i // n - g // n) + abs(i % n - g % n)
    for r in range(n):
        line = [v - 1 for v in state[r * n:(r + 1) * n] if v and (v - 1) // n == r]
        if len(line) > 1:
            h += 2 * (len(line) - lis_len([x % n for x in line]))
    for c in range(n):
        line = [v - 1 for v in state[c::n] if v and (v - 1) % n == c]
        if len(line) > 1:
            h += 2 * (len(line) - lis_len([x // n for x in line]))
    return h


def solvable(state, n):
    vals = [v for v in state if v]
    inv = sum(vals[i] > vals[j] for i in range(len(vals)) for j in range(i + 1, len(vals)))
    if n % 2:
        return inv % 2 == 0
    blank_row_from_bottom = n - state.index(0) // n
    return (inv + blank_row_from_bottom) % 2 == 1


class SearchLimit(RuntimeError):
    pass


def ida_star(start, n, max_nodes):
    goal = goal_state(n)
    nbrs = neighbors(n)
    path = []
    nodes = 0

    def search(state, blank, g, bound, prev):
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes:
            raise SearchLimit()
        f = g + heuristic(state, n)
        if f > bound:
            return f
        if state == goal:
            return True
        mn = INF
        for nb in nbrs[blank]:
            if nb == prev:
                continue
            s = list(state)
            s[blank], s[nb] = s[nb], s[blank]
            path.append(nb)
            r = search(tuple(s), nb, g + 1, bound, blank)
            if r is True:
                return True
            path.pop()
            if r < mn:
                mn = r
        return mn

    bound = heuristic(start, n)
    while True:
        r = search(start, start.index(0), 0, bound, -1)
        if r is True:
            return list(path)
        if r == INF:
            raise RuntimeError("Tidak ditemukan solusi.")
        bound = r


def weighted_astar(start, n, w, max_nodes):
    goal = goal_state(n)
    nbrs = neighbors(n)
    counter = itertools.count()
    h0 = heuristic(start, n)
    heap = [(w * h0, h0, next(counter), 0, start)]
    gbest = {start: 0}
    parent = {start: None}
    nodes = 0
    while heap:
        _, _, _, g, state = heapq.heappop(heap)
        if g > gbest.get(state, INF):
            continue
        if state == goal:
            moves = []
            cur = state
            while parent[cur] is not None:
                prev, idx = parent[cur]
                moves.append(idx)
                cur = prev
            moves.reverse()
            return moves
        nodes += 1
        if nodes > max_nodes:
            raise SearchLimit()
        blank = state.index(0)
        for nb in nbrs[blank]:
            s = list(state)
            s[blank], s[nb] = s[nb], s[blank]
            s = tuple(s)
            ng = g + 1
            if ng < gbest.get(s, INF):
                gbest[s] = ng
                parent[s] = (state, nb)
                hh = heuristic(s, n)
                heapq.heappush(heap, (ng + w * hh, hh, next(counter), ng, s))
    raise RuntimeError("Tidak ditemukan solusi.")


class Reducer:
    """Susun baris & kolom paling atas/kiri satu per satu (untuk grid besar)."""

    def __init__(self, start, n):
        self.n = n
        self.b = list(start)
        self.blank = self.b.index(0)
        self.nbrs = neighbors(n)
        self.locked = set()
        self.moves = []

    def click(self, idx):
        self.b[self.blank] = self.b[idx]
        self.b[idx] = 0
        self.blank = idx
        self.moves.append(idx)

    def path_blank(self, target):
        if self.blank == target:
            return
        prev = {self.blank: None}
        dq = collections.deque([self.blank])
        while dq:
            c = dq.popleft()
            if c == target:
                break
            for nb in self.nbrs[c]:
                if nb in self.locked or nb in prev:
                    continue
                prev[nb] = c
                dq.append(nb)
        else:
            raise RuntimeError("Jalur kotak kosong tidak ditemukan.")
        path = []
        c = target
        while c != self.blank:
            path.append(c)
            c = prev[c]
        for c in reversed(path):
            self.click(c)

    def place(self, val, target):
        t = self.b.index(val)
        if t == target:
            return
        start = (t, self.blank)
        prev = {start: None}
        dq = collections.deque([start])
        goal = None
        while dq:
            s = dq.popleft()
            tp, bp = s
            if tp == target:
                goal = s
                break
            for nb in self.nbrs[bp]:
                if nb in self.locked:
                    continue
                ns = (bp if nb == tp else tp, nb)
                if ns in prev:
                    continue
                prev[ns] = (s, nb)
                dq.append(ns)
        if goal is None:
            raise RuntimeError("Tile tidak bisa dipindahkan (reduksi gagal).")
        seq = []
        s = goal
        while prev[s] is not None:
            s, c = prev[s][0], prev[s][1]
            seq.append(c)
        for c in reversed(seq):
            self.click(c)

    def window_fix(self, A, B, p, q, window):
        """BFS atas (posisi A, posisi B, kotak kosong) dalam jendela kecil."""
        start = (self.b.index(A), self.b.index(B), self.blank)
        prev = {start: None}
        dq = collections.deque([start])
        goal = None
        while dq:
            s = dq.popleft()
            a, b, bl = s
            if a == p and b == q:
                goal = s
                break
            for nb in self.nbrs[bl]:
                if nb not in window:
                    continue
                ns = (bl if nb == a else a, bl if nb == b else b, nb)
                if ns in prev:
                    continue
                prev[ns] = (s, nb)
                dq.append(ns)
        if goal is None:
            raise RuntimeError("Dua tile terakhir tidak bisa disusun (reduksi gagal).")
        seq = []
        s = goal
        while prev[s] is not None:
            s, c = prev[s][0], prev[s][1]
            seq.append(c)
        for c in reversed(seq):
            self.click(c)

    def solve_line(self, k, start_c, transposed):
        n = self.n
        if transposed:
            cell = lambda r, c: c * n + r
            tile = lambda r, c: c * n + r + 1
        else:
            cell = lambda r, c: r * n + c
            tile = lambda r, c: r * n + c + 1
        for c in range(start_c, n - 2):
            self.place(tile(k, c), cell(k, c))
            self.locked.add(cell(k, c))
        a_cell, b_cell = cell(k, n - 2), cell(k, n - 1)
        if self.b[a_cell] == tile(k, n - 2) and self.b[b_cell] == tile(k, n - 1):
            self.locked.update((a_cell, b_cell))
            return
        self.place(tile(k, n - 2), b_cell)          # A sementara di pojok
        self.locked.add(b_cell)
        below = cell(k + 1, n - 1)
        if self.b[a_cell] == tile(k, n - 1):
            # Kasus "kantong": A dan B saling terbalik di pojok. Selesaikan lokal
            # lewat BFS pada jendela kecil (A, B, kotak kosong).
            self.locked.discard(b_cell)
            self.path_blank(cell(k + 1, n - 2))
            window = {cell(r, c) for r in range(k, k + 3) for c in range(n - 3, n)}
            window.discard(cell(k, n - 3))
            self.window_fix(tile(k, n - 2), tile(k, n - 1), a_cell, b_cell, window)
            self.locked.update((a_cell, b_cell))
            return
        self.place(tile(k, n - 1), below)           # B tepat di bawah A
        self.locked.add(below)
        self.path_blank(a_cell)
        self.click(b_cell)                          # A geser ke kiri
        self.click(below)                           # B naik
        self.locked.discard(below)
        self.locked.update((a_cell, b_cell))


def solve_reduced(start, n, stop=6):
    R = Reducer(start, n)
    k = 0
    while n - k > stop:
        R.solve_line(k, k, False)       # baris k
        R.solve_line(k, k + 1, True)    # kolom k
        k += 1
    m = n - k
    local = []
    for r in range(k, n):
        for c in range(k, n):
            v = R.b[r * n + c]
            if v == 0:
                local.append(0)
            else:
                gr, gc = divmod(v - 1, n)
                local.append((gr - k) * m + (gc - k) + 1)
    sub = solve(tuple(local), m)
    return R.moves + [(k + i // m) * n + (k + i % m) for i in sub]


def solve(start, n):
    if not solvable(start, n):
        raise RuntimeError("Susunan tidak solvable -> pengenalan gambar kemungkinan salah. "
                           "Bot tidak akan mengeklik.")
    if start == goal_state(n):
        return []
    if n > 6:
        return solve_reduced(start, n)
    if n <= 3:
        try:
            return ida_star(start, n, 3_000_000)
        except SearchLimit:
            pass
    weights = [2.0, 3.5, 6.0] if n <= 4 else [4.0, 8.0, 15.0]
    cap = 600_000 if n <= 4 else 500_000
    for w in weights:
        try:
            return weighted_astar(start, n, w, cap)
        except SearchLimit:
            continue
    raise RuntimeError("Batas pencarian tercapai; ukuran puzzle terlalu besar untuk solver ini.")


def apply_move(state, idx, n):
    b = state.index(0)
    if abs(b // n - idx // n) + abs(b % n - idx % n) != 1:
        raise RuntimeError("Langkah tidak valid (tile tidak bersebelahan dengan kotak kosong).")
    s = list(state)
    s[b], s[idx] = s[idx], s[b]
    return tuple(s)


# --------------------------------------------------------------------------
# Execution (closed loop)
# --------------------------------------------------------------------------
def wait_stable(region, min_delay=0.14, timeout=1.4):
    nap(min_delay)
    prev = grab(region)
    t0 = time.time()
    stable = 0
    while time.time() - t0 < timeout:
        nap(0.06)
        cur = grab(region)
        diff = float(np.mean(np.abs(cur.astype(np.int16) - prev.astype(np.int16))))
        stable = stable + 1 if diff < 0.8 else 0
        prev = cur
        if stable >= 2:
            break
    return prev


def observe(region, target_prepped, n):
    img = wait_stable(region)
    if looks_solved(img, target_prepped, n):   # papan menampilkan gambar penuh = menang
        return goal_state(n), 1.0
    state, min_sim, _ = identify_state(img, target_prepped, n)
    return state, min_sim


def click_tile(idx, roi, n):
    x, y, w, h = roi
    r, c = divmod(idx, n)
    pag().click(x + (c + 0.5) * w / n, y + (r + 0.5) * h / n)


def draw_preview(board, state, n):
    img = cv2.cvtColor(board, cv2.COLOR_RGB2BGR).copy()
    h, w = img.shape[:2]
    for i, v in enumerate(state):
        r, c = divmod(i, n)
        cx, cy = int((c + 0.5) * w / n), int((r + 0.5) * h / n)
        label = "X" if v == 0 else str(v)
        cv2.putText(img, label, (cx - 14, cy + 10), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 5)
        cv2.putText(img, label, (cx - 14, cy + 10), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)
    return img


def confirm_preview(board, state, n):
    """Tampilkan preview; True = lanjut. Tanpa GUI OpenCV (versi headless) -> simpan PNG + tanya di console."""
    img = draw_preview(board, state, n)
    try:
        cv2.imshow("Konfirmasi: ENTER = lanjut, ESC = batal", img)
        key = cv2.waitKey(0)
        cv2.destroyAllWindows()
        return key != 27
    except cv2.error:
        cv2.imwrite("anipuzzle_preview.png", img)
        print("OpenCV Anda versi headless (tanpa jendela). Preview disimpan: anipuzzle_preview.png")
        print("(Perbaiki permanen: py -m pip uninstall -y opencv-python-headless && "
              "py -m pip install opencv-python)")
        return input("Susunan sudah benar? Lanjut klik? [Y/n]: ").strip().lower() != "n"


def ask_blank(n):
    raw = input(f"Masukkan posisi kotak kosong 'baris kolom' (1-{n}), mis. '1 3': ").split()
    r, c = int(raw[0]) - 1, int(raw[1]) - 1
    if not (0 <= r < n and 0 <= c < n):
        raise RuntimeError("Posisi di luar papan.")
    return r * n + c


def solve_level(n, board_roi, target_roi, args):
    """Return 'done' (selesai), 'wait' (papan belum siap / masih level lama) atau 'fail'."""
    full = grab()
    target_img = crop(full, target_roi)
    target_prepped = [prep_tile(t) for t in split_grid(target_img, n)]
    board = crop(full, board_roi)
    region = board_roi

    if looks_solved(board, target_prepped, n):
        return "wait"          # papan menampilkan gambar penuh: level selesai / belum berganti

    state = None
    for attempt in range(3):   # beri waktu bila papan sedang beranimasi
        try:
            state, min_sim, mean_sim = identify_state(board, target_prepped, n)
            break
        except BlankNotFound:
            nap(0.4)
            board = crop(grab(), board_roi)
    if state is None:
        print("Kotak kosong belum terlihat; coba lagi...")
        return "wait"
    if not solvable(state, n):
        print("Susunan terbaca tidak valid (mungkin sedang animasi); baca ulang...")
        return "wait"

    print(f"\nGrid {n}x{n} terdeteksi (X = kosong):")
    for r in range(n):
        print("  " + " ".join(" X" if v == 0 else f"{v:2d}" for v in state[r * n:(r + 1) * n]))
    print(f"Pencocokan: rata-rata {mean_sim:.2f}, terendah {min_sim:.2f}")

    if args.confirm:           # opsional; satu-satunya jalur yang bertanya ke terminal
        if not confirm_preview(board, state, n):
            print("Dibatalkan.")
            return "fail"

    goal = goal_state(n)
    for attempt in range(1, MAX_REPLAN + 1):
        if state == goal:
            return "done"
        moves = solve(state, n)
        print(f"[Percobaan {attempt}] Solusi {len(moves)} langkah.")
        if args.dry:
            print("Urutan klik (baris,kolom):",
                  " ".join(f"({m // n + 1},{m % n + 1})" for m in moves))
            return "done"
        if attempt == 1:
            nap(0.3)

        diverged = False
        for step, idx in enumerate(moves, 1):
            check_stop()
            expected = apply_move(state, idx, n)
            click_tile(idx, board_roi, n)
            last = step == len(moves)
            try:
                observed, _ = observe(region, target_prepped, n)
            except BlankNotFound:
                if last:  # game mungkin menampilkan gambar penuh saat menang
                    return "done"
                nap(0.4)
                try:
                    observed, _ = observe(region, target_prepped, n)
                except BlankNotFound:
                    diverged = True
                    break
            if observed != expected:
                nap(0.4)  # beri waktu animasi, baca sekali lagi
                try:
                    observed, _ = observe(region, target_prepped, n)
                except BlankNotFound:
                    observed = None
            if observed != expected:
                print(f"Langkah {step}: kondisi tidak sesuai harapan -> hitung ulang.")
                if observed is None:
                    diverged = True
                    break
                state = observed
                diverged = True
                break
            state = expected
            if step % 10 == 0 or last:
                print(f"Langkah {step}/{len(moves)}")
        if not diverged:
            return "done"
        if state == goal:
            return "done"
        try:
            state, _ = observe(region, target_prepped, n)
        except BlankNotFound:
            return "wait"      # papan tak terbaca lagi: mungkin menang / halaman berganti
    print("Melebihi batas percobaan ulang untuk level ini.")
    return "fail"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=parse_n, help="paksa ukuran grid (2-6), mis. 6 atau 6x6; default: otomatis")
    ap.add_argument("--dry", action="store_true", help="tampilkan solusi saja, tidak klik (sekali jalan)")
    ap.add_argument("--confirm", action="store_true", help="tampilkan preview + tanya di terminal sebelum klik")
    ap.add_argument("--debug", action="store_true", help="simpan anipuzzle_debug.png hasil deteksi")
    ap.add_argument("--manual", action="store_true", help="pilih area dengan mouse (butuh opencv-python non-headless)")
    args = ap.parse_args()

    if _IMPORT_ERROR is not None:
        raise RuntimeError(f"Library belum lengkap: {_IMPORT_ERROR}\n"
                           "Jalankan: py -m pip install opencv-python pillow numpy scipy pyautogui")
    pag()

    print("=" * 56)
    print("AniPuzzle Auto Solver v5 - Windows (otomatis penuh)")
    print("=" * 56)
    print("Buka halaman AniPuzzle; papan & 'Gambar lengkap' harus terlihat bersamaan.")
    if start_hotkey_listener():
        print(">>> Tekan Ctrl+M kapan saja untuk MENGHENTIKAN (di jendela mana pun). <<<")
    else:
        print("Hotkey Ctrl+M hanya tersedia di Windows; gunakan Ctrl+C untuk berhenti.")

    cache = {}
    idle = 0
    levels = 0
    while True:
        check_stop()
        try:
            if args.manual:
                n, board_roi, target_roi = manual_locate(args, cache)
            else:
                n, board_roi, target_roi = auto_locate(args)
        except DetectError:
            idle += 1
            if idle == 1 or idle % 10 == 0:
                print("Menunggu papan puzzle & 'Gambar lengkap' terlihat...")
            nap(1.5)
            continue
        try:
            status = solve_level(n, board_roi, target_roi, args)
        except (BlankNotFound, RuntimeError) as e:
            print(f"Gagal pada level ini: {e}")
            status = "fail"
        if args.dry:
            break
        if status == "done":
            idle = 0
            levels += 1
            print(f"Level selesai (total {levels}). Menunggu level berikutnya...")
            nap(1.5)
        else:
            idle += 1
            if status == "wait" and (idle == 1 or idle % 10 == 0):
                print("Menunggu level berikutnya / papan siap...")
            nap(1.0 if status == "wait" else 2.0)
        cache.clear()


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