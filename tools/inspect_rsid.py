"""
tools/inspect_rsid.py — periksa binding rsid_py milik Anda (tanpa menyentuh data).

Jalankan di PC yang terpasang F455:
    python tools/inspect_rsid.py            # hanya dump isi modul
    python tools/inspect_rsid.py --connect  # + coba connect ke RSID_PORT dan query user

Kirim output-nya bila RealSenseBackend di core/face_service.py perlu disesuaikan
(atau untuk menambahkan Host Mode berdasarkan API yang benar-benar ada).
"""
import importlib, inspect, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import RSID_PORT, RSID_DLL_DIR

if RSID_DLL_DIR and sys.platform == "win32":
    os.add_dll_directory(RSID_DLL_DIR)
    os.environ["PATH"] = RSID_DLL_DIR + os.pathsep + os.environ.get("PATH", "")

mod = None
for name in ("rsid_py", "rsid_py314"):
    try:
        mod = importlib.import_module(name); print(f"[ok] import {name} dari {getattr(mod,'__file__','?')}"); break
    except ImportError as e:
        print(f"[--] import {name} gagal: {e}")
if mod is None:
    sys.exit(1)

for n in sorted(x for x in dir(mod) if not x.startswith("_")):
    obj = getattr(mod, n)
    kind = "class" if inspect.isclass(obj) else type(obj).__name__
    print(f"\n== {n} ({kind})")
    if inspect.isclass(obj):
        members = [m for m in dir(obj) if not m.startswith("_")]
        print("   " + ", ".join(members))
        doc = (obj.__doc__ or "").strip().splitlines()
        if doc: print("   doc:", doc[0])

if "--connect" in sys.argv:
    FA = getattr(mod, "FaceAuthenticator", None)
    SC = getattr(mod, "SerialConfig", None)
    if not (FA and SC and RSID_PORT):
        sys.exit("FaceAuthenticator/SerialConfig/RSID_PORT tidak lengkap")
    dev = FA()
    try: cfg = SC(port=RSID_PORT)
    except TypeError:
        cfg = SC(); cfg.port = RSID_PORT
    print("\nconnect ->", dev.connect(cfg))
    for m in ("query_user_ids",):
        if hasattr(dev, m):
            print(m, "->", getattr(dev, m)())
    if hasattr(dev, "disconnect"): dev.disconnect()
