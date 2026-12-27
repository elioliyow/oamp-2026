"""
tools/face_admin.py — administrasi data wajah (petugas). Mengikuti RSID_MODE di .env.

    python tools/face_admin.py status          # mode, perangkat, database lokal, konsistensi
    python tools/face_admin.py list            # UID terdaftar (tanpa data biometrik)
    python tools/face_admin.py delete <UID>    # hapus wajah peserta (profil di backend TIDAK dihapus)
    python tools/face_admin.py delete-all --yes
    python tools/face_admin.py verify          # Host Mode: dekripsi & validasi semua baris database
    python tools/face_admin.py backup [tujuan] # Host Mode: salinan konsisten host_faceprints.db (tetap terenkripsi)
    python tools/face_admin.py gen-key         # buat kunci Fernet untuk HOST_FACE_DB_KEY

Device Mode : database lokal = data/faces_db.json (tautan UID ↔ device_user_id);
              faceprint ada di memori internal F455.
Host Mode   : database = data/host_faceprints.db (SQLite, biometrik terenkripsi).
Tool ini tidak pernah mencetak faceprint.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main(argv):
    if not argv:
        sys.exit(__doc__)
    cmd = argv[0]

    if cmd == "gen-key":
        from core.host_face_store import generate_key
        print(generate_key())
        print("\nTulis di .env:  HOST_FACE_DB_KEY=<kunci di atas>\n"
              "Simpan salinan kunci di tempat aman — tanpa kunci, data wajah Host Mode tidak bisa dibaca.",
              file=sys.stderr)
        return

    import config
    from core.face_service import FaceService
    svc = FaceService()
    mode = "host" if svc.host else "device"
    if svc.role == "client":                      # PC 2: tidak ada database lokal — semuanya via Central Host
        return _client_admin(svc, cmd, argv)
    if svc.role == "central" and cmd in ("delete", "delete-all", "verify"):
        print("PERINGATAN: Central Host sebaiknya tidak diubah saat aplikasi OAMP PC 1 sedang berjalan "
              "(database SQLite & port COM dipakai aplikasi). Tutup OAMP dulu.", file=sys.stderr)

    if cmd == "status":
        db = config.HOST_FACE_DB if svc.host else config.DEVICE_FACE_DB
        print(f"Mode           : {mode}   (RSID_MODE di .env; ganti lalu restart)")
        print(f"Backend        : {config.FACE_BACKEND}   port={config.RSID_PORT or '-'}")
        print(f"Database lokal : {db}   ada={Path(db).exists()}   terenkripsi={bool(getattr(svc.db, 'encrypted', getattr(svc.db, '_fernet', None)))}")
        print(f"Peserta terdaftar (lokal): {svc.db.count()}")
        try:
            svc.ensure_connected()
            print("F455           : terhubung")
            if not svc.host:
                dev_ids = set(svc.backend.query_users())
                local_ids = {r["device_user_id"] for r in svc.db.all()}
                print(f"Pengguna di memori F455: {len(dev_ids)}")
                for x in sorted(local_ids - dev_ids):
                    print(f"  ! tautan lokal tanpa wajah di F455: {x}")
                for x in sorted(dev_ids - local_ids):
                    print(f"  ! wajah di F455 tanpa tautan lokal : {x}")
            else:
                ok, bad = svc.db.verify_all()
                print(f"Verifikasi database: {ok} baris OK, {len(bad)} rusak {bad if bad else ''}")
        except Exception as e:
            print(f"F455           : TIDAK terhubung — {e}")
        svc.close()
    elif cmd == "list":
        for r in svc.db.all():
            extra = f"tipe={r.get('faceprints_type')} v{r.get('faceprint_version')}" if svc.host \
                else f"device_id={r['device_user_id']}"
            print(f"{r['uid']:<16} {r['source']:<8} {extra:<28} "
                  f"persetujuan={r['consent'].get('subject')} v{r['consent'].get('version')}")
        print(f"total: {svc.db.count()}")
    elif cmd == "delete" and len(argv) == 2:
        ok, msg = svc.delete(argv[1])
        print(msg)
        svc.close()
        sys.exit(0 if ok else 1)
    elif cmd == "delete-all" and "--yes" in argv:
        if not svc.host:
            svc.ensure_connected()
            svc.backend.remove_all()
        svc.db.clear()
        print("semua data wajah dihapus (mode %s)" % mode)
        svc.close()
    elif cmd == "backup":
        if not svc.host:
            sys.exit("backup hanya untuk Host Mode (Device Mode: salin data/faces_db.json; wajah ada di F455).")
        import sqlite3, time as _t
        dest = Path(argv[1]) if len(argv) > 1 else Path(config.HOST_FACE_DB).with_name(
            f"host_faceprints-{_t.strftime('%Y%m%d-%H%M%S')}.db")
        src = sqlite3.connect(config.HOST_FACE_DB)
        dst = sqlite3.connect(dest)
        with dst:
            src.backup(dst)                      # API backup SQLite: konsisten walau database sedang dipakai
        src.close(); dst.close()
        print(f"Backup: {dest}\nTetap terenkripsi — simpan HOST_FACE_DB_KEY terpisah di tempat aman.")
    elif cmd == "verify":
        if not svc.host:
            sys.exit("verify hanya untuk Host Mode (Device Mode: gunakan 'status').")
        ok, bad = svc.db.verify_all()
        print(f"{ok} OK, {len(bad)} rusak {bad}")
        sys.exit(1 if bad else 0)
    else:
        sys.exit(__doc__)


def _client_admin(svc, cmd, argv):
    import config
    print(f"Mode : host / role=client   stasiun={svc.station_id}   pusat={config.CENTRAL_URL or '(CENTRAL_URL kosong)'}")
    try:
        svc.ensure_connected()
        print("F455 lokal     : terhubung\nCentral Host   : terhubung & kompatibel")
    except Exception as e:
        print(f"TIDAK siap: {e}")
        if cmd == "status":
            return
    if cmd == "status":
        svc.db.refresh()
        print(f"Peserta terdaftar di pusat: {svc.db.count()}   (PC ini tidak menyimpan database biometrik)")
    elif cmd == "list":
        svc.db.refresh()
        for r in svc.db.all():
            print(r["uid"])
        print(f"total: {svc.db.count()}")
    elif cmd == "delete" and len(argv) == 2:
        import getpass
        ok, msg = svc.delete(argv[1], operator_pin=getpass.getpass("PIN petugas: "))
        print(msg)
        sys.exit(0 if ok else 1)
    else:
        sys.exit("Di PC client hanya: status, list, delete <UID>")
    svc.close()


main(sys.argv[1:])
