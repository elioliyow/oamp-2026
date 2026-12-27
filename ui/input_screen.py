"""
ui/input_screen.py — App_Input: participant registration + camera setup screen.
"""

from __future__ import annotations
import sys
import queue
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import customtkinter
from PIL import Image, ImageTk

from config import (
    CAMERA_INDEX, CAMERA_MIRROR_X, CAMERA_MIRROR_Y, CAMERA_ZOOM,
    CAMERA_CALIBRATION, CAMERA_BRIGHTNESS, CAMERA_CONTRAST, CAMERA_SATURATION,
    SLIDER_BOUNDS, remap_slider, MAX_LEVEL,
    API_SERVER_URL, FACE_ENABLED, FACE_AUTOSTART, FACE_IDLE, FACE_IDLE_TIMEOUT,
    FACE_IDLE_UNKNOWN_COOLDOWN, ENROLL_REQUIRE_OPERATOR, RSID_MODE, HOST_NETWORK_ROLE,
    SEARCH_DEBOUNCE_MS, SEARCH_LIMIT, SEARCH_MIN_CHARS,
)
from state import STATE
from ui.theme import CLR, FONT, RADIUS, maximize_window
from ui.window_utils import maximize_window
from ui.widgets import UIDEntryFrame
from core.camera import (
    open_camera, release_camera, read_frame,
    enumerate_cameras, apply_calibration, apply_transforms,
)
from core.game_logic import save_env_value
from core.detection import DetectionThread, DetectionResult
from api.participants import (
    verify as verify_participant, search as search_participants,
    get_by_uid, create_guest,
)
from api.tournament import check_active_match
from core.voice import VOICE
from core.face_service import get_face_service
from ui.face_enrollment_screen import (
    GuestDialog, ConsentDialog, InlineScanStrip, ChoiceDialog, PinDialog,
)


_MODE_LABEL = RSID_MODE + (f"/{HOST_NETWORK_ROLE}" if HOST_NETWORK_ROLE != "standalone" else "")

# Pemain terakhir yang masuk ke game — dipakai agar siaga tidak memulai ronde berulang
# untuk orang yang sama yang masih berdiri di depan kamera setelah game selesai.
_LAST_PLAYER: dict = {"uid": "", "ts": 0.0}
_REPLAY_GUARD_SECONDS = 120.0
_IDLE_AFTER_CHANGE_BLOCK = 6.0       # jeda siaga setelah "Ganti" (orang lama masih di depan kamera)
_IDLE_STARTUP_BLOCK = 2.0


class InputScreen(customtkinter.CTk):
    """
    Layar pertama setelah consent.
    Menangani: UID scan/entry, kamera preview, kalibrasi, mode selection.
    Setelah destroy(), STATE sudah terisi nick_name / uid / mode.
    """

    def __init__(self, model=None, face_assets=(), face_service=None, voice=None):
        super().__init__()
        self._model = model
        self._face_enabled = FACE_ENABLED
        self._face = face_service or (get_face_service() if FACE_ENABLED else None)
        self._voice = voice or VOICE
        self._face_assets = face_assets
        self.user_cancelled = False
        self.title("Block Design Test")
        self.geometry("640x780")
        self.configure(fg_color=CLR.BG)
        self.minsize(480, 600)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._preview_running  = False
        self._current_imgtk   = None
        self._detecting_cams   = True
        self._available_cams: list[int] = []
        self._cek_in_progress  = False
        self._block_test_active = False
        self._block_test_frame_q = queue.Queue(maxsize=2)
        self._block_test_result_q = queue.Queue(maxsize=2)
        self._block_test_worker: DetectionThread | None = None
        self._block_test_result: DetectionResult | None = None
        self._qr_detector      = None
        self._qr_available     = False
        self._qr_last_ts       = 0.0
        self._qr_cooldown      = 3.0

        # Face / peserta
        self._alive            = True
        self._ui_q: queue.Queue = queue.Queue()          # jembatan worker thread → thread utama
        self._selected: dict | None = None               # peserta yang sedang aktif
        self._pending: dict | None = None                # enrollment menunggu Scan Wajah
        self._scan_overlay: InlineScanStrip | None = None
        self._debounce_id = None
        self._proceed_id = None
        self._search_seq = 0
        self._last_query = ""
        self._suppress_search = False
        self._idle_on          = bool(FACE_IDLE and FACE_ENABLED)
        self._idle_inflight    = False
        self._idle_id          = None
        self._idle_block_until = time.monotonic() + _IDLE_STARTUP_BLOCK
        self._reconnect_at     = 0.0
        self._guest_cache: dict[tuple, dict] = {}        # cegah record tamu ganda saat konsen dibatalkan

        # mirror state (local, synced to STATE on save)
        self._mirror_x = STATE.camera_mirror_x
        self._mirror_y = STATE.camera_mirror_y

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_title_bar()
        self._build_content()
        self._init_qr()
        self._update_mode_buttons()
        maximize_window(self)
        self._pump_id = self.after(50, self._pump)
        self._connect_face_device()
        if self._idle_on:
            self._idle_id = self.after(1200, self._idle_tick)
            self._set_status(self._idle_text(), CLR.MUTED)

    # ── Title bar ─────────────────────────────────────────────────────────────

    def _build_title_bar(self):
        bar = customtkinter.CTkFrame(self, fg_color=CLR.CARD, corner_radius=0, height=64)
        bar.grid(row=0, column=0, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_propagate(False)

        customtkinter.CTkLabel(
            bar, text="BLOCK DESIGN TEST",
            font=(FONT.P, 22, "bold"), text_color=CLR.TEXT,
        ).grid(row=0, column=0, padx=20, sticky="w")

        customtkinter.CTkLabel(
            bar, text="Otak Atik Tournament",
            font=(FONT.P, 12), text_color=CLR.ACCENT,
        ).grid(row=1, column=0, padx=20, sticky="w")

        actions = customtkinter.CTkFrame(bar, fg_color="transparent")
        actions.grid(row=0, column=1, rowspan=2, padx=(0, 16), sticky="e")

        self._btn_training = customtkinter.CTkButton(
            actions, text="Latihan",
            command=lambda: self._on_mode_change("training"),
            font=(FONT.P, 11, "bold"),
            corner_radius=RADIUS.SMALL, height=32, width=72,
        )
        self._btn_training.pack(side="left", padx=(0, 2))

        self._btn_competition = customtkinter.CTkButton(
            actions, text="Kompetisi",
            command=lambda: self._on_mode_change("competition"),
            font=(FONT.P, 11, "bold"),
            corner_radius=RADIUS.SMALL, height=32, width=80,
        )
        self._btn_competition.pack(side="left", padx=(0, 10))

        theme_label = "Light" if STATE.current_mode == "dark" else "Dark"
        self._theme_btn = customtkinter.CTkButton(
            actions, text=theme_label,
            command=self._toggle_theme,
            font=(FONT.P, 11, "bold"),
            fg_color=CLR.BG, hover_color=CLR.SUBTLE_BORDER,
            text_color=CLR.TEXT,
            corner_radius=RADIUS.PILL, height=32, width=64,
        )
        self._theme_btn.pack(side="left")

    # ── Content area ──────────────────────────────────────────────────────────

    def _build_content(self):
        content = customtkinter.CTkFrame(self, fg_color=CLR.BG, corner_radius=0)
        content.grid(row=1, column=0, sticky="nsew")
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1)
        self._content = content

        px = 20
        self._build_uid_section(content, px)          # legacy (QR/UID) — tetap tersembunyi
        self._uid_card.grid_remove()
        self._build_participant_section(content, px)
        self._uid_status = self._search_status        # legacy handler menulis ke status baris baru
        self._build_camera_section(content, px)
        self._build_action_buttons(content, px)

    def _build_uid_section(self, parent, px):
        card = customtkinter.CTkFrame(
            parent, fg_color=CLR.CARD, corner_radius=RADIUS.DEFAULT,
            border_width=1, border_color=CLR.SUBTLE_BORDER,
        )
        self._uid_card = card
        card.grid(row=0, column=0, sticky="ew", padx=px, pady=(16, 10))

        top = customtkinter.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 0))
        top.grid_columnconfigure(1, weight=1)

        customtkinter.CTkLabel(
            top, text="UID", font=(FONT.P, 13, "bold"),
            text_color=CLR.ACCENT, width=32,
        ).grid(row=0, column=0, padx=(0, 8))

        self._uid_entry = UIDEntryFrame(top)
        self._uid_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self._uid_entry.bind_return(self._cek_uid)

        self._cek_btn = customtkinter.CTkButton(
            top, text="CEK", command=self._cek_uid,
            font=(FONT.P, 13, "bold"),
            fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
            text_color=CLR.TEXT, corner_radius=RADIUS.DEFAULT,
            height=40, width=64,
        )
        self._cek_btn.grid(row=0, column=2)

        self._qr_indicator = customtkinter.CTkLabel(
            top, text="", font=(FONT.P, 10, "bold"),
            text_color=CLR.MUTED, width=56,
        )
        self._qr_indicator.grid(row=0, column=3, padx=(8, 0))

        self._uid_status = customtkinter.CTkLabel(
            card, text="", font=(FONT.P, 11), text_color=CLR.MUTED,
        )
        self._uid_status.grid(row=1, column=0, padx=16, pady=(4, 0), sticky="w")

        self._info_box = customtkinter.CTkFrame(card, fg_color="transparent")
        self._info_box.grid(row=2, column=0, sticky="ew", padx=14, pady=(4, 10))
        self._info_box.grid_columnconfigure(0, weight=1)
        self._info_box.grid_remove()

        self._participant_info = customtkinter.CTkLabel(
            self._info_box, text="Belum ada peserta",
            font=(FONT.P, 13), text_color=CLR.MUTED,
        )
        self._participant_info.grid(row=0, column=0, sticky="w")

        self._reset_btn = customtkinter.CTkButton(
            self._info_box, text="Ganti",
            command=self._reset_scan,
            font=(FONT.P, 11), fg_color="transparent",
            hover_color=CLR.SUBTLE_BORDER, text_color=CLR.MUTED,
            height=24, width=56, corner_radius=RADIUS.SMALL,
        )
        self._reset_btn.grid(row=0, column=1, sticky="e")

    def _build_participant_section(self, parent, px):
        """
        Kartu PESERTA (layout sesuai referensi):
          PESERTA | [ cari nama ........ ✕ ] [Scan Wajah]
                  daftar hasil pencarian
                  status ...                          ● F455
        Warna tetap merah (CLR.ACCENT).
        """
        card = customtkinter.CTkFrame(
            parent, fg_color=CLR.CARD, corner_radius=RADIUS.DEFAULT,
            border_width=1, border_color=CLR.SUBTLE_BORDER,
        )
        self._participant_card = card
        card.grid(row=0, column=0, sticky="ew", padx=px, pady=(16, 10))
        card.grid_columnconfigure(1, weight=1)

        customtkinter.CTkLabel(
            card, text="PESERTA", font=(FONT.P, 13, "bold"), text_color=CLR.ACCENT,
        ).grid(row=0, column=0, padx=(14, 10), pady=(14, 6), sticky="w")

        self._search_entry = customtkinter.CTkEntry(
            card, height=40, font=(FONT.P, 14), border_width=1,
            placeholder_text="Ketik nama untuk mencari peserta…",
        )
        self._search_entry.grid(row=0, column=1, padx=(0, 4), pady=(14, 6), sticky="ew")
        self._search_entry.bind("<KeyRelease>", self._on_search_key)

        self._clear_btn = customtkinter.CTkButton(
            card, text="✕", width=30, height=30, command=self._on_clear_search,
            font=(FONT.P, 13, "bold"), fg_color="transparent",
            hover_color=CLR.SUBTLE_BORDER, text_color=CLR.MUTED, corner_radius=RADIUS.SMALL,
        )
        self._clear_btn.grid(row=0, column=2, padx=(0, 6), pady=(14, 6))

        self._scan_btn = customtkinter.CTkButton(
            card, text="Scan Wajah", command=self._on_scan_face,
            font=(FONT.P, 13, "bold"), fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
            text_color=CLR.TEXT, corner_radius=RADIUS.DEFAULT, height=40, width=120,
            border_width=0, border_color=CLR.GOLD,
            state="normal" if self._face_enabled else "disabled",
        )
        self._scan_btn.grid(row=0, column=3, padx=(0, 14), pady=(14, 6))

        # Hasil pencarian (tersembunyi sampai ada hasil)
        self._results = customtkinter.CTkScrollableFrame(
            card, height=118, fg_color="transparent", corner_radius=0,
        )
        self._results.grid(row=1, column=0, columnspan=4, sticky="ew", padx=14, pady=(0, 4))
        self._results.grid_remove()

        self._search_status = customtkinter.CTkLabel(
            card, text="", font=(FONT.P, 11), text_color=CLR.MUTED, anchor="w", justify="left",
            wraplength=520,
        )
        self._search_status.grid(row=2, column=0, columnspan=3, padx=16, pady=(0, 2), sticky="w")

        self._face_dot = customtkinter.CTkLabel(
            card, text="● F455" if self._face_enabled else "F455 nonaktif",
            font=(FONT.P, 10, "bold"), text_color=CLR.MUTED,
        )
        self._face_dot.grid(row=2, column=3, padx=(0, 14), sticky="e")

        row = customtkinter.CTkFrame(card, fg_color="transparent")
        row.grid(row=3, column=0, columnspan=4, sticky="ew", padx=12, pady=(0, 10))
        row.grid_columnconfigure(0, weight=1)

        self._guest_btn = customtkinter.CTkButton(
            row, text="+ Peserta Umum / Belum Terdaftar", command=self._open_guest_dialog,
            font=(FONT.P, 11, "bold"), fg_color="transparent", hover_color=CLR.SUBTLE_BORDER,
            text_color=CLR.ACCENT, border_width=1, border_color=CLR.ACCENT,
            corner_radius=RADIUS.SMALL, height=28,
        )
        self._guest_btn.grid(row=0, column=0, sticky="w")

        self._forget_btn = customtkinter.CTkButton(
            row, text="Hapus data wajah", command=self._on_forget_face,
            font=(FONT.P, 10), fg_color="transparent", hover_color=CLR.SUBTLE_BORDER,
            text_color=CLR.MUTED, height=26, width=110, corner_radius=RADIUS.SMALL,
        )
        self._forget_btn.grid(row=0, column=1, padx=(6, 0), sticky="e")
        self._forget_btn.grid_remove()

        self._change_btn = customtkinter.CTkButton(
            row, text="Ganti", command=self._reset_scan,
            font=(FONT.P, 10), fg_color="transparent", hover_color=CLR.SUBTLE_BORDER,
            text_color=CLR.MUTED, height=26, width=56, corner_radius=RADIUS.SMALL,
        )
        self._change_btn.grid(row=0, column=2, padx=(6, 0), sticky="e")
        self._change_btn.grid_remove()

    def _build_camera_section(self, parent, px):
        cam_card = customtkinter.CTkFrame(
            parent, fg_color=CLR.CARD, corner_radius=RADIUS.DEFAULT,
            border_width=1, border_color=CLR.SUBTLE_BORDER,
        )
        cam_card.grid(row=1, column=0, sticky="nsew", padx=px, pady=(0, 10))
        cam_card.grid_columnconfigure(0, weight=1)
        cam_card.grid_rowconfigure(0, weight=1)

        # Preview label
        self._preview_lbl = customtkinter.CTkLabel(
            cam_card, text="Memulai kamera...",
            font=(FONT.P, 13), text_color=CLR.MUTED,
            fg_color="#111111", corner_radius=RADIUS.DEFAULT,
        )
        self._preview_lbl.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 0))

        # Hint row
        hint = customtkinter.CTkFrame(cam_card, fg_color="transparent")
        hint.grid(row=1, column=0, sticky="ew", padx=12, pady=(4, 0))
        hint.grid_columnconfigure(0, weight=1)

        self._qr_hint = customtkinter.CTkLabel(
            hint, text="", font=(FONT.P, 10), text_color=CLR.MUTED,
        )
        self._qr_hint.grid(row=0, column=0, sticky="w")

        self._cam_status = customtkinter.CTkLabel(
            hint, text="Memuat...", font=(FONT.P, 11), text_color=CLR.MUTED,
        )
        self._cam_status.grid(row=0, column=1, sticky="e", padx=(12, 0))

        self._detect_result = customtkinter.CTkLabel(
            cam_card, text="", font=(FONT.P, 12),
            text_color=CLR.MUTED, wraplength=400,
        )
        self._detect_result.grid(row=2, column=0, padx=12, pady=(2, 0), sticky="w")

        self._build_camera_controls(cam_card)
        self._build_calibration(cam_card)

    def _build_camera_controls(self, parent):
        ctrl = customtkinter.CTkFrame(parent, fg_color="transparent")
        ctrl.grid(row=3, column=0, sticky="ew", padx=12, pady=(8, 12))

        self._cam_dropdown = customtkinter.CTkComboBox(
            ctrl, values=["Mendeteksi..."],
            command=self._on_camera_change,
            font=(FONT.P, 11), fg_color=CLR.BG,
            border_color=CLR.SUBTLE_BORDER, height=34, width=110,
        )
        self._cam_dropdown.pack(side="left", padx=(0, 6))

        self._mirror_x_btn = customtkinter.CTkButton(
            ctrl, text="↔", command=self._toggle_mirror_x,
            font=(FONT.P, 13, "bold"),
            fg_color=CLR.BG if self._mirror_x else CLR.CARD,
            hover_color=CLR.SUBTLE_BORDER, text_color=CLR.TEXT,
            corner_radius=RADIUS.SMALL, height=34, width=38,
        )
        self._mirror_x_btn.pack(side="left", padx=(0, 6))

        for z in [1.0, 1.5, 2.0]:
            customtkinter.CTkButton(
                ctrl, text=f"{z:.1f}x",
                command=lambda v=z: self._set_zoom(v),
                font=(FONT.P, 11, "bold"),
                fg_color=CLR.BG, hover_color=CLR.SUBTLE_BORDER,
                text_color=CLR.TEXT, corner_radius=RADIUS.SMALL,
                height=34, width=42,
            ).pack(side="left", padx=(0, 4))

        self._mirror_y_btn = customtkinter.CTkButton(
            ctrl, text="↕", command=self._toggle_mirror_y,
            font=(FONT.P, 13, "bold"),
            fg_color=CLR.BG if self._mirror_y else CLR.CARD,
            hover_color=CLR.SUBTLE_BORDER, text_color=CLR.TEXT,
            corner_radius=RADIUS.SMALL, height=34, width=38,
        )
        self._mirror_y_btn.pack(side="left", padx=(0, 2))

        customtkinter.CTkLabel(
            ctrl, text="Zoom", font=(FONT.P, 10), text_color=CLR.MUTED,
        ).pack(side="left", padx=(0, 2))

        self._zoom_slider = customtkinter.CTkSlider(
            ctrl, from_=0.5, to=3.0, number_of_steps=25,
            command=self._on_zoom_change, width=100,
            button_color=CLR.ACCENT, button_hover_color=CLR.ACCENT2, progress_color=CLR.ACCENT,
        )
        self._zoom_slider.set(STATE.camera_zoom)
        self._zoom_slider.pack(side="left", padx=(0, 4))

        self._zoom_label = customtkinter.CTkLabel(
            ctrl, text=f"{STATE.camera_zoom:.1f}x",
            font=(FONT.P, 11, "bold"), text_color=CLR.ACCENT, width=36,
        )
        self._zoom_label.pack(side="left", padx=(0, 6))

        customtkinter.CTkButton(
            ctrl, text="Simpan",
            command=self._save_camera_settings,
            font=(FONT.P, 10, "bold"),
            fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
            text_color=CLR.TEXT, corner_radius=RADIUS.SMALL,
            height=30, width=60,
        ).pack(side="left", padx=(0, 8))

        self._detect_btn = customtkinter.CTkButton(
            ctrl, text="Tes Blok",
            command=self._toggle_block_test,
            font=(FONT.P, 11, "bold"),
            fg_color=CLR.SUCCESS, hover_color=CLR.SUCCESS_HOVER,
            text_color=CLR.TEXT, corner_radius=RADIUS.SMALL, height=34,
        )
        self._detect_btn.pack(side="right")

    def _build_calibration(self, parent):
        calib = customtkinter.CTkFrame(parent, fg_color="transparent")
        calib.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 8))
        calib.grid_columnconfigure(0, weight=1)

        self._calib_var = customtkinter.BooleanVar(value=STATE.camera_calibration)
        customtkinter.CTkCheckBox(
            calib, text="Kalibrasi Kamera",
            variable=self._calib_var, command=self._on_calib_toggle,
            font=(FONT.P, 11, "bold"),
            fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        sliders = customtkinter.CTkFrame(calib, fg_color="transparent")
        sliders.grid(row=1, column=0, sticky="ew")

        for ci, (label, attr, val) in enumerate([
            ("Kecerahan", "brightness", STATE.camera_brightness),
            ("Kontras",   "contrast",   STATE.camera_contrast),
            ("Saturasi",  "saturation", STATE.camera_saturation),
        ]):
            sliders.grid_columnconfigure(ci * 3 + 1, weight=1)
            customtkinter.CTkLabel(
                sliders, text=label,
                font=(FONT.P, 10, "bold"), text_color=CLR.MUTED,
            ).grid(row=0, column=ci * 3, padx=(0 if ci == 0 else 8, 4))

            s = customtkinter.CTkSlider(
                sliders, from_=0, to=255, number_of_steps=255,
                width=80, command=lambda v, a=attr: self._on_quality_slider(a, v),
                button_color=CLR.ACCENT, button_hover_color=CLR.ACCENT2, progress_color=CLR.ACCENT,
            )
            s.set(val)
            s.grid(row=0, column=ci * 3 + 1, sticky="ew")
            setattr(self, f"_slider_{attr}", s)

            lbl = customtkinter.CTkLabel(
                sliders, text=f"{round(val / 255 * 100)}%",
                font=(FONT.P, 10, "bold"), text_color=CLR.ACCENT, width=28,
            )
            lbl.grid(row=0, column=ci * 3 + 2, padx=(4, 0))
            setattr(self, f"_slider_{attr}_lbl", lbl)

        self._set_calib_sliders_state()

    def _build_action_buttons(self, parent, px):
        self._hint_lbl = customtkinter.CTkLabel(
            parent, text="", font=(FONT.P, 11), text_color=CLR.MUTED, anchor="w",
        )
        self._hint_lbl.grid(row=2, column=0, sticky="ew", padx=px + 4, pady=(0, 6))

        self._start_btn = customtkinter.CTkButton(
            parent, text="MULAI TES",
            command=self._on_start,
            font=(FONT.P, 20, "bold"),
            fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
            text_color=CLR.TEXT, corner_radius=RADIUS.DEFAULT, height=56,
        )
        self._start_btn.grid(row=3, column=0, sticky="ew", padx=px, pady=(0, 14))

        self._mode_frame = customtkinter.CTkFrame(parent, fg_color="transparent")
        self._mode_frame.grid(row=3, column=0, sticky="ew", padx=px, pady=(0, 14))
        self._mode_frame.grid_columnconfigure((0, 1), weight=1)
        self._mode_frame.grid_remove()

        self._duel_btn = customtkinter.CTkButton(
            self._mode_frame, text="Kompetisi 1v1",
            command=self._start_duel,
            font=(FONT.P, 14, "bold"),
            fg_color=CLR.ACCENT, hover_color=CLR.ACCENT2,
            text_color=CLR.TEXT, corner_radius=RADIUS.DEFAULT, height=56,
        )
        self._duel_btn.grid(row=0, column=0, padx=(0, 6), sticky="ew")

        self._tournament_btn = customtkinter.CTkButton(
            self._mode_frame, text="Turnamen",
            command=self._start_tournament,
            font=(FONT.P, 14, "bold"),
            fg_color=CLR.CARD, hover_color=CLR.ACCENT,
            text_color=CLR.TEXT, corner_radius=RADIUS.DEFAULT, height=56,
        )
        self._tournament_btn.grid(row=0, column=1, padx=(6, 0), sticky="ew")

    # ── QR init ───────────────────────────────────────────────────────────────

    def _init_qr(self):
        try:
            if hasattr(cv2, "QRCodeDetector"):
                self._qr_detector = cv2.QRCodeDetector()
                self._qr_available = True
                self._qr_indicator.configure(text="● QR", text_color=CLR.SUCCESS)
            else:
                self._qr_indicator.configure(text="✗ QR", text_color=CLR.DANGER)
        except Exception as e:
            print(f">>> [QR] Init failed: {e}")
            self._qr_indicator.configure(text="✗ QR", text_color=CLR.DANGER)

    # ── Camera preview ────────────────────────────────────────────────────────

    def start_camera_preview(self):
        self._preview_running = True
        threading.Thread(target=self._detect_cams_then_preview, daemon=True).start()

    def _post_preview_callback(self, callback):
        if not self._preview_running:
            return
        try:
            self.after(0, callback)
        except Exception:
            pass

    def _detect_cams_then_preview(self):
        available = enumerate_cameras()
        if not self._preview_running:
            return
        self._available_cams = available
        if available:
            labels = [f"Kamera {i}" for i in available]
            self._post_preview_callback(
                lambda: self._update_cam_dropdown(labels, available)
            )
        else:
            self._post_preview_callback(
                lambda: self._update_cam_dropdown(["Tidak ada kamera"], [])
            )
        if not self._preview_running:
            return
        open_camera(STATE.camera_index)
        threading.Thread(target=self._preview_loop, daemon=True).start()

    def _update_cam_dropdown(self, labels, indices):
        self._detecting_cams = False
        self._cam_dropdown.configure(values=labels)
        if indices:
            idx = STATE.camera_index
            sel = indices.index(idx) if idx in indices else 0
            self._cam_dropdown.set(labels[sel])
            self._cam_status.configure(
                text=f"Kamera aktif — {len(indices)} terdeteksi",
                text_color=CLR.SUCCESS,
            )
        else:
            self._cam_dropdown.set("Tidak ada kamera")
            self._cam_status.configure(text="Tidak ada kamera", text_color=CLR.DANGER)

    def _preview_loop(self):
        qframe = 0
        while self._preview_running:
            try:
                ret, frame = read_frame()
                if not ret or frame is None:
                    time.sleep(0.05)
                    continue

                cw = max(self._preview_lbl.winfo_width(),  400)
                ch = max(self._preview_lbl.winfo_height(), 300)

                # QR detection (every 5 frames, BGR so we read before cvtColor)
                qframe += 1
                if (self._qr_available and qframe % 5 == 0
                        and time.time() - self._qr_last_ts > self._qr_cooldown):
                    try:
                        data, _, _ = self._qr_detector.detectAndDecode(frame)
                        if data and data.strip():
                            self._qr_last_ts = time.time()
                            self._post_preview_callback(
                                lambda u=data.strip(): self._on_qr_detected(u)
                            )
                    except Exception:
                        pass

                frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                frame = apply_transforms(
                    frame, STATE.camera_mirror_x, STATE.camera_mirror_y, STATE.camera_zoom,
                )
                if STATE.camera_calibration:
                    frame = apply_calibration(
                        frame, STATE.camera_brightness,
                        STATE.camera_contrast, STATE.camera_saturation,
                    )

                if self._block_test_active:
                    frame = self._run_block_test_overlay(frame)

                # Letterbox resize
                h_f, w_f = frame.shape[:2]
                scale = min(cw / w_f, ch / h_f)
                nw, nh = int(w_f * scale), int(h_f * scale)
                img    = Image.fromarray(frame).resize((nw, nh), Image.LANCZOS)
                imgtk  = ImageTk.PhotoImage(img)
                self._current_imgtk = imgtk
                self._post_preview_callback(
                    lambda im=imgtk: self._preview_lbl.configure(image=im)
                )

            except Exception:
                pass
            time.sleep(0.03)

    def _run_block_test_overlay(self, frame: np.ndarray) -> np.ndarray:
        """Submit frames and render the latest synchronized worker result."""
        try:
            self._block_test_frame_q.put_nowait(frame.copy())
        except queue.Full:
            try:
                self._block_test_frame_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._block_test_frame_q.put_nowait(frame.copy())
            except queue.Full:
                pass

        while not self._block_test_result_q.empty():
            try:
                self._block_test_result = self._block_test_result_q.get_nowait()
            except queue.Empty:
                break

        result = self._block_test_result
        if result is None:
            return frame

        confidence = (
            sum(box[4] for box in result.boxes) / len(result.boxes)
            if result.boxes else 0.0
        )
        result_text = f"Blok: {result.block_count} | Confidence: {confidence:.2f}"
        if result.is_complete:
            result_text += f" | Face: {result.faces} | Urutan: {result.sorted_design}"
        self._post_preview_callback(
            lambda t=result_text, ok=result.is_complete: self._detect_result.configure(
                text=t, text_color=CLR.SUCCESS if ok else CLR.MUTED,
            )
        )

        display = result.img_display.copy()
        for index, (x1, y1, _, _, _) in enumerate(result.boxes):
            cv2.putText(
                display, f"Face {result.faces[index]}", (x1, max(y1 - 8, 18)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 0), 2,
            )
        cv2.putText(display, f"Blok: {result.block_count}", (12, 36),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 0), 2)
        cv2.putText(display, f"Confidence: {confidence:.2f}", (12, 72),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)
        return display

    def _draw_face_label(self, frame: np.ndarray, face_id: int, x1: int, y1: int):
        if not self._face_assets or face_id < 1 or face_id > len(self._face_assets):
            return
        face_img, face_mask = self._face_assets[face_id - 1]
        roi = frame[y1:y1 + 50, x1:x1 + 50]
        if roi.shape == (50, 50, 3):
            try:
                roi[np.where(face_mask)] = 0
                roi += face_img
            except Exception:
                pass

    # ── Camera controls ───────────────────────────────────────────────────────

    def _on_camera_change(self, choice):
        if self._detecting_cams or not self._available_cams:
            return
        idx = self._available_cams[
            list(self._cam_dropdown.cget("values")).index(choice)
        ]
        STATE.camera_index = idx
        open_camera(idx)

    def _toggle_mirror_x(self):
        self._mirror_x = not self._mirror_x
        STATE.camera_mirror_x = self._mirror_x
        self._mirror_x_btn.configure(
            fg_color=CLR.BG if self._mirror_x else CLR.CARD
        )

    def _toggle_mirror_y(self):
        self._mirror_y = not self._mirror_y
        STATE.camera_mirror_y = self._mirror_y
        self._mirror_y_btn.configure(
            fg_color=CLR.BG if self._mirror_y else CLR.CARD
        )

    def _on_zoom_change(self, value):
        STATE.camera_zoom = round(float(value), 1)
        self._zoom_label.configure(text=f"{STATE.camera_zoom:.1f}x")

    def _set_zoom(self, value):
        self._zoom_slider.set(value)
        self._on_zoom_change(value)

    def _on_calib_toggle(self):
        STATE.camera_calibration = self._calib_var.get()
        self._set_calib_sliders_state()

    def _set_calib_sliders_state(self):
        s = "normal" if self._calib_var.get() else "disabled"
        for attr in ("brightness", "contrast", "saturation"):
            sl = getattr(self, f"_slider_{attr}", None)
            if sl:
                sl.configure(state=s)

    def _on_quality_slider(self, attr: str, value):
        val = int(round(float(value)))
        lbl = getattr(self, f"_slider_{attr}_lbl", None)
        if lbl:
            lbl.configure(text=f"{round(val / 255 * 100)}%")
        remapped = remap_slider(val, attr)
        if attr == "brightness":
            STATE.camera_brightness = remapped
        elif attr == "contrast":
            STATE.camera_contrast = remapped
        elif attr == "saturation":
            STATE.camera_saturation = remapped

    def _save_camera_settings(self):
        save_env_value("CAMERA_INDEX",      str(STATE.camera_index))
        save_env_value("CAMERA_MIRROR_X",   str(STATE.camera_mirror_x).lower())
        save_env_value("CAMERA_MIRROR_Y",   str(STATE.camera_mirror_y).lower())
        save_env_value("CAMERA_ZOOM",       str(STATE.camera_zoom))
        save_env_value("CAMERA_CALIBRATION", str(STATE.camera_calibration).lower())
        save_env_value("CAMERA_BRIGHTNESS", str(int(round(self._slider_brightness.get()))))
        save_env_value("CAMERA_CONTRAST",   str(int(round(self._slider_contrast.get()))))
        save_env_value("CAMERA_SATURATION", str(int(round(self._slider_saturation.get()))))
        import tkinter.messagebox as mb
        mb.showinfo("Tersimpan", "Pengaturan kamera disimpan ke .env")

    def _toggle_block_test(self):
        self._block_test_active = not self._block_test_active
        if self._block_test_active:
            self._start_block_test_worker()
            self._detect_btn.configure(text="Stop Tes", fg_color=CLR.DANGER)
            self._detect_result.configure(
                text="Deteksi aktif — blok di-highlight",
                text_color=CLR.SUCCESS,
            )
        else:
            self._stop_block_test_worker()
            self._detect_btn.configure(text="Tes Blok", fg_color=CLR.SUCCESS)
            self._detect_result.configure(text="")

    def _start_block_test_worker(self):
        from config import USE_BANTAL_MODEL, YOLO_INFER_SIZE
        self._stop_block_test_worker()
        self._block_test_result = None
        self._block_test_worker = DetectionThread(
            self._model,
            USE_BANTAL_MODEL,
            self._block_test_frame_q,
            self._block_test_result_q,
            yolo_infer_size=YOLO_INFER_SIZE,
            face_assets=self._face_assets,
        )
        self._block_test_worker.start()

    def _stop_block_test_worker(self):
        if self._block_test_worker:
            self._block_test_worker.stop()
            self._block_test_worker = None
        while not self._block_test_frame_q.empty():
            try:
                self._block_test_frame_q.get_nowait()
            except queue.Empty:
                break
        while not self._block_test_result_q.empty():
            try:
                self._block_test_result_q.get_nowait()
            except queue.Empty:
                break

    # ── QR ────────────────────────────────────────────────────────────────────

    def _on_qr_detected(self, uid: str):
        if self._uid_entry.get() == uid:
            return
        print(f">>> [QR] Detected: {uid}")
        self._uid_entry.set(uid)
        self._qr_indicator.configure(text="✓ QR", text_color=CLR.SUCCESS)
        self._cek_uid()

    # ── UID verification ──────────────────────────────────────────────────────

    def _cek_uid(self):
        if self._cek_in_progress:
            return
        uid = self._uid_entry.get()
        if not uid:
            self._uid_status.configure(text="Masukkan UID dulu", text_color=CLR.DANGER)
            return
        self._cek_in_progress = True
        self._cek_btn.configure(state="disabled", text="...")
        self._uid_status.configure(text="Mengecek ke server...", text_color=CLR.MUTED)

        verify_participant(uid, callback=lambda ok, data: self.after(
            0, lambda: self._on_uid_result(ok, data, uid)
        ))

    def _on_uid_result(self, exists: bool, data: dict, uid: str):
        """Jalur legacy (QR/UID) — hasilnya diarahkan ke alur peserta yang sama."""
        self._cek_in_progress = False
        self._cek_btn.configure(state="normal", text="Cek")
        if not exists:
            import tkinter.messagebox as mb
            self._set_status(f"UID '{uid}' tidak ditemukan", CLR.DANGER)
            mb.showerror("UID Tidak Ditemukan", f"UID '{uid}' tidak ada di server.")
            return
        from api.participants import normalize_participant
        raw = data.get("data", {}) if isinstance(data, dict) else {}
        p = normalize_participant(raw)
        p["uid"] = uid
        print(f">>> UID verified: {uid} → {p.get('name')}")
        self._set_identified(p)

    def _on_tournament_result(self, has_match: bool, match_data: dict):
        if has_match:
            STATE.tournament_mode      = True
            STATE.tournament_room_code = match_data.get("room_id", "")
            STATE.tournament_opponent  = match_data.get("opponent", "?")
            STATE.tournament_is_p1     = match_data.get("is_player1", False)
            STATE.tournament_round     = match_data.get("match", {}).get("round", 0)

            slot       = "P1" if STATE.tournament_is_p1 else "P2"
            round_name = {1: "Round 1", 2: "Quarterfinal", 3: "Semifinal", 4: "Final"}.get(
                STATE.tournament_round, f"Ronde {STATE.tournament_round}"
            )
            self._set_status(
                f"{round_name}  |  Lawan: {STATE.tournament_opponent}  |  {slot}", CLR.SUCCESS,
            )
        else:
            STATE.tournament_mode = False
            self._set_status("Siap mulai", CLR.SUCCESS)
        self._refresh_mode_controls()

    def _reset_scan(self):
        self._cancel_proceed()
        STATE.reset_participant()
        STATE.tournament_mode = False
        self._selected = None
        self._pending = None
        self._uid_entry.set("")
        self._qr_last_ts = 0.0
        self._set_entry_text("")
        self._clear_results()
        self._change_btn.grid_remove()
        self._forget_btn.grid_remove()
        self._scan_btn.configure(border_width=0)
        self._idle_block(_IDLE_AFTER_CHANGE_BLOCK)
        self._set_status(self._idle_text(), CLR.MUTED)
        self._refresh_mode_controls()

    # ── Thread bridge (worker → thread utama) ─────────────────────────────────

    def _post(self, fn):
        """Aman dipanggil dari thread mana pun; fn dieksekusi di thread utama Tk."""
        self._ui_q.put(fn)

    def _pump(self):
        try:
            while True:
                fn = self._ui_q.get_nowait()
                try:
                    fn()
                except Exception:
                    import traceback
                    traceback.print_exc()
        except queue.Empty:
            pass
        if self._alive:
            try:
                self._pump_id = self.after(50, self._pump)
            except Exception:
                pass

    def _set_status(self, text: str, color=None):
        self._search_status.configure(text=text, text_color=color or CLR.MUTED)

    def _set_entry_text(self, text: str):
        self._suppress_search = True
        self._search_entry.delete(0, "end")
        if text:
            self._search_entry.insert(0, text)
        self._last_query = text.strip()
        self._suppress_search = False

    # ── Status perangkat F455 ─────────────────────────────────────────────────

    def _connect_face_device(self, quiet: bool = False):
        if not (self._face_enabled and self._face):
            return
        self._face_dot.configure(text="● F455 …", text_color=CLR.MUTED)
        self._face.connect_async(
            lambda ok, msg: self._post(lambda: self._on_face_connected(ok, msg, quiet))
        )

    def _on_face_connected(self, ok: bool, msg: str, quiet: bool = False):
        if not self._alive:
            return
        if ok:
            self._face_dot.configure(
                text=f"● F455 {_MODE_LABEL}" + (" · siaga" if self._idle_on else ""), text_color=CLR.SUCCESS)
        else:
            self._face_dot.configure(text="● F455 ✗", text_color=CLR.DANGER)
            if not quiet:
                self._set_status(f"F455 belum terhubung: {msg}", CLR.DANGER)
                self._voice.camera_problem()
            print(f">>> [F455] connect gagal: {msg}")

    # ── Siaga (idle) — wajah dikenali otomatis, seperti face unlock di HP ─────

    def _idle_text(self) -> str:
        return "Menunggu wajah… — atau ketik nama untuk mendaftar" if self._idle_on else ""

    def _modal_open(self) -> bool:
        for w in self.winfo_children():
            if isinstance(w, customtkinter.CTkToplevel) and w.winfo_exists():
                return True
        return False

    def _idle_can_run(self) -> bool:
        return bool(
            self._idle_on and self._face and self._face.connected
            and not self._idle_inflight and not self._face.busy
            and self._scan_overlay is None and self._pending is None
            and self._selected is None and not STATE.nick_name
            and not self._last_query and self._debounce_id is None   # sedang mengetik/mencari
            and not self._modal_open()
            and time.monotonic() >= self._idle_block_until
        )

    def _idle_block(self, seconds: float):
        self._idle_block_until = max(self._idle_block_until, time.monotonic() + seconds)

    def _idle_tick(self):
        self._idle_id = None
        if not self._alive:
            return
        try:
            if self._face and not self._face.connected and not self._face.busy \
                    and time.monotonic() >= self._reconnect_at and self._face_enabled:
                self._reconnect_at = time.monotonic() + 10.0         # coba sambung ulang tiap 10 dtk
                self._connect_face_device(quiet=True)
            elif self._idle_can_run():
                self._idle_inflight = True
                self._face.authenticate_async(
                    on_hint=lambda h: self._post(lambda: self._idle_hint(h)),
                    on_done=lambda o: self._post(lambda: self._on_idle_outcome(o)),
                    timeout=FACE_IDLE_TIMEOUT,
                )
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            if self._alive:
                self._idle_id = self.after(400, self._idle_tick)

    def _idle_hint(self, hint: str):
        if self._idle_inflight and hint in ("FaceDetected", "LookStraight", "TooClose", "TooFar"):
            self._face_dot.configure(text="● F455 memindai…", text_color=CLR.GOLD)

    def _on_idle_outcome(self, o):
        self._idle_inflight = False
        if not self._alive:
            return
        self._face_dot.configure(
            text=f"● F455 {_MODE_LABEL} · siaga", text_color=CLR.SUCCESS)
        k = o.kind
        if k == "recognized":
            # Keadaan UI mungkin sudah berubah selama pemindaian → abaikan hasil usang.
            if self._selected is not None or self._pending or self._scan_overlay or self._modal_open() \
                    or self._last_query or STATE.nick_name:
                return
            self._on_auth_outcome(o, idle=True)
        elif k == "unknown":
            self._idle_block(FACE_IDLE_UNKNOWN_COOLDOWN)     # jangan mengulang suara/pesan untuk orang yang sama
            self._voice.unknown()
            self._set_status("Wajah belum terdaftar — ketik nama Anda untuk mendaftar, atau pilih Peserta Umum",
                             CLR.WARNING)
        elif k == "error":
            self._idle_block(8.0)
            self._face_dot.configure(text="● F455 ✗", text_color=CLR.DANGER)
            print(f">>> [F455] siaga error: {o.message}")

    # ── Pencarian peserta (debounce + server-side) ────────────────────────────

    def _on_search_key(self, _event=None):
        if self._suppress_search:
            return
        text = self._search_entry.get().strip()
        if text == self._last_query:
            return
        self._last_query = text
        if self._debounce_id is not None:
            self.after_cancel(self._debounce_id)
            self._debounce_id = None
        self._search_seq += 1                      # batalkan respons lama yang masih jalan
        if len(text) < SEARCH_MIN_CHARS:
            self._clear_results()
            self._set_status(
                f"Ketik minimal {SEARCH_MIN_CHARS} huruf untuk mencari" if text else "", CLR.MUTED)
            return
        self._debounce_id = self.after(SEARCH_DEBOUNCE_MS, lambda t=text: self._run_search(t))

    def _run_search(self, text: str):
        self._debounce_id = None
        if not API_SERVER_URL:
            self._set_status("Server belum diatur — gunakan Peserta Umum", CLR.WARNING)
            return
        self._search_seq += 1
        seq = self._search_seq
        self._set_status("Mencari…", CLR.MUTED)
        search_participants(
            text,
            lambda ok, items, q=text, sq=seq: self._post(lambda: self._on_search_result(sq, q, ok, items)),
            limit=SEARCH_LIMIT,
        )

    def _on_search_result(self, seq: int, text: str, ok: bool, items: list):
        if seq != self._search_seq or not self._alive:
            return                                   # respons usang
        self._clear_results()
        if not ok:
            self._set_status("Pencarian tidak tersedia (cek server) — gunakan Peserta Umum", CLR.DANGER)
            return
        if not items:
            self._set_status(f"Tidak ditemukan “{text}” — coba ejaan lain atau Peserta Umum", CLR.WARNING)
            return
        for p in items:
            has_face = bool(self._face and self._face.db.has(p["uid"]))
            meta = [p["name"], p.get("kelas"), p.get("school"), f"{p['age']} th" if p.get("age") else "",
                    p.get("gender"), p["uid"]]
            label = "  |  ".join(str(m) for m in meta if m) + ("   ✓ wajah" if has_face else "")
            customtkinter.CTkButton(
                self._results, text=label, anchor="w", height=30,
                font=(FONT.P, 12), fg_color="transparent", hover_color=CLR.SUBTLE_BORDER,
                text_color=CLR.TEXT, corner_radius=RADIUS.SMALL,
                command=lambda x=p: self._select_participant(x),
            ).pack(fill="x", pady=1)
        self._results.grid()
        self._set_status(f"Ditemukan {len(items)} peserta — klik untuk memilih", CLR.TEXT)

    def _clear_results(self):
        for w in self._results.winfo_children():
            w.destroy()
        self._results.grid_remove()

    def _on_clear_search(self):
        self._reset_scan()
        self._search_entry.focus_set()

    # ── Memilih peserta → persetujuan → (tunggu Scan Wajah) ───────────────────

    def _select_participant(self, p: dict, source: str = "student"):
        self._cancel_proceed()
        self._clear_results()
        self._set_entry_text(p.get("name", ""))
        self._search_seq += 1
        if not (self._face_enabled and self._face):
            self._set_identified(p)                  # fitur wajah dimatikan → perilaku lama
            return
        if self._face.db.has(p["uid"]):
            def _choice(v, pp=p, src=source):
                if v == "reenroll":
                    self._begin_consent(pp, src, reenroll=True)
                else:
                    self._set_status(
                        f"{pp['name']} sudah terdaftar — tekan Scan Wajah untuk masuk", CLR.TEXT)
            ChoiceDialog(
                self, "Wajah sudah terdaftar",
                f"{p['name']} sudah mendaftarkan wajah.\n\nCukup tekan Scan Wajah untuk masuk. "
                "Daftar ulang hanya jika wajah tidak lagi dikenali.",
                [("Tutup", "cancel"), ("Daftar Ulang", "reenroll")], _choice,
            )
            return
        self._begin_consent(p, source, reenroll=False)

    def _begin_consent(self, p: dict, source: str, reenroll: bool):
        def _done(consent):
            if consent is None:
                self._pending = None
                self._scan_btn.configure(border_width=0)
                self._set_status("Pendaftaran wajah dibatalkan", CLR.MUTED)
                return
            self._pending = {"participant": p, "source": source,
                             "consent": consent, "replace": reenroll}
            self._scan_btn.configure(border_width=2)
            self._set_status(
                f"Persetujuan tersimpan untuk {p['name']} — tekan Scan Wajah untuk mendaftarkan wajah",
                CLR.GOLD)
            self._voice.scan()
        ConsentDialog(self, p, source, reenroll, _done)

    # ── Peserta umum ──────────────────────────────────────────────────────────

    def _open_guest_dialog(self):
        self._cancel_proceed()
        self._clear_results()
        GuestDialog(self, self._on_guest_form)

    def _on_guest_form(self, data):
        """Form peserta umum → persetujuan biometrik → BARU buat peserta di backend → Scan Wajah."""
        if data is None:
            return
        if not (self._face_enabled and self._face):
            self._create_guest(data, None)           # tanpa wajah: tidak ada persetujuan biometrik
            return
        provisional = {"uid": "", "name": data["name"], "age": data["age"],
                       "gender": data["gender"], "kelas": "Peserta Umum"}

        def _consent_done(consent):
            if consent is None:
                self._set_status("Pendaftaran peserta umum dibatalkan", CLR.MUTED)
                return
            self._create_guest(data, consent)
        ConsentDialog(self, provisional, "guest", False, _consent_done)

    def _create_guest(self, data: dict, consent):
        key = (data["name"].lower(), data["age"], data["gender"])
        if key in self._guest_cache:                 # sudah dibuat sesi ini → jangan buat record ganda
            self._on_guest_created("ok", self._guest_cache[key], data, consent)
            return
        self._set_status("Membuat data peserta…", CLR.MUTED)
        self._scan_btn.configure(state="disabled")
        create_guest(
            data["name"], data["age"], data["gender"],
            lambda st, p: self._post(lambda: self._on_guest_created(st, p, data, consent)),
        )

    def _on_guest_created(self, status: str, p: dict, data: dict, consent=None):
        if self._face_enabled:
            self._scan_btn.configure(state="normal")
        if status == "offline":
            import uuid
            p = {"uid": f"LOCAL-{uuid.uuid4().hex[:10]}", "name": data["name"],
                 "age": data["age"], "gender": data["gender"], "kelas": "Peserta Umum"}
        elif status != "ok":
            import tkinter.messagebox as mb
            code = (p or {}).get("http", 0)
            hint = {
                0:   "Server tidak dapat dihubungi. Periksa API_SERVER_URL dan koneksi internet.",
                401: "Station key ditolak. Samakan STATION_API_KEY di .env desktop dengan backend.",
                404: "Endpoint peserta umum belum ada di server. Patch backend (participants/guest) "
                     "belum dipasang/di-deploy.",
                405: "Endpoint peserta umum belum ada di server (metode tidak diizinkan). "
                     "Patch backend belum di-deploy.",
                400: "Server menolak data: " + str((p or {}).get("detail", "")),
            }.get(code, f"Server mengembalikan kesalahan: {(p or {}).get('detail', '')}")
            self._set_status(f"Gagal membuat peserta di server (HTTP {code})", CLR.DANGER)
            mb.showerror("Peserta Umum", f"Tidak bisa membuat data peserta di server (HTTP {code}).\n\n{hint}")
            return
        self._guest_cache[(data["name"].lower(), data["age"], data["gender"])] = p
        self._set_entry_text(p["name"])
        if consent is None or not (self._face_enabled and self._face):
            self._set_identified(p)
            return
        self._pending = {"participant": p, "source": "guest", "consent": consent, "replace": False}
        self._scan_btn.configure(border_width=2)
        self._set_status(
            f"Persetujuan tersimpan untuk {p['name']} (UID {p['uid']}) — tekan Scan Wajah untuk mendaftarkan wajah",
            CLR.GOLD)
        self._voice.scan()

    # ── Scan Wajah: enrollment atau autentikasi ───────────────────────────────

    def _on_scan_face(self):
        if not (self._face_enabled and self._face) or self._scan_overlay is not None:
            return
        self._cancel_proceed()
        self._when_device_free(self._run_enroll if self._pending else self._run_auth)

    def _when_device_free(self, fn, tries: int = 25):
        """Tombol Scan Wajah mendahului siaga: batalkan pemindaian siaga lalu jalankan."""
        if not self._alive:
            return
        if self._face.busy and tries > 0:
            self._face.cancel()
            self.after(120, lambda: self._when_device_free(fn, tries - 1))
            return
        fn()

    def _open_overlay(self, title: str):
        """Status pemindaian INLINE di panel Peserta (bukan popup, tidak berpindah halaman)."""
        self._voice.scan()
        self._scan_btn.configure(state="disabled")
        strip = InlineScanStrip(self._participant_card, title, on_cancel=self._face.cancel)
        strip.grid(row=4, column=0, columnspan=4, sticky="ew", padx=14, pady=(0, 10))
        self._scan_overlay = strip

    def _close_overlay(self):
        ov, self._scan_overlay = self._scan_overlay, None
        if ov is not None:
            ov.close()
        if self._alive and self._face_enabled:
            self._scan_btn.configure(state="normal")

    def _overlay_hint(self, hint: str):
        if self._scan_overlay is not None:
            self._scan_overlay.set_hint(hint)

    # -- autentikasi --

    def _run_auth(self):
        self._open_overlay("Scan Wajah")
        self._face.authenticate_async(
            on_hint=lambda h: self._post(lambda: self._overlay_hint(h)),
            on_done=lambda o: self._post(lambda: self._on_auth_outcome(o)),
        )

    def _on_auth_outcome(self, o, idle: bool = False):
        self._close_overlay()
        k = o.kind
        if k == "recognized":
            self._voice.recognized()
            self._set_status("Wajah dikenali — mengambil data peserta…", CLR.SUCCESS)
            rec = o.record or {}
            get_by_uid(o.uid, lambda ok, p, r=rec, uid=o.uid: self._post(
                lambda: self._on_face_participant(ok, p, r, uid, idle)))
        elif k == "unknown":
            self._voice.unknown()
            self._set_status(
                o.message or "Wajah belum terdaftar — tekan Scan Wajah untuk mencoba lagi, "
                             "atau ketik nama Anda di kolom Peserta untuk mendaftar", CLR.WARNING)
        elif k in ("no_face", "timeout"):
            self._set_status("Wajah tidak terdeteksi — hadapkan wajah ke kamera F455, lalu tekan Scan Wajah",
                             CLR.WARNING)
        elif k == "cancelled":
            self._set_status("Scan dibatalkan", CLR.MUTED)
        elif k == "busy":
            self._set_status("Perangkat sedang sibuk, coba sesaat lagi", CLR.WARNING)
        else:
            self._face_dot.configure(text="● F455 ✗", text_color=CLR.DANGER)
            self._set_status(f"Kesalahan F455: {o.message}", CLR.DANGER)
            self._voice.camera_problem()

    def _on_face_participant(self, ok: bool, p: dict, rec: dict, uid: str, idle: bool = False):
        if not ok:
            cached = (rec or {}).get("profile") or {}
            if cached.get("name"):                   # fallback offline (hanya peserta umum)
                p = {"uid": uid, **cached}
                self._set_status("Server tidak terjangkau — memakai data lokal", CLR.WARNING)
            else:
                self._set_status("Data peserta tidak dapat diverifikasi ke server", CLR.DANGER)
                self._idle_block(15.0)
                import tkinter.messagebox as mb
                mb.showerror("Verifikasi peserta", "Wajah dikenali, tetapi data peserta tidak bisa "
                             "diambil/diverifikasi dari server. Coba lagi.")
                return
        self._set_identified(p)
        self._voice.welcome(p.get("name", ""))
        self._schedule_proceed(idle=idle)

    # -- enrollment --

    def _run_enroll(self):
        pend = self._pending
        p = pend["participant"]
        self._open_overlay("Daftarkan Wajah")
        # Cache profil lokal hanya untuk peserta umum/offline (minimalkan data anak di PC).
        keep_profile = pend["source"] == "guest" or not API_SERVER_URL
        profile = {"name": p.get("name", ""), "age": p.get("age", 0),
                   "gender": p.get("gender", "")} if keep_profile else {}
        self._face.enroll_async(
            p["uid"],
            on_done=lambda o: self._post(lambda: self._on_enroll_outcome(o)),
            source=pend["source"], consent=pend["consent"], profile=profile,
            replace=pend["replace"], operator_pin=pend["consent"].get("_operator_pin", ""),
            on_hint=lambda h: self._post(lambda: self._overlay_hint(h)),
        )

    def _on_enroll_outcome(self, o):
        self._close_overlay()
        pend = self._pending
        if pend is None:
            return
        p = pend["participant"]
        k = o.kind
        if k == "ok":
            self._pending = None
            self._scan_btn.configure(border_width=0)
            self._voice.enrolled()
            self._set_identified(p)
            self._set_status(f"Pendaftaran berhasil — selamat datang, {p['name']}", CLR.SUCCESS)
            self._schedule_proceed()
        elif k == "cancelled":
            self._set_status("Pendaftaran dibatalkan — tekan Scan Wajah untuk mencoba lagi", CLR.MUTED)
        elif k == "busy":
            self._set_status("Perangkat sedang sibuk, coba sesaat lagi", CLR.WARNING)
        elif k == "forbidden":                      # PIN ditolak Central Host (PC 1)
            self._pending = None
            self._scan_btn.configure(border_width=0)
            self._set_status(f"Pendaftaran ditolak: {o.message}. Pilih peserta lagi untuk mengulang.", CLR.DANGER)
        elif k in ("duplicate_face", "duplicate_uid"):
            self._pending = None
            self._scan_btn.configure(border_width=0)
            self._set_status(o.message, CLR.DANGER)
            ChoiceDialog(
                self, "Pendaftaran ditolak",
                o.message + ("\n\nGunakan Scan Wajah untuk masuk." if k == "duplicate_face" else ""),
                [("Tutup", "cancel")], lambda v: None,
            )
        else:
            self._set_status(f"Pendaftaran gagal: {o.message}", CLR.DANGER)
            import tkinter.messagebox as mb
            if mb.askyesno(
                "Pendaftaran wajah gagal",
                f"{o.message}\n\nMain tanpa mendaftarkan wajah kali ini?\n"
                "(Pilih Tidak untuk mencoba scan lagi.)",
            ):
                self._pending = None
                self._scan_btn.configure(border_width=0)
                self._set_identified(p)

    # -- hapus data wajah --

    def _on_forget_face(self):
        """Hapus data wajah (bukan profil di backend). Hanya petugas: butuh PIN."""
        sel = self._selected
        if not (sel and self._face and self._face.db.has(sel["uid"])):
            return
        uid, name = sel["uid"], sel["name"]

        def _do_delete(pin: str = ""):
            self._set_status("Menghapus data wajah…", CLR.MUTED)
            self._face.delete_async(
                uid, lambda ok, msg: self._post(lambda: self._on_forget_done(ok, msg)), operator_pin=pin)

        if ENROLL_REQUIRE_OPERATOR:
            PinDialog(self, "Hapus data wajah",
                      f"Hapus data wajah {name}? Profil peserta di server TIDAK dihapus.\n"
                      "Masukkan PIN petugas untuk melanjutkan.",
                      lambda ok, pin="": _do_delete(pin) if ok else self._set_status("Penghapusan dibatalkan", CLR.MUTED))
            return
        import tkinter.messagebox as mb
        if mb.askyesno("Hapus data wajah", f"Hapus data wajah {name}?\nProfil di server tidak dihapus."):
            _do_delete()

    def _on_forget_done(self, ok: bool, msg: str):
        self._set_status(msg, CLR.SUCCESS if ok else CLR.DANGER)
        if ok:
            self._forget_btn.grid_remove()

    # ── Peserta aktif ─────────────────────────────────────────────────────────

    def _set_identified(self, p: dict):
        """Satu-satunya tempat STATE peserta diisi dari alur UI."""
        STATE.current_participant_uid = str(p.get("uid", ""))
        STATE.nick_name               = p.get("name", "")
        STATE.gender_code             = p.get("gender", "")
        try:
            STATE.age_range_code      = int(p.get("age", 0) or 0)
        except (TypeError, ValueError):
            STATE.age_range_code      = 0
        self._selected = p
        self._set_entry_text(p.get("name", ""))
        self._clear_results()
        self._change_btn.grid()
        if self._face and self._face.db.has(STATE.current_participant_uid):
            self._forget_btn.grid()
        else:
            self._forget_btn.grid_remove()
        meta = "  |  ".join(str(x) for x in (
            STATE.current_participant_uid, p.get("kelas"), p.get("school"),
            f"{p['age']} th" if p.get("age") else "", p.get("gender")) if x)
        self._set_status(f"Peserta: {p.get('name','')}" + (f"  |  {meta}" if meta else ""), CLR.SUCCESS)

        if STATE.current_mode == "competition" and not STATE.current_participant_uid.startswith("LOCAL-"):
            self._set_status("Mengecek jadwal turnamen…", CLR.MUTED)
            check_active_match(STATE.current_participant_uid, callback=lambda ok, d: self._post(
                lambda: self._on_tournament_result(ok, d)))
        self._refresh_mode_controls()

    def _schedule_proceed(self, idle: bool = False):
        """Mode Latihan: lanjut otomatis ke game setelah sapaan. Kompetisi: pilih 1v1/Turnamen."""
        if not FACE_AUTOSTART or STATE.current_mode != "training" or not STATE.nick_name:
            return
        if idle and _LAST_PLAYER["uid"] == STATE.current_participant_uid \
                and time.monotonic() - _LAST_PLAYER["ts"] < _REPLAY_GUARD_SECONDS:
            # Orang yang sama baru saja main dan masih di depan kamera: sambut, tapi jangan
            # memulai ronde baru sendiri (hindari loop tanpa akhir).
            self._set_status(f"Selamat datang kembali, {STATE.nick_name} — tekan Mulai Latihan", CLR.SUCCESS)
            return
        self._cancel_proceed()
        self._proceed_id = self.after(2200, self._on_start)

    def _cancel_proceed(self):
        if self._proceed_id is not None:
            try:
                self.after_cancel(self._proceed_id)
            except Exception:
                pass
            self._proceed_id = None

    def _refresh_mode_controls(self):
        has_player = bool(STATE.nick_name)
        competition = STATE.current_mode == "competition"
        if competition:
            self._start_btn.grid_remove()
            self._mode_frame.grid()
            self._duel_btn.configure(state="normal" if has_player else "disabled")
            if has_player and STATE.tournament_mode:
                self._tournament_btn.configure(
                    state="normal", fg_color=CLR.SUCCESS, hover_color=CLR.SUCCESS_HOVER)
            else:
                self._tournament_btn.configure(
                    state="disabled", fg_color=CLR.SUBTLE_BORDER, hover_color=CLR.SUBTLE_BORDER)
            self._hint_lbl.configure(
                text="Pilih peserta terdaftar lewat pencarian nama atau scan wajah F455 sebelum masuk kompetisi.")
        else:
            self._mode_frame.grid_remove()
            self._start_btn.grid()
            self._start_btn.configure(state="normal" if has_player else "disabled")
            self._hint_lbl.configure(
                text="Pilih peserta lewat pencarian nama atau scan wajah F455, lalu mulai latihan.")

    # ── Mode toggle ───────────────────────────────────────────────────────────

    def _on_mode_change(self, mode: str):
        if STATE.current_mode == mode:
            return
        STATE.current_mode = mode
        self._reset_scan()
        self._update_mode_buttons()

    def _update_mode_buttons(self):
        is_training = STATE.current_mode == "training"
        self._btn_training.configure(
            fg_color=CLR.ACCENT if is_training else CLR.BG,
        )
        self._btn_competition.configure(
            fg_color=CLR.ACCENT if not is_training else CLR.BG,
        )
        self._uid_required = not is_training
        self._start_btn.configure(
            text="Mulai Latihan" if is_training else "MULAI TES",
        )
        self._refresh_mode_controls()

    # ── Action callbacks ──────────────────────────────────────────────────────

    def _on_start(self):
        self._cancel_proceed()
        if not self._alive:
            return
        if not STATE.nick_name:
            self._set_status("Pilih peserta lewat pencarian nama atau scan wajah dulu", CLR.DANGER)
            return
        self._remember_player()
        self.destroy()

    def _remember_player(self):
        _LAST_PLAYER["uid"] = STATE.current_participant_uid
        _LAST_PLAYER["ts"] = time.monotonic()

    def _start_duel(self):
        STATE.tournament_mode = False
        self._cancel_proceed()
        self._remember_player()
        self.destroy()

    def _start_tournament(self):
        STATE.tournament_mode = True
        self._cancel_proceed()
        self._remember_player()
        self.destroy()

    def _toggle_theme(self):
        from ui.theme import set_theme
        from config import THEME
        new = "light" if THEME == "dark" else "dark"
        set_theme(new)
        import tkinter.messagebox as mb
        mb.showinfo("Tema Diubah", "Restart aplikasi untuk menerapkan tema baru.")  

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def _on_close(self):
        self._alive = False
        self._preview_running = False
        self._stop_block_test_worker()
        self.user_cancelled   = True
        self.destroy()
        sys.exit(0)

    def destroy(self):
        self._alive = False
        for _aid in (self._pump_id, self._idle_id):
            try:
                if _aid is not None:
                    self.after_cancel(_aid)
            except Exception:
                pass
        self._cancel_proceed()
        if self._debounce_id is not None:
            try:
                self.after_cancel(self._debounce_id)
            except Exception:
                pass
        if self._face is not None and self._scan_overlay is not None:
            self._face.cancel()
        self._preview_running = False
        self._stop_block_test_worker()
        super().destroy()

    def report_callback_exception(self, exc, val, tb):
        from core.game_logic import log_exception
        log_exception("Tk callback (InputScreen)", exc, val, tb)