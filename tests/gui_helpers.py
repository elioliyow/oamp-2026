"""Pembantu bersama untuk tes GUI (satu modul → satu CAP, tidak terduplikasi saat discover)."""
import time

import customtkinter

CAP = {}


def capture(cls):
    class W(cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k); CAP[cls.__name__] = self
    W.__name__ = cls.__name__
    return W


STUDENT = {"uid": "210", "name": "alfonso", "kelas": "Kelas 4B", "age": 9, "gender": "male", "school": "SDN 1"}
PIN = "4321"


class Voice:
    def __init__(self): self.said = []
    def __getattr__(self, n): return lambda *a: self.said.append((n, a))


def spin(win, secs=0.3):
    end = time.time() + secs
    while time.time() < end:
        win.update(); time.sleep(0.01)


def wait_for(win, cond, secs=3):
    end = time.time() + secs
    while time.time() < end:
        win.update()
        if cond(): return True
        time.sleep(0.01)
    return False


def toplevels(w):
    return [c for c in w.winfo_children() if isinstance(c, customtkinter.CTkToplevel) and c.winfo_exists()]


