"""
core/voice.py — Text-to-Speech offline via Windows SAPI5.

- Asynchronous: say() hanya memasukkan teks ke antrean; thread worker yang bicara,
  sehingga UI tidak pernah freeze.
- Anti-spam: ucapan yang sama tidak diulang dalam VOICE_REPEAT_GUARD detik,
  dan antrean dibatasi (ucapan lama dibuang, bukan ditumpuk).
- Offline: memakai COM `SAPI.SpVoice` (pywin32). Tidak ada layanan cloud.
- TTS_ENABLED=false → semua fungsi menjadi no-op dan worker tidak pernah dibuat.
- Di non-Windows / pywin32 tidak ada → no-op diam-diam (satu log saja).
"""

from __future__ import annotations
import queue
import sys
import threading
import time

from config import TTS_ENABLED, TTS_RATE, TTS_VOLUME

VOICE_REPEAT_GUARD = 3.0     # detik — teks identik tidak diucapkan ulang
_QUEUE_MAX = 3

# ── Kalimat standar ───────────────────────────────────────────────────────────
PHRASE_SCAN          = "Silakan scan wajah."
PHRASE_RECOGNIZED    = "Wajah berhasil dikenali."
PHRASE_UNKNOWN       = "Wajah belum terdaftar."
PHRASE_ENROLLED      = "Pendaftaran berhasil."
PHRASE_GOOD_LUCK     = "Selamat bermain."
PHRASE_GAME_OVER     = "Permainan selesai."
PHRASE_CAMERA_PROBLEM = "Kamera wajah bermasalah."


def phrase_welcome(name: str) -> str:
    return f"Halo, {name}. Selamat datang!"


def _wpm_to_sapi_rate(wpm: int) -> int:
    """SAPI Rate berskala -10..10 (0 ≈ 175 wpm). ~25 wpm per langkah."""
    return max(-10, min(10, round((wpm - 175) / 25)))


class Voice:
    def __init__(self, enabled: bool = TTS_ENABLED, rate: int = TTS_RATE,
                 volume: float = TTS_VOLUME):
        self.enabled = bool(enabled)
        self._rate = _wpm_to_sapi_rate(rate)
        self._volume = max(0, min(100, round(volume * 100)))
        self._q: queue.Queue[str | None] = queue.Queue(maxsize=_QUEUE_MAX)
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._stopped = False
        self._warned = False

    # ── Public API ────────────────────────────────────────────────────────────

    def say(self, text: str, *, force: bool = False) -> bool:
        """Antrekan ucapan. Return True jika benar-benar diantrekan."""
        if not self.enabled or self._stopped or not text:
            return False
        now = time.monotonic()
        with self._lock:
            last = self._last.get(text, 0.0)
            if not force and now - last < VOICE_REPEAT_GUARD:
                return False
            self._last[text] = now
            self._ensure_worker()
        try:
            self._q.put_nowait(text)
        except queue.Full:
            try:                       # buang ucapan terlama, pakai yang terbaru
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(text)
            except queue.Full:
                return False
        return True

    def shutdown(self):
        self._stopped = True
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    # Shortcut
    def scan(self):       self.say(PHRASE_SCAN)
    def recognized(self): self.say(PHRASE_RECOGNIZED)
    def unknown(self):    self.say(PHRASE_UNKNOWN)
    def enrolled(self):   self.say(PHRASE_ENROLLED)
    def good_luck(self):  self.say(PHRASE_GOOD_LUCK)
    def game_over(self):  self.say(PHRASE_GAME_OVER)
    def camera_problem(self): self.say(PHRASE_CAMERA_PROBLEM)
    def welcome(self, name: str): self.say(phrase_welcome(name))

    # ── Worker ────────────────────────────────────────────────────────────────

    def _ensure_worker(self):
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, daemon=True, name="tts-worker")
            self._worker.start()

    def _run(self):
        speaker = None
        pythoncom = None
        try:
            if sys.platform != "win32":
                raise RuntimeError("SAPI5 hanya tersedia di Windows")
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore
            pythoncom.CoInitialize()
            speaker = win32com.client.Dispatch("SAPI.SpVoice")
            speaker.Rate = self._rate
            speaker.Volume = self._volume
        except Exception as e:
            if not self._warned:
                self._warned = True
                print(f">>> [TTS] SAPI tidak tersedia ({e}) — voice dinonaktifkan")
            self.enabled = False
            return

        try:
            while not self._stopped:
                text = self._q.get()
                if text is None:
                    break
                try:
                    # Flags=0 → sinkron di worker ini (bukan di thread UI)
                    speaker.Speak(text, 0)
                except Exception as e:
                    print(f">>> [TTS] Speak gagal: {e}")
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


# Singleton
VOICE = Voice()
