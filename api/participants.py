"""
api/participants.py — participant verification dan result submission.
"""

from __future__ import annotations
import time
import threading
from typing import Callable
from config import (
    API_SERVER_URL, PARTICIPANT_SEARCH_PATH, PARTICIPANT_CREATE_PATH, SEARCH_LIMIT,
)
from api.client import get, post, post_json, save_backup, fire_async


def verify(uid: str, callback: Callable[[bool, dict], None]):
    """
    GET /api/v1/participants/uid/{uid} — non-blocking.
    callback(exists: bool, data: dict) dipanggil dari daemon thread.
    """
    if not API_SERVER_URL:
        callback(False, {})
        return

    def _do():
        ok, data = get(f"{API_SERVER_URL}/api/v1/participants/uid/{uid}")
        callback(ok, data)

    threading.Thread(target=_do, daemon=True).start()


def submit_results(uid: str, payload: dict) -> threading.Thread | None:
    """
    POST /api/v1/game/submit dengan retry + local backup.
    Return thread agar caller bisa join() jika perlu.
    Jika tidak ada API_SERVER_URL, simpan lokal dan return None.
    """
    if not API_SERVER_URL:
        save_backup(f"offline_{uid}_{int(time.time())}.json", payload)
        print(f">>> [API] No API_SERVER_URL — saved locally")
        return None

    def _do():
        ok = post(f"{API_SERVER_URL}/api/v1/game/submit", payload, timeout=10)
        if ok:
            print(f">>> [API] Results submitted for UID: {uid}")
        else:
            print(f">>> [API] Submit FAILED — saving locally")
            save_backup(f"failed_{uid}_{int(time.time())}.json", payload)

    t = threading.Thread(target=_do, daemon=True)
    t.start()
    return t


def save_training_locally(payload: dict):
    """Simpan hasil training tanpa UID (anonymous dataset)."""
    save_backup(f"training_{int(time.time())}.json", payload)
    print(">>> [LOCAL] Training result saved")


# ── Face Recognition: pencarian, lookup, pembuatan peserta ────────────────────
#
# Kontrak backend TABDT (diverifikasi terhadap oamp-backend; endpoint search & guest
# ditambahkan di internal/controller/participant_search.go):
#
#   GET  /api/v1/participants/search?q=<nama>&limit=<n>  → {"data":[{uid,name,age,grade,gender,school_name}]}
#   GET  /api/v1/participants/uid/{uid}                   → {"data":{... Participant ...}}   (sudah ada)
#   POST /api/v1/participants/guest {name,age,gender}     → 201 {"data":{uid,name,age,grade,...}}  UID dibuat backend
#
# Header X-Station-Key dikirim bila STATION_API_KEY diisi.

def _pick(d: dict, *keys, default=""):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def normalize_participant(raw: dict) -> dict:
    """Seragamkan field backend → {uid, name, kelas, age, gender}. Toleran terhadap variasi nama field."""
    if not isinstance(raw, dict):
        return {}
    age = _pick(raw, "age", "usia", default=0)
    try:
        age = int(age)
    except (TypeError, ValueError):
        age = 0
    return {
        "uid":    str(_pick(raw, "uid", "UID", "id")),
        "name":   str(_pick(raw, "name", "nama", "nick_name", "full_name")),
        "kelas":  str(_pick(raw, "grade", "class", "kelas", "class_name")),
        "age":    age,
        "gender": str(_pick(raw, "gender", "jenis_kelamin")),
        "school": str(_pick(raw, "school_name", "school", "sekolah")) if not isinstance(raw.get("school"), dict)
                  else str(raw["school"].get("name", "")),
    }


def _unwrap_list(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        inner = data.get("data", data.get("results", data.get("participants", [])))
        if isinstance(inner, list):
            return inner
        if isinstance(inner, dict):
            for k in ("items", "participants", "results", "rows"):
                if isinstance(inner.get(k), list):
                    return inner[k]
    return []


def search(query: str, callback: Callable[[bool, list[dict]], None], limit: int = SEARCH_LIMIT):
    """
    Pencarian nama server-side — non-blocking. callback(ok, [participant,...]) dari daemon thread.
    ok=False jika backend tidak tersedia / endpoint belum ada (UI menampilkan pesan, bukan crash).
    """
    query = (query or "").strip()
    if not API_SERVER_URL or not query:
        callback(False, [])
        return

    def _do():
        ok, data = get(f"{API_SERVER_URL}{PARTICIPANT_SEARCH_PATH}",
                       params={"q": query, "limit": limit}, station=True)
        if not ok:
            callback(False, [])
            return
        items = [normalize_participant(x) for x in _unwrap_list(data)]
        items = [x for x in items if x.get("uid") and x.get("name")][:limit]   # batas keras sisi klien
        callback(True, items)

    threading.Thread(target=_do, daemon=True).start()


def get_by_uid(uid: str, callback: Callable[[bool, dict], None]):
    """Ambil & normalisasi satu peserta. callback(ok, participant)."""
    def _cb(ok, data):
        if not ok:
            callback(False, {})
            return
        raw = data.get("data", data) if isinstance(data, dict) else {}
        p = normalize_participant(raw)
        # Verifikasi: UID yang dikembalikan harus sama dengan yang diminta.
        if not p or (p.get("uid") and p["uid"] != str(uid)):
            callback(False, {})
            return
        p["uid"] = str(uid)
        callback(True, p)
    verify(uid, _cb)


def create_guest(name: str, age: int, gender: str,
                 callback: Callable[[str, dict], None]):
    """
    Buat peserta umum di backend (UID dibuat oleh backend, bukan aplikasi).
    callback(status, participant) — status: "ok" | "offline" | "error"
    Tanpa retry otomatis agar tidak membuat record ganda.
    """
    if not API_SERVER_URL:
        callback("offline", {})
        return

    def _do():
        payload = {"name": name, "age": age}
        if gender in ("male", "female"):          # backend hanya menerima male|female (atau kosong)
            payload["gender"] = gender
        code, data = post_json(f"{API_SERVER_URL}{PARTICIPANT_CREATE_PATH}", payload,
                               timeout=10, station=True)
        if 200 <= code < 300:
            raw = data.get("data", data) if isinstance(data, dict) else {}
            p = normalize_participant(raw)
            if p.get("uid"):
                p.setdefault("name", name)
                p["name"] = p["name"] or name
                p["age"] = p["age"] or age
                p["gender"] = p["gender"] or gender
                callback("ok", p)
                return
            print(f">>> [API] create_guest: respons tanpa UID: {data}")
        # Laporkan penyebab nyata (kode HTTP + pesan server) agar mudah didiagnosis.
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or data.get("error") or "")[:160]
        print(f">>> [API] create_guest gagal: HTTP {code} {msg}")
        callback("error", {"http": code, "detail": msg})

    threading.Thread(target=_do, daemon=True).start()
