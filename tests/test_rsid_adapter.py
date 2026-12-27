"""Adapter F455 terhadap modul rsid_py PALSU berbentuk API 0.25.0 (bukan perangkat asli)."""
import sys, unittest
import tests.fake_rsid as fake
from core.face_service import RealSenseBackend
from core.face_service_errors import FaceDeviceError
from core.rsid_host import (RsidHostBackend, faceprints_to_dict, dict_to_faceprints,
                            parse_signature, call_with_handlers)
from core.host_face_store import validate_faceprint_dict


def install(**kw):
    sys.modules["rsid_py"] = fake.make(**kw)
    return sys.modules["rsid_py"]


class Device(unittest.TestCase):
    def test_connect_uses_string_port_and_com10_device_path(self):
        install(); b = RealSenseBackend(port="COM10", dll_dir="", mode="device"); b.connect()
        self.assertEqual(b._dev.port, r"\\.\COM10")
        b2 = RealSenseBackend(port="COM3", dll_dir="", mode="device"); b2.connect()
        self.assertEqual(b2._dev.port, "COM3")

    def test_enroll_authenticate_remove(self):
        install(); b = RealSenseBackend(port="COM3", dll_dir="", mode="device"); b.connect()
        hints = []
        self.assertEqual(b.enroll("210", hints.append, 2), ("ok", ""))
        self.assertEqual(b.authenticate(hints.append, 2), ("recognized", "210"))
        self.assertIn("FaceDetected", hints)
        b._dev.face = "B"; self.assertEqual(b.authenticate(lambda h: None, 2), ("unknown", ""))
        b.remove_user("210"); self.assertEqual(b.query_users(), [])

    def test_spoof_is_unknown_not_crash(self):
        m = install(); b = RealSenseBackend(port="COM3", dll_dir="", mode="device"); b.connect()
        m.FaceAuthenticator.authenticate = lambda self, on_result, on_hint: on_result(m.AuthenticateStatus.Spoof, "")
        self.assertEqual(b.authenticate(lambda h: None, 2), ("unknown", ""))

    def test_invalid_mode_rejected(self):
        install()
        with self.assertRaises(FaceDeviceError): RealSenseBackend(port="COM3", dll_dir="", mode="hybrid").connect()

    def test_port_required(self):
        install()
        with self.assertRaises(FaceDeviceError): RealSenseBackend(port="", dll_dir="", mode="device").connect()


class HostDriver(unittest.TestCase):
    def backend(self, **kw):
        install(**kw); b = RsidHostBackend("COM10", "", mode="host"); b.connect(); return b

    def test_enroll_extraction_is_converted_to_storable_faceprints(self):
        b = self.backend()
        st, fp = b.extract(True, lambda h: None, 2)
        self.assertEqual(st, "ok"); validate_faceprint_dict(fp)
        feats = fake.feats("A")
        self.assertEqual((fp["version"], fp["flags"]), (8, 3))
        self.assertEqual(fp["features_type"], {"name": "RGB", "value": 1})
        for k in ("enroll_descriptor", "adaptive_descriptor_nomask", "adaptive_descriptor_withmask"):
            self.assertEqual(fp[k], feats, k)                    # 259 angka disalin ke tiap descriptor
        self.assertEqual(fp["reserved"], [0] * 5)

    def test_auth_extraction_stays_raw_element_dict(self):
        b = self.backend()
        st, el = b.extract(False, lambda h: None, 2)
        self.assertEqual(st, "ok"); self.assertEqual(set(el), {"version", "features_type", "flags", "features"})
        self.assertEqual(len(el["features"]), 259); self.assertIsInstance(el["features_type"], int)

    def test_match_uses_element_vs_stored_faceprints(self):
        b = self.backend()
        stored = b.extract(True, lambda h: None, 2)[1]
        scan = b.extract(False, lambda h: None, 2)[1]
        self.assertEqual(b.match(scan, stored), (True, None)); self.assertEqual(b.last_match_score, 0.93)
        b._dev.face = "Z"; other = b.extract(False, lambda h: None, 2)[1]
        self.assertEqual(b.match(other, stored), (False, None))

    def test_adaptive_update_returns_faceprints_dict(self):
        b = self.backend(should_update=True)
        stored = b.extract(True, lambda h: None, 2)[1]; scan = b.extract(False, lambda h: None, 2)[1]
        ok, upd = b.match(scan, stored)
        self.assertTrue(ok); validate_faceprint_dict(upd); self.assertEqual(upd["version"], stored["version"] + 1)

    def test_roundtrip_dict_object_dict(self):
        m = install(); b = RsidHostBackend("COM3", "", mode="host"); b.connect()
        d = b.extract(True, lambda h: None, 2)[1]
        obj = dict_to_faceprints(m, d)
        self.assertIsInstance(obj, m.Faceprints); self.assertIsInstance(obj.features_type, m.FaceprintsType)
        self.assertEqual(faceprints_to_dict(obj), d)

    def test_wrong_array_size_rejected_by_binding_setter(self):
        m = install(); d = faceprints_to_dict(m.Faceprints()); d["enroll_descriptor"] = [1, 2, 3]
        with self.assertRaises(TypeError): dict_to_faceprints(m, d)

    def test_unexpected_on_result_payload_reports_structure_not_values(self):
        b = self.backend(payload="wrong")
        with self.assertRaises(FaceDeviceError) as e: b.extract(True, lambda h: None, 2)
        msg = str(e.exception)
        self.assertIn("ExtractedFaceprintsElement", msg); self.assertIn("Faceprints{", msg)
        self.assertIn("enroll_descriptor: list[259] of int", msg)          # struktur + panjang
        self.assertNotRegex(msg, r"\[\d+, \d+, \d+")                         # tanpa nilai biometrik

    def test_features_length_mismatch_is_explicit(self):
        m = install(); b = RsidHostBackend("COM3", "", mode="host"); b.connect()
        from core.rsid_host import element_dict_to_faceprints_dict
        with self.assertRaises(FaceDeviceError) as e:
            element_dict_to_faceprints_dict(m, {"version": 8, "features_type": 1, "flags": 0, "features": [1, 2]})
        self.assertIn("host_inspect", str(e.exception))

    def test_no_face_and_spoof(self):
        b = self.backend(); b._dev.face = None
        self.assertEqual(b.extract(False, lambda h: None, 2), ("no_face", None))
        b._dev.face = "SPOOF"; self.assertEqual(b.extract(False, lambda h: None, 2), ("spoof", None))

    def test_missing_host_api_fails_fast_with_names(self):
        install(with_host=False)
        with self.assertRaises(FaceDeviceError) as e: RsidHostBackend("COM3", "", mode="host").connect()
        self.assertIn("match_faceprints", str(e.exception))

    def test_unknown_required_parameter_is_reported_not_guessed(self):
        b = self.backend(extra_required_param=True)
        with self.assertRaises(FaceDeviceError) as e: b.extract(False, lambda h: None, 2)
        self.assertIn("mystery", str(e.exception))

    def test_signature_parser_on_real_docstring_format(self):
        m = install(); fn = m.FaceAuthenticator.extract_faceprints_for_enroll
        self.assertEqual(parse_signature(fn),
                         [("on_result", True), ("on_progress", True), ("on_hint", True), ("on_faces", True)])
        self.assertEqual([n for n, _ in parse_signature(m.FaceAuthenticator.match_faceprints)], ["arg0", "arg1", "arg2"])

    def test_device_user_ids_unaffected_by_host(self):
        b = self.backend(); b.extract(True, lambda h: None, 2)
        self.assertEqual(b.query_users(), [])                  # Host Mode tidak menulis ke memori F455


if __name__ == "__main__":
    unittest.main()
