"""
ui/face_enrollment_screen.py — dialog modal untuk alur wajah.

BUKAN halaman login terpisah: semuanya modal di atas InputScreen yang sama,
sehingga layout utama (header, mode, peserta, preview kamera) tidak berubah.

  GuestDialog     formulir peserta umum (nama, usia, gender) — sekali saja
  ConsentDialog   persetujuan biometrik + verifikasi kepemilikan identitas
  InlineScanStrip status pemindaian F455 di dalam panel Peserta (bukan popup) + tombol Batal
  PinDialog       PIN petugas (hapus data wajah)
  ChoiceDialog    pilihan generik (mis. wajah tidak dikenali → coba lagi / cari nama)

Semua class hanya UI; tidak ada pemanggilan perangkat/API di sini.
"""

from __future__ import annotations
import hmac
import random
import time
from typing import Callable, Optional

import customtkinter

from config import (
    FACE_CONSENT_VERSION, ENROLL_OWNERSHIP_CHECK, ENROLL_OPERATOR_PIN, ENROLL_REQUIRE_OPERATOR,
    MINOR_AGE_LIMIT, HOST_NETWORK_ROLE,
)
from ui.theme import CLR, FONT, RADIUS

# Terjemahan petunjuk F455 → Indonesia. Nama yang tidak ada di sini hanya dicatat di log.
HINT_TEXT = {   # nama = anggota enum AuthenticateStatus/EnrollStatus di rsid_py 0.25.0
    "FaceDetected":                "Wajah terdeteksi",
    "NoFaceDetected":              "Wajah belum terlihat",
    "CameraStarted":               "Kamera perangkat aktif",
    "FaceIsTooFarToTheTop":        "Turunkan wajah sedikit",
    "FaceIsTooFarToTheBottom":     "Naikkan wajah sedikit",
    "FaceIsTooFarToTheRight":      "Geser wajah ke kiri",
    "FaceIsTooFarToTheLeft":       "Geser wajah ke kanan",
    "FaceTiltIsTooUp":             "Turunkan dagu sedikit",
    "FaceTiltIsTooDown":           "Angkat dagu sedikit",
    "FaceTiltIsTooRight":          "Luruskan kepala (miring ke kanan)",
    "FaceTiltIsTooLeft":           "Luruskan kepala (miring ke kiri)",
    "FaceIsNotFrontal":            "Hadap lurus ke kamera",
    "MultipleFacesDetected":       "Pastikan hanya satu orang di depan kamera",
    "MaskDetectedInHighSecurity":  "Lepas masker",
    "Spoof":                       "Wajah tidak valid",
}


def hint_to_text(hint: str) -> str:
    if hint.startswith("progress:"):
        return "Memindai wajah…"
    return HINT_TEXT.get(hint, "")


def is_minor(age: int, source: str) -> bool:
    """Siswa SD selalu dianggap anak-anak; usia 0/tidak diketahui untuk siswa juga dianggap anak."""
    if source == "student":
        return age < MINOR_AGE_LIMIT or age <= 0
    return 0 < age < MINOR_AGE_LIMIT


class _Modal(customtkinter.CTkToplevel):
    def __init__(self, parent, title: str, width: int = 460, height: int = 320):
        super().__init__(parent)
        self.title(title)
        self.configure(fg_color=CLR.BG)
        self.resizable(False, False)
        self.transient(parent.winfo_toplevel())
        self._center(parent, width, height)
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self._grab_id = self.after(120, self._grab)

    def _center(self, parent, w: int, h: int):
        parent.update_idletasks()
        top = parent.winfo_toplevel()
        x = top.winfo_rootx() + max((top.winfo_width() - w) // 2, 0)
        y = top.winfo_rooty() + max((top.winfo_height() - h) // 3, 0)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            pass

    def _on_cancel(self):
        self.close()

    def close(self):
        try:
            self.after_cancel(self._grab_id)
        except Exception:
            pass
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    def _title(self, text: str):
        customtkinter.CTkLabel(
            self, text=text, font=(FONT.P, 16, "bold"), text_color=CLR.ACCENT,
        ).pack(anchor="w", padx=20, pady=(18, 6))


def _btn(parent, text, command, primary=True, width=120):
    return customtkinter.CTkButton(
        parent, text=text, command=command, width=width, height=36,
        font=(FONT.P, 12, "bold"), corner_radius=RADIUS.SMALL,
        fg_color=CLR.ACCENT if primary else CLR.CARD,
        hover_color=CLR.ACCENT2 if primary else CLR.SUBTLE_BORDER,
        text_color=CLR.TEXT,
    )


# ── Peserta umum ──────────────────────────────────────────────────────────────

class GuestDialog(_Modal):
    GENDERS = {"Laki-laki": "male", "Perempuan": "female"}      # sesuai backend: hanya male | female

    def __init__(self, parent, on_submit: Callable[[Optional[dict]], None]):
        super().__init__(parent, "Peserta Umum / Belum Terdaftar", 460, 340)
        self._on_submit = on_submit
        self._title("Peserta Umum / Belum Terdaftar")
        customtkinter.CTkLabel(
            self, text="Isi sekali saja. Setelah ini Anda cukup scan wajah.",
            font=(FONT.P, 11), text_color=CLR.MUTED,
        ).pack(anchor="w", padx=20)

        form = customtkinter.CTkFrame(self, fg_color="transparent")
        form.pack(fill="x", padx=20, pady=10)
        form.grid_columnconfigure(1, weight=1)

        customtkinter.CTkLabel(form, text="Nama", font=(FONT.P, 12, "bold")).grid(row=0, column=0, sticky="w", pady=5)
        self.name_entry = customtkinter.CTkEntry(form, height=36, placeholder_text="Nama lengkap")
        self.name_entry.grid(row=0, column=1, sticky="ew", padx=(10, 0), pady=5)

        customtkinter.CTkLabel(form, text="Usia", font=(FONT.P, 12, "bold")).grid(row=1, column=0, sticky="w", pady=5)
        self.age_entry = customtkinter.CTkEntry(form, height=36, width=90, placeholder_text="Tahun")
        self.age_entry.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=5)

        customtkinter.CTkLabel(form, text="Gender", font=(FONT.P, 12, "bold")).grid(row=2, column=0, sticky="w", pady=5)
        self.gender_box = customtkinter.CTkComboBox(
            form, values=["Pilih jenis kelamin", *self.GENDERS], height=36, state="readonly",
        )
        self.gender_box.set("Pilih jenis kelamin")
        self.gender_box.grid(row=2, column=1, sticky="ew", padx=(10, 0), pady=5)

        self.error = customtkinter.CTkLabel(self, text="", font=(FONT.P, 11), text_color=CLR.DANGER)
        self.error.pack(anchor="w", padx=20)

        row = customtkinter.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(6, 14), side="bottom")
        _btn(row, "Lanjut", self.submit).pack(side="right")
        _btn(row, "Batal", self._on_cancel, primary=False).pack(side="right", padx=(0, 8))
        self.name_entry.bind("<Return>", lambda _e: self.submit())
        self.after(200, self.name_entry.focus_set)

    def submit(self):
        name = self.name_entry.get().strip()
        try:
            age = int(self.age_entry.get().strip())
        except ValueError:
            age = -1
        g = self.gender_box.get()
        if len(name) < 2:
            return self._err("Nama wajib diisi")
        if not 3 <= age <= 120:
            return self._err("Usia harus antara 3 dan 120 tahun")
        if g not in self.GENDERS:
            return self._err("Pilih jenis kelamin")
        cb = self._on_submit
        self.close()
        cb({"name": name, "age": age, "gender": self.GENDERS[g]})

    def _err(self, msg: str):
        self.error.configure(text=msg)

    def _on_cancel(self):
        cb = self._on_submit
        self.close()
        cb(None)


# ── Persetujuan biometrik ─────────────────────────────────────────────────────

class ConsentDialog(_Modal):
    """
    Persetujuan pendaftaran wajah + verifikasi awal.

    Pencarian nama BUKAN bukti kepemilikan identitas, maka ada lapis verifikasi:
      1. Tantangan usia (siswa): pilih usia yang cocok dengan data server — bisa dikerjakan mandiri.
      2. Persetujuan orang tua/wali untuk anak-anak (nama wali + centang).
      3. PIN petugas (opsional, ENROLL_OPERATOR_PIN) — wajib untuk anak-anak & daftar ulang.
    Ini pengaman ringan, bukan pengganti kebijakan perlindungan data sekolah/penyelenggara.
    """
    MAX_ATTEMPTS = 3

    def __init__(self, parent, participant: dict, source: str, reenroll: bool,
                 on_result: Callable[[Optional[dict]], None]):
        super().__init__(parent, "Persetujuan Pendaftaran Wajah", 520, 640)
        self._p = participant
        self._source = source
        self._reenroll = reenroll
        self._on_result = on_result
        self._attempts = 0
        age = int(participant.get("age") or 0)
        self._minor = is_minor(age, source)
        self._need_age_check = bool(ENROLL_OWNERSHIP_CHECK and source == "student" and age > 0)
        # Enrollment hanya boleh dilakukan petugas → PIN petugas wajib (ENROLL_REQUIRE_OPERATOR).
        self._need_pin = bool(ENROLL_REQUIRE_OPERATOR)
        # role=client (PC 2): PIN diverifikasi oleh Central Host (PC 1), jadi tidak perlu ada di .env PC ini.
        self._remote_pin = HOST_NETWORK_ROLE == "client"
        self._pin_missing = bool(ENROLL_REQUIRE_OPERATOR and not ENROLL_OPERATOR_PIN and not self._remote_pin)

        self._title("Daftarkan wajah untuk masuk lebih cepat")
        who = participant.get("name", "")
        meta = "  |  ".join(x for x in (
            participant.get("kelas"), f"{age} th" if age else "", participant.get("gender")) if x)
        customtkinter.CTkLabel(
            self, text=who, font=(FONT.P, 18, "bold"), text_color=CLR.TEXT,
        ).pack(anchor="w", padx=20)
        customtkinter.CTkLabel(
            self, text=meta, font=(FONT.P, 12), text_color=CLR.MUTED,
        ).pack(anchor="w", padx=20, pady=(0, 6))

        if reenroll:
            customtkinter.CTkLabel(
                self, text="Wajah peserta ini sudah terdaftar. Daftar ulang akan MENGGANTI data wajah lama.",
                font=(FONT.P, 11, "bold"), text_color=CLR.WARNING, wraplength=470, justify="left",
            ).pack(anchor="w", padx=20, pady=(0, 6))

        info = (
            "• Wajah dipindai oleh perangkat F455. Data wajah (template) disimpan terenkripsi di "
            "dalam perangkat dan ditautkan ke ID peserta — foto wajah TIDAK disimpan.\n"
            "• Digunakan hanya untuk mengenali peserta saat bermain.\n"
            "• Dapat dihapus kapan saja oleh peserta/wali; pendaftaran ulang dimungkinkan."
        )
        customtkinter.CTkLabel(
            self, text=info, font=(FONT.P, 11), text_color=CLR.TEXT,
            wraplength=470, justify="left",
        ).pack(anchor="w", padx=20, pady=(0, 8))

        self._age_var = customtkinter.StringVar(value="")
        if self._need_age_check:
            self._build_age_challenge(age)

        self._guardian_entry = None
        if self._minor:
            customtkinter.CTkLabel(
                self, text="Persetujuan orang tua / wali", font=(FONT.P, 12, "bold"),
                text_color=CLR.ACCENT,
            ).pack(anchor="w", padx=20, pady=(8, 2))
            self._guardian_entry = customtkinter.CTkEntry(
                self, height=34, placeholder_text="Nama orang tua / wali")
            self._guardian_entry.pack(fill="x", padx=20)
            text = "Saya orang tua/wali dan menyetujui pendaftaran wajah anak saya."
        else:
            text = "Saya menyetujui pendaftaran wajah saya."
        self._agree = customtkinter.BooleanVar(value=False)
        customtkinter.CTkCheckBox(
            self, text=text, variable=self._agree, font=(FONT.P, 11, "bold"),
            fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
        ).pack(anchor="w", padx=20, pady=(10, 4))

        self._pin_entry = None
        if self._need_pin:
            customtkinter.CTkLabel(
                self, text="PIN petugas (pendaftaran wajah hanya oleh petugas)", font=(FONT.P, 12, "bold"),
                text_color=CLR.ACCENT,
            ).pack(anchor="w", padx=20, pady=(6, 2))
            self._pin_entry = customtkinter.CTkEntry(self, height=34, show="•", width=160)
            self._pin_entry.pack(anchor="w", padx=20)

        self._error = customtkinter.CTkLabel(
            self, text="", font=(FONT.P, 11), text_color=CLR.DANGER, wraplength=470, justify="left")
        self._error.pack(anchor="w", padx=20, pady=(6, 0))
        if self._pin_missing:
            self._error.configure(
                text="PIN petugas belum diatur. Isi ENROLL_OPERATOR_PIN di .env (atau ENROLL_REQUIRE_OPERATOR=false) "
                     "lalu jalankan ulang aplikasi.")

        row = customtkinter.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(8, 14), side="bottom")
        _btn(row, "Setuju", self.confirm).pack(side="right")
        _btn(row, "Batal", self._on_cancel, primary=False).pack(side="right", padx=(0, 8))

    def _build_age_challenge(self, real_age: int):
        customtkinter.CTkLabel(
            self, text="Konfirmasi: berapa usia kamu?", font=(FONT.P, 12, "bold"),
            text_color=CLR.ACCENT,
        ).pack(anchor="w", padx=20, pady=(4, 2))
        pool = [a for a in range(max(3, real_age - 3), real_age + 4) if a != real_age]
        options = random.sample(pool, k=min(3, len(pool))) + [real_age]
        random.shuffle(options)
        row = customtkinter.CTkFrame(self, fg_color="transparent")
        row.pack(anchor="w", padx=20)
        self._age_buttons = []
        for a in options:
            rb = customtkinter.CTkRadioButton(
                row, text=f"{a} th", variable=self._age_var, value=str(a),
                font=(FONT.P, 12), fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
            )
            rb.pack(side="left", padx=(0, 14))
            self._age_buttons.append(rb)

    def confirm(self):
        if self._pin_missing:
            return self._fail("Pendaftaran wajah dinonaktifkan sampai PIN petugas diatur di .env")
        checks: list[str] = []
        if self._need_age_check:
            if self._age_var.get() != str(int(self._p.get("age") or 0)):
                self._attempts += 1
                self._age_var.set("")
                if self._attempts >= self.MAX_ATTEMPTS:
                    return self._abort("Verifikasi gagal 3 kali. Mohon minta bantuan petugas.")
                return self._fail("Usia tidak cocok dengan data. Pastikan Anda memilih nama sendiri.")
            checks.append("age_check")

        guardian = ""
        if self._minor:
            guardian = (self._guardian_entry.get() if self._guardian_entry else "").strip()
            if len(guardian) < 3:
                return self._fail("Nama orang tua/wali wajib diisi")
        if not self._agree.get():
            return self._fail("Centang persetujuan terlebih dahulu")

        pin = ""
        if self._need_pin:
            pin = self._pin_entry.get() or ""
            if self._remote_pin:
                if not pin:
                    return self._fail("PIN petugas wajib diisi (diverifikasi oleh PC pusat)")
            elif not hmac.compare_digest(pin.encode(), ENROLL_OPERATOR_PIN.encode()):
                self._pin_entry.delete(0, "end")
                return self._fail("PIN petugas salah")
            checks.append("operator_pin")

        consent = {
            "version": FACE_CONSENT_VERSION,
            "at": int(time.time()),
            "subject": "guardian" if self._minor else "self",
            "guardian_name": guardian,
            "minor": self._minor,
            "checks": checks,
        }
        if self._remote_pin and pin:
            consent["_operator_pin"] = pin     # hanya dikirim ke PC pusat; FaceService membuangnya sebelum disimpan
        cb = self._on_result
        self.close()
        cb(consent)

    def _fail(self, msg: str):
        self._error.configure(text=msg)

    def _abort(self, msg: str):
        cb = self._on_result
        self.close()
        import tkinter.messagebox as mb
        mb.showwarning("Verifikasi", msg)
        cb(None)

    def _on_cancel(self):
        cb = self._on_result
        self.close()
        cb(None)


# ── Strip pemindaian inline (BUKAN popup) ─────────────────────────────────────

class InlineScanStrip(customtkinter.CTkFrame):
    """
    Status pemindaian di dalam panel Peserta: petunjuk + progress + tombol Batal.
    Tidak menutupi layar dan tidak memblokir input; muncul hanya selama pemindaian.
    """
    def __init__(self, parent, title: str, on_cancel: Callable[[], None]):
        super().__init__(parent, fg_color="transparent")
        self._cancel_cb = on_cancel
        self.grid_columnconfigure(1, weight=1)
        self.title_lbl = customtkinter.CTkLabel(
            self, text=title, font=(FONT.P, 12, "bold"), text_color=CLR.ACCENT)
        self.title_lbl.grid(row=0, column=0, padx=(4, 10), sticky="w")
        self.state_lbl = customtkinter.CTkLabel(
            self, text="Hadapkan wajah ke kamera F455…", font=(FONT.P, 12), text_color=CLR.TEXT, anchor="w")
        self.state_lbl.grid(row=0, column=1, sticky="w")
        self.hint_lbl = customtkinter.CTkLabel(
            self, text="", font=(FONT.P, 11, "bold"), text_color=CLR.GOLD, anchor="e")
        self.hint_lbl.grid(row=0, column=2, padx=8, sticky="e")
        self.bar = customtkinter.CTkProgressBar(self, mode="indeterminate", height=5, progress_color=CLR.ACCENT)
        self.bar.grid(row=1, column=0, columnspan=2, sticky="ew", padx=4, pady=(4, 0))
        self.bar.start()
        self.cancel_btn = customtkinter.CTkButton(
            self, text="Batal", command=self._on_cancel, width=64, height=26,
            font=(FONT.P, 11, "bold"), fg_color=CLR.CARD, hover_color=CLR.SUBTLE_BORDER,
            text_color=CLR.TEXT, corner_radius=RADIUS.SMALL)
        self.cancel_btn.grid(row=1, column=2, padx=8, pady=(4, 0), sticky="e")

    def set_hint(self, hint: str):
        text = hint_to_text(hint)
        if not text:
            return                                   # hint tak dikenal: tidak ditampilkan (tanpa log berisik)
        try:
            self.hint_lbl.configure(text=text)
        except Exception:
            pass

    def set_state(self, text: str):
        try:
            self.state_lbl.configure(text=text)
        except Exception:
            pass

    def _on_cancel(self):
        self._cancel_cb()
        self.set_state("Membatalkan…")

    def close(self):
        try:
            self.bar.stop()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


ScanOverlay = InlineScanStrip        # nama lama dipertahankan untuk kompatibilitas


# ── PIN petugas (mis. untuk menghapus data wajah) ─────────────────────────────

class PinDialog(_Modal):
    def __init__(self, parent, title: str, message: str, on_result: Callable[[bool, str], None]):
        super().__init__(parent, title, 400, 230)
        self._on_result = on_result
        self._title(title)
        customtkinter.CTkLabel(self, text=message, font=(FONT.P, 12), text_color=CLR.TEXT,
                               wraplength=350, justify="left").pack(anchor="w", padx=20)
        self._remote = HOST_NETWORK_ROLE == "client"       # PIN diverifikasi Central Host
        self._missing = not ENROLL_OPERATOR_PIN and not self._remote
        self._entry = customtkinter.CTkEntry(self, height=34, show="•", width=180, placeholder_text="PIN petugas")
        self._entry.pack(anchor="w", padx=20, pady=(10, 0))
        self._err = customtkinter.CTkLabel(self, text="", font=(FONT.P, 11), text_color=CLR.DANGER,
                                           wraplength=350, justify="left")
        self._err.pack(anchor="w", padx=20, pady=(4, 0))
        if self._missing:
            self._err.configure(text="PIN petugas belum diatur di .env (ENROLL_OPERATOR_PIN).")
        row = customtkinter.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(6, 14), side="bottom")
        _btn(row, "OK", self.confirm).pack(side="right")
        _btn(row, "Batal", self._on_cancel, primary=False).pack(side="right", padx=(0, 8))
        self._entry.bind("<Return>", lambda _e: self.confirm())
        self.after(200, self._entry.focus_set)

    def confirm(self):
        if self._missing:
            return
        pin = self._entry.get() or ""
        if self._remote:
            if not pin:
                self._err.configure(text="PIN petugas wajib diisi")
                return
        elif not hmac.compare_digest(pin.encode(), ENROLL_OPERATOR_PIN.encode()):
            self._entry.delete(0, "end")
            self._err.configure(text="PIN petugas salah")
            return
        cb = self._on_result
        self.close()
        cb(True, pin if self._remote else "")

    def _on_cancel(self):
        cb = self._on_result
        self.close()
        cb(False, "")


# ── Pilihan generik ───────────────────────────────────────────────────────────

class ChoiceDialog(_Modal):
    def __init__(self, parent, title: str, message: str,
                 choices: list[tuple[str, str]], on_choice: Callable[[str], None]):
        """choices: [(label, value), ...] — tombol pertama = utama; Esc/close = value 'cancel'."""
        super().__init__(parent, title, 460, 220)
        self._on_choice = on_choice
        self._title(title)
        customtkinter.CTkLabel(
            self, text=message, font=(FONT.P, 12), text_color=CLR.TEXT,
            wraplength=410, justify="left",
        ).pack(anchor="w", padx=20, pady=(0, 10))
        row = customtkinter.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(0, 14), side="bottom")
        for i, (label, value) in enumerate(choices):
            primary = i == 0          # pack dari kanan: tombol pertama = paling kanan = utama
            _btn(row, label, lambda v=value: self._pick(v), primary=primary, width=150).pack(
                side="right", padx=(8, 0))

    def _pick(self, value: str):
        cb = self._on_choice
        self.close()
        cb(value)

    def _on_cancel(self):
        self._pick("cancel")
