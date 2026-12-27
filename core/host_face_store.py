"""
core/host_face_store.py — database faceprint Host Mode (SQLite, satu file).

    data/host_faceprints.db

Skema
-----
schema_info(key, value)         versi skema + token uji kunci (mendeteksi HOST_FACE_DB_KEY salah)
faceprints(
    uid            TEXT PRIMARY KEY      UID peserta dari backend TABDT
    faceprints_type TEXT                 'RGB' | 'W10' (FaceprintsType SDK)   — plaintext, bukan biometrik
    version        INTEGER               Faceprints.version                   — plaintext
    source         TEXT                  'student' | 'guest'
    enrolled_at    INTEGER
    updated_at     INTEGER               terakhir adaptive update
    faceprint_enc  BLOB                  Fernet(JSON field Faceprints)        — BIOMETRIK, terenkripsi
    meta_enc       BLOB                  Fernet(JSON {consent, profile})      — data pribadi, terenkripsi
)

Keamanan
--------
* Biometrik dan metadata pribadi hanya ada di disk dalam bentuk terenkripsi Fernet.
  Kolom plaintext hanya UID, tipe, versi, sumber, dan waktu.
* Kunci = HOST_FACE_DB_KEY di .env (WAJIB). Tidak ada kunci otomatis, tidak ada fallback plaintext.
* Serialisasi = JSON berisi bilangan bulat (bukan repr(), bukan pickle).
* Faceprint tidak pernah dicatat ke log dan tidak pernah dikirim ke backend.

Antarmuka sengaja sama dengan FaceDatabase (has/get/all/count/add/remove/clear) agar FaceService
dan UI tidak perlu tahu mode yang aktif; ditambah with_faceprints() & update_faceprint().
"""

from __future__ import annotations
import contextlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from core.face_database import DuplicateUIDError, FaceDatabaseError

SCHEMA_VERSION = 1
_KEY_CHECK_PLAIN = b"oamp-host-faceprints-v1"

# Field Faceprints yang diserialisasi (diverifikasi dari simbol rsid_py.pyd 0.25.0):
#   version, features_type (FaceprintsType: RGB/W10), flags,
#   adaptive_descriptor_nomask, adaptive_descriptor_withmask, enroll_descriptor, reserved
_REQUIRED_FP_FIELDS = ("version", "features_type", "flags", "adaptive_descriptor_nomask",
                       "adaptive_descriptor_withmask", "enroll_descriptor", "reserved")


def generate_key() -> str:
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode("ascii")


def validate_faceprint_dict(fp: dict) -> None:
    """Pastikan dict faceprint lengkap & berisi hanya int/list-int (bukan repr/objek)."""
    missing = [k for k in _REQUIRED_FP_FIELDS if k not in fp]
    if missing:
        raise FaceDatabaseError(f"Faceprint tidak lengkap, field hilang: {', '.join(missing)}")
    for k in ("version", "flags"):
        if not isinstance(fp[k], int) or isinstance(fp[k], bool):
            raise FaceDatabaseError(f"Faceprint.{k} harus int")
    ft = fp["features_type"]
    if not (isinstance(ft, dict) and isinstance(ft.get("name"), str) and isinstance(ft.get("value"), int)):
        raise FaceDatabaseError("Faceprint.features_type harus {name, value}")
    for k in ("adaptive_descriptor_nomask", "adaptive_descriptor_withmask", "enroll_descriptor", "reserved"):
        v = fp[k]
        if not isinstance(v, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
            raise FaceDatabaseError(f"Faceprint.{k} harus list[int]")


class SchemaError(FaceDatabaseError):
    """Data biometrik dari luar tidak sesuai skema/SDK pusat."""


def validate_scan_dict(d) -> None:
    """Scan mentah (ExtractedFaceprintsElement dalam bentuk dict): hanya int / list[int]."""
    if not isinstance(d, dict):
        raise SchemaError("scan harus objek JSON")
    for k in ("version", "features_type", "flags"):
        if not isinstance(d.get(k), int) or isinstance(d.get(k), bool):
            raise SchemaError(f"scan.{k} harus int")
    f = d.get("features")
    if not isinstance(f, list) or not f or not all(isinstance(x, int) and not isinstance(x, bool) for x in f):
        raise SchemaError("scan.features harus list[int] tidak kosong")
    if set(d) - {"version", "features_type", "flags", "features"}:
        raise SchemaError("scan memuat field tak dikenal")


def check_schema(kind: str, d: dict, schema: dict) -> None:
    """
    Bandingkan ukuran/tipe dengan skema SDK pusat. kind: 'scan' | 'faceprints'.
    schema = {features_len, reserved_len, feature_types} (None = tidak diperiksa).
    """
    fl, rl, types = schema.get("features_len"), schema.get("reserved_len"), schema.get("feature_types")
    if kind == "scan":
        if fl is not None and len(d["features"]) != fl:
            raise SchemaError(f"panjang features {len(d['features'])} ≠ {fl} (SDK/firmware stasiun tidak kompatibel)")
        return
    for k in ("adaptive_descriptor_nomask", "adaptive_descriptor_withmask", "enroll_descriptor"):
        if fl is not None and len(d[k]) != fl:
            raise SchemaError(f"panjang {k} {len(d[k])} ≠ {fl} (SDK/firmware stasiun tidak kompatibel)")
    if rl is not None and len(d["reserved"]) != rl:
        raise SchemaError(f"panjang reserved {len(d['reserved'])} ≠ {rl}")
    if types and d["features_type"]["name"] not in types:
        raise SchemaError(f"features_type {d['features_type']['name']} tidak dikenal pusat")


class HostFaceStore:
    def __init__(self, path: Path | str, key: str):
        if not key:
            raise FaceDatabaseError(
                "HOST_FACE_DB_KEY belum diisi. Host Mode menyimpan biometrik dan wajib terenkripsi.\n"
                "Buat kunci:  python tools/face_admin.py gen-key   lalu tulis di .env sebagai HOST_FACE_DB_KEY=..."
            )
        try:
            from cryptography.fernet import Fernet, InvalidToken
        except ImportError as e:
            raise FaceDatabaseError("Paket 'cryptography' belum terpasang (pip install cryptography)") from e
        try:
            self._fernet = Fernet(key.encode("utf-8"))
        except Exception as e:
            raise FaceDatabaseError(f"HOST_FACE_DB_KEY bukan kunci Fernet yang valid: {e}") from e
        self._InvalidToken = InvalidToken
        self.path = Path(path)
        self._lock = threading.RLock()
        self._cache: Optional[dict[str, dict]] = None     # rekaman terdekripsi (hanya di RAM)
        self._init_db()

    # ── Infrastruktur ─────────────────────────────────────────────────────────

    @property
    def encrypted(self) -> bool:
        return True

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    @contextlib.contextmanager
    def _tx(self):
        """Satu transaksi: commit bila sukses, rollback bila error, koneksi SELALU ditutup
        (penting di Windows agar file .db tidak terkunci)."""
        con = self._connect()
        try:
            with con:
                yield con
        finally:
            con.close()

    def _checkpoint(self):
        """Gabungkan WAL ke file utama agar baris yang dihapus tidak tertinggal di *.db-wal."""
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()

    def _enc(self, data: bytes) -> bytes:
        return self._fernet.encrypt(data)

    def _dec(self, token: bytes) -> bytes:
        try:
            return self._fernet.decrypt(bytes(token))
        except self._InvalidToken as e:
            raise FaceDatabaseError("Dekripsi gagal — HOST_FACE_DB_KEY tidak cocok dengan database ini") from e

    def _init_db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not self.path.exists()
        with self._lock, self._tx() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS schema_info (key TEXT PRIMARY KEY, value BLOB NOT NULL)")
            con.execute("""CREATE TABLE IF NOT EXISTS faceprints (
                uid TEXT PRIMARY KEY,
                faceprints_type TEXT NOT NULL,
                version INTEGER NOT NULL,
                source TEXT NOT NULL,
                enrolled_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                faceprint_enc BLOB NOT NULL,
                meta_enc BLOB NOT NULL)""")
            row = con.execute("SELECT value FROM schema_info WHERE key='key_check'").fetchone()
            if row is None:
                if not new_file and con.execute("SELECT COUNT(*) FROM faceprints").fetchone()[0] > 0:
                    raise FaceDatabaseError("Database berisi data tetapi tidak punya token uji kunci")
                con.execute("INSERT OR REPLACE INTO schema_info VALUES ('key_check', ?)",
                            (self._enc(_KEY_CHECK_PLAIN),))
                con.execute("INSERT OR REPLACE INTO schema_info VALUES ('schema_version', ?)",
                            (str(SCHEMA_VERSION).encode(),))
            else:
                if self._dec(row[0]) != _KEY_CHECK_PLAIN:
                    raise FaceDatabaseError("HOST_FACE_DB_KEY tidak cocok dengan database ini")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _load_all(self) -> dict[str, dict]:
        if self._cache is not None:
            return self._cache
        out: dict[str, dict] = {}
        with self._tx() as con:
            for r in con.execute("SELECT * FROM faceprints ORDER BY enrolled_at"):
                meta = json.loads(self._dec(r["meta_enc"]).decode("utf-8"))
                out[r["uid"]] = {
                    "uid": r["uid"],
                    "source": r["source"],
                    "enrolled_at": r["enrolled_at"],
                    "updated_at": r["updated_at"],
                    "faceprints_type": r["faceprints_type"],
                    "faceprint_version": r["version"],
                    "consent": meta.get("consent", {}),
                    "profile": meta.get("profile", {}),
                    "faceprint": json.loads(self._dec(r["faceprint_enc"]).decode("utf-8")),
                }
        self._cache = out
        return out

    @staticmethod
    def _public(rec: dict, with_fp: bool) -> dict:
        d = dict(rec)
        if not with_fp:
            d.pop("faceprint", None)
        return d

    # ── Queries (antarmuka seperti FaceDatabase) ──────────────────────────────

    def has(self, uid: str) -> bool:
        with self._lock:
            return str(uid) in self._load_all()

    def get(self, uid: str) -> Optional[dict]:
        with self._lock:
            rec = self._load_all().get(str(uid))
            return self._public(rec, False) if rec else None

    def get_by_device_id(self, device_user_id: str) -> Optional[dict]:
        return None                                   # tidak ada device_user_id di Host Mode

    def all(self) -> list[dict]:
        with self._lock:
            return [self._public(r, False) for r in self._load_all().values()]

    def count(self) -> int:
        with self._lock:
            return len(self._load_all())

    def with_faceprints(self) -> list[dict]:
        """Rekaman + faceprint terdekripsi (hanya dipakai untuk pencocokan di RAM)."""
        with self._lock:
            return [self._public(r, True) for r in self._load_all().values()]

    # ── Mutations ─────────────────────────────────────────────────────────────

    def add(self, uid: str, *, source: str, consent: dict, profile: dict | None = None,
            device_user_id: str | None = None, replace: bool = False,
            faceprint: dict | None = None) -> dict:
        uid = str(uid).strip()
        if not uid:
            raise FaceDatabaseError("UID kosong")
        if faceprint is None:
            raise FaceDatabaseError("Host Mode: faceprint wajib ada")
        validate_faceprint_dict(faceprint)
        now = int(time.time())
        with self._lock:
            existing = self._load_all().get(uid)
            if existing is not None and not replace:
                raise DuplicateUIDError(uid)
            enrolled_at = existing["enrolled_at"] if (existing and replace) else now
            meta = {"consent": consent, "profile": profile or {}}
            with self._tx() as con:
                con.execute(
                    "INSERT OR REPLACE INTO faceprints VALUES (?,?,?,?,?,?,?,?)",
                    (uid, faceprint["features_type"]["name"], faceprint["version"], source,
                     enrolled_at, now,
                     self._enc(json.dumps(faceprint, separators=(",", ":")).encode("utf-8")),
                     self._enc(json.dumps(meta, ensure_ascii=False).encode("utf-8"))),
                )
            rec = {"uid": uid, "source": source, "enrolled_at": enrolled_at, "updated_at": now,
                   "faceprints_type": faceprint["features_type"]["name"],
                   "faceprint_version": faceprint["version"],
                   "consent": consent, "profile": profile or {}, "faceprint": faceprint}
            self._cache = None if self._cache is None else {**self._cache, uid: rec}
            return self._public(rec, False)

    def update_faceprint(self, uid: str, faceprint: dict) -> bool:
        """Adaptive update dari matcher SDK. consent/profil tidak berubah."""
        validate_faceprint_dict(faceprint)
        now = int(time.time())
        with self._lock:
            rec = self._load_all().get(str(uid))
            if rec is None:
                return False
            with self._tx() as con:
                con.execute(
                    "UPDATE faceprints SET faceprints_type=?, version=?, updated_at=?, faceprint_enc=? WHERE uid=?",
                    (faceprint["features_type"]["name"], faceprint["version"], now,
                     self._enc(json.dumps(faceprint, separators=(",", ":")).encode("utf-8")), str(uid)),
                )
            rec["faceprint"] = faceprint
            rec["updated_at"] = now
            rec["faceprints_type"] = faceprint["features_type"]["name"]
            rec["faceprint_version"] = faceprint["version"]
            return True

    def remove(self, uid: str) -> Optional[dict]:
        with self._lock:
            rec = self._load_all().get(str(uid))
            if rec is None:
                return None
            with self._tx() as con:
                con.execute("DELETE FROM faceprints WHERE uid=?", (str(uid),))
            self._checkpoint()
            self._cache.pop(str(uid), None)
            return self._public(rec, False)

    def clear(self):
        with self._lock:
            with self._tx() as con:
                con.execute("DELETE FROM faceprints")
            self._checkpoint()
            self._cache = {}

    def verify_all(self) -> tuple[int, list[str]]:
        """Dekripsi & validasi semua baris (face_admin verify). Return (jumlah_ok, daftar_uid_rusak)."""
        bad, ok = [], 0
        with self._lock:
            self._cache = None
            with self._tx() as con:
                for r in con.execute("SELECT uid, faceprint_enc, meta_enc FROM faceprints"):
                    try:
                        validate_faceprint_dict(json.loads(self._dec(r["faceprint_enc"]).decode()))
                        json.loads(self._dec(r["meta_enc"]).decode())
                        ok += 1
                    except Exception:
                        bad.append(r["uid"])
            self._cache = None
        return ok, bad
