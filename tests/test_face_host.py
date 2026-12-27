"""FaceService Host Mode (MockHostBackend + HostFaceStore) — bukan pengujian F455."""
import tempfile, unittest
from pathlib import Path
from core.face_service import FaceService
from core.host_face_store import HostFaceStore, generate_key
from core.rsid_host import MockHostBackend

C = {"by": "self"}


def mk(face="face-A"):
    d = Path(tempfile.mkdtemp()); key = generate_key()
    be = MockHostBackend(current_face=face)
    return FaceService(db=HostFaceStore(d / "h.db", key), backend=be, timeout=2), be, (d / "h.db", key)


class Service(unittest.TestCase):
    def test_is_host_and_same_interface(self):
        s, *_ = mk(); self.assertTrue(s.host)

    def test_enroll_then_authenticate_gives_uid(self):
        s, be, _ = mk()
        self.assertEqual(s.enroll("210", source="student", consent=C).kind, "ok")
        o = s.authenticate(); self.assertEqual((o.kind, o.uid), ("recognized", "210"))
        self.assertNotIn("faceprint", o.record)                       # biometrik tidak bocor ke UI/state

    def test_persistence_across_restart(self):
        s, be, (path, key) = mk(); s.enroll("210", source="student", consent=C)
        s2 = FaceService(db=HostFaceStore(path, key), backend=MockHostBackend("face-A"), timeout=2)
        self.assertEqual(s2.authenticate().uid, "210")

    def test_unknown_face_not_created(self):
        s, be, _ = mk(); s.enroll("210", source="student", consent=C); be.current_face = "face-B"
        self.assertEqual(s.authenticate().kind, "unknown"); self.assertEqual(s.db.count(), 1)

    def test_same_face_other_uid_blocked(self):
        s, be, _ = mk(); s.enroll("210", source="student", consent=C)
        r = s.enroll("999", source="guest", consent=C)
        self.assertEqual((r.kind, r.existing_uid), ("duplicate_face", "210")); self.assertFalse(s.db.has("999"))

    def test_uid_duplicate_and_reenroll_replace(self):
        s, be, _ = mk(); s.enroll("210", source="student", consent=C)
        self.assertEqual(s.enroll("210", source="student", consent=C).kind, "duplicate_uid")
        be.current_face = "face-A2"
        self.assertEqual(s.enroll("210", source="student", consent=C, replace=True).kind, "ok")
        self.assertEqual(s.authenticate().uid, "210"); self.assertEqual(s.db.count(), 1)

    def test_adaptive_update_saved(self):
        s, be, _ = mk(); s.enroll("210", source="student", consent=C)
        be.update_on_match = True; s.authenticate()
        self.assertEqual(s.db.get("210")["faceprint_version"], 2)

    def test_ambiguous_match_refused(self):
        from core.rsid_host import mock_faceprint
        s, be, _ = mk()
        s.db.add("1", source="guest", consent=C, faceprint=mock_faceprint("face-A"))
        s.db.add("2", source="guest", consent=C, faceprint=mock_faceprint("face-A"))
        o = s.authenticate(); self.assertEqual(o.kind, "unknown"); self.assertIn("lebih dari satu", o.message)

    def test_delete_removes_biometrics_not_profile_elsewhere(self):
        s, be, _ = mk(); s.enroll("210", source="student", consent=C)
        self.assertEqual(s.delete("210"), (True, "Data wajah dihapus"))
        self.assertEqual(s.authenticate().kind, "unknown"); self.assertEqual(s.db.count(), 0)

    def test_no_face_cancel_paths(self):
        s, be, _ = mk(face=None); self.assertEqual(s.authenticate().kind, "no_face")

    def test_idle_timeout_override(self):
        s, be, _ = mk(); seen = []; orig = be.extract
        be.extract = lambda e, h, t: (seen.append(t), orig(e, h, t))[1]
        s.authenticate(timeout=4); self.assertEqual(seen, [4])


if __name__ == "__main__":
    unittest.main()
