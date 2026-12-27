"""HostFaceStore (SQLite + Fernet) — bukan pengujian F455."""
import sqlite3, tempfile, unittest
from pathlib import Path
from core.face_database import DuplicateUIDError, FaceDatabaseError
from core.host_face_store import HostFaceStore, generate_key, validate_faceprint_dict
from core.rsid_host import mock_faceprint

C = {"version": "1.0", "subject": "guardian", "guardian_name": "Ibu Rahasia"}


def mk(key=None):
    d = Path(tempfile.mkdtemp()); key = key or generate_key()
    return HostFaceStore(d / "host_faceprints.db", key), d / "host_faceprints.db", key


class Store(unittest.TestCase):
    def test_requires_key(self):
        with self.assertRaises(FaceDatabaseError) as e: HostFaceStore(Path(tempfile.mkdtemp()) / "x.db", "")
        self.assertIn("gen-key", str(e.exception))

    def test_invalid_key(self):
        with self.assertRaises(FaceDatabaseError): HostFaceStore(Path(tempfile.mkdtemp()) / "x.db", "bukan-kunci")

    def test_add_get_and_public_view_hides_faceprint(self):
        s, *_ = mk(); s.add("210", source="student", consent=C, profile={"name": "Rahasia"}, faceprint=mock_faceprint("abc"))
        self.assertNotIn("faceprint", s.get("210")); self.assertNotIn("faceprint", s.all()[0])
        self.assertEqual(s.with_faceprints()[0]["faceprint"]["enroll_descriptor"], list(b"abc"))
        self.assertEqual((s.get("210")["faceprints_type"], s.get("210")["faceprint_version"]), ("RGB", 1))

    def test_biometrics_and_personal_data_encrypted_at_rest(self):
        s, path, _ = mk(); s.add("210", source="guest", consent=C, profile={"name": "NamaRahasia"}, faceprint=mock_faceprint("ABCDEF"))
        con = sqlite3.connect(path)
        row = con.execute("SELECT faceprint_enc, meta_enc FROM faceprints").fetchone(); con.close()
        for blob in row:
            self.assertTrue(bytes(blob).startswith(b"gAAAA"))                    # token Fernet
        raw = b"".join(p.read_bytes() for p in path.parent.glob(path.name + "*"))
        for secret in (b"NamaRahasia", b"Ibu Rahasia", b"enroll_descriptor", b"adaptive_descriptor"):
            self.assertNotIn(secret, raw)

    def test_survives_restart(self):
        s, path, key = mk(); s.add("210", source="student", consent=C, faceprint=mock_faceprint("abc"))
        s2 = HostFaceStore(path, key)
        self.assertTrue(s2.has("210")); self.assertEqual(s2.count(), 1)
        self.assertEqual(s2.with_faceprints()[0]["faceprint"], mock_faceprint("abc"))
        self.assertEqual(s2.get("210")["consent"]["guardian_name"], "Ibu Rahasia")

    def test_wrong_key_detected_at_open(self):
        s, path, _ = mk(); s.add("1", source="guest", consent=C, faceprint=mock_faceprint("a"))
        with self.assertRaises(FaceDatabaseError) as e: HostFaceStore(path, generate_key())
        self.assertIn("tidak cocok", str(e.exception))

    def test_duplicate_uid_and_replace(self):
        s, *_ = mk(); s.add("1", source="guest", consent=C, faceprint=mock_faceprint("a"))
        with self.assertRaises(DuplicateUIDError): s.add("1", source="guest", consent=C, faceprint=mock_faceprint("b"))
        t0 = s.get("1")["enrolled_at"]
        s.add("1", source="guest", consent=C, faceprint=mock_faceprint("b"), replace=True)
        self.assertEqual(s.count(), 1); self.assertEqual(s.get("1")["enrolled_at"], t0)

    def test_adaptive_update_persisted(self):
        s, path, key = mk(); s.add("1", source="guest", consent=C, faceprint=mock_faceprint("a", version=1))
        self.assertTrue(s.update_faceprint("1", mock_faceprint("a", version=2)))
        s2 = HostFaceStore(path, key)
        self.assertEqual(s2.get("1")["faceprint_version"], 2); self.assertEqual(s2.with_faceprints()[0]["faceprint"]["version"], 2)
        self.assertEqual(s2.get("1")["consent"], C)                              # consent tidak berubah
        self.assertFalse(s.update_faceprint("tidak-ada", mock_faceprint("a")))

    def test_remove_and_clear(self):
        s, path, key = mk(); s.add("1", source="guest", consent=C, faceprint=mock_faceprint("a"))
        s.add("2", source="guest", consent=C, faceprint=mock_faceprint("b"))
        self.assertIsNotNone(s.remove("1")); self.assertIsNone(s.remove("1"))
        self.assertEqual(HostFaceStore(path, key).count(), 1)
        s.clear(); self.assertEqual(HostFaceStore(path, key).count(), 0)

    def test_rejects_repr_strings_and_bad_shapes(self):
        s, *_ = mk()
        with self.assertRaises(FaceDatabaseError): s.add("1", source="guest", consent=C, faceprint=None)
        with self.assertRaises(FaceDatabaseError): s.add("1", source="guest", consent=C, faceprint={"repr": "<rsid_py.Faceprints ...>"})
        bad = mock_faceprint("a"); bad["enroll_descriptor"] = "0x1234"
        with self.assertRaises(FaceDatabaseError): validate_faceprint_dict(bad)
        bad = mock_faceprint("a"); bad["features_type"] = "RGB"
        with self.assertRaises(FaceDatabaseError): validate_faceprint_dict(bad)

    def test_verify_all(self):
        s, path, key = mk(); s.add("1", source="guest", consent=C, faceprint=mock_faceprint("a"))
        self.assertEqual(s.verify_all(), (1, []))
        con = sqlite3.connect(path); con.execute("UPDATE faceprints SET faceprint_enc = x'00'"); con.commit(); con.close()
        self.assertEqual(s.verify_all(), (0, ["1"]))


if __name__ == "__main__":
    unittest.main()
