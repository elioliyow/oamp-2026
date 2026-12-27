"""
core/rsid_host.py — Host Mode untuk Intel RealSense ID F455 (rsid_py 0.25.0).

Host Mode
---------
  enrollment : F455 mengekstrak faceprint → PC menyimpan (HostFaceStore, terenkripsi)
  autentikasi: F455 mengekstrak faceprint baru → PC mencocokkan dengan matcher SDK
               (FaceAuthenticator.match_faceprints) → UID; adaptive update disimpan.

Struktur API — DIVERIFIKASI dari keluaran tools/host_inspect.py pada binding Anda (rsid_py 0.25.0)
----------------------------------------------------------------------------------------------
  extract_faceprints_for_enroll/auth(on_result, on_hint, on_faces[, on_progress])  — semua opsional
      on_result(status, ExtractedFaceprintsElement)
  ExtractedFaceprintsElement : features (list[259] int), features_type (int), flags (int), version (int)
                               = hasil MENTAH satu kali scan, BUKAN Faceprints
  Faceprints                 : version, features_type (FaceprintsType: W10|RGB), flags,
                               adaptive_descriptor_nomask[259], adaptive_descriptor_withmask[259],
                               enroll_descriptor[259], reserved[5]   = bentuk yang DISIMPAN
  match_faceprints(arg0: ExtractedFaceprintsElement,   # hasil scan baru
                   arg1: Faceprints,                   # faceprint tersimpan
                   arg2: Faceprints) -> MatchResult    # hasil update (out-param)
  MatchResult                : success, should_update, score

Alur:
  enrollment : extract(enroll) → element → DIUBAH menjadi Faceprints → disimpan terenkripsi
  autentikasi: extract(auth)   → element → match_faceprints(element, tersimpan, updated)

Satu ASUMSI (tidak tertulis di binary; dibuktikan oleh tools/host_selftest.py di F455):
  element → Faceprints = features disalin ke ketiga descriptor, reserved = 0, version/flags/tipe disalin.
  Ukuran 259 yang sama pada features dan tiap descriptor mendukung asumsi ini. Jika salah,
  selftest langkah 5 (wajah sama harus cocok) akan FAIL.
"""

from __future__ import annotations
import re
import threading
import time
from typing import Callable, Optional

from core.face_service import RealSenseBackend, _sname
from core.face_service_errors import FaceDeviceError

HintCb = Callable[[str], None]

_REQUIRED_METHODS = ("extract_faceprints_for_enroll",
                     "extract_faceprints_for_auth", "match_faceprints")
_INT_LIST_FIELDS = ("adaptive_descriptor_nomask", "adaptive_descriptor_withmask",
                    "enroll_descriptor", "reserved")


# ── Serialisasi (hanya int / list[int]; BUKAN repr, BUKAN pickle) ─────────────

def faceprints_to_dict(fp) -> dict:
    ft = fp.features_type
    return {
        "version": int(fp.version),
        "features_type": {"name": str(getattr(ft, "name", ft)), "value": int(getattr(ft, "value", ft))},
        "flags": int(fp.flags),
        **{k: [int(x) for x in getattr(fp, k)] for k in _INT_LIST_FIELDS},
    }


def dict_to_faceprints(mod, d: dict):
    """Pulihkan dict → rsid_py.Faceprints. Setter pybind memvalidasi ukuran array."""
    fp = mod.Faceprints()
    fp.version = int(d["version"])
    ftype = mod.FaceprintsType
    name, value = d["features_type"]["name"], d["features_type"]["value"]
    try:
        fp.features_type = ftype[name]
    except (KeyError, TypeError):
        fp.features_type = ftype(value)
    fp.flags = int(d["flags"])
    for k in _INT_LIST_FIELDS:
        setattr(fp, k, [0] * len(d[k]) if k == "reserved" else list(d[k]))
    return fp


def element_to_dict(el) -> dict:
    """ExtractedFaceprintsElement → dict (hasil scan mentah)."""
    return {"version": int(el.version), "features_type": int(el.features_type),
            "flags": int(el.flags), "features": [int(x) for x in el.features]}


def dict_to_element(mod, d: dict):
    el = mod.ExtractedFaceprintsElement()
    el.version = int(d["version"])
    el.features_type = int(d["features_type"])
    el.flags = int(d["flags"])
    el.features = list(d["features"])
    return el


def element_dict_to_faceprints_dict(mod, d: dict) -> dict:
    """
    Scan mentah → Faceprints yang disimpan saat enrollment.
    features disalin ke ketiga descriptor (ASUMSI — lihat docstring modul); reserved = 0.
    """
    template = mod.Faceprints()
    feats = list(d["features"])
    for k in ("adaptive_descriptor_nomask", "adaptive_descriptor_withmask", "enroll_descriptor"):
        n = len(getattr(template, k))
        if len(feats) != n:
            raise FaceDeviceError(
                f"Panjang features ({len(feats)}) ≠ panjang {k} ({n}); "
                "pemetaan scan→Faceprints tidak berlaku untuk binding ini — jalankan tools/host_inspect.py")
    try:
        ft = mod.FaceprintsType(int(d["features_type"]))
    except ValueError as e:
        raise FaceDeviceError(
            f"features_type {d['features_type']} bukan anggota FaceprintsType") from e
    return {
        "version": int(d["version"]),
        "features_type": {"name": str(ft.name), "value": int(getattr(ft, "value", ft))},
        "flags": int(d["flags"]),
        "adaptive_descriptor_nomask": feats,
        "adaptive_descriptor_withmask": list(feats),
        "enroll_descriptor": list(feats),
        "reserved": [0] * len(template.reserved),
    }


# ── Pembacaan signature pybind11 dari __doc__ ─────────────────────────────────

def parse_signature(fn) -> Optional[list[tuple[str, bool]]]:
    """
    Dari docstring pybind11, mis.
      'extract_faceprints_for_auth(self: rsid_py.FaceAuthenticator, on_result: Callable[[...], None], ...) -> None'
    kembalikan [(nama_param, punya_default), ...] tanpa self. None bila tidak terbaca.
    """
    doc = getattr(fn, "__doc__", None) or ""
    m = re.search(r"\w+\((.*)\)\s*->", doc, re.S)
    if not m:
        return None
    body, parts, depth, cur = m.group(1), [], 0, ""
    for ch in body:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    out = []
    for p in parts:
        name = p.strip().split(":", 1)[0].strip()
        if not name or name == "self":
            continue
        out.append((name, " = " in p))
    return out


def call_with_handlers(fn, handlers: dict, what: str):
    """Panggil fn hanya dengan parameter yang benar-benar dideklarasikan binding."""
    sig = parse_signature(fn)
    if sig is None:
        # Docstring tak terbaca: pakai keyword yang terbukti dipakai authenticate()/enroll() di F455 ini.
        kwargs = {k: v for k, v in handlers.items() if k in (
            "on_result", "on_hint", "on_progress")}
        return fn(**kwargs)
    kwargs = {}
    for name, has_default in sig:
        if name in handlers:
            kwargs[name] = handlers[name]
        elif not has_default:
            raise FaceDeviceError(
                f"{what}: parameter wajib '{name}' tidak dikenal aplikasi. "
                f"Signature binding: {(fn.__doc__ or '').strip().splitlines()[0]}"
            )
    return fn(**kwargs)


# ── Pencarian element scan & diagnosis ────────────────────────────────────────

_EL_ATTRS = ("version", "features_type", "flags", "features")


def _public_attrs(obj) -> list[str]:
    out = []
    for n in dir(obj):
        if n.startswith("_"):
            continue
        try:
            if not callable(getattr(obj, n)):
                out.append(n)
        except Exception:
            continue
    return out


def _is_seq(x) -> bool:
    return isinstance(x, (list, tuple)) or (
        hasattr(x, "__len__") and hasattr(x, "__getitem__") and not isinstance(x, (str, bytes, dict)))


def _find_element(el_cls, payload, depth: int = 0):
    """Argumen on_result → objek ExtractedFaceprintsElement (atau yang memiliki keempat atributnya)."""
    for x in payload if isinstance(payload, (list, tuple)) else [payload]:
        if x is None or depth > 2:
            continue
        if (el_cls is not None and isinstance(x, el_cls)) or all(hasattr(x, a) for a in _EL_ATTRS):
            return x
        if _is_seq(x):
            found = _find_element(el_cls, list(x), depth + 1)
            if found is not None:
                return found
    return None


def describe_structure(obj, depth: int = 0) -> str:
    """Nama atribut, tipe, dan panjang — TIDAK pernah nilai (aman dari kebocoran biometrik)."""
    t = type(obj).__name__
    if isinstance(obj, (bool, int, float, str)) or obj is None:
        return t
    if _is_seq(obj):
        try:
            n = len(obj)
            first = describe_structure(
                obj[0], depth + 1) if n and depth < 2 else ""
        except Exception:
            n, first = "?", ""
        return f"{t}[{n}]" + (f" of {first}" if first else "")
    if depth >= 2:
        return t
    parts = []
    for name in _public_attrs(obj):
        try:
            parts.append(
                f"{name}: {describe_structure(getattr(obj, name), depth + 1)}")
        except Exception:
            parts.append(f"{name}: ?")
    return f"{t}{{{', '.join(parts)}}}" if parts else t


# ── Driver F455 asli ──────────────────────────────────────────────────────────

class RsidHostBackend(RealSenseBackend):
    """Koneksi/cancel/disconnect diwarisi dari RealSenseBackend (sudah teruji di F455 Anda)."""

    def __init__(self, port: str, dll_dir: str = "", mode: str = "host"):
        super().__init__(port=port, dll_dir=dll_dir, mode=mode)
        self.last_match_score: Optional[float] = None

    def connect(self) -> None:
        super().connect()
        # Fail-fast: pastikan API Host Mode memang ada pada binding yang terpasang.
        missing = [m for m in _REQUIRED_METHODS if not callable(
            getattr(self._dev, m, None))]
        missing += [n for n in ("Faceprints", "FaceprintsType")
                    if not hasattr(self._rsid, n)]
        if missing:
            self.disconnect()
            raise FaceDeviceError(
                "Binding rsid_py ini tidak mendukung Host Mode — tidak ada: " + ", ".join(missing) +
                ". Gunakan RSID_MODE=device atau bangun ulang binding dengan API faceprint."
            )

    # -- ekstraksi --

    def faceprint_schema(self) -> dict:
        """Skema faceprint SDK ini (dipakai Central Host untuk menolak stasiun yang tidak kompatibel)."""
        self._require()
        t = self._rsid.Faceprints()
        return {"schema": 1, "features_len": len(t.enroll_descriptor), "reserved_len": len(t.reserved),
                "feature_types": sorted(m.name for m in self._rsid.FaceprintsType),
                "sdk": str(getattr(self._rsid, "__version__", "unknown"))}

    # -- ekstraksi --

    def extract(self, for_enroll: bool, on_hint: HintCb, timeout: float):
        """
        Return (status, data); status: ok|no_face|spoof|failed|timeout|cancelled.
          for_enroll=True : data = dict Faceprints (siap disimpan)  — scan mentah sudah diubah
          for_enroll=False: data = dict scan mentah (ExtractedFaceprintsElement) untuk match()
        """
        self._require()
        result: dict = {}
        flag: dict = {}
        el_cls = getattr(self._rsid, "ExtractedFaceprintsElement", None)

        def on_result(status, *payload):
            name = _sname(status)
            if name in self._NONFINAL:
                return
            result["status"] = name
            if name == "Success":
                try:                                    # salin SEKARANG: memori C++ valid hanya selama callback
                    el = _find_element(el_cls, list(payload))
                    if el is None:
                        result["error"] = (
                            "on_result tidak membawa ExtractedFaceprintsElement. Struktur yang diterima "
                            "(tanpa nilai biometrik): " + " | ".join(describe_structure(p) for p in payload))
                    else:
                        result["el"] = element_to_dict(el)
                except Exception as e:
                    result["error"] = f"serialisasi hasil scan gagal: {e}"

        def on_hint_cb(hint, *_):
            on_hint(_sname(hint))

        def on_progress(progress, *_):
            on_hint(f"progress:{_sname(progress)}")

        handlers = {"on_result": on_result, "on_hint": on_hint_cb, "on_progress": on_progress,
                    "on_faces": lambda *a, **k: None}
        fn_name = "extract_faceprints_for_enroll" if for_enroll else "extract_faceprints_for_auth"
        fn = getattr(self._dev, fn_name)

        timer = self._watchdog(timeout, flag)
        try:
            call_with_handlers(fn, handlers, fn_name)
        except FaceDeviceError:
            raise
        except Exception as e:
            if flag.get("timeout"):
                return "timeout", None
            raise FaceDeviceError(f"{fn_name} gagal: {e}") from e
        finally:
            timer.cancel()

        name = result.get("status")
        if name is None:
            return ("timeout" if flag.get("timeout") else "cancelled"), None
        if name == "Success":
            if "el" not in result:
                raise FaceDeviceError(result.get(
                    "error", "Perangkat sukses tanpa hasil scan"))
            if for_enroll:
                return "ok", element_dict_to_faceprints_dict(self._rsid, result["el"])
            return "ok", result["el"]
        if name == "NoFaceDetected":
            return "no_face", None
        if name in ("Spoof", "MaskDetectedInHighSecurity"):
            return "spoof", None
        return "failed", None

    # -- pencocokan memakai matcher SDK --

    def match(self, scanned: dict, stored: dict):
        """
        match_faceprints(arg0=scan mentah, arg1=Faceprints tersimpan, arg2=Faceprints hasil update).
        Return (cocok, dict Faceprints hasil update | None).
        """
        self._require()
        new = dict_to_element(self._rsid, scanned)
        existing = dict_to_faceprints(self._rsid, stored)
        # out-param; mulai dari salinan tersimpan
        updated = dict_to_faceprints(self._rsid, stored)
        try:
            res = self._dev.match_faceprints(new, existing, updated)
        except Exception as e:
            raise FaceDeviceError(f"match_faceprints gagal: {e}") from e
        self.last_match_score = getattr(res, "score", None)
        if not bool(getattr(res, "success", False)):
            return False, None
        if bool(getattr(res, "should_update", False)):
            return True, faceprints_to_dict(updated)
        return True, None


# ── Mock Host (pengembangan & tes; BUKAN bukti F455 bekerja) ──────────────────

def mock_faceprint(token: str, version: int = 1) -> dict:
    """Faceprints (bentuk TERSIMPAN) palsu; ukuran array bebas di mock."""
    raw = list(token.encode("utf-8"))
    return {
        "version": version,
        "features_type": {"name": "RGB", "value": 0},
        "flags": 0,
        "adaptive_descriptor_nomask": raw,
        "adaptive_descriptor_withmask": raw,
        "enroll_descriptor": raw,
        "reserved": [0, 0],
    }


def mock_element(token: str, version: int = 1) -> dict:
    """Scan mentah palsu (bentuk ExtractedFaceprintsElement)."""
    return {"version": version, "features_type": 0, "flags": 0, "features": list(token.encode("utf-8"))}


class MockHostBackend:
    def __init__(self, current_face: Optional[str] = "face-A", latency: float = 0.02):
        self.current_face = current_face
        self.latency = latency
        self._connected = False
        self._cancel = threading.Event()
        self.fail_connect = False
        self.update_on_match = False
        self.calls = {"extract_auth": 0, "extract_enroll": 0, "match": 0}
        self.last_match_score = None

    def connect(self):
        if self.fail_connect:
            raise FaceDeviceError("mock: perangkat tidak ditemukan")
        self._connected = True

    def disconnect(self): self._connected = False
    def is_connected(self): return self._connected
    def cancel(self): self._cancel.set()

    def faceprint_schema(self) -> dict:
        return {"schema": 1, "features_len": None, "reserved_len": None,
                "feature_types": ["RGB", "W10"], "sdk": "mock"}

    def _wait(self) -> bool:
        self._cancel.clear()
        end = time.monotonic() + self.latency
        while time.monotonic() < end:
            if self._cancel.is_set():
                return False
            time.sleep(0.005)
        return True

    def extract(self, for_enroll, on_hint, timeout):
        if not self._connected:
            raise FaceDeviceError("F455 belum terhubung")
        self.calls["extract_enroll" if for_enroll else "extract_auth"] += 1
        on_hint("FaceDetected")
        if not self._wait():
            return "cancelled", None
        if self.current_face is None:
            return "no_face", None
        return "ok", (mock_faceprint(self.current_face) if for_enroll else mock_element(self.current_face))

    def match(self, scanned, stored):
        self.calls["match"] += 1
        ok = scanned["features"] == stored["enroll_descriptor"]
        self.last_match_score = 1.0 if ok else 0.0
        upd = dict(stored, version=stored["version"] +
                   1) if (ok and self.update_on_match) else None
        return ok, upd
