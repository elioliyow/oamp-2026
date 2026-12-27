"""
api/biometric_client.py — klien Central Biometric Host (dipakai PC 2 / role=client).

Yang TIDAK dilakukan modul ini:
  * tidak membuka/menulis database faceprint lokal (RemoteFaceDirectory hanya menyimpan daftar UID di RAM)
  * tidak mengirim apa pun ke backend TABDT (token ke Central Host ≠ STATION_API_KEY TABDT)
  * tidak mencatat body request/respons (berisi faceprint) ke log
  * tidak ada fallback diam-diam: Central Host offline = error yang jelas

Transport: HTTPS (TLS) + token unik per stasiun (Authorization: Bearer) + X-Station-Id.
Server dipercaya lewat sertifikat PC 1 (CENTRAL_CA_CERT) — sertifikat self-signed boleh, asal file-nya
disalin ke PC ini; verifikasi TIDAK dimatikan.
"""

from __future__ import annotations
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import requests


class BiometricClientError(Exception):
    """kind: config | offline | tls | auth | forbidden | busy | incompatible | invalid | server"""

    def __init__(self, kind: str, message: str, http: int = 0):
        super().__init__(message)
        self.kind, self.http = kind, http


def new_request_id() -> str:
    return uuid.uuid4().hex


class BiometricClient:
    def __init__(self, url: str, station_id: str, token: str, ca_cert: str = "",
                 timeout: float = 12.0, allow_insecure: bool = False):
        url = (url or "").strip().rstrip("/")
        if not url:
            raise BiometricClientError("config", "CENTRAL_URL belum diisi di .env (contoh https://192.168.1.10:8443)")
        if not station_id:
            raise BiometricClientError("config", "STATION_ID belum diisi di .env (mis. station2)")
        if not token:
            raise BiometricClientError("config", "CENTRAL_TOKEN belum diisi di .env")
        if url.startswith("http://") and not allow_insecure:
            raise BiometricClientError("config", "CENTRAL_URL harus https:// (HTTP polos hanya untuk uji lokal)")
        if not (url.startswith("https://") or url.startswith("http://")):
            raise BiometricClientError("config", "CENTRAL_URL harus diawali https://")
        verify: object = True
        if ca_cert:
            if not Path(ca_cert).is_file():
                raise BiometricClientError("config", f"CENTRAL_CA_CERT tidak ditemukan: {ca_cert}")
            verify = ca_cert
        self.url, self.station_id, self._token, self.timeout = url, station_id, token, timeout
        self._verify = verify
        self._session = requests.Session()

    # ── transport ─────────────────────────────────────────────────────────────

    def _call(self, method: str, path: str, payload: Optional[dict], retries: int = 1) -> dict:
        headers = {"Authorization": f"Bearer {self._token}", "X-Station-Id": self.station_id}
        last: Optional[BiometricClientError] = None
        for attempt in range(retries + 1):
            try:
                resp = self._session.request(method, self.url + path, json=payload, headers=headers,
                                             timeout=self.timeout, verify=self._verify)
            except requests.exceptions.SSLError as e:
                raise BiometricClientError(
                    "tls", "Sertifikat Central Host tidak dipercaya. Salin sertifikat PC 1 ke PC ini "
                           "dan isi CENTRAL_CA_CERT (alamat di CENTRAL_URL harus sama dengan SAN sertifikat).") from e
            except requests.exceptions.Timeout as e:
                last = BiometricClientError("offline", "Central Host tidak menjawab (timeout)")
                if attempt < retries:
                    continue                      # request_id yang sama dipakai ulang → aman (idempotent)
                raise last from e
            except requests.exceptions.RequestException as e:
                raise BiometricClientError("offline", f"Central Host tidak dapat dihubungi ({type(e).__name__})") from e
            try:
                data = resp.json()
            except ValueError:
                data = {}
            code = resp.status_code
            if code == 200:
                return data
            msg = str(data.get("message", "")) if isinstance(data, dict) else ""
            if code == 503 and attempt < retries:
                time.sleep(0.5)
                continue
            kind = {400: "invalid", 401: "auth", 403: "forbidden", 409: "incompatible",
                    413: "invalid", 503: "busy"}.get(code, "server")
            raise BiometricClientError(kind, msg or f"Central Host mengembalikan HTTP {code}", code)
        raise last or BiometricClientError("server", "gagal")

    # ── API ───────────────────────────────────────────────────────────────────

    def health(self) -> dict:
        return self._call("GET", "/v1/health", None)

    def match(self, scan: dict) -> dict:
        return self._call("POST", "/v1/match", {"request_id": new_request_id(), "station_id": self.station_id,
                                                "scan": scan})

    def enroll(self, *, uid: str, source: str, consent: dict, profile: dict, replace: bool,
               probe: Optional[dict], faceprints: dict, operator_pin: str = "",
               request_id: Optional[str] = None) -> dict:
        return self._call("POST", "/v1/enroll", {
            "request_id": request_id or new_request_id(), "station_id": self.station_id,
            "uid": uid, "source": source, "consent": consent, "profile": profile, "replace": replace,
            "probe": probe, "faceprints": faceprints, "operator_pin": operator_pin})

    def delete(self, uid: str, operator_pin: str = "", request_id: Optional[str] = None) -> dict:
        return self._call("POST", "/v1/delete", {
            "request_id": request_id or new_request_id(), "station_id": self.station_id,
            "uid": uid, "operator_pin": operator_pin})

    def enrolled(self) -> list[str]:
        return list(self._call("GET", "/v1/enrolled", None).get("uids", []))


class RemoteFaceDirectory:
    """
    Pengganti HostFaceStore di PC 2 untuk kebutuhan UI (has/get/count/all): HANYA daftar UID yang
    terdaftar di pusat, disimpan di RAM dan disegarkan di thread latar — tidak pernah di disk, tidak ada biometrik,
    tidak memblokir thread UI.
    """
    encrypted = True            # tidak ada data lokal sama sekali

    def __init__(self, client: Optional[BiometricClient] = None, refresh_seconds: float = 15.0):
        self._client = client
        self._period = refresh_seconds
        self._uids: set[str] = set()
        self._lock = threading.Lock()
        self._kick = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self.last_error = ""

    def bind(self, client: BiometricClient):
        self._client = client

    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._stop = False
            self._thread = threading.Thread(target=self._run, daemon=True, name="central-directory")
            self._thread.start()

    def stop(self):
        self._stop = True
        self._kick.set()

    def _run(self):
        while not self._stop:
            self.refresh()
            self._kick.wait(self._period)
            self._kick.clear()

    def refresh(self) -> bool:
        if self._client is None:
            return False
        try:
            uids = set(self._client.enrolled())
        except BiometricClientError as e:
            self.last_error = str(e)
            return False
        with self._lock:
            self._uids = uids
        self.last_error = ""
        return True

    def invalidate(self):
        """Segera segarkan (setelah enroll/hapus)."""
        self._kick.set()

    # antarmuka seperti FaceDatabase/HostFaceStore yang dipakai UI & FaceService
    def has(self, uid: str) -> bool:
        with self._lock:
            return str(uid) in self._uids

    def get(self, uid: str):
        return {"uid": str(uid), "source": "central"} if self.has(uid) else None

    def all(self) -> list[dict]:
        with self._lock:
            return [{"uid": u, "source": "central"} for u in sorted(self._uids)]

    def count(self) -> int:
        with self._lock:
            return len(self._uids)

    def get_by_device_id(self, _id): return None
    def with_faceprints(self): return []
    def update_faceprint(self, *_a, **_k): return False

    def add(self, *_a, **_k):
        raise RuntimeError("PC 2 tidak menyimpan database biometrik lokal")

    remove = clear = add
