"""Exception bersama untuk lapisan perangkat wajah (dipisah agar tidak ada import melingkar)."""


class FaceDeviceError(Exception):
    """Kesalahan perangkat / binding — pesan aman ditampilkan ke operator."""


class CentralBusyError(Exception):
    """Lock bersama tidak tersedia dalam batas waktu (UI PC 1 / permintaan lain sedang memakai SDK)."""


class CentralInvalidError(Exception):
    """Permintaan dari stasiun tidak valid (skema/field)."""


class CentralIncompatibleError(Exception):
    """Faceprint dari stasiun tidak kompatibel dengan SDK/firmware pusat."""
