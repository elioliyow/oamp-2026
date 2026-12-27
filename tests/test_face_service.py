import tempfile, unittest, time, threading
from pathlib import Path
from core.face_database import FaceDatabase, DuplicateUIDError, make_device_user_id
from core.face_service import FaceService, MockBackend

CONSENT = {"by": "self", "at": 1}

def mk(face="face-A"):
    d = tempfile.mkdtemp()
    be = MockBackend(current_face=face, latency=0.01)
    return FaceService(db=FaceDatabase(Path(d) / "f.json", key=""), backend=be, timeout=2), be, d

class T(unittest.TestCase):
    def test_enroll_then_auth(self):
        s, be, _ = mk()
        r = s.enroll("210", source="student", consent=CONSENT, profile={"name": "A"})
        self.assertEqual(r.kind, "ok")
        o = s.authenticate()
        self.assertEqual((o.kind, o.uid), ("recognized", "210"))

    def test_unknown_face_not_autocreated(self):
        s, be, _ = mk()
        s.enroll("210", source="student", consent=CONSENT)
        be.current_face = "face-B"
        o = s.authenticate()
        self.assertEqual(o.kind, "unknown")
        self.assertEqual(s.db.count(), 1)

    def test_duplicate_uid_blocked_and_replace_ok(self):
        s, be, _ = mk()
        s.enroll("210", source="student", consent=CONSENT)
        self.assertEqual(s.enroll("210", source="student", consent=CONSENT).kind, "duplicate_uid")
        self.assertEqual(s.enroll("210", source="student", consent=CONSENT, replace=True).kind, "ok")
        self.assertEqual(s.db.count(), 1)

    def test_same_face_other_uid_blocked(self):
        s, be, _ = mk()
        s.enroll("210", source="student", consent=CONSENT)
        r = s.enroll("999", source="guest", consent=CONSENT)
        self.assertEqual((r.kind, r.existing_uid), ("duplicate_face", "210"))
        self.assertFalse(s.db.has("999"))
        self.assertEqual(len(be.users), 1)

    def test_delete_and_reenroll(self):
        s, be, _ = mk()
        s.enroll("210", source="student", consent=CONSENT)
        ok, _ = s.delete("210")
        self.assertTrue(ok); self.assertEqual(be.users, {}); self.assertEqual(s.db.count(), 0)
        self.assertEqual(s.enroll("210", source="student", consent=CONSENT).kind, "ok")

    def test_delete_keeps_link_if_device_fails(self):
        s, be, _ = mk()
        s.enroll("210", source="student", consent=CONSENT)
        be.fail_remove = True
        ok, _ = s.delete("210")
        self.assertFalse(ok); self.assertTrue(s.db.has("210"))

    def test_rollback_when_db_write_fails(self):
        s, be, _ = mk()
        s.db.add = lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
        r = s.enroll("210", source="student", consent=CONSENT)
        self.assertEqual(r.kind, "error"); self.assertEqual(be.users, {})

    def test_no_face(self):
        s, be, _ = mk(face=None)
        self.assertEqual(s.authenticate().kind, "no_face")

    def test_connect_failure_reported(self):
        s, be, _ = mk(); be.fail_connect = True
        self.assertEqual(s.authenticate().kind, "error")

    def test_busy(self):
        s, be, _ = mk(); be.latency = 0.3
        got = []
        s.authenticate_async(lambda h: None, got.append)
        time.sleep(0.05)
        s.authenticate_async(lambda h: None, got.append)
        time.sleep(0.6)
        pass
        self.assertIn("busy", [o.kind for o in got])

    def test_long_uid_mapped(self):
        self.assertTrue(len(make_device_user_id("x" * 80)) <= 29)
        self.assertEqual(make_device_user_id("210"), "210")

    def test_db_persist_and_encrypted(self):
        from cryptography.fernet import Fernet
        d = tempfile.mkdtemp(); key = Fernet.generate_key().decode()
        db = FaceDatabase(Path(d) / "f.json", key=key); db.add("1", source="guest", consent={})
        self.assertNotIn(b"guest", (Path(d) / "f.json").read_bytes())
        self.assertTrue(FaceDatabase(Path(d) / "f.json", key=key).has("1"))
        with self.assertRaises(DuplicateUIDError): db.add("1", source="guest", consent={})

if __name__ == "__main__":
    unittest.main()
