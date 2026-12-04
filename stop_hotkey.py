"""
Hotkey berhenti global Ctrl+M / F8 (Windows) - modul bersama semua solver.

Pakai:
    from stop_hotkey import STOP, StopRequested, check_stop, nap, start_hotkey_listener

    start_hotkey_listener()          # aktifkan sejak awal main()
    check_stop()                     # di tiap loop / sebelum aksi penting
    nap(0.5)                         # pengganti time.sleep yang bisa dihentikan hotkey
    # tangkap StopRequested di __main__
"""
import ctypes
import os
import sys
import threading
import time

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
    except (OSError, AttributeError) as e:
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
    """Uji hotkey tanpa game: py script.py --test-hotkey"""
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
