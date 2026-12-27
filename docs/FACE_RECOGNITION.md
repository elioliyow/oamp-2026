# Face Recognition OAMP — Device Mode & Host Mode

Face recognition = **salah satu cara memilih peserta** di panel *Peserta* pada tampilan utama OAMP.
Tidak ada halaman login/standby terpisah dan tidak ada popup yang menutupi layar.

## 1. Alur di tampilan utama
| Situasi | Yang terjadi |
|---|---|
| Aplikasi dibuka | Tampilan utama OAMP seperti biasa. Panel Peserta: kolom cari nama + tombol **Scan Wajah** + status `● F455 <mode>` |
| Peserta terdaftar menghadap F455 | Siaga (`FACE_IDLE=true`) mengenali otomatis → nama terisi, sapaan suara, (Latihan) langsung mulai. Atau tekan **Scan Wajah** |
| Wajah tidak dikenal | Hanya pesan di panel (+suara). Tidak membuat peserta baru, tidak ada dialog |
| Siswa pertama kali | Ketik nama → pilih (nama sama tampil sebagai beberapa baris, dibedakan UID/kelas/sekolah) → dialog persetujuan (+PIN petugas) → **Scan Wajah** |
| Peserta umum | `+ Peserta Umum / Belum Terdaftar` → isi nama/usia/gender (male/female) → persetujuan → peserta dibuat di backend (UID dari backend) → **Scan Wajah** |
| Setelah game | Kembali ke tampilan utama seperti sebelumnya |

Pemindaian tampil **inline** di panel Peserta (petunjuk + progress + Batal). Dialog hanya untuk persetujuan, PIN petugas, dan konfirmasi.
Live preview F455: **tidak diimplementasikan** — binding `rsid_py` 0.25.0 tidak memiliki API preview (hanya `on_faces` berisi kotak wajah, tanpa gambar), dan membuka kamera F455 lewat OpenCV berisiko bentrok dengan kamera permainan.

## 2. Arsitektur
```
UI (input_screen.py)  ──►  FaceService (core/face_service.py)   ← antarmuka SAMA untuk kedua mode
                              │
        RSID_MODE=device ─────┼───── RSID_MODE=host
   RealSenseBackend           │     RsidHostBackend (core/rsid_host.py, mewarisi koneksi RealSenseBackend)
   FaceDatabase (JSON)        │     HostFaceStore  (core/host_face_store.py, SQLite + Fernet)
```
**Device Mode** — enroll(`user_id`) & authenticate() dijalankan F455; faceprint tinggal di memori internal F455.
Python menerima `device_user_id`, lalu `faces_db.json` memetakannya ke UID. Faceprint tidak ada di PC / backend.

**Host Mode** — `extract_faceprints_for_enroll()` → objek `Faceprints` diserialisasi (bilangan bulat saja) → dienkripsi Fernet → SQLite.
Autentikasi: `extract_faceprints_for_auth()` → `match_faceprints(baru, tersimpan, hasil_update)` untuk tiap baris → UID.
Bila SDK menandai `should_update`, faceprint hasil update disimpan. Cocok ke >1 UID → ditolak (tidak menebak).

Kedua mode menghasilkan **UID backend yang sama** → `submit_results(uid, payload)` → `POST /api/v1/game/submit` tidak berubah.
Faceprint tidak pernah masuk payload, log, maupun backend/Hostinger.

## 3. Struktur database
**Device — `data/faces_db.json`** (tanpa biometrik)
```json
{"version":1,"records":{"210":{"uid":"210","device_user_id":"210","source":"student",
  "enrolled_at":1797601647,"consent":{"version":"1.0","at":..,"subject":"guardian","guardian_name":"..","minor":true,"checks":["age_check","operator_pin"]},
  "profile":{}}}}
```
**Host — `data/host_faceprints.db`** (SQLite)
| Tabel | Kolom |
|---|---|
| `schema_info` | `key`, `value` — versi skema + token uji kunci (salah kunci terdeteksi saat dibuka) |
| `faceprints` | `uid` PK · `faceprints_type` (`RGB`/`W10`) · `version` · `source` · `enrolled_at` · `updated_at` · `faceprint_enc` (Fernet) · `meta_enc` (Fernet: persetujuan + profil) |

Hanya UID, tipe, versi, sumber, dan waktu yang terbaca polos. Biometrik & data pribadi terenkripsi.

## 4. Konfigurasi `.env`
Device Mode:
```env
RSID_MODE=device
RSID_PORT=COM10
DEVICE_FACE_DB=data/faces_db.json
ENROLL_OPERATOR_PIN=123456
```
Host Mode:
```env
RSID_MODE=host
RSID_PORT=COM10
HOST_FACE_DB=data/host_faceprints.db
HOST_FACE_DB_KEY=<hasil: python tools/face_admin.py gen-key>
ENROLL_OPERATOR_PIN=123456
```
Aturan: default `device`; nilai selain `device`/`host` menghentikan aplikasi; tidak ada fallback diam-diam; berlaku setelah restart;
Host tanpa `HOST_FACE_DB_KEY` → berhenti dengan pesan. **Cadangkan `HOST_FACE_DB_KEY`** — tanpanya data Host Mode tak terbaca.
**Penting:** `ENROLL_REQUIRE_OPERATOR=true` (default) → pendaftaran & penghapusan wajah hanya dengan `ENROLL_OPERATOR_PIN`.
PIN kosong = pendaftaran terkunci (pesan jelas di dialog). Set `ENROLL_REQUIRE_OPERATOR=false` hanya bila Anda sadar risikonya.

## 5. Instalasi
1. Hentikan aplikasi. Jalankan `python apply_patch.py <folder proyek>` (membackup dulu ke `_backup_before_host_patch/<waktu>/`; tidak menyentuh `.env`, `data/`, `results/`, `MODEL`, `FILES`, `AUDIO`, `rsid*`).
2. Tambahkan baris `.env` yang dilaporkan skrip (atau `--append-env`). Isi `ENROLL_OPERATOR_PIN`.
3. Host Mode saja: `python tools/face_admin.py gen-key` → salin ke `HOST_FACE_DB_KEY`.
4. `pip install -r requirements.txt` (butuh `cryptography`, `pywin32`).
5. Backend TABDT: terapkan `tabdt-backend-face-patch.zip`, set `STATION_API_KEY` (sama di desktop), deploy.
6. `python main.py`.

## 6. Pemakaian sehari-hari
Peserta terdaftar: berdiri di depan F455 (atau tekan Scan Wajah) → langsung masuk. Peserta baru: lihat tabel §1 (petugas mengetik PIN).
Salah orang / pergantian pemain: tombol **Ganti** (siaga jeda 6 dtk agar orang sebelumnya tidak langsung masuk lagi).
Hapus wajah: pilih peserta → **Hapus data wajah** → PIN petugas. Profil peserta di backend **tidak** ikut terhapus. Daftar ulang: pilih peserta terdaftar → *Daftar Ulang*.

## 7. Mengganti mode
Edit `RSID_MODE` di `.env` → restart. Enrollment tidak berpindah antar mode: peserta yang terdaftar di Device Mode
harus didaftarkan ulang di Host Mode (dan sebaliknya); data mode sebelumnya tetap utuh.

## 8. Memeriksa data
| Yang diperiksa | Cara |
|---|---|
| Ringkasan semua (mode, F455, DB lokal, konsistensi) | `python tools/face_admin.py status` |
| Database lokal (tanpa biometrik) | `python tools/face_admin.py list` · Device: buka `data/faces_db.json` · Host: `sqlite3 data/host_faceprints.db "select uid,faceprints_type,version,source,datetime(enrolled_at,'unixepoch') from faceprints"` |
| Integritas Host DB | `python tools/face_admin.py verify` |
| Database F455 (Device Mode) | `face_admin status` — membandingkan `query_user_ids()` F455 dengan tautan lokal (menandai yatim/menggantung) |
| Hasil pertandingan | Backend: tabel `game_results`/`game_sessions` (leaderboard) via `POST /api/v1/game/submit`; lokal bila server mati: folder `results/*.json` (`training_*.json` untuk latihan tanpa UID) |

## 9. Pengujian
**A. Tes otomatis — perangkat TIRUAN (mock), 110 tes lulus di Linux/xvfb**: store SQLite (enkripsi, restart, salah kunci, adaptive update, hapus),
service Host & Device, adapter terhadap modul `rsid_py` palsu berbentuk API 0.25.0, pemilihan mode `.env`, alur GUI (Device, Host, siaga),
PIN petugas, persetujuan sebelum pembuatan tamu, gender male/female, pemindaian inline tanpa popup, nama kembar per UID.
**B. Build/sintaks** — semua file Python ter-kompilasi; Go hanya diperiksa `gofmt` (modul tidak dapat diunduh di lingkungan kerja → **Go belum dikompilasi & tes Go belum dijalankan**).
**C. F455 fisik — BELUM dilakukan oleh pengembang patch ini.** Device Mode: adapter koneksi/enroll/authenticate adalah kode milik Anda yang sudah berjalan
(bukti: enrollment di `faces_db.json`); perubahan saya padanya hanya penambahan nama status (`Spoof`, `MaskDetectedInHighSecurity`) dan izin `mode=host` pada `connect()`.
Host Mode: jalankan `python tools/host_selftest.py` di PC F455 — hasilnya bukti.

## 10. Keterbatasan yang butuh uji fisik
* Struktur API Host Mode kini terverifikasi dari keluaran `tools/host_inspect.py` di binding Anda: scan mentah = `ExtractedFaceprintsElement` (features[259], features_type, flags, version); yang disimpan = `Faceprints`; `match_faceprints(scan, tersimpan, update)`.
* **ASUMSI tersisa:** cara mengubah scan → `Faceprints` saat enrollment (features disalin ke 3 descriptor, reserved=0). Dibuktikan oleh `tools/host_selftest.py` langkah 5 (wajah sama harus cocok).
* Perilaku `should_update`/hasil update `match_faceprints` (updated diinisialisasi sebagai salinan faceprint tersimpan) belum teruji.
* Waktu pencocokan Host Mode linear terhadap jumlah peserta terdaftar (satu `match_faceprints` per baris) — ukur pada jumlah peserta nyata.
* Build Python 3.12 (`rsid_py.cp312-win_amd64.pyd`) tidak ada di ZIP; kode memakai nama modul `rsid_py` yang sama untuk 3.12/3.14 (belum diuji di 3.12).
* Tantangan usia = pengamanan ringan; kebijakan persetujuan anak harus ditetapkan penyelenggara. `faces_db.json` Device Mode tidak berisi biometrik; file `.db` Host Mode + kunci harus diperlakukan sebagai data pribadi anak.
* Siaga membuka F455 terus-menerus selama layar utama aktif; matikan dengan `FACE_IDLE=false` bila tidak diinginkan.
