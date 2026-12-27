# Kontrak backend TABDT untuk fitur Face Recognition

Diverifikasi terhadap `TABDT-main/oamp-backend` (route.go, participant.go, model.go).

## Temuan pada backend yang ada
| Kebutuhan | Kondisi backend | Tindakan |
|---|---|---|
| Cari nama | `GET /participants` mengembalikan SEMUA peserta (+skor, tanpa filter nama, tanpa limit); `GET /participants/lookup/:nickname` hanya 1 hasil persis | **Ditambah** `GET /api/v1/participants/search?q=&limit=` |
| Ambil peserta by UID | `GET /api/v1/participants/uid/:uid` sudah ada (tanpa nama sekolah) | dipakai; **ditambah** field aditif `school_name` (hanya peserta bersekolah) di `game.go` |
| Buat peserta umum | `POST /participants` tanpa login mewajibkan `uid` dan `grade` dari klien; UID otomatis hanya untuk guru/admin berisi sekolah | **Ditambah** `POST /api/v1/participants/guest` (UID dibuat backend) |
| Kirim hasil, room, turnamen | sudah ada | tidak diubah |

## Endpoint baru (file: `internal/controller/participant_search.go`)
- `GET /api/v1/participants/search?q=<2–50 huruf>&limit=<1–20, default 8>` → `data: [{uid,name,age,grade,gender,school_name}]`.
  Substring, tidak peka huruf besar/kecil, wildcard `%`/`_` di-escape, awalan didahulukan. Tanpa data kesehatan/skor/AI.
- `POST /api/v1/participants/guest` `{name, age, gender?}` → `201`, `data` = participant. UID = `<nama-bersih><nomor>`
  (`budisantoso1`), `grade` = env `GUEST_GRADE` (default `Kelas Lainnya`), tanpa sekolah. `uid`/`grade` dari klien diabaikan.
  `gender` hanya `male|female` (sesuai model); desktop mengirim kosong untuk pilihan lain.
- Keduanya dilindungi `X-Station-Key` bila `STATION_API_KEY` diset (`internal/middleware/stationkey.go`);
  kosong = tanpa pengecekan (sama seperti `CLOUD_API_KEY`). **Isi di produksi**: endpoint search membuka daftar nama anak.

## Catatan privasi
Search publik tanpa key = siapa pun yang bisa menjangkau server dapat menebak nama siswa. Isi `STATION_API_KEY`,
batasi jaringan stasiun, dan pertimbangkan membatasi hasil per sekolah/batch event.
