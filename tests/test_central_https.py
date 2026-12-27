"""
Central Biometric Host multi-station — HTTPS NYATA di localhost + dua FaceService (PC 1 central, PC 2 client)
dengan perangkat TIRUAN. Ini menguji logika, TLS, autentikasi, atomisitas, dan lock — BUKAN dua F455 fisik.
"""
import http.client, json, ssl, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock

import core.face_service as fs
from api.biometric_client import BiometricClient, BiometricClientError, RemoteFaceDirectory
from core.biometric_server import BiometricServer, CentralConfigError, parse_tokens
from core.face_service import FaceService
from core.face_service_errors import FaceDeviceError
from core.host_face_store import HostFaceStore, generate_key
from core.rsid_host import MockHostBackend

from tests.central_rig import (Rig, patch_pin, CERT, KEY, ROOT, TOK2, TOK3, PIN, CONSENT)


class Base(unittest.TestCase):
    def setUp(self):
        self._patches = patch_pin()
        for p in self._patches: p.start()
        self.rig = Rig().make()

    def tearDown(self):
        self.rig.close()
        for p in self._patches: p.stop()


class CrossStation(Base):
    def test_1_enroll_pc1_authenticate_pc2(self):
        self.assertEqual(self.rig.pc1.enroll("210", source="student", consent=CONSENT).kind, "ok")
        o = self.rig.pc2.authenticate()
        self.assertEqual((o.kind, o.uid), ("recognized", "210"))

    def test_2_enroll_pc2_authenticate_pc1(self):
        r = self.rig.pc2.enroll("211", source="guest", consent=dict(CONSENT, _operator_pin=PIN))
        self.assertEqual(r.kind, "ok", r.message)
        o = self.rig.pc1.authenticate()
        self.assertEqual((o.kind, o.uid), ("recognized", "211"))
        self.assertEqual(self.rig.pc1.db.get("211")["consent"], CONSENT)             # PIN tidak ikut tersimpan
        self.assertNotIn("_operator_pin", json.dumps(self.rig.pc1.db.get("211")))

    def test_pc2_never_creates_local_database(self):
        self.rig.pc2.enroll("211", source="guest", consent=dict(CONSENT, _operator_pin=PIN))
        self.rig.pc2.authenticate(); self.rig.pc2.db.refresh()
        self.assertIsInstance(self.rig.pc2.db, RemoteFaceDirectory)
        self.assertEqual(list(self.rig.client_dir.iterdir()), [])
        self.assertEqual(self.rig.pc2.db.count(), 1)
        self.assertEqual(list(self.rig.pc2.db.all()), [{"uid": "211", "source": "central"}])   # hanya UID
        with self.assertRaises(RuntimeError): self.rig.pc2.db.add("x", source="g", consent={})

    def test_4_unknown_face(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        self.rig.be2.current_face = "Z"
        self.assertEqual(self.rig.pc2.authenticate().kind, "unknown")
        self.assertEqual(self.rig.pc1.db.count(), 1)

    def test_5_duplicate_face_other_uid(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        r = self.rig.pc2.enroll("999", source="guest", consent=dict(CONSENT, _operator_pin=PIN))
        self.assertEqual((r.kind, r.existing_uid), ("duplicate_face", "210"))
        self.assertFalse(self.rig.pc1.db.has("999"))

    def test_6_duplicate_uid_and_atomic_replace(self):
        self.rig.pc2.enroll("210", source="student", consent=dict(CONSENT, _operator_pin=PIN))
        self.rig.be2.current_face = "A3"          # scan baru (pada F455 asli tidak pernah persis sama)
        r = self.rig.pc2.enroll("210", source="student", consent=dict(CONSENT, _operator_pin=PIN))
        self.assertEqual(r.kind, "duplicate_uid")
        self.rig.be2.current_face = "A"
        before = self.rig.pc1.db.with_faceprints()[0]["faceprint"]
        self.rig.be2.current_face = "A2"
        r = self.rig.pc2.enroll("210", source="student", consent=dict(CONSENT, _operator_pin=PIN), replace=True)
        self.assertEqual(r.kind, "ok"); self.assertEqual(self.rig.pc1.db.count(), 1)
        self.assertNotEqual(self.rig.pc1.db.with_faceprints()[0]["faceprint"], before)

    def test_6b_failed_replacement_keeps_old_faceprint(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        old = self.rig.pc1.db.with_faceprints()[0]["faceprint"]
        bad = dict(old, enroll_descriptor="bukan-list")
        with self.assertRaises(BiometricClientError) as e:
            self.rig.cli.enroll(uid="210", source="student", consent=CONSENT, profile={}, replace=True,
                                probe=None, faceprints=bad, operator_pin=PIN)
        self.assertEqual(e.exception.kind, "invalid")
        self.assertEqual(self.rig.pc1.db.with_faceprints()[0]["faceprint"], old)       # lama TIDAK terhapus

    def test_7_adaptive_update_saved_by_central(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        self.rig.be1.update_on_match = True
        self.assertEqual(self.rig.pc2.authenticate().kind, "recognized")
        self.assertEqual(self.rig.pc1.db.get("210")["faceprint_version"], 2)

    def test_8_delete_from_pc2_needs_pin(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        ok, msg = self.rig.pc2.delete("210", operator_pin="0000")
        self.assertFalse(ok); self.assertIn("PIN petugas salah", msg); self.assertTrue(self.rig.pc1.db.has("210"))
        ok, msg = self.rig.pc2.delete("210", operator_pin=PIN)
        self.assertTrue(ok, msg); self.assertFalse(self.rig.pc1.db.has("210"))
        self.assertEqual(self.rig.pc2.authenticate().kind, "unknown")

    def test_pin_lockout_after_five_failures(self):
        for _ in range(5): self.rig.pc2.delete("210", operator_pin="bad")
        ok, msg = self.rig.pc2.delete("210", operator_pin=PIN)
        self.assertFalse(ok); self.assertIn("1 menit", msg)

    def test_enrollment_without_pin_is_forbidden(self):
        r = self.rig.pc2.enroll("211", source="guest", consent=CONSENT)
        self.assertEqual(r.kind, "forbidden"); self.assertEqual(self.rig.pc1.db.count(), 0)

    def test_pin_unset_on_central_locks_enrollment(self):
        with mock.patch.object(fs, "ENROLL_OPERATOR_PIN", ""):
            r = self.rig.pc2.enroll("211", source="guest", consent=dict(CONSENT, _operator_pin="x"))
        self.assertEqual(r.kind, "forbidden"); self.assertIn("belum diatur", r.message)

    def test_idempotent_request_id_replay(self):
        self.rig.be2.connect(); _, fp = self.rig.be2.extract(True, lambda h: None, 2)
        _, probe = self.rig.be2.extract(False, lambda h: None, 2)
        kw = dict(uid="212", source="guest", consent=CONSENT, profile={}, replace=False, probe=probe,
                  operator_pin=PIN, request_id="req-1")
        a = self.rig.cli.enroll(faceprints=fp, **kw)
        b = self.rig.cli.enroll(faceprints=fp, **kw)          # klien mengirim ulang setelah timeout
        self.assertEqual(a["status"], "ok"); self.assertEqual(b["status"], "ok"); self.assertTrue(b.get("replay"))
        self.assertEqual(self.rig.pc1.db.count(), 1)

    def test_replay_survives_central_restart(self):
        self.rig.be2.connect(); _, fp = self.rig.be2.extract(True, lambda h: None, 2)
        _, probe = self.rig.be2.extract(False, lambda h: None, 2)
        kw = dict(uid="212", source="guest", consent=CONSENT, profile={}, replace=False, probe=probe,
                  faceprints=fp, operator_pin=PIN, request_id="req-restart")
        self.assertEqual(self.rig.cli.enroll(**kw)["status"], "ok")
        self.rig.stop_central(); self.rig.start_central()
        self.rig.cli.url = f"https://127.0.0.1:{self.rig.server.port}"
        again = self.rig.cli.enroll(**kw)                      # cache request_id hilang, isi sama → tetap ok
        self.assertEqual(again["status"], "ok"); self.assertEqual(self.rig.pc1.db.count(), 1)


class Concurrency(Base):
    def test_9_simultaneous_authentications_are_serialized(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        active, peak = [0], [0]
        guard = threading.Lock()
        orig = self.rig.be1.match

        def slow_match(scan, stored):
            with guard:
                active[0] += 1; peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            try: return orig(scan, stored)
            finally:
                with guard: active[0] -= 1
        self.rig.be1.match = slow_match
        cli3 = BiometricClient(f"https://127.0.0.1:{self.rig.server.port}", "station3", TOK3, CERT, timeout=5)
        pc3 = FaceService(backend=MockHostBackend("A", latency=0.01), role="client", remote=cli3,
                          station_id="station3", timeout=2)
        results, done = [], threading.Event()
        ui_done = []

        def run(svc): results.append(svc.authenticate().kind)
        ts = [threading.Thread(target=run, args=(self.rig.pc2,)), threading.Thread(target=run, args=(pc3,))]
        self.rig.pc1.authenticate_async(lambda h: None, lambda o: ui_done.append(o.kind))   # UI PC 1 ikut bersamaan
        for t in ts: t.start()
        for t in ts: t.join(10)
        time.sleep(0.5)
        self.assertEqual(sorted(results), ["recognized", "recognized"])
        self.assertEqual(ui_done, ["recognized"])
        self.assertEqual(peak[0], 1, "matching dari UI & API tidak boleh berjalan bersamaan")

    def test_busy_when_shared_lock_is_held_returns_503_not_corruption(self):
        self.rig.stop_central(); self.rig.start_central(lock_wait=0.2)
        self.rig.cli.url = f"https://127.0.0.1:{self.rig.server.port}"
        self.rig.pc2._remote_ok = False
        self.rig.pc1._op_lock.acquire()
        try:
            o = self.rig.pc2.authenticate()
        finally:
            self.rig.pc1._op_lock.release()
        self.assertEqual(o.kind, "error"); self.assertIn("sedang dipakai", o.message)
        self.assertEqual(self.rig.pc2.authenticate().kind, "unknown")                  # pulih setelah lock bebas


class Resilience(Base):
    def test_10_central_offline_no_silent_fallback(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        self.assertEqual(self.rig.pc2.authenticate().kind, "recognized")
        self.rig.stop_central()
        o = self.rig.pc2.authenticate()
        self.assertEqual(o.kind, "error"); self.assertIn("Central", o.message)
        self.assertEqual(list(self.rig.client_dir.iterdir()), [])                       # tidak ada DB lokal dibuat
        r = self.rig.pc2.enroll("300", source="guest", consent=dict(CONSENT, _operator_pin=PIN))
        self.assertEqual(r.kind, "error")

    def test_11_restart_central_recovers_sqlite_and_clients_reconnect(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        self.rig.stop_central()
        self.assertEqual(self.rig.pc2.authenticate().kind, "error")
        self.rig.start_central()                                    # proses baru, file SQLite sama, port sama
        o = self.rig.pc2.authenticate()
        self.assertEqual((o.kind, o.uid), ("recognized", "210"))

    def test_incompatible_sdk_schema_refused_by_client(self):
        class Wide(MockHostBackend):
            def faceprint_schema(self): return dict(super().faceprint_schema(), features_len=300, reserved_len=5)
        class Narrow(MockHostBackend):
            def faceprint_schema(self): return dict(super().faceprint_schema(), features_len=259, reserved_len=5)
        r = Rig().make(central_backend=Wide("A"), client_backend=Narrow("A"))
        try:
            o = r.pc2.authenticate()
            self.assertEqual(o.kind, "error"); self.assertIn("tidak kompatibel", o.message)
        finally: r.close()

    def test_central_rejects_incompatible_scan(self):
        class Strict(MockHostBackend):
            def faceprint_schema(self): return dict(super().faceprint_schema(), features_len=259, reserved_len=5)
        r = Rig().make(central_backend=Strict("A"))
        try:
            with self.assertRaises(BiometricClientError) as e:
                r.cli.match({"version": 8, "features_type": 1, "flags": 0, "features": [1, 2, 3]})
            self.assertEqual(e.exception.kind, "incompatible")
        finally: r.close()


class Security(Base):
    def _req(self, method, path, headers=None, body=None, raw=None):
        ctx = ssl.create_default_context(cafile=CERT)
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT                     # sertifikat harus lolos mode ketat OpenSSL
        c = http.client.HTTPSConnection("127.0.0.1", self.rig.server.port, context=ctx, timeout=5)
        payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
        c.request(method, path, body=payload, headers=headers or {})
        r = c.getresponse(); data = r.read(); c.close()
        return r.status, data

    def _h(self, sid="station2", tok=TOK2): return {"X-Station-Id": sid, "Authorization": f"Bearer {tok}",
                                                    "Content-Type": "application/json"}

    def test_tls_certificate_passes_strict_verification_and_requires_tls(self):
        self.assertEqual(self._req("GET", "/v1/health", self._h())[0], 200)
        with self.assertRaises(Exception):                                  # HTTP polos ke port HTTPS ditolak
            c = http.client.HTTPConnection("127.0.0.1", self.rig.server.port, timeout=3)
            c.request("GET", "/v1/health", headers=self._h()); c.getresponse().read()

    def test_untrusted_server_certificate_rejected_by_client(self):
        other = Path(tempfile.mkdtemp())
        subprocess.run([sys.executable, str(ROOT / "tools" / "make_central_cert.py"), "--ip", "127.0.0.1",
                        "--out", str(other)], check=True, capture_output=True)
        cli = BiometricClient(f"https://127.0.0.1:{self.rig.server.port}", "station2", TOK2,
                              str(other / "central.crt"), timeout=3)
        with self.assertRaises(BiometricClientError) as e: cli.health()
        self.assertEqual(e.exception.kind, "tls")

    def test_authentication_matrix(self):
        self.assertEqual(self._req("GET", "/v1/health")[0], 401)                                  # tanpa token
        self.assertEqual(self._req("GET", "/v1/health", self._h(tok="salah" * 9))[0], 401)         # token salah
        self.assertEqual(self._req("GET", "/v1/health", self._h("station2", TOK3))[0], 401)        # token stasiun lain
        self.assertEqual(self._req("GET", "/v1/health", self._h("station9", TOK2))[0], 401)        # station_id tak dikenal
        self.assertEqual(self._req("POST", "/v1/delete", self._h(), {"station_id": "station3", "uid": "1",
                                                                      "request_id": "r"})[0], 401)  # body ≠ header
        self.assertEqual(self._req("GET", "/v1/health", self._h("station3", TOK3))[0], 200)

    def test_ip_allowlist_private_lan_only(self):
        self.rig.stop_central()
        import ipaddress
        self.rig.start_central(networks=[ipaddress.ip_network("10.0.0.0/8")])
        self.assertEqual(self._req("GET", "/v1/health", self._h())[0], 403)

    def test_body_limit_and_bad_json(self):
        self.assertEqual(self._req("POST", "/v1/match", self._h(), raw="x" * (300 * 1024))[0], 413)
        self.assertEqual(self._req("POST", "/v1/match", self._h(), raw="{bukan json")[0], 400)
        self.assertEqual(self._req("POST", "/v1/nope", self._h(), {})[0], 404)

    def test_failed_auth_rate_limit(self):
        for _ in range(10): self._req("GET", "/v1/health", self._h(tok="x" * 30))
        self.assertEqual(self._req("GET", "/v1/health", self._h())[0], 429)

    def test_responses_and_logs_never_contain_biometrics_or_pins(self):
        self.rig.pc2.enroll("211", source="guest", consent=dict(CONSENT, _operator_pin=PIN))
        self.rig.be2.connect(); _, fp = self.rig.be2.extract(False, lambda h: None, 2)
        code, raw = self._req("POST", "/v1/match", self._h(), {"request_id": "r", "station_id": "station2", "scan": fp})
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual(set(body), {"status", "uid"})
        for forbidden in (b"features", b"descriptor", b"faceprint"): self.assertNotIn(forbidden, raw)
        log = "\n".join(self.rig.logs)
        self.assertIn("station2", log)
        for secret in (PIN, TOK2, "features", "descriptor", str(fp["features"][:3])): self.assertNotIn(secret, log)

    def test_server_refuses_bad_configuration(self):
        mk = lambda **kw: BiometricServer(self.rig.pc1, host="127.0.0.1", port=0, **{**dict(
            cert=CERT, key=KEY, tokens={"station2": TOK2}), **kw})
        with self.assertRaises(CentralConfigError): mk(tokens={})
        with self.assertRaises(CentralConfigError): mk(tokens={"station2": "pendek"})
        with self.assertRaises(CentralConfigError): mk(tokens={"station2": TOK2, "station3": TOK2})
        with self.assertRaises(CentralConfigError): mk(tabdt_station_key=TOK2)                   # token ≠ key TABDT
        with self.assertRaises(CentralConfigError): mk(cert="", key="")                          # TLS wajib
        with self.assertRaises(CentralConfigError): parse_tokens("station2-tanpa-titik-dua")
        mk(cert="", key="", allow_insecure=True)                                                 # hanya bila eksplisit

    def test_client_config_validation(self):
        for kw in (dict(url="http://127.0.0.1:1", token=TOK2), dict(url="", token=TOK2),
                   dict(url="https://x", token=""), dict(url="https://x", token=TOK2, ca_cert="/tidak/ada.pem")):
            kw = dict(dict(station_id="station2", ca_cert=""), **kw)
            with self.assertRaises(BiometricClientError) as e: BiometricClient(**kw)
            self.assertEqual(e.exception.kind, "config")

    def test_only_central_serves_external_requests(self):
        with self.assertRaises(Exception): self.rig.pc2.match_external_faceprint({})


if __name__ == "__main__":
    unittest.main()
