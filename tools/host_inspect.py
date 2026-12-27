"""
tools/host_inspect.py — cetak API Host Mode persis seperti yang dilaporkan binding Anda.
TIDAK butuh wajah dan tidak mengubah data apa pun (hanya import + baca docstring).

    python tools/host_inspect.py

Docstring pybind11 memuat TIPE tiap properti/method (mis. "-> rsid_py.Faceprints"), sehingga
hasilnya menentukan bentuk data tanpa menebak. Kirim seluruh output ini bila Host Mode gagal.
"""
import importlib, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

if config.RSID_DLL_DIR and sys.platform == "win32":
    os.add_dll_directory(config.RSID_DLL_DIR)
    os.environ["PATH"] = config.RSID_DLL_DIR + os.pathsep + os.environ.get("PATH", "")

m = None
for name in ("rsid_py", "rsid_py314"):
    try:
        m = importlib.import_module(name)
        print(f"import {name}: OK ({getattr(m, '__file__', '?')})")
        break
    except ImportError as e:
        print(f"import {name}: gagal ({e})")
if m is None:
    sys.exit(1)


def show_class(cls_name, only=None):
    cls = getattr(m, cls_name, None)
    print(f"\n=== {cls_name}")
    if cls is None:
        print("   (TIDAK ADA di binding)")
        return
    for n in dir(cls):
        if n.startswith("_") or (only and n not in only):
            continue
        attr = getattr(cls, n)
        doc = (getattr(attr, "__doc__", "") or "").strip().replace("\n", " ")
        print(f"   {n}: {doc[:600] if doc else type(attr).__name__}")


show_class("Faceprints")
show_class("ExtractedFaceprintsElement")
show_class("MatchResult")
show_class("FaceprintsType")
show_class("FaceAuthenticator", only=("extract_faceprints_for_enroll", "extract_faceprints_for_auth",
                                      "match_faceprints", "enroll", "authenticate"))

fp = m.Faceprints()
print("\n=== Faceprints() bawaan — ukuran array")
for k in ("adaptive_descriptor_nomask", "adaptive_descriptor_withmask", "enroll_descriptor", "reserved"):
    try:
        print(f"   {k}: len={len(getattr(fp, k))}")
    except Exception as e:
        print(f"   {k}: ? ({e})")
print(f"   version={fp.version} features_type={fp.features_type}")
try:
    el = m.ExtractedFaceprintsElement()
    print("\n=== ExtractedFaceprintsElement() bawaan")
    from core.rsid_host import describe_structure
    print("   " + describe_structure(el))
except Exception as e:
    print(f"\nExtractedFaceprintsElement() tidak bisa dibuat langsung: {e}")
