"""
tools/host_selftest.py — uji Host Mode di PERANGKAT F455 ASLI (butuh orang di depan kamera).

    set RSID_MODE=host     (tidak wajib; skrip memaksa Host Mode sendiri)
    python tools/host_selftest.py

Yang diuji, berurutan (PASS/FAIL tiap langkah; tidak menyentuh database asli — memakai file sementara):
  1. import rsid_py & koneksi
  2. API Host Mode tersedia + signature yang dibaca dari binding
  3. extract_faceprints_for_enroll  → faceprint (diserialisasi, tidak dicetak)
  4. simpan terenkripsi ke SQLite sementara, baca ulang, pulihkan jadi objek rsid_py.Faceprints
  5. extract_faceprints_for_auth    → match_faceprints terhadap data yang dipulihkan (harus cocok)
  6. (opsional) orang LAIN menghadap kamera → match_faceprints (harus TIDAK cocok)
Hasil langkah 3–6 adalah bukti Host Mode berfungsi pada perangkat Anda. Kirim output skrip ini
jika ada FAIL.
"""
import sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from core.face_service_errors import FaceDeviceError


def step(name, fn):
    try:
        res = fn()
        print(f"[PASS] {name}")
        return res
    except Exception as e:
        print(f"[FAIL] {name}: {e}")
        raise SystemExit(1)


def main():
    from core.rsid_host import RsidHostBackend, parse_signature
    from core.host_face_store import HostFaceStore, generate_key
    be = RsidHostBackend(config.RSID_PORT, config.RSID_DLL_DIR, mode="host")
    step("1. import rsid_py + connect (%s)" % (config.RSID_PORT or "RSID_PORT kosong"), be.connect)

    def sigs():
        for n in ("extract_faceprints_for_enroll", "extract_faceprints_for_auth", "match_faceprints"):
            fn = getattr(be._dev, n)
            print(f"        {n}: {(fn.__doc__ or '(tanpa docstring)').strip().splitlines()[0]}")
            if n != "match_faceprints":
                print(f"          parameter terbaca: {parse_signature(fn)}")
    step("2. API Host Mode + signature", sigs)

    hints = []
    print("\n>>> Hadapkan wajah ke F455 untuk ENROLL …")
    st, fp = be.extract(True, hints.append, 30)
    step("3. extract_faceprints_for_enroll → status=%s" % st, lambda: None if st == "ok" else (_ for _ in ()).throw(FaceDeviceError(f"status {st}")))
    print(f"        tipe={fp['features_type']['name']} version={fp['version']} "
          f"panjang descriptor={len(fp['enroll_descriptor'])}/{len(fp['adaptive_descriptor_nomask'])}/{len(fp['adaptive_descriptor_withmask'])}")

    d = Path(tempfile.mkdtemp()); key = generate_key()
    def roundtrip():
        s = HostFaceStore(d / "selftest.db", key); s.add("SELFTEST", source="guest", consent={}, faceprint=fp)
        back = HostFaceStore(d / "selftest.db", key).with_faceprints()[0]["faceprint"]
        assert back == fp, "faceprint hasil baca berbeda dari yang disimpan"
        return back
    stored = step("4. simpan terenkripsi → baca ulang → identik", roundtrip)

    print("\n>>> Hadapkan wajah YANG SAMA untuk AUTH …")
    st, probe = be.extract(False, hints.append, 30)
    step("5a. extract_faceprints_for_auth → status=%s" % st, lambda: None if st == "ok" else (_ for _ in ()).throw(FaceDeviceError(f"status {st}")))
    ok, upd = be.match(probe, stored)
    step(f"5b. match_faceprints orang sama → cocok={ok} skor={be.last_match_score} update={'ya' if upd else 'tidak'}",
         lambda: None if ok else (_ for _ in ()).throw(FaceDeviceError("wajah yang sama tidak cocok")))

    ans = input("\nUji orang LAIN? (y/N) ").strip().lower()
    if ans == "y":
        input(">>> Orang lain menghadap F455, tekan Enter …")
        st, other = be.extract(False, hints.append, 30)
        if st == "ok":
            ok2, _ = be.match(other, stored)
            step(f"6. match_faceprints orang lain → cocok={ok2} skor={be.last_match_score}",
                 lambda: None if not ok2 else (_ for _ in ()).throw(FaceDeviceError("orang berbeda dianggap cocok!")))
    be.disconnect()
    print("\nSELESAI: Host Mode berfungsi pada perangkat ini (langkah 3–5%s lulus)." % ("–6" if ans == "y" else ""))


main()
