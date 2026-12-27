"""
tools/central_selftest.py — uji stasiun CLIENT (PC 2) terhadap Central Host (PC 1) dengan F455 ASLI.

Jalankan di PC 2 (HOST_NETWORK_ROLE=client). Central Host (PC 1) harus sedang berjalan.

    python tools/central_selftest.py            # cek koneksi, kompatibilitas, dan pengenalan wajah
    python tools/central_selftest.py --enroll   # + daftarkan UID uji, kenali lagi, lalu hapus (butuh PIN petugas)

Untuk bukti LINTAS stasiun (dua F455):
  A. PC 2 --enroll-keep → di PC 1 hadapkan wajah yang sama ke F455 PC 1 (aplikasi OAMP: Scan Wajah) → harus dikenali "SELFTEST-<stasiun>"
  B. kebalikannya: daftarkan di PC 1 lewat aplikasi, lalu jalankan skrip tanpa opsi di PC 2 → harus 'recognized'.
Skrip tidak mencetak faceprint dan tidak membuat database lokal.
"""
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from core.face_service import FaceService


def step(ok, name, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        raise SystemExit(1)


def main():
    if config.HOST_NETWORK_ROLE != "client":
        sys.exit("Skrip ini untuk PC 2: set HOST_NETWORK_ROLE=client di .env")
    svc = FaceService()
    try:
        svc.ensure_connected()
        step(True, "F455 lokal terhubung + Central Host terjangkau + SDK kompatibel")
    except Exception as e:
        step(False, "koneksi", str(e))
    print("\n>>> Hadapkan wajah ke F455 PC ini …")
    o = svc.authenticate()
    step(o.kind in ("recognized", "unknown"), f"scan + matching di pusat → {o.kind}" + (f" uid={o.uid}" if o.uid else ""),
         o.message)
    uid = f"SELFTEST-{svc.station_id}"
    if "--enroll" in sys.argv or "--enroll-keep" in sys.argv:
        pin = getpass.getpass("PIN petugas (diverifikasi PC 1): ")
        print("\n>>> Hadapkan wajah untuk ENROLL (dan jangan bergerak) …")
        r = svc.enroll(uid, source="guest", consent={"version": "selftest", "subject": "self"},
                       replace=True, operator_pin=pin)
        step(r.kind == "ok", f"enroll {uid} di pusat → {r.kind}", r.message)
        o2 = svc.authenticate()
        step(o2.kind == "recognized" and o2.uid == uid, f"kenali lagi → {o2.kind} uid={o2.uid}")
        if "--enroll-keep" in sys.argv:
            print(f"\nDIBIARKAN: {uid}. Uji di PC 1, lalu hapus:  python tools/face_admin.py delete {uid}")
        else:
            ok, msg = svc.delete(uid, operator_pin=pin)
            step(ok, f"hapus {uid}", msg)
    svc.close()
    print("\nSELESAI. Ini bukti satu stasiun client; bukti lintas stasiun butuh langkah A/B di docstring.")


main()
