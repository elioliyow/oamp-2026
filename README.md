# OAMP Desktop

OAMP Desktop adalah aplikasi tes Block Design Test (BDT). Peserta menyusun pola dari balok, sementara aplikasi menggunakan kamera dan model visi komputer untuk mendeteksi susunan, mengukur waktu, dan mencatat hasil.

Aplikasi dapat digunakan untuk latihan mandiri maupun sesi kompetisi yang terhubung ke backend. Input tombol ESP32 tersedia sebagai opsi tambahan.

## Menjalankan aplikasi

Persiapan awal di Windows, dari folder proyek:

```powershell
py -m venv oamp_venv
.\oamp_venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Lalu jalankan:

```powershell
python main.py
```

`run.bat` juga dapat digunakan untuk mengaktifkan virtual environment dan membuka aplikasi.

Aplikasi memerlukan webcam serta aset proyek yang ada di folder `MODEL/`, `FILES/`, dan `AUDIO/`. Pada awal proses, model deteksi dimuat sebelum layar aplikasi dibuka, jadi startup pertama dapat memerlukan waktu.

## Pengaturan

Pengaturan lokal berada di `.env`. Gunakan `.env.example` sebagai titik awal; beberapa pengaturan yang umum:

- `API_SERVER_URL`: alamat backend. Kosongkan untuk menggunakan aplikasi tanpa koneksi backend.
- `PC_MODE`: mode awal, `training` atau `competition`.
- `CAMERA_INDEX`: memilih webcam jika perangkat memiliki lebih dari satu kamera.
- `BUTTON_MODE=true`: mengaktifkan input tombol ESP32.
- `MODEL_BANTAL=true`: memilih model bantal; nilai default menggunakan model deteksi tangan.
- `MAX_LEVEL`: jumlah level, dari 1 sampai 8.

Pengaturan kamera dan opsi lainnya dapat dilihat di `.env.example`. File `.env` berisi konfigurasi lokal; jangan masukkan ke Git.

## Audio

Audio game memakai file WAV di `AUDIO/` untuk utterance dan efek tertentu. Transisi level menggabungkan ucapan jawaban benar dan ucapan level berikutnya sebelum diputar agar keduanya terdengar berurutan. `generate_audio.py` hanya diperlukan bila ingin membuat ulang suara dengan ElevenLabs; atur `ELEVENLABS_API_KEY` di `.env` sebelum menjalankannya. Jangan menyimpan API key di source code atau commit ke Git.

`generate_bgm_preview.py` membuat file preview BGM secara terpisah dan tidak otomatis diputar oleh aplikasi.

## Struktur proyek

- `main.py`: titik masuk aplikasi dan inisialisasi model.
- `ui/`: layar persetujuan, input peserta, room, dan permainan.
- `core/`: logika permainan, kamera, deteksi, audio, dan pembacaan serial.
- `api/`: komunikasi dengan backend, termasuk room, duel, dan turnamen.
- `MODEL/`, `FILES/`, `AUDIO/`: model dan aset yang digunakan aplikasi.
- `results/`: penyimpanan hasil lokal atau cadangan.

Jangan memindahkan atau mengganti nama aset di folder `MODEL/`, `FILES/`, atau `AUDIO/` tanpa memperbarui referensi di kode.


## Face Recognition (Intel RealSense ID F455) — Device Mode & Host Mode

Face recognition adalah salah satu cara memilih peserta di **panel Peserta** pada tampilan utama
(tombol **Scan Wajah**, plus siaga otomatis). Tidak ada halaman login/standby terpisah.

- Mode dipilih di `.env`: `RSID_MODE=device` (default) atau `host`; restart untuk mengganti.
  Database tiap mode terpisah (`data/faces_db.json` vs `data/host_faceprints.db`).
- Panduan lengkap: **docs/FACE_RECOGNITION.md** · kontrak backend: docs/BACKEND_CONTRACT.md
- Admin: `python tools/face_admin.py status|list|delete|verify|gen-key`
- Uji F455 fisik Host Mode: `python tools/host_selftest.py`
- Tes otomatis (perangkat tiruan): `python -m unittest discover -s tests` (Linux: `xvfb-run -a ...`)
- **Multi-station (dua PC, satu database biometrik pusat):** `HOST_NETWORK_ROLE=standalone|central|client` — panduan
  lengkap (TLS, token, firewall, uji fisik, backup) di **docs/MULTI_STATION_HOST_GUIDE.md**.
