"""UI PC 2 (role=client) terhadap Central Host HTTPS nyata di localhost — perangkat TIRUAN."""
import time, unittest
from unittest import mock

import customtkinter
import core.face_service as fs
import ui.face_enrollment_screen as FE
import ui.input_screen as IS
from state import STATE
from tests.central_rig import Rig, PIN, CONSENT, patch_pin
from tests.gui_helpers import CAP, Voice, capture, spin, wait_for, toplevels, STUDENT

IS.ConsentDialog = capture(FE.ConsentDialog)
IS.ChoiceDialog = capture(FE.ChoiceDialog)
IS.PinDialog = capture(FE.PinDialog)


class ClientStationGUI(unittest.TestCase):
    def setUp(self):
        STATE.full_reset(); STATE.current_mode = "training"; CAP.clear()
        self.ps = patch_pin()
        for p in self.ps: p.start()
        # PC 2 TIDAK punya PIN di .env-nya sendiri: diverifikasi PC 1
        self.ps += [mock.patch.object(FE, "HOST_NETWORK_ROLE", "client"), mock.patch.object(FE, "ENROLL_OPERATOR_PIN", ""),
                    mock.patch.object(IS, "HOST_NETWORK_ROLE", "client"),
                    mock.patch.object(IS, "_MODE_LABEL", "host/client")]
        for p in self.ps[2:]: p.start()
        IS.API_SERVER_URL = "http://fake"; IS.FACE_AUTOSTART = False; IS.FACE_IDLE = False
        IS._LAST_PLAYER.update(uid="", ts=0.0)
        IS.ENROLL_REQUIRE_OPERATOR = True; FE.ENROLL_REQUIRE_OPERATOR = True
        FE.MINOR_AGE_LIMIT = 18; FE.ENROLL_OWNERSHIP_CHECK = True      # independen dari .env pengguna
        IS.search_participants = lambda q, cb, limit=8: cb(True, [STUDENT])
        IS.get_by_uid = lambda uid, cb: cb(uid == "210", STUDENT if uid == "210" else {})
        IS.check_active_match = lambda uid, callback: callback(False, {})
        self.rig = Rig().make()
        self.voice = Voice()
        self.w = IS.InputScreen(model=None, face_assets=(), face_service=self.rig.pc2, voice=self.voice)
        spin(self.w, 0.3)

    def tearDown(self):
        try: self.w.destroy()
        except Exception: pass
        self.rig.close()
        for p in self.ps: p.stop()

    def enroll_via_ui(self, pin):
        self.w._select_participant(STUDENT); spin(self.w, 0.2)
        d = CAP["ConsentDialog"]
        self.assertTrue(d._remote_pin and not d._pin_missing)           # tidak butuh PIN di .env PC 2
        d._age_var.set("9"); d._guardian_entry.insert(0, "Ibu"); d._agree.set(True); d._pin_entry.insert(0, pin)
        d.confirm()
        self.assertIsNotNone(self.w._pending)
        self.w._on_scan_face()

    def test_status_dot_shows_role(self):
        self.assertTrue(wait_for(self.w, lambda: self.rig.pc2.connected))
        self.assertIn("host/client", self.w._face_dot.cget("text"))

    def test_enroll_on_pc2_stored_only_at_pc1_and_login_again(self):
        self.enroll_via_ui(PIN)
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 5))
        self.assertTrue(self.rig.pc1.db.has("210"))                      # database ada di PC 1
        self.assertEqual(list(self.rig.client_dir.iterdir()), [])        # PC 2 tidak menulis apa pun
        self.assertNotIn("_operator_pin", str(self.rig.pc1.db.get("210")))
        self.w._reset_scan(); self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 5))

    def test_wrong_pin_is_rejected_by_pc1_without_enrolling(self):
        self.enroll_via_ui("0000")
        self.assertTrue(wait_for(self.w, lambda: "ditolak" in self.w._search_status.cget("text"), 5))
        self.assertEqual(self.rig.pc1.db.count(), 0); self.assertEqual(STATE.nick_name, "")

    def test_delete_from_pc2_ui_uses_pin_verified_by_pc1(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        self.rig.pc2.db.refresh(); self.w._set_identified(STUDENT)
        self.w._on_forget_face(); spin(self.w, 0.2)
        p = CAP["PinDialog"]; self.assertTrue(p._remote)
        p._entry.insert(0, "0000"); p.confirm()                           # PC 2 tidak bisa menilai benar/salah
        self.assertTrue(wait_for(self.w, lambda: "PIN petugas salah" in self.w._search_status.cget("text"), 5))
        self.assertTrue(self.rig.pc1.db.has("210"))

    def test_scan_is_inline_no_popup_on_pc2(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT); self.rig.be2.latency = 0.4
        self.w._on_scan_face(); spin(self.w, 0.15)
        self.assertEqual(toplevels(self.w), [])
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 5))

    def test_central_offline_shows_error_not_fallback(self):
        self.rig.pc1.enroll("210", source="student", consent=CONSENT)
        self.rig.stop_central()
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: "Kesalahan F455" in self.w._search_status.cget("text"), 5))
        self.assertEqual(STATE.nick_name, "")


if __name__ == "__main__":
    unittest.main()
