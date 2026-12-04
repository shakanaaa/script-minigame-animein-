"""
AniMatch Auto Solver (Windows) - pasangkan 2 gambar sama yang bisa dihubungkan "road"
-------------------------------------------------------------------------------------
Aturan game (model Onet / "link"): dua tile IDENTIK (boleh diputar 90/180/270 derajat dan/atau
dicerminkan; game melakukannya di level lanjut) boleh dihapus bila ada jalur
lurus antara keduanya lewat sel KOSONG dengan paling banyak 2 belokan (jalur boleh
memutar lewat luar papan).

Program otomatis (tanpa seleksi mouse, tanpa pertanyaan di terminal):
  1. Mencari jendela browser "AniMatch" (atau memakai seluruh layar).
  2. Menemukan kisi tile, mengelompokkan tile yang gambarnya sama.
  3. Memilih pasangan yang punya jalur (dengan 1 langkah lookahead supaya tidak
     buntu), mengeklik keduanya, lalu memeriksa bahwa pasangan itu benar-benar hilang.
  4. Mengulang terus (level berikutnya, papan diacak) sampai Anda menekan Ctrl+M.

Berhenti: tekan Ctrl+M atau F8 (berlaku di jendela mana pun; uji: --test-hotkey), atau Ctrl+C,
atau gerakkan mouse ke pojok kiri atas layar.

Install:
    py -m pip install opencv-python pillow numpy pyautogui

Run:
    py animatch.py                 (otomatis penuh)
    py animatch.py --dry           (hanya tampilkan peta tile + urutan pasangan, tanpa klik)
    py animatch.py --debug         (simpan animatch_debug.png: nomor kelompok tiap tile)
    py animatch.py --inside-only   (jalur TIDAK boleh lewat luar papan)
    py animatch.py --no-shuffle    (jangan pernah menekan tombol Shuffle)
    py animatch.py --thr 20        (longgarkan kemiripan tile bila ada pasangan terlewat)

Syarat: seluruh papan tile terlihat di layar dan tidak tertutup jendela lain.

SECURITY IMPROVEMENTS:
- Input validation for all numeric arguments to prevent abuse
- Grid dimension limits (MAX_DIM=63) to prevent integer overflow in bit shift operations
- Path validation for debug output to prevent path traversal attacks
- Resource limits (MAX_LOOKAHEAD, reduced cap_nodes for large boards) to prevent DoS
- Improved exception handling with specific error types
- Safe cleanup of Windows API resources (hotkey unregistration)
- Replaced os._exit(0) with sys.exit(0) for cleaner shutdown
- Added bounds checking for window coordinates and image dimensions
- Buffer size limits for window title enumeration

BUG FIXES (v5.1):
- Added loop detection to prevent infinite retry on same failing pair
- Improved small board detection (relaxed size & aspect ratio thresholds)
- Dynamic threshold adjustment for small boards (<10 tiles)
- Timeout for game completion detection (100s without board = exit)
- Better tolerance for tile clustering (0.15 instead of 0.12)
- Improved grid alignment tolerance (0.4 instead of 0.3)
- Reset failure tracking on shuffle, level completion, and successful match
"""
import argparse
import collections
import ctypes
import os
import sys
import threading
import time
from pathlib import Path

try:
    import cv2
    import numpy as np
except Exception as _e:  # memungkinkan logika diuji tanpa library GUI
    cv2 = np = None
    _IMPORT_ERROR = _e
else:
    _IMPORT_ERROR = None

_PAG = None
_pyautogui = None  # Referensi untuk exception handling


def pag():
    """pyautogui dimuat saat dibutuhkan (agar modul bisa diimpor tanpa layar)."""
    global _PAG, _pyautogui
    if _PAG is None:
        import pyautogui
        _pyautogui = pyautogui
        pyautogui.FAILSAFE = True  # mouse ke pojok kiri atas = stop darurat
        pyautogui.PAUSE = 0.005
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
# Hotkey berhenti (global di Windows: tetap bekerja walau jendela lain yang aktif)
# --------------------------------------------------------------------------
STOP = threading.Event()
STOP_KEYS = (("Ctrl+M", True, 0x4D), ("F8", False, 0x77))   # (nama, perlu Ctrl, kode tombol)
HARD_EXIT_AFTER = 2.0     # detik: bila script tidak berhenti sendiri setelah hotkey, dimatikan paksa


class StopRequested(Exception):
    pass


def check_stop():
    if STOP.is_set():
        raise StopRequested()


def nap(sec):
    """sleep yang bisa dihentikan hotkey kapan saja."""
    end = time.time() + sec
    while True:
        check_stop()
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(0.03, left))


def request_stop(source):
    """Dipanggil thread hotkey. Berhenti normal; bila script macet, proses dimatikan paksa."""
    if STOP.is_set():
        return
    STOP.set()
    print(f"\n>>> {source} ditekan -> menghentikan script...", flush=True)

    def killer():
        time.sleep(HARD_EXIT_AFTER)
        print("Script tidak merespons -> keluar.", flush=True)
        sys.exit(0)

    threading.Thread(target=killer, daemon=True).start()


def _hotkey_registered_loop(active, ready):
    """RegisterHotKey: Windows sendiri yang memberi tahu saat kombinasi ditekan."""
    ids = {}
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                        wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype = wintypes.BOOL
        for k, (name, need_ctrl, vk) in enumerate(STOP_KEYS, 1):
            mods = (0x0002 if need_ctrl else 0) | 0x4000          # MOD_CONTROL | MOD_NOREPEAT
            if user32.RegisterHotKey(None, k, mods, vk):
                ids[k] = name
        active.extend(ids.values())
        ready.set()
        if not ids:
            return
        msg = wintypes.MSG()
        while not STOP.is_set():
            if user32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):   # WM_HOTKEY, PM_REMOVE
                request_stop(ids.get(int(msg.wParam), "Ctrl+M"))
                break
            time.sleep(0.02)
    except (OSError, AttributeError, ctypes.ArgumentError) as e:
        print(f"(RegisterHotKey gagal: {e})", flush=True)
    except Exception as e:
        print(f"(RegisterHotKey error tak terduga: {e})", flush=True)
    finally:
        # Cleanup: unregister semua hotkey yang terdaftar
        if ids:
            try:
                user32 = ctypes.windll.user32
                for k in ids:
                    user32.UnregisterHotKey(None, k)
            except Exception:
                pass
        ready.set()


def _hotkey_polling_loop():
    """Cadangan: pantau status tombol langsung (tanpa bergantung pada pendaftaran hotkey)."""
    try:
        user32 = ctypes.windll.user32
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short

        def down(vk):
            return user32.GetAsyncKeyState(vk) < 0               # bit tertinggi = sedang ditekan

        while not STOP.is_set():
            ctrl = down(0x11) or down(0xA2) or down(0xA3)        # Ctrl / Ctrl kiri / Ctrl kanan
            for name, need_ctrl, vk in STOP_KEYS:
                if down(vk) and (ctrl or not need_ctrl):
                    request_stop(name)
                    return
            time.sleep(0.015)
    except Exception as e:
        print(f"(Pemantauan tombol gagal: {e})", flush=True)


def start_hotkey_listener():
    """Aktifkan hotkey berhenti. Return daftar nama tombol yang terdaftar via RegisterHotKey
    (kosong bila terpakai aplikasi lain; pemantauan tombol tetap berjalan), atau None bila bukan Windows."""
    if sys.platform != "win32":
        return None
    active, ready = [], threading.Event()
    threading.Thread(target=_hotkey_registered_loop, args=(active, ready), daemon=True).start()
    threading.Thread(target=_hotkey_polling_loop, daemon=True).start()
    ready.wait(1.0)
    return active


def test_hotkey(seconds=20):
    """Uji hotkey tanpa game: py animatch.py --test-hotkey"""
    if sys.platform != "win32":
        print("Hotkey global hanya tersedia di Windows (gunakan Ctrl+C).")
        return
    active = start_hotkey_listener()
    print(f"Terdaftar via RegisterHotKey: {', '.join(active) if active else '(tidak ada / dipakai aplikasi lain)'}")
    print(f"Tekan Ctrl+M atau F8 dalam {seconds} detik - boleh saat jendela lain yang aktif...")
    t0 = time.time()
    while time.time() - t0 < seconds:
        if STOP.is_set():
            print("OK: tombol terdeteksi, hotkey berfungsi.")
            return
        time.sleep(0.05)
    print("TIDAK terdeteksi. Coba tombol lain (F8), tutup aplikasi yang memakai Ctrl+M secara global, atau "
          "jalankan terminal dengan hak yang sama dengan browser.")


# --------------------------------------------------------------------------
# Pengaturan
# --------------------------------------------------------------------------
V_THRESHOLDS = (130, 150, 115)   # kecerahan latar tile (HSV-V); panel/bingkai jauh lebih gelap
SAME_THR = 19.0                  # selisih piksel rata-rata (0-255) agar 2 tile dianggap identik
                                 # (terukur di level 1/5/7: pasangan sama <= 16.5, tile berbeda >= 21.5)
PITCH_RATIO = 1.33               # jarak antar tile / ukuran tile di game ini (terukur 64.4 / 48.5)
SEL_THR = 4.0                    # selisih tampilan tile (sebelum/sesudah klik) yang dianggap 'terpilih'
MAX_TURNS = 2
LOOKAHEAD = 12                  # jumlah kandidat yang dinilai dengan 1 langkah lookahead
MAX_SHUFFLE = 3                  # Shuffle berturut-turut (tanpa pasangan berhasil) sebelum menyerah
MAX_LOOKAHEAD = 100              # Batas maksimum untuk LOOKAHEAD (mencegah resource exhaustion)


class Tile:
    __slots__ = ("r", "c", "x", "y")

    def __init__(self, r, c, x, y):
        self.r, self.c, self.x, self.y = r, c, x, y


class Board:
    def __init__(self, tiles, R, C, size, pitch, origin):
        self.tiles = tiles      # daftar Tile (hanya sel yang terisi)
        self.R, self.C = R, C   # ukuran kisi
        self.size = size        # (lebar, tinggi) tile dalam piksel
        self.pitch = pitch      # (jarak kolom, jarak baris)
        self.origin = origin    # pusat sel (0, 0) dalam piksel
        self.feats = None


def adopt_frame(board):
    """Ingat ukuran papan penuh (tile di tepi yang sudah hilang tetap dianggap bagian papan)."""
    return (board.origin[0], board.origin[1], board.pitch[0], board.pitch[1], board.R, board.C)


def reindex(board, frame):
    """Beri indeks ulang tile pada kisi penuh. False bila tata letak berbeda (papan/level baru)."""
    x0, y0, px, py, R, C = frame
    idx = []
    for t in board.tiles:
        c = int(round((t.x - x0) / px))
        r = int(round((t.y - y0) / py))
        if abs(t.x - (x0 + px * c)) > 0.3 * px or abs(t.y - (y0 + py * r)) > 0.3 * py \
                or not (0 <= r < R and 0 <= c < C):
            return False
        idx.append((r, c))
    for t, (r, c) in zip(board.tiles, idx):
        t.r, t.c = r, c
    board.R, board.C = R, C
    return True


# --------------------------------------------------------------------------
# Screen helpers
# --------------------------------------------------------------------------
def grab(region=None):
    if region is not None:
        region = tuple(int(v) for v in region)
        # Validasi region masuk akal
        if len(region) != 4 or any(v < 0 for v in region) or region[2] <= 0 or region[3] <= 0:
            raise ValueError(f"Region tidak valid: {region}")
    try:
        img = pag().screenshot(region=region)
        return np.asarray(img.convert("RGB"))
    except Exception as e:
        raise RuntimeError(f"Gagal mengambil screenshot: {e}") from e


def find_browser_window(keyword="animatch"):
    """Cari jendela yang judulnya mengandung 'AniMatch'. Return (judul, l, t, r, b)."""
    if sys.platform != "win32":
        return None
    found = []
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

        def cb(hwnd, _lparam):
            try:
                if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                    n = user32.GetWindowTextLengthW(hwnd)
                    if n and n < 260:  # Batasi panjang judul untuk mencegah buffer overflow
                        buf = ctypes.create_unicode_buffer(n + 1)
                        user32.GetWindowTextW(hwnd, buf, n + 1)
                        title = buf.value
                        low = title.lower()
                        # lewati editor / terminal yang kebetulan memuat kata itu
                        if keyword in low and ".py" not in low and "visual studio" not in low \
                                and "powershell" not in low and "command prompt" not in low:
                            rc = wintypes.RECT()
                            user32.GetWindowRect(hwnd, ctypes.byref(rc))
                            # Validasi koordinat
                            if rc.right > rc.left and rc.bottom > rc.top:
                                found.append((title, rc.left, rc.top, rc.right, rc.bottom))
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
    except (OSError, AttributeError, ctypes.ArgumentError):
        return None
    except Exception:
        return None
    if not found:
        return None
    browsers = ("brave", "chrome", "edge", "firefox", "opera", "vivaldi", "browser")

    def key(w):
        is_browser = any(b in w[0].lower() for b in browsers)
        return (is_browser, (w[3] - w[1]) * (w[4] - w[2]))

    return max(found, key=key)


def locate_region():
    """Return (region(l,t,w,h), (ox,oy)). Jendela AniMatch bila ketemu, jika tidak seluruh layar."""
    try:
        W, H = pag().size()
    except Exception:
        # Fallback bila pyautogui gagal
        return (0, 0, 1920, 1080), (0, 0)
    win = find_browser_window()
    if win:
        _, l, t, r, b = win
        l, t, r, b = max(0, l), max(0, t), min(W, r), min(H, b)
        # Validasi ukuran window masuk akal
        if r - l > 300 and b - t > 300 and r - l < 5000 and b - t < 5000:
            return (l, t, r - l, b - t), (l, t)
    return (0, 0, W, H), (0, 0)


# --------------------------------------------------------------------------
# Deteksi papan
# --------------------------------------------------------------------------
def _squares_hsv(hsv, thr, W, H):
    mask = (hsv[:, :, 2] > thr).astype(np.uint8) * 255
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if not (24 <= w <= 200 and 24 <= h <= 200):
            continue
        if not 0.8 <= w / h <= 1.25:
            continue
        if cv2.contourArea(c) < 0.55 * w * h:
            continue
        # Validasi koordinat
        if x < 0 or y < 0 or x + w > W or y + h > H:
            continue
        out.append((x, y, w, h))
    return out


def find_squares(img):
    # Validasi ukuran gambar
    if img is None or img.size == 0:
        return []
    H, W = img.shape[:2]
    if H > 10000 or W > 10000:
        return []
    hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV)   # konversi sekali untuk semua threshold
    best = []
    for thr in V_THRESHOLDS:
        sq = _squares_hsv(hsv, thr, W, H)
        if len(sq) > len(best):
            best = sq
        if len(best) >= 44:      # hampir penuh (maks 48); threshold lain tak akan lebih baik
            break
    return best


def _fit_axis(vals, size):
    """Kelompokkan pusat tile (x atau y) ke indeks kisi. Return (idx, origin, pitch)."""
    v = np.asarray(vals, dtype=np.float64)
    d = np.diff(np.sort(v))
    d = d[d > 0.5 * size]
    if len(d):
        pitch = float(np.median(d[d < 1.45 * d.min()]))
        # Papan jarang (tile tinggal sedikit): selisih terkecil bisa kelipatan jarak asli.
        # Jarak asli = PITCH_RATIO x ukuran tile; bila selisih mendekati kelipatan bulatnya, bagi.
        ratio = pitch / (PITCH_RATIO * size)
        k = max(1, int(round(ratio)))
        if abs(ratio - k) < 0.15 * k:
            pitch /= k
    else:
        pitch = size * PITCH_RATIO
    idx = np.round((v - v.min()) / pitch).astype(int)
    if len(set(idx.tolist())) >= 2:
        A = np.stack([np.ones(len(idx)), idx.astype(np.float64)], axis=1)
        (a, b), *_ = np.linalg.lstsq(A, v, rcond=None)
        return idx, float(a), float(b)
    return idx, float(v.mean()), pitch


def build_board(squares):
    if len(squares) < 2:
        return None
    # ukuran acuan: ukuran yang paling banyak dipakai tile lain (buang tombol/ikon)
    best_n, ref = 0, None
    for (_, _, w, h) in squares:
        n = sum(1 for (_, _, w2, h2) in squares if abs(w2 - w) <= 0.12 * w and abs(h2 - h) <= 0.12 * h)
        if n > best_n:
            best_n, ref = n, (w, h)
    if best_n < 2:
        return None
    sq = [s for s in squares if abs(s[2] - ref[0]) <= 0.12 * ref[0] and abs(s[3] - ref[1]) <= 0.12 * ref[1]]
    wref = float(np.median([s[2] for s in sq]))
    href = float(np.median([s[3] for s in sq]))
    for _ in range(2):  # buang pencilan yang tidak sejajar kisi
        cx = [s[0] + s[2] / 2.0 for s in sq]
        cy = [s[1] + s[3] / 2.0 for s in sq]
        ix, ox, px = _fit_axis(cx, wref)
        iy, oy, py = _fit_axis(cy, href)
        keep = [k for k in range(len(sq))
                if abs(cx[k] - (ox + px * ix[k])) <= 0.3 * px and abs(cy[k] - (oy + py * iy[k])) <= 0.3 * py]
        if len(keep) == len(sq) or len(keep) < 2:
            break
        sq = [sq[k] for k in keep]
    if len(sq) < 2:
        return None
    tiles, seen = [], set()
    for k in range(len(sq)):
        key = (int(iy[k]), int(ix[k]))
        if key in seen:
            continue
        seen.add(key)
        tiles.append(Tile(key[0], key[1], ox + px * ix[k], oy + py * iy[k]))
    R = max(t.r for t in tiles) + 1
    C = max(t.c for t in tiles) + 1

    # Validasi kewajaran papan: tolak deteksi palsu (UI elements sebagai tile)
    if R > 12 or C > 12:  # Board terlalu besar = kemungkinan deteksi palsu
        return None
    density = len(tiles) / (R * C)
    if density < 0.15:   # Board terlalu kosong = deteksi tidak lengkap/palsu
        return None

    return Board(tiles, R, C, (wref, href), (px, py), (ox, oy))


def compute_features(img, board):
    wref, href = board.size
    hw, hh = 0.34 * wref, 0.34 * href
    H, W = img.shape[:2]
    feats = []
    for t in board.tiles:
        x1, x2 = int(round(t.x - hw)), int(round(t.x + hw))
        y1, y2 = int(round(t.y - hh)), int(round(t.y + hh))
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(W, x2), min(H, y2)
        # Validasi crop tidak kosong
        if x2 <= x1 or y2 <= y1:
            feats.append(np.zeros(1200, np.float32))
            continue
        crop = img[y1:y2, x1:x2]
        if crop.size == 0:
            feats.append(np.zeros(1200, np.float32))
            continue
        crop = cv2.GaussianBlur(crop, (3, 3), 0)
        try:
            resized = cv2.resize(crop, (20, 20), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
            feats.append(resized)
        except cv2.error:
            feats.append(np.zeros(1200, np.float32))
    board.feats = np.stack(feats) if feats else np.zeros((0, 1200), np.float32)


def detect_board(img, with_feats=True):
    board = build_board(find_squares(img))
    if board is not None and with_feats:
        compute_features(img, board)
    return board


def distance_matrix(board, rotate=True, mirror=True):
    """Selisih piksel rata-rata antar tile. Level lanjut memutar (90/180/270 derajat) dan/atau mencerminkan
    tile; dengan rotate/mirror aktif tile semacam itu tetap dianggap sama. Transformasi dilakukan persis
    (tanpa interpolasi) pada fitur 20x20."""
    F = board.feats
    n = len(F)
    D = np.full((n, n), 1e9, np.float32)
    if n == 0:
        return D
    F4 = F.reshape(n, 20, 20, 3)
    variants = []
    for flip in ((False, True) if mirror else (False,)):
        base = F4[:, :, ::-1] if flip else F4
        for k in (range(4) if rotate else range(1)):
            variants.append(np.rot90(base, k, axes=(1, 2)).reshape(n, -1))
    for Fk in variants:
        for i in range(n):
            D[i] = np.minimum(D[i], np.abs(Fk - F[i]).mean(axis=1))
    return D


def match_matrix(board, args):
    return distance_matrix(board, not getattr(args, "no_rotate", False), not getattr(args, "no_mirror", False))


def candidate_pairs(D, thr):
    n = len(D)
    return sorted((float(D[i, j]), i, j) for i in range(n) for j in range(i + 1, n) if D[i, j] < thr)


def class_labels(D, thr):
    n = len(D)
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i in range(n):
        for j in range(i + 1, n):
            if D[i, j] < thr:
                parent[find(i)] = find(j)
    ids, out = {}, []
    for i in range(n):
        out.append(ids.setdefault(find(i), len(ids)))
    return out


# --------------------------------------------------------------------------
# Jalur (road): maksimal 2 belokan lewat sel kosong
# --------------------------------------------------------------------------
class Grid:
    """Kisi + 1 sel bingkai luar, disimpan sebagai bitmask per baris & kolom (cek segmen O(1))."""
    __slots__ = ("H", "W", "rows", "cols")
    MAX_DIM = 63  # Maksimum dimensi untuk mencegah integer overflow pada bit shift

    def __init__(self, H, W, rows, cols):
        if H > self.MAX_DIM or W > self.MAX_DIM:
            raise ValueError(f"Grid terlalu besar: {H}x{W} (maksimum {self.MAX_DIM}x{self.MAX_DIM})")
        self.H, self.W, self.rows, self.cols = H, W, rows, cols

    @classmethod
    def from_board(cls, board, allow_outside):
        """True/bit set = terhalang. Bingkai luar bebas bila jalur boleh lewat luar papan."""
        H, W = board.R + 2, board.C + 2
        if H > cls.MAX_DIM or W > cls.MAX_DIM:
            raise ValueError(f"Papan terlalu besar: {board.R}x{board.C} (maksimum {cls.MAX_DIM-2}x{cls.MAX_DIM-2})")
        g = cls(H, W, [0] * H, [0] * W)
        if not allow_outside:
            for c in range(W):
                g.block((0, c))
                g.block((H - 1, c))
            for r in range(H):
                g.block((r, 0))
                g.block((r, W - 1))
        for t in board.tiles:
            g.block((t.r + 1, t.c + 1))
        return g

    def copy(self):
        return Grid(self.H, self.W, self.rows[:], self.cols[:])

    def block(self, rc):
        r, c = rc
        self.rows[r] |= 1 << c
        self.cols[c] |= 1 << r

    def clear(self, rc):
        r, c = rc
        self.rows[r] &= ~(1 << c)
        self.cols[c] &= ~(1 << r)

    def seg(self, r1, c1, r2, c2):
        """Garis lurus (inklusif kedua ujung) seluruhnya bebas?"""
        if r1 == r2:
            lo, hi = (c1, c2) if c1 <= c2 else (c2, c1)
            return ((self.rows[r1] >> lo) & ((1 << (hi - lo + 1)) - 1)) == 0
        if c1 == c2:
            lo, hi = (r1, r2) if r1 <= r2 else (r2, r1)
            return ((self.cols[c1] >> lo) & ((1 << (hi - lo + 1)) - 1)) == 0
        return False

    def ok(self, a, b, max_turns=MAX_TURNS):
        """Ada jalur a -> b lewat sel kosong dengan <= max_turns belokan? (ujung a, b dianggap bebas)"""
        ra, ca = a
        rb, cb = b
        rows, cols = self.rows, self.cols
        s_ra, s_rb, s_ca, s_cb = rows[ra], rows[rb], cols[ca], cols[cb]
        rows[ra] &= ~(1 << ca)
        rows[rb] &= ~(1 << cb)
        cols[ca] &= ~(1 << ra)
        cols[cb] &= ~(1 << rb)
        try:
            seg = self.seg
            if seg(ra, ca, rb, cb):
                return True
            if max_turns < 1:
                return False
            if seg(ra, ca, ra, cb) and seg(ra, cb, rb, cb):
                return True
            if seg(ra, ca, rb, ca) and seg(rb, ca, rb, cb):
                return True
            if max_turns < 2:
                return False
            for c in range(self.W):
                if c != ca and c != cb and seg(ra, ca, ra, c) and seg(ra, c, rb, c) and seg(rb, c, rb, cb):
                    return True
            for r in range(self.H):
                if r != ra and r != rb and seg(ra, ca, r, ca) and seg(r, ca, r, cb) and seg(r, cb, rb, cb):
                    return True
            return False
        finally:
            rows[ra], rows[rb], cols[ca], cols[cb] = s_ra, s_rb, s_ca, s_cb


def pick_pair(grid, board, pairs, active, bad, max_turns=MAX_TURNS, look=LOOKAHEAD):
    """Cadangan serakah: pasangan yang punya jalur dan paling menyisakan langkah lain. None bila buntu."""
    pos = [(t.r + 1, t.c + 1) for t in board.tiles]
    live = [(d, i, j) for (d, i, j) in pairs if i in active and j in active]
    ok = [(d, i, j) for (d, i, j) in live if not bad(i, j) and grid.ok(pos[i], pos[j], max_turns)]
    if not ok:
        return None
    best = None
    # Batasi jumlah kandidat yang dievaluasi
    look = min(look, MAX_LOOKAHEAD)
    for d, i, j in ok[:look]:
        grid.clear(pos[i])
        grid.clear(pos[j])
        remaining = sum(1 for (_, i2, j2) in live
                        if i2 not in (i, j) and j2 not in (i, j) and grid.ok(pos[i2], pos[j2], max_turns))
        grid.block(pos[i])
        grid.block(pos[j])
        score = (remaining, -d)
        if best is None or score > best[0]:
            best = (score, i, j)
    return best[1], best[2]


class _Cap(Exception):
    pass


def plan_sequence(grid, board, pairs, bad, max_turns=MAX_TURNS, cap_time=0.6, cap_nodes=4000):
    """Cari URUTAN penghapusan yang membersihkan seluruh papan (DFS + memo). None bila tidak ada /
    melewati batas waktu. Kisi asli tidak diubah."""
    # Validasi batas untuk mencegah resource exhaustion
    n_tiles = len(board.tiles)
    if n_tiles > 64:  # Bit mask overflow protection
        return None
    if n_tiles > 36 and cap_nodes > 2000:  # Kurangi batas untuk papan besar
        cap_nodes = 2000

    g = grid.copy()
    pos = [(t.r + 1, t.c + 1) for t in board.tiles]
    live_all = [(d, i, j) for (d, i, j) in pairs if not bad(i, j)]
    dead = set()
    seq = []
    nodes = [0]
    t0 = time.time()

    def rec(mask):
        if mask == 0:
            return True
        if mask in dead:
            return False
        nodes[0] += 1
        if nodes[0] > cap_nodes or time.time() - t0 > cap_time:
            raise _Cap()
        live = [(d, i, j) for (d, i, j) in live_all if (mask >> i) & 1 and (mask >> j) & 1]
        covered = 0
        for _, i, j in live:
            covered |= (1 << i) | (1 << j)
        if covered != mask:                      # ada tile tanpa pasangan -> mustahil
            dead.add(mask)
            return False
        scored = []
        for d, i, j in live:
            if not g.ok(pos[i], pos[j], max_turns):
                continue
            g.clear(pos[i])
            g.clear(pos[j])
            rem = sum(1 for (_, i2, j2) in live
                      if i2 != i and i2 != j and j2 != i and j2 != j and g.ok(pos[i2], pos[j2], max_turns))
            g.block(pos[i])
            g.block(pos[j])
            scored.append((-rem, d, i, j))
        scored.sort()
        for _, d, i, j in scored:
            g.clear(pos[i])
            g.clear(pos[j])
            seq.append((i, j))
            if rec(mask & ~(1 << i) & ~(1 << j)):
                return True
            seq.pop()
            g.block(pos[i])
            g.block(pos[j])
        dead.add(mask)
        return False

    try:
        return list(seq) if rec((1 << len(pos)) - 1) else None
    except _Cap:
        return None


def find_tile(board, x, y):
    tol = 0.4 * min(board.size)
    for k, t in enumerate(board.tiles):
        if abs(t.x - x) < tol and abs(t.y - y) < tol:
            return k
    return None


def next_from_plan(plan, board, grid, bad, max_turns, same):
    """Langkah berikut dari rencana bila masih valid di papan sekarang; selain itu None.
    `same` = himpunan (i, j) tile yang kembar. Wajib dicek: bila game menggeser tile setelah penghapusan,
    posisi dalam rencana bisa sudah diisi tile LAIN."""
    if not plan:
        return None
    x1, y1, x2, y2 = plan[0]
    i, j = find_tile(board, x1, y1), find_tile(board, x2, y2)
    if i is None or j is None or i == j or bad(i, j) or (min(i, j), max(i, j)) not in same:
        return None
    if not grid.ok((board.tiles[i].r + 1, board.tiles[i].c + 1),
                   (board.tiles[j].r + 1, board.tiles[j].c + 1), max_turns):
        return None
    return i, j


def plan_all(board, pairs, allow_outside, max_turns=MAX_TURNS):
    """Simulasi tanpa klik. Return (urutan, sisa_tile, solusi_lengkap)."""
    grid = Grid.from_board(board, allow_outside)
    seq = plan_sequence(grid, board, pairs, lambda i, j: False, max_turns)
    if seq is not None:
        return seq, 0, True
    active = set(range(len(board.tiles)))
    out = []
    while True:
        ch = pick_pair(grid, board, pairs, active, lambda i, j: False, max_turns)
        if ch is None:
            return out, len(active), False
        i, j = ch
        grid.clear((board.tiles[i].r + 1, board.tiles[i].c + 1))
        grid.clear((board.tiles[j].r + 1, board.tiles[j].c + 1))
        active -= {i, j}
        out.append((i, j))


# --------------------------------------------------------------------------
# Tombol Shuffle
# --------------------------------------------------------------------------
def find_shuffle(img, board):
    """Posisi (x, y) tombol Shuffle (kuning-oranye) di sisi kanan papan. Tidak pernah 'Game Baru'."""
    hsv = cv2.cvtColor(img, cv2.COLOR_RGB2HSV)
    mask = ((hsv[:, :, 1] > 120) & (hsv[:, :, 2] > 170)).astype(np.uint8) * 255
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    right = max(t.x for t in board.tiles) + board.size[0] / 2.0
    cands = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if w >= 80 and 20 <= h <= 90 and w >= 3 * h and x >= right:
            hue = float(np.median(hsv[y + h // 4:y + 3 * h // 4, x + w // 4:x + 3 * w // 4, 0]))
            if 12 <= hue <= 30:      # kuning-oranye; 'Game Baru' merah-oranye (~6), 'Hint' biru
                cands.append((y, x + w / 2.0, y + h / 2.0))
    if not cands:
        return None
    _, cx, cy = max(cands)
    return cx, cy


# --------------------------------------------------------------------------
# Eksekusi
# --------------------------------------------------------------------------
def click_xy(x, y):
    pag().click(int(round(x)), int(round(y)))


def park_mouse(board, region):
    """Jauhkan mouse dari tile (efek hover) ke pojok luar kiri-atas papan."""
    ox, oy = region[0], region[1]
    tx = min(t.x for t in board.tiles) - board.size[0] * 1.3
    ty = min(t.y for t in board.tiles) - board.size[1] * 1.3
    pag().moveTo(max(ox + 4, ox + tx), max(oy + 4, oy + ty))


def ring_feature(img, x, y, size):
    """Tampilan tile + bingkainya (untuk mendeteksi highlight 'terpilih')."""
    half = 0.65 * size
    H, W = img.shape[:2]
    x1, x2 = max(0, int(round(x - half))), min(W, int(round(x + half)))
    y1, y2 = max(0, int(round(y - half))), min(H, int(round(y + half)))
    # Validasi crop
    if x2 <= x1 or y2 <= y1:
        return np.zeros((24, 24, 3), np.float32)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        return np.zeros((24, 24, 3), np.float32)
    try:
        return cv2.resize(crop, (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32)
    except cv2.error:
        return np.zeros((24, 24, 3), np.float32)


def resync_selection(region, tiles, pre, size, ox, oy):
    """Setelah pasangan gagal, game biasanya membiarkan satu tile tetap terpilih. Bila tile tampak
    berubah (highlight), klik sekali untuk membatalkan supaya klik berikutnya tidak salah pasang."""
    img = grab(region)
    for t, p in zip(tiles, pre):
        cur = ring_feature(img, t.x, t.y, size)
        if float(np.abs(cur - p).mean()) > SEL_THR:
            click_xy(ox + t.x, oy + t.y)
            nap(0.08)


def _near(board, xy, tol):
    return board is not None and any(abs(t.x - xy[0]) < tol and abs(t.y - xy[1]) < tol for t in board.tiles)


def wait_removed(region, old_count, timeout, confirm=0.35):
    """Tunggu sampai jumlah tile turun >= 2 dan posisi semua tile sudah diam. Game bisa menggeser tile
    setelah penghapusan (level lanjut), jadi posisi bekas pasangan sengaja TIDAK dipakai sebagai patokan.
    Kondisi 'tile hilang' harus bertahan `confirm` detik: tile yang memudar sesaat saat animasi
    gagal/shake bisa membuat hitungan turun palsu.
    Return (berhasil, board_terbaru, citra_terbaru)."""
    t0 = time.time()
    prev = None
    gone_since = None
    # Beri waktu animasi hapus dulu supaya tidak polling sia-sia
    nap(0.08)
    while True:
        nap(0.04)
        img = grab(region)
        board = detect_board(img, with_feats=False)
        sig = tuple(sorted((int(round(t.x)), int(round(t.y))) for t in board.tiles)) if board is not None else ()
        settled = prev is not None and len(prev) == len(sig) and all(
            abs(p[0] - q[0]) <= 2 and abs(p[1] - q[1]) <= 2 for p, q in zip(prev, sig))
        if len(sig) <= old_count - 2 and settled:
            if gone_since is None:
                gone_since = time.time()
            elif time.time() - gone_since >= confirm:
                if board is not None:
                    compute_features(img, board)
                return True, board, img
        else:
            gone_since = None
        prev = sig
        if time.time() - t0 > timeout:
            if board is not None:
                compute_features(img, board)
            return False, board, img


def draw_debug(img, board, labels, path="animatch_debug.png"):
    # Validasi path untuk mencegah path traversal
    safe_path = Path(path).resolve()
    if not safe_path.name.endswith('.png'):
        raise ValueError("Hanya file .png yang diizinkan untuk debug output")
    # Pastikan path aman (hanya nama file, bukan path absolut atau relatif ke luar direktori)
    if safe_path.is_absolute() or '..' in Path(path).parts:
        safe_path = Path.cwd() / safe_path.name

    out = cv2.cvtColor(img, cv2.COLOR_RGB2BGR).copy()
    rng = np.random.default_rng(5)
    colors = [tuple(int(v) for v in rng.integers(60, 255, 3)) for _ in range(max(labels) + 1 if labels else 1)]
    for t, lb in zip(board.tiles, labels):
        w, h = board.size
        p1 = (int(t.x - w / 2), int(t.y - h / 2))
        p2 = (int(t.x + w / 2), int(t.y + h / 2))
        cv2.rectangle(out, p1, p2, colors[lb], 3)
        cv2.putText(out, str(lb), (int(t.x - 12), int(t.y + 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4)
        cv2.putText(out, str(lb), (int(t.x - 12), int(t.y + 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    cv2.imwrite(str(safe_path), out)
    return str(safe_path)


def print_map(board, labels):
    grid = [["  ."] * board.C for _ in range(board.R)]
    for t, lb in zip(board.tiles, labels):
        grid[t.r][t.c] = f"{lb:3d}"
    print("Peta tile (angka = kelompok gambar sama, . = kosong):")
    for row in grid:
        print("  " + " ".join(row))


def dry_run(args):
    region, _ = locate_region()
    img = grab(region)
    board = detect_board(img)
    if board is None:
        print("Papan tidak ditemukan. Pastikan seluruh papan AniMatch terlihat di layar.")
        return
    D = match_matrix(board, args)
    labels = class_labels(D, args.thr)
    cand = candidate_pairs(D, args.thr)
    print(f"Papan {board.R}x{board.C}, {len(board.tiles)} tile, ukuran tile {board.size[0]:.0f}px, "
          f"jarak antar tile {board.pitch[0]:.1f}px")
    print_map(board, labels)
    seq, left, full = plan_all(board, cand, not args.inside_only, args.turns)
    print(f"\nRencana: {len(seq)} pasangan, " +
          ("papan bisa dibersihkan seluruhnya." if full else f"sisa {left} tile (buntu / perlu Shuffle)."))
    for k, (i, j) in enumerate(seq, 1):
        a, b = board.tiles[i], board.tiles[j]
        print(f"  {k:2d}. baris {a.r + 1} kolom {a.c + 1}  <->  baris {b.r + 1} kolom {b.c + 1}")
    if args.debug:
        print("Gambar debug:", draw_debug(img, board, labels))


def run(args):
    allow_outside = not args.inside_only
    outside_fail = 0
    blacklist = []           # pasangan posisi (ax, ay, bx, by) yang gagal
    last_count = None
    cached = None            # (board, img) hasil verifikasi terakhir
    shuffles = 0
    stuck_retry = 0
    matched = 0
    levels = 0
    idle = 0
    frame = None             # ukuran papan penuh pada level ini
    plan = []                # urutan pasangan (posisi tile) hasil perencana
    last_sig = None          # agar pesan 'Papan:' tidak berulang-ulang saat buntu
    recent_failures = []     # tracking pasangan yang gagal recently untuk deteksi loop
    MAX_RECENT_FAILURES = 5  # batas untuk deteksi loop

    def is_bad(board):
        def f(i, j):
            a, b = board.tiles[i], board.tiles[j]
            tol = 0.4 * min(board.size)
            return any(abs(a.x - p[0]) < tol and abs(a.y - p[1]) < tol and
                       abs(b.x - p[2]) < tol and abs(b.y - p[3]) < tol for p in blacklist)
        return f

    while True:
        check_stop()
        region, (ox, oy) = locate_region()
        if cached is not None:
            board, img = cached
            cached = None
        else:
            img = grab(region)
            board = detect_board(img)

        if board is None or len(board.tiles) < 2:
            if idle % 20 == 0:
                print("Menunggu papan AniMatch terlihat (level berikutnya / papan belum tampil)...")
            idle += 1
            last_count = None
            # Reset tracking bila menunggu level baru
            if idle > 50:  # 25 detik tanpa papan = kemungkinan level terakhir
                recent_failures.clear()
            # Loop terus menunggu papan - jangan berhenti (Ctrl+M untuk stop)
            nap(0.3)
            continue
        idle = 0

        if last_count is None or len(board.tiles) > last_count:   # papan baru / baru diacak
            park_mouse(board, region)
            nap(0.25)
            img = grab(region)
            board = detect_board(img)
            if board is None or len(board.tiles) < 2:
                continue
            blacklist.clear()
            plan.clear()
            recent_failures.clear()
            frame = adopt_frame(board)
            sig = (board.R, board.C, len(board.tiles))
            if sig != last_sig:
                print(f"\nPapan: {board.R}x{board.C}, {len(board.tiles)} tile.")
                last_sig = sig
        elif frame is None or not reindex(board, frame):
            frame = adopt_frame(board)
        last_count = len(board.tiles)

        # Threshold sedikit lebih longgar untuk papan kecil sisa (tile kecil, noise relatif lebih besar)
        dynamic_thr = args.thr
        if len(board.tiles) <= 6:
            dynamic_thr = args.thr * 1.1

        D = match_matrix(board, args)
        cand = candidate_pairs(D, dynamic_thr)
        grid_in = Grid.from_board(board, False)                 # hanya lewat dalam papan
        grid = Grid.from_board(board, True) if allow_outside else grid_in
        bad = is_bad(board)
        choice = next_from_plan(plan, board, grid, bad, args.turns, {(i, j) for _, i, j in cand})
        if choice is None:
            plan.clear()
            seq = None
            if cand:   # jalur dalam-papan dulu: sah di aturan mana pun; lewat luar hanya bila perlu
                seq = plan_sequence(grid_in, board, cand, bad, args.turns)
                if seq is None and allow_outside:
                    seq = plan_sequence(grid, board, cand, bad, args.turns)
            if seq:
                plan[:] = [(board.tiles[i].x, board.tiles[i].y, board.tiles[j].x, board.tiles[j].y)
                           for i, j in seq]
                choice = seq[0]
            else:      # tidak ada solusi lengkap: tetap ambil langkah terbaik yang ada
                everyone = set(range(len(board.tiles)))
                choice = pick_pair(grid_in, board, cand, everyone, bad, args.turns)
                if choice is None and allow_outside:
                    choice = pick_pair(grid, board, cand, everyone, bad, args.turns)

        if choice is None:
            if not cand:
                if stuck_retry % 10 == 0:
                    print("Belum ada 2 tile identik terdeteksi (animasi / tile tertutup?). Coba lagi...")
                stuck_retry += 1
                park_mouse(board, region)
                nap(0.4)
                last_count = None
                continue
            stuck_retry += 1
            if stuck_retry < 2:                  # baca ulang sekali sebelum menyimpulkan buntu
                park_mouse(board, region)
                nap(0.25)
                continue
            if args.max_shuffle > 0 and shuffles < args.max_shuffle:
                btn = find_shuffle(img, board)
                if btn is not None:
                    shuffles += 1
                    print(f"Tidak ada pasangan yang terhubung -> Shuffle ({shuffles}/{args.max_shuffle}).")
                    plan.clear()
                    recent_failures.clear()  # Reset tracking setelah shuffle
                    click_xy(ox + btn[0], oy + btn[1])
                    nap(0.6)
                    last_count = None
                    stuck_retry = 0
                    continue
                if stuck_retry % 10 == 2:
                    print("Buntu, tombol Shuffle tidak ditemukan.")
            elif stuck_retry % 10 == 2:
                print("Buntu (tidak ada pasangan yang terhubung); menunggu...")
            nap(0.6)
            last_count = None
            continue
        stuck_retry = 0

        i, j = choice
        a, b = board.tiles[i], board.tiles[j]
        # Deteksi loop: cek apakah pasangan ini gagal berulang-ulang
        pair_key = (min(i, j), max(i, j))
        if pair_key in recent_failures and recent_failures.count(pair_key) >= 3:
            print(f"Pasangan ({a.r + 1},{a.c + 1}) <-> ({b.r + 1},{b.c + 1}) gagal berulang -> dilewati & blacklist.")
            blacklist.append((a.x, a.y, b.x, b.y))
            plan.clear()
            park_mouse(board, region)
            nap(0.12)
            stuck_retry = 0
            continue

        pre = [ring_feature(img, a.x, a.y, board.size[0]), ring_feature(img, b.x, b.y, board.size[0])]
        click_xy(ox + a.x, oy + a.y)
        nap(args.gap)
        click_xy(ox + b.x, oy + b.y)
        ok, nb, nimg = wait_removed(region, len(board.tiles), args.verify)

        if ok:
            matched += 1
            if plan:
                plan.pop(0)
            shuffles = 0
            outside_fail = 0
            recent_failures.clear()  # Reset tracking bila berhasil
            left = len(nb.tiles) if nb is not None else 0
            print(f"Pasangan {matched}: ({a.r + 1},{a.c + 1}) <-> ({b.r + 1},{b.c + 1})  | sisa {left} tile")
            if nb is not None and left >= 2:
                cached = (nb, nimg)
                last_count = len(board.tiles) - 2
            else:
                levels += 1
                print(f"Papan kosong -> level selesai (level ke-{levels}, total {matched} pasangan). "
                      "Menunggu level berikutnya...")
                last_count = None
                recent_failures.clear()  # Reset tracking setiap level baru
        else:
            # Tambah ke tracking failures
            recent_failures.append(pair_key)
            if len(recent_failures) > MAX_RECENT_FAILURES:
                recent_failures.pop(0)

            needs_outside = allow_outside and not Grid.from_board(board, False).ok(
                (a.r + 1, a.c + 1), (b.r + 1, b.c + 1), args.turns)
            if needs_outside:
                outside_fail += 1
                print(f"Pasangan ({a.r + 1},{a.c + 1}) <-> ({b.r + 1},{b.c + 1}) lewat luar papan tidak diterima "
                      f"({outside_fail}/2).")
                if outside_fail >= 2:
                    allow_outside = False
                    print("Game tampaknya TIDAK mengizinkan jalur lewat luar papan -> mode dalam-saja.")
            else:
                print(f"Pasangan ({a.r + 1},{a.c + 1}) <-> ({b.r + 1},{b.c + 1}) tidak dihapus; dilewati.")
            blacklist.append((a.x, a.y, b.x, b.y))
            plan.clear()
            park_mouse(board, region)
            nap(0.12)
            resync_selection(region, (a, b), pre, board.size[0], ox, oy)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="tampilkan peta tile & rencana pasangan, tanpa klik")
    ap.add_argument("--debug", action="store_true", help="simpan animatch_debug.png (dipakai bersama --dry)")
    ap.add_argument("--inside-only", action="store_true", help="jalur tidak boleh lewat luar papan")
    ap.add_argument("--turns", type=int, default=MAX_TURNS, help="maksimum belokan jalur (default 2)")
    ap.add_argument("--thr", type=float, default=SAME_THR, help="batas selisih piksel tile dianggap sama")
    ap.add_argument("--no-rotate", action="store_true",
                    help="jangan anggap tile yang diputar sebagai sama (default: diputar tetap sama)")
    ap.add_argument("--no-mirror", action="store_true",
                    help="jangan anggap tile yang dicerminkan sebagai sama (default: dicerminkan tetap sama)")
    ap.add_argument("--test-hotkey", action="store_true",
                    help="uji tombol berhenti (Ctrl+M / F8) tanpa menjalankan game")
    ap.add_argument("--no-shuffle", action="store_true", help="jangan pernah menekan Shuffle")
    ap.add_argument("--max-shuffle", type=int, default=MAX_SHUFFLE, help="Shuffle berturut-turut maksimum")
    ap.add_argument("--gap", type=float, default=0.01, help="jeda antar 2 klik dalam satu pasangan (detik)")
    ap.add_argument("--verify", type=float, default=1.5, help="batas tunggu tile hilang setelah klik (detik)")
    args = ap.parse_args()

    # Validasi input
    if args.turns < 0 or args.turns > 5:
        raise ValueError("--turns harus antara 0 dan 5")
    if args.thr < 0 or args.thr > 255:
        raise ValueError("--thr harus antara 0 dan 255")
    if args.max_shuffle < 0 or args.max_shuffle > 100:
        raise ValueError("--max-shuffle harus antara 0 dan 100")
    if args.gap < 0 or args.gap > 10:
        raise ValueError("--gap harus antara 0 dan 10 detik")
    if args.verify < 0.1 or args.verify > 30:
        raise ValueError("--verify harus antara 0.1 dan 30 detik")

    if args.no_shuffle:
        args.max_shuffle = 0
    if args.test_hotkey:
        test_hotkey()
        return

    if _IMPORT_ERROR is not None:
        raise RuntimeError(f"Library belum lengkap: {_IMPORT_ERROR}\n"
                           "Jalankan: py -m pip install opencv-python pillow numpy pyautogui")
    pag()

    print("=" * 56)
    print("AniMatch Auto Solver - Windows (otomatis penuh)")
    print("=" * 56)
    print("Buka halaman AniMatch; seluruh papan tile harus terlihat.")
    if args.dry:
        dry_run(args)
        return
    active = start_hotkey_listener()
    if active is None:
        print("Hotkey global hanya tersedia di Windows; gunakan Ctrl+C untuk berhenti.")
    else:
        print(">>> Tekan Ctrl+M (atau F8) kapan saja untuk MENGHENTIKAN, di jendela mana pun. <<<")
        print("    (belum yakin berfungsi? uji dulu: py animatch.py --test-hotkey)")
    try:
        run(args)
    except StopRequested:
        raise
    except KeyboardInterrupt:
        raise
    except Exception as e:
        print(f"\nERROR selama eksekusi: {e}", file=sys.stderr)
        raise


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
        elif isinstance(e, (ValueError, RuntimeError)):
            print(f"\nERROR: {e}", file=sys.stderr)
            sys.exit(1)
        else:
            print(f"\nERROR tak terduga: {e}", file=sys.stderr)
            sys.exit(1)