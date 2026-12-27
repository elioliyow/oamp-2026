"""Rig Central Host (PC 1) + client (PC 2) bersama untuk tes HTTPS & GUI."""
import subprocess, sys, tempfile, threading
from pathlib import Path
from unittest import mock

import core.face_service as fs
from api.biometric_client import BiometricClient
from core.biometric_server import BiometricServer
from core.face_service import FaceService
from core.host_face_store import HostFaceStore, generate_key
from core.rsid_host import MockHostBackend

ROOT = Path(__file__).resolve().parent.parent
TOK2, TOK3 = "t2-" + "a" * 40, "t3-" + "b" * 40
PIN = "2468"
CONSENT = {"version": "1.0", "subject": "self"}

_CERT_DIR = Path(tempfile.mkdtemp())
subprocess.run([sys.executable, str(ROOT / "tools" / "make_central_cert.py"), "--ip", "127.0.0.1",
                "--out", str(_CERT_DIR)], check=True, capture_output=True)
CERT, KEY = str(_CERT_DIR / "central.crt"), str(_CERT_DIR / "central.key")


class Rig:
    """PC 1 (central + station 1) dan PC 2 (client) dengan kamera 'F455' masing-masing."""

    def make(self, face1="A", face2="A", networks=None, lock_wait=2.0, central_backend=None, client_backend=None):
        self.dir = Path(tempfile.mkdtemp())
        self.key = generate_key()
        self.db_path = self.dir / "host_faceprints.db"
        self.be1 = central_backend or MockHostBackend(current_face=face1, latency=0.01)
        self.be2 = client_backend or MockHostBackend(current_face=face2, latency=0.01)
        self.logs: list[str] = []
        self.start_central()
        self.client_dir = Path(tempfile.mkdtemp())          # PC 2 tidak boleh menulis apa pun di sini
        self.cli = BiometricClient(f"https://127.0.0.1:{self.server.port}", "station2", TOK2, CERT, timeout=5)
        self.pc2 = FaceService(backend=self.be2, role="client", remote=self.cli, station_id="station2", timeout=2)
        return self

    def start_central(self, networks=None, lock_wait=2.0):
        self.pc1 = FaceService(db=HostFaceStore(self.db_path, self.key), backend=self.be1,
                               role="central", station_id="station1", timeout=2)
        self.server = BiometricServer(
            self.pc1, host="127.0.0.1", port=getattr(self, "_port", 0), cert=CERT, key=KEY,
            tokens={"station2": TOK2, "station3": TOK3}, allowed_networks=networks, lock_wait=lock_wait,
            log=self.logs.append)
        self.server.start()
        self._port = self.server.port

    def stop_central(self): self.server.stop()

    def close(self):
        try: self.server.stop()
        except Exception: pass


def patch_pin(pin=PIN, require=True):
    return [mock.patch.object(fs, "ENROLL_OPERATOR_PIN", pin), mock.patch.object(fs, "ENROLL_REQUIRE_OPERATOR", require)]


