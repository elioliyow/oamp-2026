"""
core/biometric_server.py — Central Biometric Host: API HTTPS untuk stasiun lain (PC 2, ...).

Berjalan DI DALAM proses OAMP PC 1 (role=central) dan memakai instance FaceService yang SAMA dengan UI
Station 1: satu koneksi COM, satu RsidHostBackend, satu HostFaceStore, satu lock bersama
(FaceService._op_lock). Server tidak membuat koneksi F455 atau database sendiri.

Keamanan
  * HTTPS (TLS >= 1.2). Tanpa sertifikat+kunci server menolak start (kecuali CENTRAL_ALLOW_INSECURE_HTTP,
    hanya untuk uji lokal).
  * Token unik per stasiun (Authorization: Bearer) + header X-Station-Id yang harus cocok dengan token dan
    dengan station_id di body. Token ≠ STATION_API_KEY TABDT (ditolak bila sama).
  * Hanya alamat LAN privat (CENTRAL_ALLOWED_NETWORKS) — selain firewall OS.
  * Body tidak pernah dicatat; log hanya: stasiun, metode, path, status.
  * Respons tidak pernah memuat faceprint — hanya UID/status.
  * Batas ukuran body 256 KB, rate-limit kegagalan autentikasi per IP, batas percobaan PIN di FaceService.
Endpoint (JSON):
  GET  /v1/health     skema SDK pusat (untuk uji kompatibilitas) + jumlah terdaftar
  GET  /v1/enrolled   daftar UID terdaftar
  POST /v1/match      {request_id, station_id, scan}            → {status: recognized|unknown|ambiguous, uid?}
  POST /v1/enroll     {request_id, station_id, uid, source, consent, profile, replace, probe, faceprints, operator_pin}
  POST /v1/delete     {request_id, station_id, uid, operator_pin}
"""

from __future__ import annotations
import hmac
import ipaddress
import json
import os
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core.face_service_errors import (
    FaceDeviceError, CentralBusyError, CentralInvalidError, CentralIncompatibleError,
)

MAX_BODY = 256 * 1024
MIN_TOKEN_LEN = 24


class CentralConfigError(Exception):
    pass


def parse_tokens(spec: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        sid, sep, tok = part.partition(":")
        sid, tok = sid.strip(), tok.strip()
        if not sep or not sid or not tok:
            raise CentralConfigError(f"CENTRAL_STATION_TOKENS salah format di '{part[:12]}…' (harus station2:token)")
        if sid in out:
            raise CentralConfigError(f"Station '{sid}' muncul dua kali di CENTRAL_STATION_TOKENS")
        out[sid] = tok
    return out


def parse_networks(spec: str):
    nets = []
    for part in (spec or "").split(","):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError as e:
                raise CentralConfigError(f"CENTRAL_ALLOWED_NETWORKS tidak valid: {part} ({e})") from e
    return nets


class BiometricServer:
    def __init__(self, service, *, host: str = "0.0.0.0", port: int = 8443, cert: str = "", key: str = "",
                 tokens: dict[str, str] | None = None, allowed_networks=None, allow_insecure: bool = False,
                 lock_wait: float = 8.0, tabdt_station_key: str = "", log=print):
        self.service = service
        self.host, self.port, self.cert, self.key = host, port, cert, key
        self.tokens = dict(tokens or {})
        self.networks = list(allowed_networks if allowed_networks is not None else parse_networks(
            "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"))
        self.allow_insecure = allow_insecure
        self.lock_wait = lock_wait
        self.log = log
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._auth_fail: dict[str, list] = {}
        self._fail_lock = threading.Lock()
        self._conns: set = set()                    # koneksi keep-alive aktif (ditutup saat stop())
        self._conns_lock = threading.Lock()
        self._validate(tabdt_station_key)

    # ── validasi konfigurasi (gagal keras, tidak diam-diam) ───────────────────

    def _validate(self, tabdt_key: str):
        if self.service.role == "client" or not self.service.host:
            raise CentralConfigError("Central Host butuh RSID_MODE=host dan role central/standalone")
        if not self.tokens:
            raise CentralConfigError("CENTRAL_STATION_TOKENS kosong — tidak ada stasiun yang boleh terhubung "
                                     "(format: station2:token,station3:token)")
        seen = set()
        for sid, tok in self.tokens.items():
            if len(tok) < MIN_TOKEN_LEN:
                raise CentralConfigError(f"Token stasiun '{sid}' terlalu pendek (minimal {MIN_TOKEN_LEN} karakter). "
                                         "Buat: python -c \"import secrets;print(secrets.token_urlsafe(32))\"")
            if tok in seen:
                raise CentralConfigError("Token harus UNIK per stasiun (ada token yang sama dipakai dua stasiun)")
            if tabdt_key and hmac.compare_digest(tok.encode(), tabdt_key.encode()):
                raise CentralConfigError(f"Token stasiun '{sid}' sama dengan STATION_API_KEY TABDT — pisahkan keduanya")
            seen.add(tok)
        if not self.allow_insecure:
            for label, path in (("CENTRAL_TLS_CERT", self.cert), ("CENTRAL_TLS_KEY", self.key)):
                if not path or not os.path.isfile(path):
                    raise CentralConfigError(
                        f"{label} tidak ditemukan ({path or 'kosong'}). Buat sertifikat: "
                        "python tools/make_central_cert.py --ip <IP-PC1> --out certs")

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def start(self):
        outer = self

        class Handler(_Handler):
            server_ref = outer

        httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        httpd.daemon_threads = True
        if not self.allow_insecure:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(self.cert, self.key)
            # handshake dilakukan di thread handler (bukan di thread accept) agar klien lambat tidak menahan server
            httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="central-api")
        self._thread.start()
        scheme = "http (TIDAK AMAN, uji lokal)" if self.allow_insecure else "https"
        self.log(f">>> [CENTRAL] Central Biometric Host aktif: {scheme}://{self.host}:{self.port} "
                 f"stasiun terdaftar: {', '.join(sorted(self.tokens))}")

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        with self._conns_lock:                      # putuskan koneksi keep-alive: server benar-benar berhenti
            conns, self._conns = list(self._conns), set()
        for c in conns:
            try:
                c.shutdown(2)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass

    # ── autentikasi ───────────────────────────────────────────────────────────

    def ip_allowed(self, ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip.split("%")[0])
        except ValueError:
            return False
        return any(addr in n for n in self.networks)

    def _blocked(self, ip: str) -> bool:
        with self._fail_lock:
            cnt, first = self._auth_fail.get(ip, [0, time.monotonic()])
            if time.monotonic() - first > 60:
                self._auth_fail.pop(ip, None)
                return False
            return cnt >= 10

    def _note_fail(self, ip: str):
        with self._fail_lock:
            cnt, first = self._auth_fail.get(ip, [0, time.monotonic()])
            if time.monotonic() - first > 60:
                cnt, first = 0, time.monotonic()
            self._auth_fail[ip] = [cnt + 1, first]

    def authenticate(self, station_id: str, bearer: str) -> bool:
        expected = self.tokens.get(station_id or "", "")
        ok = hmac.compare_digest((bearer or "").encode(), (expected or "x" * MIN_TOKEN_LEN).encode())
        return bool(expected) and ok


class _Handler(BaseHTTPRequestHandler):
    server_ref: BiometricServer
    protocol_version = "HTTP/1.1"
    timeout = 30                      # tidak ada koneksi yang menggantung

    def setup(self):
        super().setup()
        with self.server_ref._conns_lock:
            self.server_ref._conns.add(self.connection)

    def finish(self):
        with self.server_ref._conns_lock:
            self.server_ref._conns.discard(self.connection)
        try:
            super().finish()
        except OSError:
            pass

    # Log hanya metadata — TIDAK PERNAH body (berisi faceprint).
    def log_message(self, fmt, *args):
        return

    def _log(self, status: int):
        sid = getattr(self, "_station", "-")
        self.server_ref.log(f">>> [CENTRAL] {sid} {self.command} {self.path} → {status}")

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        self._log(status)

    def _err(self, status: int, message: str):
        self._send(status, {"status": "error", "message": message})

    def _auth(self) -> bool:
        srv = self.server_ref
        ip = self.client_address[0]
        if srv._blocked(ip):
            self._err(429, "Terlalu banyak percobaan gagal")
            return False
        if not srv.ip_allowed(ip):
            self._err(403, "Alamat tidak diizinkan")
            return False
        sid = self.headers.get("X-Station-Id", "")
        bearer = self.headers.get("Authorization", "")
        bearer = bearer[7:] if bearer.startswith("Bearer ") else ""
        if not srv.authenticate(sid, bearer):
            srv._note_fail(ip)
            self._err(401, "Autentikasi gagal")
            return False
        self._station = sid
        return True

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self._err(413, "Body terlalu besar")
            return None
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except (ValueError, UnicodeDecodeError):
            self._err(400, "Body bukan JSON yang valid")
            return None
        if not isinstance(body, dict):
            self._err(400, "Body harus objek JSON")
            return None
        if body.get("station_id", self._station) != self._station:
            self._err(401, "station_id tidak sesuai dengan token")
            return None
        return body

    def do_GET(self):
        if not self._auth():
            return
        self._dispatch({"/v1/health": self._health, "/v1/enrolled": self._enrolled}, None)

    def do_POST(self):
        if not self._auth():
            return
        body = self._read_json()
        if body is None:
            return
        self._dispatch({"/v1/match": self._match, "/v1/enroll": self._enroll, "/v1/delete": self._delete}, body)

    def _dispatch(self, routes: dict, body):
        fn = routes.get(self.path.split("?")[0])
        if fn is None:
            return self._err(404, "Endpoint tidak ada")
        try:
            result = fn(body)
        except CentralBusyError as e:
            return self._err(503, str(e))
        except CentralInvalidError as e:
            return self._err(400, str(e))
        except CentralIncompatibleError as e:
            return self._err(409, str(e))
        except FaceDeviceError as e:
            return self._err(503, f"F455 Central Host: {e}")
        except Exception as e:                      # jangan membocorkan isi permintaan ke respons/log
            self.server_ref.log(f">>> [CENTRAL] kesalahan internal: {type(e).__name__}")
            return self._err(500, "Kesalahan internal Central Host")
        self._send(200, result)

    # ── handler endpoint ──────────────────────────────────────────────────────

    def _health(self, _b):
        svc = self.server_ref.service
        return {"ok": True, "role": svc.role, "schema": svc.external_schema(), "enrolled": len(svc.enrolled_uids())}

    def _enrolled(self, _b):
        return {"uids": self.server_ref.service.enrolled_uids()}

    @staticmethod
    def _req(body: dict, key: str, typ, required=True):
        v = body.get(key)
        if v is None and not required:
            return None
        if not isinstance(v, typ) or isinstance(v, bool) and typ is not bool:
            raise CentralInvalidError(f"field '{key}' tidak valid")
        return v

    def _match(self, body):
        scan = self._req(body, "scan", dict)
        return self.server_ref.service.match_external_faceprint(
            scan, station_id=self._station, wait=self.server_ref.lock_wait)

    def _enroll(self, body):
        r = self._req
        uid = r(body, "uid", str)
        source = r(body, "source", str)
        if source not in ("student", "guest"):
            raise CentralInvalidError("source harus student atau guest")
        return self.server_ref.service.enroll_external_faceprint(
            uid=uid, source=source, consent=r(body, "consent", dict), profile=r(body, "profile", dict, False) or {},
            replace=bool(r(body, "replace", bool, False)), probe=r(body, "probe", dict, False),
            faceprints=r(body, "faceprints", dict), operator_pin=str(body.get("operator_pin") or ""),
            station_id=self._station, request_id=r(body, "request_id", str)[:64],
            wait=self.server_ref.lock_wait)

    def _delete(self, body):
        return self.server_ref.service.delete_external_faceprint(
            self._req(body, "uid", str), operator_pin=str(body.get("operator_pin") or ""),
            station_id=self._station, request_id=self._req(body, "request_id", str)[:64],
            wait=self.server_ref.lock_wait)


# ── Pembuat dari konfigurasi .env (dipakai main.py) ───────────────────────────

def create_server_from_config(service) -> BiometricServer:
    import config
    return BiometricServer(
        service, host=config.CENTRAL_BIND_HOST, port=config.CENTRAL_PORT,
        cert=config.CENTRAL_TLS_CERT, key=config.CENTRAL_TLS_KEY,
        tokens=parse_tokens(config.CENTRAL_STATION_TOKENS),
        allowed_networks=parse_networks(config.CENTRAL_ALLOWED_NETWORKS),
        allow_insecure=config.CENTRAL_ALLOW_INSECURE_HTTP, lock_wait=config.CENTRAL_LOCK_WAIT,
        tabdt_station_key=config.STATION_API_KEY,
    )
