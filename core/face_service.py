"""
core/face_service.py — enrollment & autentikasi wajah dengan Intel RealSense ID F455.

Arsitektur
----------
FaceService        orkestrasi: aturan bisnis (cegah UID/wajah ganda, rollback, hapus),
                   menjalankan operasi di worker thread; TIDAK menyentuh UI. Antarmukanya
                   sama untuk kedua mode — UI tidak perlu tahu mode yang aktif.
Device Mode        (RSID_MODE=device, default) RealSenseBackend + FaceDatabase (data/faces_db.json).
                   Faceprint disimpan & dicocokkan DI DALAM F455; PC hanya menyimpan tautan
                   device_user_id ↔ UID + bukti persetujuan.
Host Mode          (RSID_MODE=host) RsidHostBackend (core/rsid_host.py) + HostFaceStore
                   (data/host_faceprints.db, SQLite, biometrik terenkripsi Fernet). F455 hanya
                   mengekstrak faceprint; pencocokan memakai FaceAuthenticator.match_faceprints (SDK).
MockBackend / MockHostBackend  perangkat palsu untuk tes (FACE_BACKEND=mock) — bukan bukti F455 bekerja.

Mode dipilih HANYA lewat .env dan tidak pernah berpindah diam-diam: setiap mode memiliki
database sendiri dan nilai RSID_MODE yang tidak valid menghentikan aplikasi (lihat config.py).

Catatan API rsid_py 0.25.0: connect() menerima string port, callback berupa fungsi Python yang
dikirim lewat keyword (on_result / on_hint / on_progress). Bagian Device Mode di RealSenseBackend
sudah teruji di F455 pengguna; bagian Host Mode diverifikasi terhadap nama simbol di rsid_py.pyd
(lihat core/rsid_host.py dan tools/host_selftest.py).
"""

from __future__ import annotations
import hmac
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from config import (
    FACE_BACKEND, RSID_PORT, RSID_DLL_DIR, RSID_MODE,
    FACE_SCAN_TIMEOUT, FACE_DUPLICATE_CHECK, FACE_MATCH_AMBIGUITY_ABORT,
    DEVICE_FACE_DB, FACE_DB_KEY, HOST_FACE_DB, HOST_FACE_DB_KEY,
    HOST_NETWORK_ROLE, STATION_ID, CENTRAL_URL, CENTRAL_TOKEN, CENTRAL_CA_CERT, CENTRAL_TIMEOUT,
    CENTRAL_ALLOW_INSECURE_HTTP, CENTRAL_LOCK_WAIT, ENROLL_OPERATOR_PIN, ENROLL_REQUIRE_OPERATOR,
)
from core.face_database import (
    FaceDatabase, DuplicateUIDError, FaceDatabaseError, make_device_user_id,
)
from core.face_service_errors import (
    FaceDeviceError, CentralBusyError, CentralInvalidError, CentralIncompatibleError,
)
from core.host_face_store import SchemaError, validate_faceprint_dict, validate_scan_dict, check_schema


# ── Hasil operasi ─────────────────────────────────────────────────────────────

@dataclass
class ScanOutcome:
    # recognized | unknown | no_face | timeout | cancelled | busy | error
    kind: str
    uid: str = ""
    device_user_id: str = ""
    record: Optional[dict] = None
    message: str = ""


@dataclass
class EnrollOutcome:
    # ok | duplicate_face | duplicate_uid | failed | cancelled | busy | error
    kind: str
    uid: str = ""
    existing_uid: str = ""
    message: str = ""


HintCb = Callable[[str], None]


# ── Antarmuka backend ─────────────────────────────────────────────────────────

class FaceBackend(Protocol):
    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def is_connected(self) -> bool: ...
    def authenticate(self, on_hint: HintCb, timeout: float) -> tuple[str, str]:
        """Return (status, device_user_id). status: recognized|unknown|no_face|timeout|cancelled."""
    def enroll(self, device_user_id: str, on_hint: HintCb, timeout: float) -> tuple[str, str]:
        """Return (status, message). status: ok|failed|timeout|cancelled."""
    def remove_user(self, device_user_id: str) -> None: ...
    def remove_all(self) -> None: ...
    def query_users(self) -> list[str]: ...
    def cancel(self) -> None: ...


# ── RealSense ID (rsid_py) ────────────────────────────────────────────────────

def _sname(status) -> str:
    """Nama enum yang stabil: 'Success' dari AuthenticateStatus.Success / 'Success' / 0-str."""
    name = getattr(status, "name", None)
    if name:
        return str(name)
    return str(status).split(".")[-1]


class RealSenseBackend:
    # Status final yang dianggap "wajah tidak cocok" / "tidak ada wajah".
    # Dicocokkan lewat nama; status lain dilaporkan apa adanya sebagai error.
    _UNKNOWN = {"Forbidden", "NotRecognized", "Spoof", "MaskDetectedInHighSecurity",
                "FaceIsRealFailed", "FaceIsSpoof", "SpoofDetected"}
    _NOFACE = {"NoFaceDetected"}
    _NONFINAL = {"FaceDetected", "LedFlowSuccess", "Pending"}

    def __init__(self, port: str = RSID_PORT, dll_dir: str = RSID_DLL_DIR, mode: str = RSID_MODE):
        self.port = port
        self.dll_dir = dll_dir
        self.mode = mode
        self._rsid = None
        self._dev = None
        self._connected = False

    # -- helpers --

    def _need(self, obj, name: str, where: str):
        fn = getattr(obj, name, None)
        if fn is None:
            have = sorted(n for n in dir(obj) if not n.startswith("_"))
            raise FaceDeviceError(
                f"rsid_py: '{where}.{name}' tidak ditemukan pada binding Anda. "
                f"Yang tersedia: {', '.join(have[:60])}"
            )
        return fn

    def _make_callback(self, cls_name: str, **handlers):
        """
        Buat objek callback. Urutan percobaan (semuanya berbasis introspeksi, bukan asumsi):
          1) cls(**handlers) — lalu coba tanpa handler opsional bila TypeError
          2) subclass dengan method snake_case & PascalCase
        """
        cls = self._need(self._rsid, cls_name, "rsid_py")
        required = {k: v for k, v in handlers.items() if k in ("on_result",)}
        optional_order = [k for k in handlers if k not in required]
        attempts = []
        for n in range(len(optional_order), -1, -1):
            kw = dict(required)
            kw.update({k: handlers[k] for k in optional_order[:n]})
            attempts.append(kw)
        last_err: Exception | None = None
        for kw in attempts:
            try:
                return cls(**kw)
            except TypeError as e:
                last_err = e
        try:
            ns = {}
            for k, fn in handlers.items():
                pascal = "".join(p.capitalize() for p in k.split("_"))
                ns[k] = (lambda f: (lambda self, *a, **kw: f(*a, **kw)))(fn)
                ns[pascal] = ns[k]
            sub = type(f"_{cls_name}Impl", (cls,), ns)
            return sub()
        except Exception as e:
            raise FaceDeviceError(
                f"Tidak bisa membuat rsid_py.{cls_name} ({last_err}; {e}). "
                f"Jalankan tools/inspect_rsid.py dan sesuaikan RealSenseBackend."
            ) from e

    # -- lifecycle --

    def connect(self) -> None:
        if self.mode not in ("device", "host"):
            raise FaceDeviceError(
                f"RSID_MODE='{self.mode}' tidak valid. Gunakan device atau host."
            )
        if self._connected:
            return
        if not self.port:
            raise FaceDeviceError("RSID_PORT belum diisi (contoh: COM3)")
        if self.dll_dir and sys.platform == "win32":
            try:
                os.add_dll_directory(self.dll_dir)
            except (OSError, AttributeError) as e:
                raise FaceDeviceError(f"RSID_DLL_DIR tidak valid: {e}") from e
            os.environ["PATH"] = self.dll_dir + \
                os.pathsep + os.environ.get("PATH", "")
        try:
            # nama modul sesuai binding yang Anda bangun (rsid_py314)
            import rsid_py
        except ImportError:
            try:
                import importlib
                rsid_py = importlib.import_module("rsid_py314")
            except ImportError as e:
                raise FaceDeviceError(
                    "Modul rsid_py / rsid_py314 tidak bisa di-import. "
                    "Pastikan .pyd dan rsid.dll ada di PYTHONPATH / RSID_DLL_DIR."
                ) from e
        self._rsid = rsid_py

        auth_cls = self._need(rsid_py, "FaceAuthenticator", "rsid_py")
        self._dev = auth_cls()

        # Binding rsid_py milik F455 menerima string port langsung, bukan SerialConfig.
        # Untuk COM10 ke atas, gunakan format device path Windows.
        port = str(self.port).strip()
        if port.upper().startswith("COM"):
            try:
                if int(port[3:]) >= 10:
                    port = rf"\\.\{port.upper()}"
            except ValueError:
                pass

        status = self._need(self._dev, "connect", "FaceAuthenticator")(port)
        # beberapa versi mengembalikan status, beberapa melempar exception
        if status is not None and _sname(status) not in ("Ok", "Success", "None"):
            raise FaceDeviceError(f"connect() gagal: {_sname(status)}")
        self._connected = True

    def disconnect(self) -> None:
        dev, self._dev, self._connected = self._dev, None, False
        if dev is not None:
            fn = getattr(dev, "disconnect", None)
            if fn:
                try:
                    fn()
                except Exception:
                    pass

    def is_connected(self) -> bool:
        return self._connected

    # -- operasi --

    def cancel(self) -> None:
        fn = getattr(self._dev, "cancel",
                     None) if self._dev is not None else None
        if fn:
            try:
                fn()
            except Exception as e:
                print(f">>> [F455] cancel gagal: {e}")

    def _watchdog(self, timeout: float, flag: dict) -> threading.Timer:
        def _fire():
            flag["timeout"] = True
            self.cancel()
        t = threading.Timer(timeout, _fire)
        t.daemon = True
        t.start()
        return t

    def authenticate(self, on_hint: HintCb, timeout: float) -> tuple[str, str]:
        self._require()
        result: dict = {}
        flag: dict = {}

        def on_result(status, user_id=""):
            name = _sname(status)
            if name in self._NONFINAL:
                return
            result["status"], result["user_id"] = name, user_id or ""

        def on_hint_cb(hint, *_):
            on_hint(_sname(hint))

        # Binding F455 menerima callback Python secara langsung melalui keyword.
        timer = self._watchdog(timeout, flag)
        try:
            self._need(self._dev, "authenticate", "FaceAuthenticator")(
                on_result=on_result,
                on_hint=on_hint_cb,
            )
        except FaceDeviceError:
            raise
        except Exception as e:
            if flag.get("timeout"):
                return "timeout", ""
            raise FaceDeviceError(f"authenticate gagal: {e}") from e
        finally:
            timer.cancel()

        if flag.get("timeout") and "status" not in result:
            return "timeout", ""
        name = result.get("status")
        if name is None:
            return "cancelled", ""
        if name == "Success":
            return "recognized", result.get("user_id", "")
        if name in self._UNKNOWN:
            return "unknown", ""
        if name in self._NOFACE:
            return "no_face", ""
        raise FaceDeviceError(
            f"Status autentikasi tidak dikenal dari perangkat: {name}")

    def enroll(self, device_user_id: str, on_hint: HintCb, timeout: float) -> tuple[str, str]:
        self._require()
        result: dict = {}
        flag: dict = {}

        def on_result(status, *_):
            name = _sname(status)
            if name in self._NONFINAL:
                return
            result["status"] = name

        def on_hint_cb(hint, *_):
            on_hint(_sname(hint))

        def on_progress(progress, *_):
            on_hint(f"progress:{_sname(progress)}")

        # Binding F455 menerima callback Python langsung dan user_id sebagai keyword.
        timer = self._watchdog(timeout, flag)
        try:
            self._need(self._dev, "enroll", "FaceAuthenticator")(
                on_result=on_result,
                on_progress=on_progress,
                on_hint=on_hint_cb,
                user_id=device_user_id,
            )
        except FaceDeviceError:
            raise
        except Exception as e:
            if flag.get("timeout"):
                return "timeout", ""
            raise FaceDeviceError(f"enroll gagal: {e}") from e
        finally:
            timer.cancel()

        name = result.get("status")
        if flag.get("timeout") and name is None:
            return "timeout", ""
        if name is None:
            return "cancelled", ""
        if name == "Success":
            return "ok", ""
        return "failed", name

    def remove_user(self, device_user_id: str) -> None:
        self._require()
        self._need(self._dev, "remove_user",
                   "FaceAuthenticator")(device_user_id)

    def remove_all(self) -> None:
        self._require()
        self._need(self._dev, "remove_all_users", "FaceAuthenticator")()

    def query_users(self) -> list[str]:
        self._require()
        return list(self._need(self._dev, "query_user_ids", "FaceAuthenticator")())

    def _require(self):
        if not self._connected or self._dev is None:
            raise FaceDeviceError("F455 belum terhubung")


# ── Mock (tanpa hardware) ─────────────────────────────────────────────────────

class MockBackend:
    """
    Perangkat palsu. `current_face` = "wajah" yang sedang berada di depan kamera
    (token bebas). Hanya untuk pengembangan dan tes otomatis — BUKAN bukti F455 bekerja.
    """
    def __init__(self, current_face: str = "face-A", latency: float = 0.05):
        self.current_face = current_face
        self.latency = latency
        self.users: dict[str, str] = {}          # device_user_id -> face token
        self._connected = False
        self._cancel = threading.Event()
        self.fail_connect = False
        self.fail_remove = False

    def connect(self):
        if self.fail_connect:
            raise FaceDeviceError("mock: perangkat tidak ditemukan")
        self._connected = True

    def disconnect(self): self._connected = False
    def is_connected(self): return self._connected
    def cancel(self): self._cancel.set()

    def _wait(self) -> bool:
        self._cancel.clear()
        end = time.monotonic() + self.latency
        while time.monotonic() < end:
            if self._cancel.is_set():
                return False
            time.sleep(0.005)
        return True

    def authenticate(self, on_hint, timeout):
        if not self._connected: raise FaceDeviceError("F455 belum terhubung")
        on_hint("LookStraight")
        if not self._wait(): return "cancelled", ""
        if self.current_face is None: return "no_face", ""
        for dev_id, face in self.users.items():
            if face == self.current_face:
                return "recognized", dev_id
        return "unknown", ""

    def enroll(self, device_user_id, on_hint, timeout):
        if not self._connected: raise FaceDeviceError("F455 belum terhubung")
        on_hint("LookStraight")
        if not self._wait(): return "cancelled", ""
        if self.current_face is None: return "failed", "NoFaceDetected"
        self.users[device_user_id] = self.current_face
        return "ok", ""

    def remove_user(self, device_user_id):
        if self.fail_remove: raise FaceDeviceError("mock: remove gagal")
        self.users.pop(device_user_id, None)

    def remove_all(self): self.users.clear()
    def query_users(self): return list(self.users)


# ── Service ───────────────────────────────────────────────────────────────────

def create_backend():
    """Backend sesuai RSID_MODE. Tidak ada fallback ke mode lain: kegagalan dilaporkan apa adanya."""
    host = RSID_MODE == "host"
    if FACE_BACKEND == "mock":
        face = os.getenv("MOCK_FACE", "face-A")
        if host:
            from core.rsid_host import MockHostBackend
            return MockHostBackend(current_face=face)
        return MockBackend(current_face=face)
    if host:
        from core.rsid_host import RsidHostBackend      # impor lambat: rsid_host mewarisi RealSenseBackend
        return RsidHostBackend(RSID_PORT, RSID_DLL_DIR, mode="host")
    return RealSenseBackend()


def create_database(host: bool):
    """Setiap mode memiliki database sendiri; keduanya tidak pernah dicampur."""
    if host:
        from core.host_face_store import HostFaceStore
        return HostFaceStore(HOST_FACE_DB, HOST_FACE_DB_KEY)
    return FaceDatabase(DEVICE_FACE_DB, key=FACE_DB_KEY)


class FaceService:
    """
    Semua method *_async menjalankan kerja di worker thread dan memanggil `on_done`
    dari worker thread itu. Pemanggil (UI) wajib mengembalikan ke thread utama
    (lihat InputScreen._post). Hanya satu operasi perangkat berjalan pada satu waktu.
    """

    def __init__(self, db=None, backend=None,
                 timeout: float = FACE_SCAN_TIMEOUT, duplicate_check: bool = FACE_DUPLICATE_CHECK,
                 ambiguity_abort: bool = FACE_MATCH_AMBIGUITY_ABORT,
                 role: str | None = None, remote=None, station_id: str | None = None):
        self.role = role or HOST_NETWORK_ROLE                   # standalone | central | client
        self.station_id = station_id if station_id is not None else STATION_ID
        self.backend = backend or create_backend()
        self.host = hasattr(self.backend, "extract")          # Host Mode = backend punya extract()
        if self.role != "standalone" and not self.host:
            raise FaceDeviceError(f"HOST_NETWORK_ROLE={self.role} membutuhkan RSID_MODE=host")
        self.remote = remote                                    # BiometricClient (role=client)
        if self.role == "client":
            # PC 2 TIDAK punya database biometrik lokal: hanya daftar UID dari pusat (RAM).
            from api.biometric_client import RemoteFaceDirectory
            self.db = db or RemoteFaceDirectory(remote)
            self._remote_ok = False
        else:
            self.db = db or create_database(self.host)
        self.ambiguity_abort = ambiguity_abort
        self.timeout = timeout
        self.duplicate_check = duplicate_check
        # SATU lock bersama: ekstraksi, matching, enrollment, hapus, adaptive update — baik dari UI
        # maupun dari API stasiun lain — tidak pernah mengakses SDK/database secara bersamaan.
        self._op_lock = threading.Lock()
        self._idem: dict[tuple, tuple[float, dict]] = {}       # (station, request_id) → (waktu, hasil)
        self._pin_fails: dict[str, list] = {}
        self.last_error = ""

    # -- status --

    @property
    def busy(self) -> bool:
        return self._op_lock.locked()

    @property
    def connected(self) -> bool:
        return self.backend.is_connected()

    def ensure_connected(self) -> None:
        if not self.backend.is_connected():
            self.backend.connect()
        if self.role == "client":
            self._ensure_remote_ready()

    def close(self):
        try:
            if self.role == "client" and hasattr(self.db, "stop"):
                self.db.stop()
            self.backend.cancel()
            self.backend.disconnect()
        except Exception:
            pass

    # -- role=client: sambungan ke Central Host --

    def _remote_client(self):
        if self.remote is None:
            from api.biometric_client import BiometricClient, BiometricClientError
            try:
                self.remote = BiometricClient(CENTRAL_URL, self.station_id, CENTRAL_TOKEN, CENTRAL_CA_CERT,
                                              CENTRAL_TIMEOUT, CENTRAL_ALLOW_INSECURE_HTTP)
            except BiometricClientError as e:
                raise FaceDeviceError(str(e)) from e
            if hasattr(self.db, "bind"):
                self.db.bind(self.remote)
        return self.remote

    def _ensure_remote_ready(self):
        """Cek Central Host + kompatibilitas SDK sekali per sambungan. Tanpa fallback ke database lokal."""
        from api.biometric_client import BiometricClientError
        if self._remote_ok:
            return
        cli = self._remote_client()
        try:
            info = cli.health()
        except BiometricClientError as e:
            raise FaceDeviceError(f"Central Biometric Host: {e}") from e
        central, mine = info.get("schema") or {}, self.backend.faceprint_schema()
        for k in ("features_len", "reserved_len"):
            if central.get(k) is not None and mine.get(k) is not None and central[k] != mine[k]:
                raise FaceDeviceError(
                    f"SDK/firmware stasiun ini tidak kompatibel dengan Central Host ({k}: {mine[k]} ≠ {central[k]})")
        missing = set(mine.get("feature_types") or []) - set(central.get("feature_types") or [])
        if central.get("feature_types") and missing:
            raise FaceDeviceError(f"Tipe fitur tidak didukung Central Host: {sorted(missing)}")
        self._remote_ok = True
        if hasattr(self.db, "start"):
            self.db.start()

    def _remote_failed(self, e) -> str:
        """Pesan untuk operator; sambungan dianggap perlu diperiksa ulang pada percobaan berikutnya."""
        if getattr(e, "kind", "") in ("offline", "tls", "auth", "incompatible", "config"):
            self._remote_ok = False
        return f"Central Biometric Host: {e}"

    def cancel(self):
        self.backend.cancel()

    # -- eksekusi di worker --

    def _spawn(self, fn: Callable[[], object], on_done: Callable, busy_value):
        if not self._op_lock.acquire(blocking=False):
            on_done(busy_value)
            return False

        def _run():
            try:
                res = fn()
            finally:
                self._op_lock.release()
            on_done(res)

        threading.Thread(target=_run, daemon=True, name="face-op").start()
        return True

    # -- connect --

    def connect_async(self, on_done: Callable[[bool, str], None]):
        def _do():
            try:
                self.ensure_connected()
                self.last_error = ""
                return True, ""
            except Exception as e:
                self.last_error = str(e)
                return False, str(e)
        self._spawn(_do, lambda r: on_done(*r) if isinstance(r, tuple) else on_done(False, "sibuk"),
                    (False, "Perangkat sedang sibuk"))

    # -- authenticate --

    def authenticate(self, on_hint: HintCb = lambda h: None,
                     timeout: float | None = None) -> ScanOutcome:
        """Blocking. Panggil dari worker thread saja."""
        if self.host:
            return self._authenticate_host(on_hint, timeout or self.timeout)
        try:
            self.ensure_connected()
            status, dev_id = self.backend.authenticate(on_hint, timeout or self.timeout)
        except Exception as e:
            self.last_error = str(e)
            return ScanOutcome("error", message=str(e))

        if status == "recognized":
            rec = self.db.get_by_device_id(dev_id)
            if rec is None:
                # Wajah ada di perangkat tapi tautan lokal hilang → anggap tidak dikenali.
                return ScanOutcome("unknown", device_user_id=dev_id,
                                   message="Wajah terdaftar di perangkat tetapi tidak ada di database lokal")
            return ScanOutcome("recognized", uid=rec["uid"], device_user_id=dev_id, record=rec)
        return ScanOutcome(status)

    def authenticate_async(self, on_hint: HintCb, on_done: Callable[[ScanOutcome], None],
                           timeout: float | None = None):
        return self._spawn(lambda: self.authenticate(on_hint, timeout), on_done,
                           ScanOutcome("busy", message="Perangkat sedang sibuk"))

    # -- enroll --

    def enroll(self, uid: str, *, source: str, consent: dict, profile: dict | None = None,
               replace: bool = False, on_hint: HintCb = lambda h: None,
               operator_pin: str = "") -> EnrollOutcome:
        """
        Blocking. Urutan sengaja menjaga konsistensi:
          1. cek UID (tolak jika sudah terdaftar & replace=False)
          2. cek wajah ganda (autentikasi dulu): wajah ini sudah milik UID lain → tolak
          3. hapus enrollment lama bila replace
          4. enroll di perangkat
          5. tulis database; bila gagal → rollback perangkat
        """
        uid = str(uid).strip()
        if not uid:
            return EnrollOutcome("error", message="UID kosong")
        # PIN petugas tidak pernah ikut tersimpan: kunci berawalan "_" dibuang dari consent.
        consent = dict(consent or {})
        operator_pin = operator_pin or consent.get("_operator_pin", "")
        consent = {k: v for k, v in consent.items() if not str(k).startswith("_")}
        if self.role == "client":
            return self._enroll_remote(uid, source, consent, profile, replace, on_hint, operator_pin)
        if self.host:
            return self._enroll_host(uid, source, consent, profile, replace, on_hint)
        dev_id = make_device_user_id(uid)
        try:
            self.ensure_connected()

            if self.db.has(uid) and not replace:
                return EnrollOutcome("duplicate_uid", uid=uid,
                                     message="Peserta ini sudah punya data wajah")

            if self.duplicate_check:
                status, found = self.backend.authenticate(on_hint, self.timeout)
                if status == "recognized":
                    if found != dev_id:
                        owner = self.db.get_by_device_id(found)
                        return EnrollOutcome(
                            "duplicate_face", uid=uid,
                            existing_uid=owner["uid"] if owner else "",
                            message="Wajah ini sudah terdaftar atas peserta lain",
                        )
                elif status == "cancelled":
                    return EnrollOutcome("cancelled", uid=uid)
                # unknown / no_face / timeout → lanjut enroll

            if replace or dev_id in self._safe_query():
                self.backend.remove_user(dev_id)

            status, detail = self.backend.enroll(dev_id, on_hint, self.timeout)
            if status == "cancelled":
                return EnrollOutcome("cancelled", uid=uid)
            if status == "timeout":
                self._best_effort_remove(dev_id)
                return EnrollOutcome("failed", uid=uid, message="Waktu pemindaian habis")
            if status != "ok":
                self._best_effort_remove(dev_id)
                return EnrollOutcome("failed", uid=uid, message=f"Enrollment gagal ({detail})")

            try:
                self.db.add(uid, source=source, consent=consent, profile=profile,
                            device_user_id=dev_id, replace=True)
            except (DuplicateUIDError, FaceDatabaseError, OSError) as e:
                self._best_effort_remove(dev_id)       # rollback agar tidak ada wajah yatim
                return EnrollOutcome("error", uid=uid, message=f"Gagal menyimpan database: {e}")
            return EnrollOutcome("ok", uid=uid)
        except Exception as e:
            self.last_error = str(e)
            return EnrollOutcome("error", uid=uid, message=str(e))

    def enroll_async(self, uid: str, on_done: Callable[[EnrollOutcome], None], *, source: str,
                     consent: dict, profile: dict | None = None, replace: bool = False,
                     on_hint: HintCb = lambda h: None, operator_pin: str = ""):
        return self._spawn(
            lambda: self.enroll(uid, source=source, consent=consent, profile=profile,
                                replace=replace, on_hint=on_hint, operator_pin=operator_pin),
            on_done, EnrollOutcome("busy", uid=uid, message="Perangkat sedang sibuk"),
        )

    # -- delete --

    def delete(self, uid: str, operator_pin: str = "") -> tuple[bool, str]:
        """Hapus wajah dari perangkat DAN database lokal. Blocking."""
        if self.role == "client":
            return self._delete_remote(uid, operator_pin)
        rec = self.db.get(uid)
        if rec is None:
            return True, "Tidak ada data wajah"
        if self.host:                       # faceprint hanya ada di database lokal → hapus tuntas
            self.db.remove(uid)
            return True, "Data wajah dihapus"
        try:
            self.ensure_connected()
            self.backend.remove_user(rec["device_user_id"])
        except Exception as e:
            # Jangan hapus tautan lokal bila data biometrik masih mungkin ada di perangkat.
            return False, f"Gagal menghapus di perangkat: {e}"
        self.db.remove(uid)
        return True, "Data wajah dihapus"

    def delete_async(self, uid: str, on_done: Callable[[bool, str], None], operator_pin: str = ""):
        return self._spawn(lambda: self.delete(uid, operator_pin),
                           lambda r: on_done(*r) if isinstance(r, tuple) else on_done(False, "sibuk"),
                           (False, "Perangkat sedang sibuk"))

    # -- role=client: enrollment & hapus via Central Host --

    def _enroll_remote(self, uid, source, consent, profile, replace, on_hint, operator_pin) -> EnrollOutcome:
        """
        PC 2: ekstraksi di F455 lokal, lalu SATU request ke pusat berisi probe (extract_faceprints_for_auth)
        dan faceprint enrollment (extract_faceprints_for_enroll). Pusat memeriksa duplikasi & menyimpan atomik.
        """
        from api.biometric_client import BiometricClientError, new_request_id
        try:
            self.ensure_connected()
            probe = None
            if self.duplicate_check:
                st, probe = self.backend.extract(False, on_hint, self.timeout)
                if st == "cancelled":
                    return EnrollOutcome("cancelled", uid=uid)
                if st != "ok":
                    probe = None                     # tak ada wajah terbaca untuk probe → pusat yang memutuskan
            status, fp = self.backend.extract(True, on_hint, self.timeout)
            if status == "cancelled":
                return EnrollOutcome("cancelled", uid=uid)
            if status == "timeout":
                return EnrollOutcome("failed", uid=uid, message="Waktu pemindaian habis")
            if status != "ok":
                return EnrollOutcome("failed", uid=uid, message=f"Enrollment gagal ({status})")
            res = self._remote_client().enroll(
                uid=uid, source=source, consent=consent, profile=profile or {}, replace=replace,
                probe=probe, faceprints=fp, operator_pin=operator_pin, request_id=new_request_id())
        except BiometricClientError as e:
            self.last_error = self._remote_failed(e)
            return EnrollOutcome("error", uid=uid, message=self.last_error)
        except Exception as e:
            self.last_error = str(e)
            return EnrollOutcome("error", uid=uid, message=str(e))
        if hasattr(self.db, "invalidate"):
            self.db.invalidate()
        return EnrollOutcome(res.get("status", "error"), uid=uid, existing_uid=str(res.get("existing_uid", "")),
                             message=str(res.get("message", "")))

    def _delete_remote(self, uid: str, operator_pin: str) -> tuple[bool, str]:
        from api.biometric_client import BiometricClientError
        try:
            self.ensure_connected()
            res = self._remote_client().delete(uid, operator_pin)
        except BiometricClientError as e:
            return False, self._remote_failed(e)
        except Exception as e:
            return False, str(e)
        if hasattr(self.db, "invalidate"):
            self.db.invalidate()
        return res.get("status") == "ok", str(res.get("message", ""))

    # ══ API untuk stasiun lain (Central Biometric Host, role=central) ══════════════
    # Semua method di bawah memegang lock bersama (_op_lock) selama bekerja, sehingga tidak pernah
    # berjalan bersamaan dengan ekstraksi/matching dari UI PC 1 maupun permintaan stasiun lain.
    # Tidak ada yang mengembalikan data biometrik; hanya UID/status.

    def _central_guard(self):
        if self.role == "client" or not self.host:
            raise CentralInvalidError("Hanya Central Host (RSID_MODE=host, role central/standalone) yang melayani ini")

    def _central_acquire(self, wait: float):
        if not self._op_lock.acquire(timeout=wait):
            raise CentralBusyError("Central Host sedang dipakai (pemindaian/pendaftaran lain), coba sesaat lagi")

    def external_schema(self) -> dict:
        """Skema faceprint SDK pusat (untuk health & validasi). Butuh F455 pusat terhubung."""
        self._central_guard()
        try:
            self.ensure_connected()
            return self.backend.faceprint_schema()
        except FaceDeviceError as e:
            raise CentralBusyError(f"F455 Central Host belum terhubung: {e}") from e

    def _check_external(self, kind: str, data: dict, schema: dict):
        try:
            if kind == "scan":
                validate_scan_dict(data)
            else:
                validate_faceprint_dict(data)
            check_schema(kind, data, schema)
        except SchemaError as e:
            msg = str(e)
            if "tidak kompatibel" in msg:
                raise CentralIncompatibleError(msg) from e
            raise CentralInvalidError(msg) from e
        except Exception as e:
            raise CentralInvalidError(str(e)) from e

    def verify_operator_pin(self, pin: str, station_id: str = "") -> str:
        """'ok' | 'wrong' | 'locked' | 'unset'. 5 kesalahan dalam 60 dtk mengunci stasiun itu selama 60 dtk."""
        if not ENROLL_REQUIRE_OPERATOR:
            return "ok"
        if not ENROLL_OPERATOR_PIN:
            return "unset"
        now = time.monotonic()
        cnt, first = self._pin_fails.get(station_id, [0, now])
        if now - first > 60:
            cnt, first = 0, now
        if cnt >= 5:
            return "locked"
        if hmac.compare_digest((pin or "").encode(), ENROLL_OPERATOR_PIN.encode()):
            self._pin_fails.pop(station_id, None)
            return "ok"
        self._pin_fails[station_id] = [cnt + 1, first]
        return "wrong"

    def _pin_denied(self, pin: str, station_id: str):
        st = self.verify_operator_pin(pin, station_id)
        if st == "ok":
            return None
        msg = {"wrong": "PIN petugas salah", "locked": "Terlalu banyak PIN salah — tunggu 1 menit",
               "unset": "PIN petugas belum diatur di Central Host (ENROLL_OPERATOR_PIN)"}[st]
        return {"status": "forbidden", "message": msg}

    def _idem_get(self, station_id: str, request_id: str):
        now = time.monotonic()
        for k in [k for k, (t, _) in self._idem.items() if now - t > 900]:
            self._idem.pop(k, None)
        hit = self._idem.get((station_id, request_id))
        return dict(hit[1], replay=True) if hit else None

    def _idem_put(self, station_id: str, request_id: str, result: dict) -> dict:
        if len(self._idem) > 2000:
            self._idem.pop(next(iter(self._idem)), None)
        self._idem[(station_id, request_id)] = (time.monotonic(), result)
        return result

    def match_external_faceprint(self, scan: dict, *, station_id: str = "",
                                 wait: float = CENTRAL_LOCK_WAIT) -> dict:
        """Cocokkan scan dari stasiun lain. Return {status: recognized|unknown|ambiguous, uid?}."""
        self._central_guard()
        self._central_acquire(wait)
        try:
            self.ensure_connected()
            self._check_external("scan", scan, self.backend.faceprint_schema())
            kind, rec = self._resolve_scan(scan)           # termasuk penyimpanan adaptive update
        except FaceDeviceError as e:
            raise CentralBusyError(f"F455 Central Host belum terhubung: {e}") from e
        finally:
            self._op_lock.release()
        print(f">>> [CENTRAL] match dari {station_id or '?'} → {kind}")
        return {"status": kind, **({"uid": rec["uid"]} if rec else {})}

    def enroll_external_faceprint(self, *, uid: str, source: str, consent: dict, profile: dict | None,
                                  replace: bool, probe: dict | None, faceprints: dict,
                                  operator_pin: str = "", station_id: str = "", request_id: str = "",
                                  wait: float = CENTRAL_LOCK_WAIT) -> dict:
        """
        Enrollment dari stasiun lain — ATOMIK di bawah satu lock:
          PIN → skema → replay idempoten → UID ganda → wajah ganda (probe) → simpan (INSERT OR REPLACE satu
          transaksi; faceprint lama tidak dihapus sebelum penggantinya tersimpan).
        """
        self._central_guard()
        uid = str(uid or "").strip()
        if not uid or not request_id:
            raise CentralInvalidError("uid dan request_id wajib")
        self._central_acquire(wait)
        try:
            cached = self._idem_get(station_id, request_id)
            if cached is not None:
                return cached
            denied = self._pin_denied(operator_pin, station_id)
            if denied:
                return denied                              # tidak di-cache: stasiun boleh mencoba PIN lain
            self.ensure_connected()
            schema = self.backend.faceprint_schema()
            self._check_external("faceprints", faceprints, schema)
            if probe is not None:
                self._check_external("scan", probe, schema)
            consent = {k: v for k, v in dict(consent or {}).items() if not str(k).startswith("_")}

            existing = None
            for r in self.db.with_faceprints():
                if r["uid"] == uid:
                    existing = r
                    break
            if existing is not None and existing["faceprint"].get("enroll_descriptor") == faceprints["enroll_descriptor"]:
                return self._idem_put(station_id, request_id, {"status": "ok", "uid": uid, "replay": True})
            if existing is not None and not replace:
                return self._idem_put(station_id, request_id, {
                    "status": "duplicate_uid", "message": "Peserta ini sudah punya data wajah"})
            if self.duplicate_check:
                if probe is None:
                    raise CentralInvalidError("Central Host mewajibkan probe untuk pemeriksaan wajah ganda")
                others = [r for r, _u in self._match_all(probe) if r["uid"] != uid]
                if others:
                    return self._idem_put(station_id, request_id, {
                        "status": "duplicate_face", "existing_uid": others[0]["uid"],
                        "message": "Wajah ini sudah terdaftar atas peserta lain"})
            try:
                self.db.add(uid, source=source, consent=consent, profile=profile or {},
                            replace=True, faceprint=faceprints)
            except (DuplicateUIDError, FaceDatabaseError, OSError) as e:
                return {"status": "error", "message": f"Gagal menyimpan database pusat: {e}"}
            print(f">>> [CENTRAL] enroll dari {station_id or '?'} uid={uid} → ok")
            return self._idem_put(station_id, request_id, {"status": "ok", "uid": uid})
        except FaceDeviceError as e:
            raise CentralBusyError(f"F455 Central Host belum terhubung: {e}") from e
        finally:
            self._op_lock.release()

    def delete_external_faceprint(self, uid: str, *, operator_pin: str = "", station_id: str = "",
                                  request_id: str = "", wait: float = CENTRAL_LOCK_WAIT) -> dict:
        """Hapus faceprint (BUKAN profil di backend). PIN petugas diverifikasi di sini."""
        self._central_guard()
        uid = str(uid or "").strip()
        if not uid or not request_id:
            raise CentralInvalidError("uid dan request_id wajib")
        self._central_acquire(wait)
        try:
            cached = self._idem_get(station_id, request_id)
            if cached is not None:
                return cached
            denied = self._pin_denied(operator_pin, station_id)
            if denied:
                return denied
            removed = self.db.remove(uid)
            print(f">>> [CENTRAL] delete dari {station_id or '?'} uid={uid} → {'ok' if removed else 'tidak ada'}")
            return self._idem_put(station_id, request_id, {
                "status": "ok", "message": "Data wajah dihapus" if removed else "Tidak ada data wajah"})
        finally:
            self._op_lock.release()

    def enrolled_uids(self) -> list[str]:
        """Daftar UID terdaftar (bukan biometrik) — dipakai UI stasiun lain."""
        self._central_guard()
        return sorted(r["uid"] for r in self.db.all())

    # -- Host Mode --

    def _match_all(self, scanned: dict):
        """Cocokkan faceprint hasil scan ke seluruh database. Return list[(record, updated_fp)]."""
        hits = []
        for rec in self.db.with_faceprints():
            matched, upd = self.backend.match(scanned, rec["faceprint"])
            if matched:
                hits.append((rec, upd))
                if not self.ambiguity_abort:
                    break                    # tidak perlu memeriksa sisanya
        return hits

    def _authenticate_host(self, on_hint: HintCb, timeout: float) -> ScanOutcome:
        try:
            self.ensure_connected()
            status, fp = self.backend.extract(False, on_hint, timeout)
            if status != "ok":
                kind = {"no_face": "no_face", "timeout": "timeout", "cancelled": "cancelled",
                        "spoof": "unknown"}.get(status, "error")
                return ScanOutcome(kind, message="" if kind != "error" else "Ekstraksi faceprint gagal")
            if self.role == "client":
                return self._authenticate_remote(fp)
            kind, rec = self._resolve_scan(fp)
        except Exception as e:
            self.last_error = str(e)
            return ScanOutcome("error", message=str(e))

        if kind == "unknown":
            return ScanOutcome("unknown")
        if kind == "ambiguous":
            return ScanOutcome("unknown", message="Wajah cocok ke lebih dari satu peserta — hubungi petugas")
        return ScanOutcome("recognized", uid=rec["uid"], device_user_id=rec.get("device_user_id", ""),
                           record={k: v for k, v in rec.items() if k != "faceprint"})

    def _resolve_scan(self, scan: dict):
        """
        Cocokkan scan ke database lokal. Return ("recognized", rec) | ("unknown", None) | ("ambiguous", None).
        Menyimpan adaptive update bila diminta SDK. Pemanggil WAJIB sudah memegang lock bersama.
        """
        hits = self._match_all(scan)
        if not hits:
            return "unknown", None
        if len(hits) > 1:
            # Satu wajah cocok ke beberapa UID → jangan menebak siapa (risiko salah identitas).
            print(f">>> [FACE] ambigu: wajah cocok ke {len(hits)} UID")
            return "ambiguous", None
        rec, upd = hits[0]
        if upd:
            self.db.update_faceprint(rec["uid"], upd)
        return "recognized", rec

    def _authenticate_remote(self, scan: dict) -> ScanOutcome:
        from api.biometric_client import BiometricClientError
        try:
            res = self._remote_client().match(scan)
        except BiometricClientError as e:
            self.last_error = self._remote_failed(e)
            return ScanOutcome("error", message=self.last_error)
        st = res.get("status")
        if st == "recognized" and res.get("uid"):
            return ScanOutcome("recognized", uid=str(res["uid"]), record={"uid": str(res["uid"])})
        if st == "ambiguous":
            return ScanOutcome("unknown", message="Wajah cocok ke lebih dari satu peserta — hubungi petugas")
        return ScanOutcome("unknown")

    def _enroll_host(self, uid, source, consent, profile, replace, on_hint) -> EnrollOutcome:
        try:
            self.ensure_connected()
            if self.db.has(uid) and not replace:
                return EnrollOutcome("duplicate_uid", uid=uid, message="Peserta ini sudah punya data wajah")

            if self.duplicate_check:
                status, probe = self.backend.extract(False, on_hint, self.timeout)
                if status == "cancelled":
                    return EnrollOutcome("cancelled", uid=uid)
                if status == "ok":
                    others = [(r, u) for r, u in self._match_all(probe) if r["uid"] != uid]
                    if others:
                        return EnrollOutcome("duplicate_face", uid=uid, existing_uid=others[0][0]["uid"],
                                             message="Wajah ini sudah terdaftar atas peserta lain")

            status, fp = self.backend.extract(True, on_hint, self.timeout)
            if status == "cancelled":
                return EnrollOutcome("cancelled", uid=uid)
            if status == "timeout":
                return EnrollOutcome("failed", uid=uid, message="Waktu pemindaian habis")
            if status != "ok":
                return EnrollOutcome("failed", uid=uid, message=f"Enrollment gagal ({status})")
            try:
                self.db.add(uid, source=source, consent=consent, profile=profile,
                            replace=True, faceprint=fp)
            except (DuplicateUIDError, FaceDatabaseError, OSError) as e:
                return EnrollOutcome("error", uid=uid, message=f"Gagal menyimpan database: {e}")
            return EnrollOutcome("ok", uid=uid)
        except Exception as e:
            self.last_error = str(e)
            return EnrollOutcome("error", uid=uid, message=str(e))

    # -- util --

    def _safe_query(self) -> list[str]:
        try:
            return self.backend.query_users()
        except Exception:
            return []

    def _best_effort_remove(self, dev_id: str):
        try:
            self.backend.remove_user(dev_id)
        except Exception as e:
            print(f">>> [F455] rollback remove_user gagal: {e}")


# ── Singleton (dipakai InputScreen yang dibuat ulang saat "ganti pemain") ─────

_SERVICE: FaceService | None = None
_SERVICE_LOCK = threading.Lock()


def get_face_service() -> FaceService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = FaceService()
        return _SERVICE
