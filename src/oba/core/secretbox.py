"""Encrypted-at-rest secrets (12.4, D49). Windows DPAPI: the key is held by Windows and bound to THIS user account on THIS
machine, so a copied settings database is useless elsewhere. No key material lives in our files.

Not used on non-Windows (raises rather than silently falling back to plaintext).
"""
from __future__ import annotations

import base64
import sys

_ENTROPY = b"oba-settings-v1"         # extra binding: other apps' DPAPI blobs can't be opened with this, and vice versa


class DpapiBox:
    PREFIX = "dpapi:"

    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("DpapiBox requires Windows; refusing to fall back to plaintext")
        import ctypes
        from ctypes import wintypes as wt

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        self._ct, self._BLOB = ctypes, BLOB
        self._crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        p = ctypes.POINTER(BLOB)
        for fn in (self._crypt.CryptProtectData, self._crypt.CryptUnprotectData):
            fn.argtypes = [p, wt.LPCWSTR if fn is self._crypt.CryptProtectData else ctypes.c_void_p, p, ctypes.c_void_p,
                           ctypes.c_void_p, wt.DWORD, p]
            fn.restype = wt.BOOL
        self._kernel.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel.LocalFree.restype = ctypes.c_void_p

    def _blob(self, data: bytes):
        buf = self._ct.create_string_buffer(data, len(data))
        return self._BLOB(len(data), self._ct.cast(buf, self._ct.POINTER(self._ct.c_char))), buf

    def _run(self, fn, data: bytes, protect: bool) -> bytes:
        ct = self._ct
        src, keep1 = self._blob(data)
        ent, keep2 = self._blob(_ENTROPY)
        out = self._BLOB()
        ok = fn(ct.byref(src), None, ct.byref(ent), None, None, 0, ct.byref(out)) if protect else \
            fn(ct.byref(src), None, ct.byref(ent), None, None, 0, ct.byref(out))
        if not ok:
            raise OSError(f"DPAPI {'protect' if protect else 'unprotect'} failed (error {ct.get_last_error()})")
        try:
            return ct.string_at(out.pbData, out.cbData)
        finally:
            self._kernel.LocalFree(ct.cast(out.pbData, ct.c_void_p))

    def seal(self, plain: str) -> str:
        return self.PREFIX + base64.b64encode(self._run(self._crypt.CryptProtectData, plain.encode(), True)).decode()

    def open(self, sealed: str) -> str:
        if not sealed.startswith(self.PREFIX):
            raise ValueError("not a DPAPI-sealed value (plaintext stored? refusing to trust it)")
        return self._run(self._crypt.CryptUnprotectData, base64.b64decode(sealed[len(self.PREFIX):]), False).decode()


def default_box():
    """Production default: DPAPI on Windows. Tests may pass PlainBox explicitly."""
    return DpapiBox()
