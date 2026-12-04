# Script Mini-Game Animein

Kumpulan bot Python untuk mini-game di [animein.net](https://teman.animein.net) (Windows).
Semua bot bekerja **tanpa seleksi mouse** — bot menemukan jendela browser, membaca layar
(screenshot + OCR/vision), menghitung solusi, lalu mengklik/menyeret secara otomatis.

## Daftar Bot

| File | Game | Cara menyelesaikan |
|------|------|--------------------|
| `anipeek.py` | **AniPeek** — tebak judul anime dari potongan poster + 4 pilihan | OCR judul pilihan → ambil poster dari AniList/Kitsu/Jikan → pencocokan gambar multi-skala; fallback Gemini Vision / SauceNAO |
| `animesort.py` | **AniSort** — susun judul acak & strip gambar acak | Judul: OCR + pencocokan ke AniList/Jikan/MyAnimeList. Gambar: kesinambungan tepi Lab/gradien + pencarian jalur top-k |
| `animemory_auto.py` | **AniMemory** — kartu memory_pairs | Deteksi grid otomatis, strategi memori sempurna (wajah yang pernah terlihat diingat), lanjut antar-level |
| `puzzle_animein.py` | **AniPuzzle** — puzzle geser dengan gambar referensi | Deteksi papan + referensi, tebak ukuran grid, selesaikan dengan IDA*/weighted A* |
| `animatch.py` | **AniMatch** — model Onet/link-link | Deteksi tile identik, cari pasangan dengan jalur ≤2 belokan, lookahead 1 langkah agar tidak buntu |
| `aniguard.py` | **AniGuard** — gambar garis memantulkan monster | Tracking monster per frame → garis tegak lurus arah serang, hemat mana, prioritas ancaman tercepat |
| `stop_hotkey.py` | Modul bersama | Hotkey global **Ctrl+M / F8** untuk menghentikan semua bot (dipakai solver lain) |

## Kebutuhan

- **Windows** (deteksi jendela & hotkey pakai `ctypes`/Win32 API)
- Python 3.8+
- Browser dengan game animein terbuka di jendela tersendiri

## Instalasi

```bash
pip install opencv-python pillow numpy pyautogui mss rapidocr onnxruntime scipy
```

Catatan library:

- `mss` opsional tapi membuat screenshot jauh lebih cepat.
- `rapidocr` + `onnxruntime` untuk OCR (cadangan: `pytesseract` + Tesseract terinstal).
- `scipy` hanya dibutuhkan `puzzle_animein.py`.
- Sebagian bot butuh internet (AniList / Kitsu / Jikan / MyAnimeList).

## File `.env` (opsional)

Isi di file `.env` di folder yang sama (sudah di-`.gitignore`, jangan di-commit):

```env
GEMINI_API_KEY=...        # identifikasi visual cadangan (AniPeek)
GEMINI_MODEL=...          # opsional, default gemini-2.0-flash
SAUCENAO_API_KEY=...      # reverse image search (AniPeek)
MAL_CLIENT_ID=...         # aktifkan provider MyAnimeList (AniSort)
```

## Cara Pakai

Jalankan dari folder ini. Biarkan game terbuka di jendela browser, lalu:

```bash
# AniPeek
py anipeek.py --build-db     # sekali saja (~2 menit): bangun indeks judul->poster
py anipeek.py                # main penuh otomatis
py anipeek.py --dry          # analisis saja, tidak klik / tidak Peek
py anipeek.py --max-peeks 1  # izinkan tombol Peek saat potongan belum jelas

# AniSort
py animesort.py              # main penuh, auto game baru
py animesort.py --no-loop    # berhenti setelah satu game
py animesort.py --dry        # tampilkan solusi tanpa klik
py animesort.py --strict-image  # berhenti bila susunan gambar ambigu

# AniMemory
py animemory_auto.py         # lanjut level terus
py animemory_auto.py --once  # satu level saja
py animemory_auto.py --detect-only  # uji deteksi grid saja

# AniPuzzle
py puzzle_animein.py         # full otomatis
py puzzle_animein.py --dry   # hanya tampilkan solusi
py puzzle_animein.py --n 6   # paksa ukuran grid
py puzzle_animein.py --manual # pilih area dengan mouse

# AniMatch
py animatch.py               # full otomatis sampai Ctrl+M
py animatch.py --dry         # peta tile + urutan pasangan saja
py animatch.py --inside-only # jalur tidak boleh keluar papan

# AniGuard
py aniguard.py               # main terus
py aniguard.py --dry         # amati saja, tidak menggambar
py aniguard.py --loop        # game baru setelah selesai
```

Flag umum yang sering dipakai: `--debug` (simpan `*_debug.png`), `--verbose`
(log detail), `--delay`/`--idle`/`--next-timeout` (timing).

## Menghentikan Bot

- **Ctrl+M** atau **F8** — berlaku di jendela mana pun (via `stop_hotkey.py`)
- **Ctrl+C** di console
- Geser mouse ke **pojok kiri atas layar** (pyautogui failsafe)

## Catatan Penting

- **Jangan geser/scroll halaman** saat bot berjalan — semua koordinat berbasis screenshot.
- Pastikan jendela game tidak tertutup jendela lain dan seluruh area game terlihat.
- File cache/runtime (`anipeek_cache/`, `*_log.txt`, `*_debug.png`, `*_cache.json`)
  dibuat otomatis dan sudah di-`.gitignore`.
- Bot dibuat untuk pembelajaran otomasi; penggunaan di game online adalah tanggung jawabmu.
