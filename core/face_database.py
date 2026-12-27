"""
core/face_database.py — database lokal penghubung  Wajah → UID peserta.

Isi file (data/faces_db.json):
    uid              UID peserta dari backend TABDT (sumber kebenaran identitas)
    device_user_id   ID pengguna di database F455 (Device Mode). Faceprint-nya
                     disimpan di dalam perangkat, BUKAN di file ini.
    consent          bukti persetujuan (waktu, versi, wali, cara verifikasi)
    profile          cache minimal (nama/usia/gender) hanya untuk fallback offline

Tidak ada gambar wajah dan tidak ada faceprint mentah di file ini.
Perlindungan:
  - tulis atomik (tmp + os.replace) agar tidak korup saat listrik mati
  - izin file 0600 (best effort; di Windows mengikuti ACL folder user)
  - enkripsi Fernet opsional bila FACE_DB_KEY diisi (butuh paket `cryptography`)
  - UID unik; menimpa data harus eksplisit (replace=True)
"""

from __future__ import annotations
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional

from config import FACE_DB_PATH, FACE_DB_KEY

_DB_VERSION = 1
_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,29}$")


class DuplicateUIDError(Exception):
    """UID sudah punya enrollment dan replace=False."""


class FaceDatabaseError(Exception):
    pass


def make_device_user_id(uid: str) -> str:
    """ID yang aman dipakai di F455 (ASCII, <=29 karakter). UID pendek dipakai apa adanya."""
    uid = str(uid).strip()
    if _SAFE_ID.match(uid):
        return uid
    return "u" + hashlib.sha1(uid.encode("utf-8")).hexdigest()[:16]


class FaceDatabase:
    def __init__(self, path: Path | str = FACE_DB_PATH, key: str = FACE_DB_KEY):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._fernet = None
        if key:
            try:
                from cryptography.fernet import Fernet
                self._fernet = Fernet(key.encode("utf-8"))
            except ImportError as e:
                raise FaceDatabaseError(
                    "FACE_DB_KEY diisi tetapi paket 'cryptography' belum terpasang"
                ) from e
            except Exception as e:
                raise FaceDatabaseError(f"FACE_DB_KEY tidak valid (harus kunci Fernet): {e}") from e
        self._records: dict[str, dict] = {}
        self._load()

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load(self):
        with self._lock:
            if not self.path.exists():
                self._records = {}
                return
            raw = self.path.read_bytes()
            try:
                if self._fernet:
                    raw = self._fernet.decrypt(raw)
                doc = json.loads(raw.decode("utf-8"))
            except Exception as e:
                # Jangan menimpa file yang tidak bisa dibaca — simpan salinan untuk pemulihan.
                bak = self.path.with_suffix(f".corrupt-{int(time.time())}")
                try:
                    self.path.replace(bak)
                except OSError:
                    pass
                raise FaceDatabaseError(
                    f"faces_db tidak bisa dibaca ({e}). Salinan dipindah ke {bak.name}"
                ) from e
            self._records = {str(k): v for k, v in (doc.get("records") or {}).items()}

    def _save(self):
        doc = {"version": _DB_VERSION, "records": self._records}
        data = json.dumps(doc, indent=2, ensure_ascii=False).encode("utf-8")
        if self._fernet:
            data = self._fernet.encrypt(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(data)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    # ── Queries ───────────────────────────────────────────────────────────────

    def get(self, uid: str) -> Optional[dict]:
        with self._lock:
            rec = self._records.get(str(uid))
            return dict(rec) if rec else None

    def get_by_device_id(self, device_user_id: str) -> Optional[dict]:
        with self._lock:
            for rec in self._records.values():
                if rec.get("device_user_id") == device_user_id:
                    return dict(rec)
        return None

    def has(self, uid: str) -> bool:
        with self._lock:
            return str(uid) in self._records

    def all(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._records.values()]

    def count(self) -> int:
        with self._lock:
            return len(self._records)

    # ── Mutations ─────────────────────────────────────────────────────────────

    def add(self, uid: str, *, source: str, consent: dict, profile: dict | None = None,
            device_user_id: str | None = None, replace: bool = False) -> dict:
        uid = str(uid).strip()
        if not uid:
            raise FaceDatabaseError("UID kosong")
        device_user_id = device_user_id or make_device_user_id(uid)
        with self._lock:
            if uid in self._records and not replace:
                raise DuplicateUIDError(uid)
            for other_uid, rec in self._records.items():
                if other_uid != uid and rec.get("device_user_id") == device_user_id:
                    raise DuplicateUIDError(f"device_user_id '{device_user_id}' dipakai UID {other_uid}")
            rec = {
                "uid": uid,
                "device_user_id": device_user_id,
                "source": source,                      # "student" | "guest"
                "enrolled_at": int(time.time()),
                "consent": consent,
                "profile": profile or {},
            }
            self._records[uid] = rec
            self._save()
            return dict(rec)

    def remove(self, uid: str) -> Optional[dict]:
        with self._lock:
            rec = self._records.pop(str(uid), None)
            if rec is not None:
                self._save()
            return dict(rec) if rec else None

    def clear(self):
        with self._lock:
            self._records = {}
            self._save()
