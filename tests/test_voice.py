import sys, types, time, unittest
import core.voice as V

class FakeSpeaker:
    spoken = []
    Rate = 0; Volume = 0
    def Speak(self, text, flags): FakeSpeaker.spoken.append(text); time.sleep(0.02)

def install_fake_com():
    pc = types.ModuleType("pythoncom"); pc.CoInitialize = lambda: None; pc.CoUninitialize = lambda: None
    w32 = types.ModuleType("win32com"); cl = types.ModuleType("win32com.client")
    cl.Dispatch = lambda name: FakeSpeaker(); w32.client = cl
    sys.modules.update({"pythoncom": pc, "win32com": w32, "win32com.client": cl})

class T(unittest.TestCase):
    def setUp(self):
        FakeSpeaker.spoken.clear(); install_fake_com()
        self._plat = sys.platform; sys.platform = "win32"
    def tearDown(self): sys.platform = self._plat

    def test_disabled_is_noop_and_starts_no_thread(self):
        v = V.Voice(enabled=False)
        self.assertFalse(v.say("halo")); v.scan(); v.welcome("A")
        time.sleep(0.1); self.assertEqual(FakeSpeaker.spoken, []); self.assertIsNone(v._worker)

    def test_enabled_speaks_async_and_dedupes(self):
        v = V.Voice(enabled=True)
        t0 = time.monotonic(); self.assertTrue(v.say("Silakan scan wajah.")); self.assertLess(time.monotonic() - t0, 0.05)
        self.assertFalse(v.say("Silakan scan wajah."))            # anti-spam
        time.sleep(0.2); self.assertEqual(FakeSpeaker.spoken, ["Silakan scan wajah."])
        v.shutdown()

    def test_phrases(self):
        self.assertEqual(V.phrase_welcome("Budi"), "Halo, Budi. Selamat datang!")
        self.assertEqual(V.PHRASE_UNKNOWN, "Wajah belum terdaftar.")

    def test_rate_mapping(self):
        self.assertEqual(V._wpm_to_sapi_rate(175), 0); self.assertEqual(V._wpm_to_sapi_rate(300), 5)
        self.assertEqual(V._wpm_to_sapi_rate(80), -4)

    def test_no_sapi_degrades_silently(self):
        sys.platform = "linux"
        v = V.Voice(enabled=True); v.say("x"); time.sleep(0.2)
        self.assertFalse(v.enabled)

if __name__ == "__main__":
    unittest.main()
