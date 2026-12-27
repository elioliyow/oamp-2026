"""Pemilihan mode lewat .env: validasi, database terpisah, tanpa fallback diam-diam."""
import importlib, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock


def load_config(env: dict):
    """Muat ulang config dengan env tertentu (load_dotenv dinetralkan agar .env pengguna tidak ikut)."""
    for k in ("RSID_MODE", "HOST_FACE_DB", "HOST_FACE_DB_KEY", "DEVICE_FACE_DB", "FACE_DB_PATH", "HOST_NETWORK_ROLE", "STATION_ID"):
        os.environ.pop(k, None)
    with mock.patch.dict(os.environ, env, clear=False), mock.patch("dotenv.load_dotenv", lambda *a, **k: None):
        sys.modules.pop("config", None)
        return importlib.import_module("config")


class Mode(unittest.TestCase):
    def tearDown(self):
        for k in ("RSID_MODE", "HOST_FACE_DB", "HOST_FACE_DB_KEY", "DEVICE_FACE_DB", "HOST_NETWORK_ROLE", "STATION_ID"):
            os.environ.pop(k, None)
        sys.modules.pop("config", None)

    def test_default_is_device(self):
        self.assertEqual(load_config({}).RSID_MODE, "device")

    def test_valid_values_case_insensitive(self):
        self.assertEqual(load_config({"RSID_MODE": "HOST"}).RSID_MODE, "host")
        self.assertEqual(load_config({"RSID_MODE": "device"}).RSID_MODE, "device")

    def test_invalid_value_stops_app(self):
        for bad in ("hybrid", "auto", "both"):
            with self.assertRaises(RuntimeError) as e: load_config({"RSID_MODE": bad})
            self.assertIn("device", str(e.exception))

    def test_each_mode_has_its_own_database_file(self):
        c = load_config({})
        self.assertEqual(c.DEVICE_FACE_DB.name, "faces_db.json"); self.assertEqual(c.HOST_FACE_DB.name, "host_faceprints.db")
        self.assertNotEqual(c.DEVICE_FACE_DB, c.HOST_FACE_DB)
        c = load_config({"HOST_FACE_DB": "data/x.db", "DEVICE_FACE_DB": "data/y.json"})
        self.assertEqual((c.HOST_FACE_DB.name, c.DEVICE_FACE_DB.name), ("x.db", "y.json"))

    def test_legacy_face_db_path_still_honoured(self):
        self.assertEqual(load_config({"FACE_DB_PATH": "data/legacy.json"}).DEVICE_FACE_DB.name, "legacy.json")


class Role(unittest.TestCase):
    def tearDown(self):
        for k in ("RSID_MODE", "HOST_NETWORK_ROLE", "HOST_FACE_DB_KEY", "STATION_ID"):
            os.environ.pop(k, None)
        sys.modules.pop("config", None)

    def test_default_standalone_and_device_mode_unchanged(self):
        c = load_config({}); self.assertEqual((c.RSID_MODE, c.HOST_NETWORK_ROLE), ("device", "standalone"))
        c = load_config({"RSID_MODE": "host"}); self.assertEqual(c.HOST_NETWORK_ROLE, "standalone")

    def test_valid_roles_require_host_mode(self):
        for role in ("central", "client", "STANDALONE"):
            c = load_config({"RSID_MODE": "host", "HOST_NETWORK_ROLE": role}); self.assertEqual(c.HOST_NETWORK_ROLE, role.lower())
        for role in ("central", "client"):
            with self.assertRaises(RuntimeError) as e: load_config({"RSID_MODE": "device", "HOST_NETWORK_ROLE": role})
            self.assertIn("RSID_MODE=host", str(e.exception))

    def test_invalid_role_stops_app(self):
        with self.assertRaises(RuntimeError): load_config({"RSID_MODE": "host", "HOST_NETWORK_ROLE": "master"})

    def test_client_must_not_hold_the_encryption_key(self):
        with self.assertRaises(RuntimeError) as e:
            load_config({"RSID_MODE": "host", "HOST_NETWORK_ROLE": "client", "HOST_FACE_DB_KEY": "abc"})
        self.assertIn("hanya boleh ada di PC 1", str(e.exception))
        load_config({"RSID_MODE": "host", "HOST_NETWORK_ROLE": "central", "HOST_FACE_DB_KEY": "abc"})

    def test_station_id_defaults(self):
        self.assertEqual(load_config({"RSID_MODE": "host", "HOST_NETWORK_ROLE": "central"}).STATION_ID, "station1")
        self.assertEqual(load_config({"RSID_MODE": "host", "HOST_NETWORK_ROLE": "client"}).STATION_ID, "")


class Factories(unittest.TestCase):
    def test_device_mode_builds_device_backend_and_json_db(self):
        import core.face_service as fs
        from core.face_database import FaceDatabase
        d = Path(tempfile.mkdtemp())
        with mock.patch.object(fs, "RSID_MODE", "device"), mock.patch.object(fs, "FACE_BACKEND", "rsid"), \
                mock.patch.object(fs, "DEVICE_FACE_DB", d / "faces_db.json"), mock.patch.object(fs, "FACE_DB_KEY", ""):
            self.assertIsInstance(fs.create_backend(), fs.RealSenseBackend)
            self.assertNotIn("Host", type(fs.create_backend()).__name__)
            self.assertIsInstance(fs.create_database(False), FaceDatabase)

    def test_host_mode_builds_host_backend_and_sqlite_db_and_needs_key(self):
        import core.face_service as fs
        from core.host_face_store import HostFaceStore, generate_key
        from core.face_database import FaceDatabaseError
        d = Path(tempfile.mkdtemp())
        with mock.patch.object(fs, "RSID_MODE", "host"), mock.patch.object(fs, "FACE_BACKEND", "rsid"), \
                mock.patch.object(fs, "HOST_FACE_DB", d / "h.db"):
            self.assertEqual(type(fs.create_backend()).__name__, "RsidHostBackend")
            with mock.patch.object(fs, "HOST_FACE_DB_KEY", ""):
                with self.assertRaises(FaceDatabaseError): fs.create_database(True)       # tanpa kunci = berhenti
            with mock.patch.object(fs, "HOST_FACE_DB_KEY", generate_key()):
                self.assertIsInstance(fs.create_database(True), HostFaceStore)

    def test_switching_mode_does_not_touch_other_modes_data(self):
        import core.face_service as fs
        from core.face_database import FaceDatabase
        from core.host_face_store import HostFaceStore, generate_key
        from core.rsid_host import mock_faceprint
        d = Path(tempfile.mkdtemp()); key = generate_key()
        dev = FaceDatabase(d / "faces_db.json", key=""); dev.add("1", source="guest", consent={})
        host = HostFaceStore(d / "h.db", key); host.add("2", source="guest", consent={}, faceprint=mock_faceprint("a"))
        self.assertFalse(FaceDatabase(d / "faces_db.json", key="").has("2"))               # enrollment tidak menyeberang
        self.assertFalse(HostFaceStore(d / "h.db", key).has("1"))
        self.assertTrue(FaceDatabase(d / "faces_db.json", key="").has("1")); self.assertTrue(HostFaceStore(d / "h.db", key).has("2"))


if __name__ == "__main__":
    unittest.main()
