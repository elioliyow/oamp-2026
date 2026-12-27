# Panduan Multi-Station Host Mode (Central Biometric Host)

Arsitektur:

```
 PC 1  (Central Biometric Host + Station 1)              PC 2  (Station 2)
 ┌──────────────────────────────────────────┐   LAN     ┌───────────────────────────────┐
 │ F455 #1 ─USB─ OAMP (UI Station 1)        │  HTTPS    │ F455 #2 ─USB─ OAMP (client)   │
 │   FaceService (SATU instance, SATU lock) │◄──────────│  ekstraksi faceprint lokal    │
 │   RsidHostBackend (SATU koneksi COM)     │ faceprint │  → kirim ke PC 1              │
 │   HostFaceStore  (SATU SQLite terenkripsi)│──────────►│  ← terima UID (tanpa biometrik)│
 │   API HTTPS :8443                        │           │  TIDAK ada database lokal     │
 └──────────────────────────────────────────┘           └───────────────────────────────┘
              │ identitas, UID, hasil game (tanpa faceprint)         │
              └────────────────────► Backend TABDT ◄─────────────────┘
```
Satu database biometrik di PC 1 → peserta cukup didaftarkan **sekali**, bisa dikenali di kedua kamera.
Backend TABDT tidak pernah menerima faceprint. Token Central Host **berbeda** dari `STATION_API_KEY` TABDT.

> **STATUS PENGUJIAN:** logika, TLS, autentikasi, atomisitas, dan lock sudah lulus tes otomatis dengan perangkat **tiruan**.
> **Dua F455 fisik BELUM diuji.** Jangan menganggap multi-station berhasil sebelum §10 (uji fisik) dijalankan.

## 1. Prasyarat
* Dua PC Windows, OAMP terpasang (patch Host Mode terbaru), masing-masing satu F455 via USB.
* **Kedua F455 harus memakai SDK 0.25.0 dan firmware yang sama** (4.3.0.300 di PC Anda). Klien menolak otomatis bila ukuran faceprint berbeda,
  tetapi kesamaan firmware tetap harus Anda pastikan sendiri (faceprint dari firmware berbeda bisa tidak cocok walau ukurannya sama).
* Kedua PC satu LAN privat, jam sistem akurat (sertifikat TLS memeriksa tanggal).
* **IP PC 1 tetap** (reservasi DHCP di router, atau IP statis), mis. `192.168.1.10`.
* Python 3.12/3.14 + `pip install -r requirements.txt` di kedua PC.

## 2. Sertifikat TLS (sekali, di PC 1)
```powershell
cd D:\oamp-2026-rewrite-dm
.\oamp_venv\Scripts\python.exe tools\make_central_cert.py --ip 192.168.1.10 --out certs
```
Hasil: `certs\central.crt` (publik) dan `certs\central.key` (**privat**).
* `central.key` hanya di PC 1. Jangan disalin ke PC 2, jangan di-commit.
* `central.crt` disalin ke PC 2 (mis. `D:\oamp-2026-rewrite-dm\certs\central.crt`) — ini yang membuat PC 2 percaya pada PC 1.
* Alamat di `CENTRAL_URL` harus sama dengan `--ip`/`--dns` saat membuat sertifikat. Jika IP berubah, buat ulang sertifikat dan salin lagi.

## 3. Token per stasiun (di PC 1)
Satu token unik per stasiun (≥24 karakter, tidak sama satu dengan lainnya, tidak sama dengan `STATION_API_KEY`):
```powershell
.\oamp_venv\Scripts\python.exe -c "import secrets;print(secrets.token_urlsafe(32))"
```
Jalankan sekali per stasiun.

## 4. Konfigurasi PC 1 (`.env`, role central)
```env
RSID_MODE=host
HOST_NETWORK_ROLE=central
STATION_ID=station1
RSID_PORT=COM10
HOST_FACE_DB=data/host_faceprints.db
HOST_FACE_DB_KEY=<kunci Fernet — python tools/face_admin.py gen-key>      # HANYA di PC 1
ENROLL_REQUIRE_OPERATOR=true
ENROLL_OPERATOR_PIN=123456                                                # PIN diverifikasi di PC 1

CENTRAL_BIND_HOST=0.0.0.0
CENTRAL_PORT=8443
CENTRAL_TLS_CERT=certs/central.crt
CENTRAL_TLS_KEY=certs/central.key
CENTRAL_STATION_TOKENS=station2:<TOKEN-STATION2>
CENTRAL_ALLOWED_NETWORKS=192.168.1.0/24
API_SERVER_URL=...   STATION_API_KEY=...        # untuk TABDT, seperti biasa (BEDA dari token di atas)
```
Jika standalone Host Mode Anda sudah punya database, **database itu langsung menjadi database pusat** (tidak perlu enrollment ulang di PC 1).

## 5. Konfigurasi PC 2 (`.env`, role client)
```env
RSID_MODE=host
HOST_NETWORK_ROLE=client
STATION_ID=station2
RSID_PORT=COM10                        # port F455 #2 di PC 2
CENTRAL_URL=https://192.168.1.10:8443
CENTRAL_TOKEN=<TOKEN-STATION2>
CENTRAL_CA_CERT=certs/central.crt
# JANGAN isi HOST_FACE_DB_KEY / HOST_FACE_DB — aplikasi berhenti bila HOST_FACE_DB_KEY ada di PC client.
# ENROLL_OPERATOR_PIN tidak perlu: PIN diketik petugas di dialog lalu diverifikasi PC 1.
API_SERVER_URL=...   STATION_API_KEY=...        # TABDT, sama seperti PC 1
```
**Jangan menyalin `.env` PC 1 ke PC 2** (berisi kunci enkripsi, PIN, dan semua token).

## 6. Jaringan & firewall
IP PC 1 tetap (§1). Di PC 1, PowerShell **Administrator**:
```powershell
New-NetFirewallRule -DisplayName "OAMP Central Biometric Host" -Direction Inbound -Protocol TCP `
  -LocalPort 8443 -RemoteAddress 192.168.1.0/24 -Profile Private -Action Allow
```
Jaringan harus berprofil **Private** (bukan Public). Port 8443 **jangan** di-forward di router. Aplikasi sendiri juga menolak alamat di luar
`CENTRAL_ALLOWED_NETWORKS`. Cek dari PC 2: `Test-NetConnection 192.168.1.10 -Port 8443`.

## 7. Menjalankan
1. **PC 1:** `python main.py`. Konsol harus menampilkan `Central Biometric Host aktif: https://0.0.0.0:8443`. Jika tidak ada sertifikat/token/PIN,
   aplikasi berhenti dengan pesan yang menyebut apa yang kurang (tidak diam-diam).
2. **PC 2:** `python main.py`. Titik status di panel Peserta menampilkan `● F455 host/client`. Jika merah, baca pesan di panel status
   (Central tak terjangkau, sertifikat tidak dipercaya, token salah, SDK tidak kompatibel).
3. Urutan: PC 1 harus hidup lebih dulu. Bila PC 1 mati, PC 2 menampilkan error — **tidak ada fallback ke database lokal**.

## 8. Enrollment
* **Dari Station 1 (PC 1):** alur biasa (cari nama → persetujuan + PIN → Scan Wajah). Tersimpan langsung di SQLite pusat.
* **Dari Station 2 (PC 2):** alur UI sama. PC 2 mengambil **probe** (`extract_faceprints_for_auth`) dan **faceprint enrollment**
  (`extract_faceprints_for_enroll`), mengirim keduanya dalam **satu request** beserta PIN. PC 1 memeriksa PIN, skema SDK, UID ganda, dan
  wajah ganda, lalu menyimpan dalam satu transaksi di bawah satu lock. Faceprint lama (daftar ulang) baru diganti setelah yang baru tersimpan.
* Bila koneksi putus saat enrollment, PC 2 mencoba ulang dengan `request_id` yang sama; PC 1 tidak menyimpan dobel.

## 9. Autentikasi & penghapusan
* **Autentikasi:** peserta menghadap F455 mana pun (siaga otomatis atau tombol Scan Wajah). PC 2 mengekstrak lokal dan mengirim scan;
  PC 1 mencocokkan dengan `match_faceprints` SDK dan membalas **UID saja** (tanpa data biometrik). Adaptive update disimpan oleh PC 1.
* **Hapus wajah:** tombol *Hapus data wajah* → PIN petugas → PC 1 menghapus. Profil peserta di TABDT tidak dihapus.
* Admin: `python tools\face_admin.py status|list|delete|backup|verify` (di PC 1 tutup OAMP dulu; di PC 2 hanya `status|list|delete`).

## 10. Uji fisik dua F455 (WAJIB sebelum dianggap berhasil)
| # | Uji | Cara | Lulus bila |
|---|---|---|---|
| 1 | Enroll PC 1 → auth PC 2 | Daftarkan peserta A di PC 1; di PC 2 `python tools\central_selftest.py` | `recognized uid=<A>` |
| 2 | Enroll PC 2 → auth PC 1 | Di PC 2 `central_selftest.py --enroll-keep`; di PC 1 aplikasi → Scan Wajah | dikenali `SELFTEST-station2` (lalu `face_admin delete`) |
| 3 | Dua F455 kompatibel | Jalankan #1 dan #2 dengan orang yang sama | tidak ada "tidak kompatibel", skor/pengenalan konsisten |
| 4 | Wajah tak dikenal | Orang belum terdaftar scan di kedua PC | `unknown`, database tidak berubah |
| 5 | Wajah duplikat | Orang terdaftar mendaftar lagi dengan UID lain | ditolak `duplicate_face` |
| 6 | UID duplikat | Daftar UID yang sudah ada tanpa "Daftar Ulang" | ditolak `duplicate_uid` |
| 7 | Adaptive update | Scan berulang; `face_admin list` (OAMP PC 1 ditutup) | kolom versi bertambah bila SDK meminta |
| 8 | Hapus dari PC 2 | Hapus peserta dari UI PC 2 dengan PIN | PC 1 & PC 2 tidak mengenali lagi |
| 9 | Dua scan bersamaan | Orang berbeda scan di PC 1 dan PC 2 hampir bersamaan | keduanya selesai tanpa error/crash |
| 10 | Central offline | Matikan OAMP PC 1 lalu scan di PC 2 | pesan "Central Biometric Host … tidak dapat dihubungi", tidak ada login |
| 11 | Restart | Restart OAMP PC 1 | peserta tetap dikenali (SQLite pulih) |
| 12 | Device Mode & standalone | Ubah `.env` ke `device` / `standalone` | berfungsi seperti sebelumnya |
Catat hasil tiap baris; jangan menyatakan multi-station berhasil bila ada yang belum dijalankan.

## 11. Troubleshooting
| Gejala (panel status PC 2) | Penyebab & tindakan |
|---|---|
| `Central Host tidak dapat dihubungi` | PC 1 mati/OAMP belum jalan, IP/port salah, firewall (§6). `Test-NetConnection` |
| `Sertifikat Central Host tidak dipercaya` | `CENTRAL_CA_CERT` bukan `central.crt` PC 1 yang sekarang, atau IP di `CENTRAL_URL` ≠ SAN. Buat ulang & salin sertifikat |
| `Autentikasi gagal` (401) | `STATION_ID`/`CENTRAL_TOKEN` salah, atau stasiun belum ada di `CENTRAL_STATION_TOKENS` PC 1 |
| `Alamat tidak diizinkan` (403) | IP PC 2 di luar `CENTRAL_ALLOWED_NETWORKS` |
| `Terlalu banyak percobaan gagal` (429) | 10 autentikasi gagal dari satu IP; tunggu 1 menit |
| `Central Host sedang dipakai` (503) | PC 1 sedang scan/mendaftar; coba lagi. Perbesar `CENTRAL_LOCK_WAIT` bila sering |
| `F455 Central Host belum terhubung` | F455 PC 1 lepas/`RSID_PORT` PC 1 salah (matcher SDK memakai koneksi F455 PC 1) |
| `SDK/firmware … tidak kompatibel` | Versi SDK/firmware kedua F455 berbeda → samakan |
| `PIN petugas salah` / `Terlalu banyak PIN salah` | PIN diverifikasi di PC 1; 5 salah = terkunci 1 menit |
| `PIN petugas belum diatur di Central Host` | Isi `ENROLL_OPERATOR_PIN` di `.env` PC 1 |
| Aplikasi PC 2 berhenti saat start | `HOST_FACE_DB_KEY` ada di `.env` PC 2 → hapus |
| PC 1 berhenti saat start | Pesan menyebut yang kurang: sertifikat, token, atau `HOST_FACE_DB_KEY` |

## 12. Backup & pemulihan database (PC 1)
* Backup konsisten (boleh saat aplikasi jalan): `python tools\face_admin.py backup D:\backup\host_faceprints.db` — tetap terenkripsi.
* Cadangkan **`HOST_FACE_DB_KEY` terpisah** dari file database (mis. manajer kata sandi). Tanpa kunci, backup tidak berguna.
* Periksa integritas: `python tools\face_admin.py verify` (OAMP ditutup).
* Pulihkan: tutup OAMP → salin backup ke `data\host_faceprints.db` (hapus `host_faceprints.db-wal`/`-shm` lama) → `face_admin verify` → jalankan OAMP.
* Kunci salah → pesan `HOST_FACE_DB_KEY tidak cocok`; pasang kunci yang benar, jangan membuat database baru di atas file lama.
* Database rusak → aplikasi tidak menimpa; pulihkan dari backup. Peserta bisa didaftarkan ulang bila tidak ada backup.

## 13. Keterbatasan yang diketahui
* Matching SDK serial: satu `match_faceprints` per peserta terdaftar, di bawah satu lock; ukur latensi pada jumlah peserta nyata.
* Pencocokan memakai koneksi F455 PC 1 → PC 2 tidak bisa mencocokkan bila F455 PC 1 terlepas.
* Sertifikat self-signed harus disalin manual dan diperbarui sebelum kedaluwarsa (default 825 hari).
* Cache `request_id` ada di RAM PC 1 (15 menit); setelah restart, pengulangan enrollment diterima bila isinya identik dengan yang sudah tersimpan.
