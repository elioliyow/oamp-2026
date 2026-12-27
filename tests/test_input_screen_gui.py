"""
Smoke test GUI headless (xvfb) untuk Device Mode DAN Host Mode dengan perangkat tiruan.
BUKAN pengujian F455 fisik.
"""
import tempfile, time, unittest
from pathlib import Path

import customtkinter
import ui.input_screen as IS
import ui.face_enrollment_screen as FE
from core.face_database import FaceDatabase
from core.face_service import FaceService, MockBackend
from core.host_face_store import HostFaceStore, generate_key
from core.rsid_host import MockHostBackend
from state import STATE

from tests.gui_helpers import CAP, capture, Voice, spin, wait_for, toplevels, STUDENT, PIN

IS.ConsentDialog = capture(FE.ConsentDialog)
IS.ChoiceDialog = capture(FE.ChoiceDialog)
IS.GuestDialog = capture(FE.GuestDialog)
IS.PinDialog = capture(FE.PinDialog)



class Base:
    MODE = "host"
    IDLE = False

    def make_service(self):
        d = Path(tempfile.mkdtemp())
        if self.MODE == "host":
            self.be = MockHostBackend(current_face="face-A", latency=0.02)
            db = HostFaceStore(d / "h.db", generate_key())
        else:
            self.be = MockBackend(current_face="face-A", latency=0.02)
            db = FaceDatabase(d / "f.json", key="")
        return FaceService(db=db, backend=self.be, timeout=2)

    def setUp(self):
        STATE.full_reset(); STATE.current_mode = "training"
        CAP.clear()
        IS.API_SERVER_URL = "http://fake"; IS.FACE_AUTOSTART = False; IS.FACE_IDLE = self.IDLE
        IS._LAST_PLAYER.update(uid="", ts=0.0)
        FE.ENROLL_OPERATOR_PIN = PIN; FE.ENROLL_REQUIRE_OPERATOR = True
        FE.MINOR_AGE_LIMIT = 18; FE.ENROLL_OWNERSHIP_CHECK = True      # independen dari .env pengguna
        IS.ENROLL_REQUIRE_OPERATOR = True
        self.svc = self.make_service()
        self.voice = Voice()
        self.calls = {"search": [], "create": 0}

        def fake_search(q, cb, limit=8):
            self.calls["search"].append(q)
            cb(True, [STUDENT, dict(STUDENT, uid="211", kelas="Kelas 5A")] if "alf" in q else [])   # nama sama, UID beda
        IS.search_participants = fake_search
        IS.get_by_uid = lambda uid, cb: cb(uid == "210", STUDENT if uid == "210" else {})
        def fake_create(name, age, gender, cb):
            self.calls["create"] += 1
            cb("ok", {"uid": "777", "name": name, "age": age, "gender": gender, "kelas": "Kelas Lainnya"})
        IS.create_guest = fake_create
        IS.check_active_match = lambda uid, callback: callback(False, {})
        self.w = IS.InputScreen(model=None, face_assets=(), face_service=self.svc, voice=self.voice)
        spin(self.w, 0.3)

    def tearDown(self):
        try: self.w.destroy()
        except Exception: pass

    def type_search(self, text):
        self.w._search_entry.delete(0, "end"); self.w._search_entry.insert(0, text); self.w._on_search_key()

    def consent_ok(self, age=None, pin=PIN, guardian="Ibu Alfonso"):
        d = CAP["ConsentDialog"]
        if age is not None and d._need_age_check: d._age_var.set(str(age))
        if d._guardian_entry is not None: d._guardian_entry.insert(0, guardian)
        d._agree.set(True)
        if d._pin_entry is not None: d._pin_entry.insert(0, pin)
        d.confirm()
        return d

    # ---------------------------------------------------------------- tata letak & UX
    def test_00_main_screen_layout_and_no_extra_pages(self):
        for n in ("_search_entry", "_scan_btn", "_results", "_guest_btn", "_start_btn", "_duel_btn",
                  "_preview_lbl", "_detect_btn", "_zoom_slider", "_calib_var", "_participant_card"):
            self.assertTrue(hasattr(self.w, n), n)
        self.assertEqual(self.w._scan_btn.cget("text"), "Scan Wajah")
        self.assertEqual(self.w._scan_btn.cget("fg_color"), IS.CLR.ACCENT)
        self.assertEqual(self.w._duel_btn.cget("text"), "Kompetisi 1v1")
        self.assertTrue(wait_for(self.w, lambda: self.svc.connected))
        self.assertIn(IS.RSID_MODE, self.w._face_dot.cget("text"))
        self.assertEqual(toplevels(self.w), [])                      # tidak ada popup/halaman saat dibuka

    def test_01_debounce_and_duplicate_names_listed_by_uid(self):
        self.type_search("a"); self.type_search("al"); self.type_search("alf")
        spin(self.w, 0.15); self.assertEqual(self.calls["search"], [])
        self.assertTrue(wait_for(self.w, lambda: self.calls["search"]))
        self.assertEqual(self.calls["search"], ["alf"])
        self.assertTrue(wait_for(self.w, lambda: len(self.w._results.winfo_children()) == 2))
        labels = [b.cget("text") for b in self.w._results.winfo_children()]
        self.assertTrue(all("alfonso" in t for t in labels))
        last = [t.split("|")[-1].strip() for t in labels]
        self.assertTrue(any(x.startswith("210") for x in last) and any(x.startswith("211") for x in last))
        self.assertTrue(any("SDN 1" in t for t in labels))            # sekolah tampil

    # ---------------------------------------------------------------- enrollment siswa
    def test_02_student_enroll_requires_operator_then_login_without_typing(self):
        self.w._select_participant(STUDENT); spin(self.w, 0.2)
        d = CAP["ConsentDialog"]
        self.assertTrue(d._need_pin)
        d._age_var.set("12"); d._guardian_entry.insert(0, "Ibu"); d._agree.set(True); d._pin_entry.insert(0, PIN)
        d.confirm(); self.assertIsNone(self.w._pending); self.assertIn("Usia tidak cocok", d._error.cget("text"))
        d._age_var.set("9"); d._pin_entry.delete(0, "end"); d._pin_entry.insert(0, "0000"); d.confirm()
        self.assertIsNone(self.w._pending); self.assertIn("PIN petugas salah", d._error.cget("text"))   # bukan petugas
        d._age_var.set("9"); d._pin_entry.delete(0, "end"); d._pin_entry.insert(0, PIN); d.confirm()
        self.assertIsNotNone(self.w._pending)
        self.assertEqual(self.w._pending["consent"]["subject"], "guardian")
        self.assertIn("operator_pin", self.w._pending["consent"]["checks"])
        self.assertEqual(STATE.nick_name, "")                         # belum boleh main sebelum scan
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso"))
        self.assertEqual((STATE.current_participant_uid, STATE.age_range_code), ("210", 9))
        self.assertTrue(self.svc.db.has("210")); self.assertIn(("enrolled", ()), self.voice.said)
        self.assertEqual(self.svc.db.get("210")["profile"], {})       # data anak tidak di-cache
        self.w._reset_scan(); self.assertEqual(STATE.nick_name, "")
        self.w._on_scan_face()                                        # kunjungan berikutnya: cukup Scan Wajah
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso"))
        self.assertTrue(any(n == "welcome" and a == ("alfonso",) for n, a in self.voice.said))
        self.assertIn("SDN 1", self.w._search_status.cget("text"))    # profil: nama, UID, kelas, sekolah
        self.assertIn("210", self.w._search_status.cget("text"))

    def test_03_operator_pin_not_configured_blocks_enrollment(self):
        FE.ENROLL_OPERATOR_PIN = ""
        self.w._select_participant(STUDENT); spin(self.w, 0.2)
        d = CAP["ConsentDialog"]; self.assertTrue(d._pin_missing)
        d._age_var.set("9"); d._guardian_entry.insert(0, "Ibu"); d._agree.set(True); d.confirm()
        self.assertIsNone(self.w._pending); self.assertIn("dinonaktifkan", d._error.cget("text"))

    # ---------------------------------------------------------------- scan: inline, tanpa popup
    def test_04_scan_is_inline_not_popup(self):
        self.svc.enroll("210", source="student", consent={}); self.be.latency = 0.5
        self.w._on_scan_face(); spin(self.w, 0.15)
        self.assertIsInstance(self.w._scan_overlay, FE.InlineScanStrip)
        self.assertEqual(toplevels(self.w), [])                       # tidak ada jendela baru
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 4))
        self.assertIsNone(self.w._scan_overlay)

    def test_05_unknown_face_inline_message_no_dialog_no_autocreate(self):
        self.be.current_face = "face-X"
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: ("unknown", ()) in self.voice.said))
        spin(self.w, 0.1)
        self.assertEqual(toplevels(self.w), []); self.assertEqual(self.svc.db.count(), 0)
        self.assertEqual(self.calls["create"], 0); self.assertEqual(STATE.nick_name, "")
        self.assertIn("belum terdaftar", self.w._search_status.cget("text"))

    def test_06_cancel_scan(self):
        self.be.latency = 1.0
        self.w._on_scan_face(); spin(self.w, 0.1)
        self.assertIsNotNone(self.w._scan_overlay); self.w._scan_overlay._on_cancel()
        self.assertTrue(wait_for(self.w, lambda: self.w._scan_overlay is None))
        self.assertIn("dibatalkan", self.w._search_status.cget("text"))

    def test_07_device_error_speaks_camera_problem(self):
        self.be.fail_connect = True; self.w._face.backend.disconnect()
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: ("camera_problem", ()) in self.voice.said))
        self.assertIn("Kesalahan F455", self.w._search_status.cget("text"))

    # ---------------------------------------------------------------- peserta umum
    def test_08_guest_gender_only_male_female(self):
        g = FE.GuestDialog(self.w, lambda d: None)
        self.assertEqual(list(g.GENDERS), ["Laki-laki", "Perempuan"]); self.assertEqual(set(g.GENDERS.values()), {"male", "female"})
        g.close()

    def test_09_guest_created_only_AFTER_consent_and_no_duplicate(self):
        self.w._on_guest_form({"name": "Budi", "age": 30, "gender": "male"}); spin(self.w, 0.2)
        d = CAP["ConsentDialog"]; self.assertFalse(d._minor)
        self.assertEqual(self.calls["create"], 0)                     # belum dibuat sebelum persetujuan
        d._on_cancel(); self.assertEqual(self.calls["create"], 0)     # batal → tidak ada record
        self.w._on_guest_form({"name": "Budi", "age": 30, "gender": "male"}); spin(self.w, 0.2)
        self.consent_ok(); self.assertEqual(self.calls["create"], 1)
        self.w._pending = None                                        # ulangi dengan data sama → pakai record lama
        self.w._on_guest_form({"name": "Budi", "age": 30, "gender": "male"}); spin(self.w, 0.2)
        self.consent_ok(); self.assertEqual(self.calls["create"], 1)
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "Budi"))
        self.assertEqual(STATE.current_participant_uid, "777")
        self.assertEqual(self.svc.db.get("777")["source"], "guest")

    def test_10_same_face_other_person_blocked(self):
        self.svc.enroll("210", source="student", consent={})
        self.w._pending = {"participant": {"uid": "999", "name": "Lain", "age": 30, "gender": "male"},
                           "source": "guest", "consent": {}, "replace": False}
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: "ChoiceDialog" in CAP))
        self.assertFalse(self.svc.db.has("999")); self.assertEqual(STATE.nick_name, "")

    # ---------------------------------------------------------------- kompetisi, mulai, hapus
    def test_11_competition_buttons_gate(self):
        self.w._on_mode_change("competition"); spin(self.w, 0.1)
        self.assertEqual(self.w._duel_btn.cget("state"), "disabled")
        self.w._set_identified(STUDENT); spin(self.w, 0.1)
        self.assertEqual(self.w._duel_btn.cget("state"), "normal")

    def test_12_delete_face_needs_operator_pin_and_keeps_profile_data(self):
        self.svc.enroll("210", source="student", consent={}); self.w._set_identified(STUDENT)
        self.w._on_forget_face(); spin(self.w, 0.2)
        p = CAP["PinDialog"]; p._entry.insert(0, "0000"); p.confirm()
        self.assertTrue(self.svc.db.has("210")); self.assertIn("salah", p._err.cget("text"))   # bukan petugas
        p._entry.delete(0, "end"); p._entry.insert(0, PIN); p.confirm()
        self.assertTrue(wait_for(self.w, lambda: not self.svc.db.has("210")))
        self.assertEqual(self.svc.authenticate().kind, "unknown")
        self.assertEqual(STATE.nick_name, "alfonso")                  # identitas peserta tidak ikut terhapus

    def test_13_start_requires_participant(self):
        self.w._on_start(); self.assertTrue(self.w._alive)
        self.assertIn("Pilih peserta", self.w._search_status.cget("text"))
        self.w._set_identified(STUDENT); self.w._on_start()
        self.assertFalse(self.w._alive)                               # kembali ke alur game seperti biasa


class HostMode(Base, unittest.TestCase):
    MODE = "host"


class DeviceMode(Base, unittest.TestCase):
    MODE = "device"


class IdleHost(Base, unittest.TestCase):
    """Siaga di panel Peserta: peserta terdaftar dikenali tanpa menekan tombol."""
    MODE = "host"; IDLE = True

    def _fast(self): self.w._idle_block_until = 0.0

    def test_idle_recognizes_without_button_or_popup(self):
        self.svc.enroll("210", source="student", consent={}); self._fast()
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 6))
        self.assertIsNone(self.w._scan_overlay); self.assertEqual(toplevels(self.w), [])

    def test_idle_unknown_quiet_and_throttled(self):
        self.be.current_face = "face-X"; self._fast()
        self.assertTrue(wait_for(self.w, lambda: ("unknown", ()) in self.voice.said, 4))
        n = self.be.calls["extract_auth"]; spin(self.w, 1.5)
        self.assertEqual(self.be.calls["extract_auth"], n); self.assertEqual(toplevels(self.w), [])

    def test_manual_scan_preempts_idle(self):
        self.svc.enroll("210", source="student", consent={}); self.be.latency = 0.6; self._fast()
        self.assertTrue(wait_for(self.w, lambda: self.w._idle_inflight, 3))
        self.w._on_scan_face()
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 6))

    def test_ganti_blocks_immediate_relogin(self):
        self.svc.enroll("210", source="student", consent={}); self._fast()
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 6))
        self.w._reset_scan(); spin(self.w, 1.5); self.assertEqual(STATE.nick_name, "")

    def test_no_replay_loop_for_same_player(self):
        IS.FACE_AUTOSTART = True
        self.svc.enroll("210", source="student", consent={}); self._fast()
        IS._LAST_PLAYER.update(uid="210", ts=time.monotonic())
        self.assertTrue(wait_for(self.w, lambda: STATE.nick_name == "alfonso", 6))
        spin(self.w, 2.8); self.assertTrue(self.w._alive)

    def test_reconnect_when_device_appears_later(self):
        self.be.fail_connect = True; self.w._face.backend.disconnect()
        self.assertTrue(wait_for(self.w, lambda: self.w._face_dot.cget("text").endswith("✗"), 4))
        self.be.fail_connect = False; self.w._reconnect_at = 0.0
        self.assertTrue(wait_for(self.w, lambda: self.svc.connected, 4))


if __name__ == "__main__":
    unittest.main()
