"""Extractor nativo en memoria de íconos reales de programas de Windows (.exe/.ico).

Usa `shell32.ExtractIconExW` + `user32.GetIconInfo` + `gdi32.GetDIBits` y codifica
un PNG RGBA de 32×32 en Python puro (`struct` + `zlib`), sin abrir procesos
externos ni requerir Pillow. Tarda ~1 ms por ícono y mantiene caché en memoria.
"""

from __future__ import annotations

import ctypes
import os
import shlex
import struct
import sys
import zlib
from functools import lru_cache
from pathlib import Path

if sys.platform == "win32":
    import winreg
    from ctypes import wintypes
else:
    winreg = None  # type: ignore[assignment]
    wintypes = None  # type: ignore[assignment]

from discoclaro.domain.models import Program


@lru_cache(maxsize=1)
def _msi_product_icons() -> dict[str, str]:
    """Lee `ProductName -> ProductIcon` de las claves Installer de Windows
    (donde MSI guarda los íconos de apps como MongoDB, MySQL Workbench, etc.)."""
    icons: dict[str, str] = {}
    if winreg is None:
        return icons
    roots = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Classes\Installer\Products"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Installer\Products"),
    )
    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        try:
            idx = 0
            while True:
                try:
                    child_name = winreg.EnumKey(key, idx)
                except OSError:
                    break
                idx += 1
                try:
                    ckey = winreg.OpenKey(hive, f"{sub}\\{child_name}")
                    try:
                        pname, _ = winreg.QueryValueEx(ckey, "ProductName")
                        picon, _ = winreg.QueryValueEx(ckey, "ProductIcon")
                        if (
                            isinstance(pname, str)
                            and isinstance(picon, str)
                            and pname.strip()
                            and picon.strip()
                        ):
                            icons[pname.strip().casefold()] = picon.strip()
                    finally:
                        winreg.CloseKey(ckey)
                except OSError:
                    continue
        finally:
            winreg.CloseKey(key)
    return icons


class _ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _rgba_to_png(width: int, height: int, rgba: bytes) -> bytes:
    stride = width * 4
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        start = y * stride
        rows.extend(rgba[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), level=6))
        + _png_chunk(b"IEND", b"")
    )


def _parse_icon_spec(raw: str | None) -> tuple[str | None, int]:
    """Separa `DisplayIcon` (ej. `"C:\\App\\app.exe",0`) en `(ruta, índice)`."""
    if not raw or not raw.strip():
        return None, 0
    text = raw.strip()
    idx = 0
    if "," in text:
        head, tail = text.rsplit(",", 1)
        tail_clean = tail.strip().strip('"')
        try:
            idx = int(tail_clean)
            text = head.strip()
        except ValueError:
            pass
    path = os.path.expandvars(text.strip().strip('"'))
    if os.path.isfile(path):
        return path, idx
    return None, 0


def resolve_program_icon_source(program: Program) -> tuple[str | None, int]:
    """Encuentra el mejor archivo `.ico` o `.exe` para el ícono de `program`."""
    path, idx = _parse_icon_spec(program.display_icon)
    if path:
        # Si DisplayIcon apunta a un desinstalador (ej. unins000.exe de Ollama),
        # preferir el ejecutable principal en la misma carpeta si existe.
        if "unins" in os.path.basename(path).lower():
            parent = Path(path).parent
            try:
                better = [
                    e
                    for e in parent.iterdir()
                    if e.is_file()
                    and e.suffix.lower() == ".exe"
                    and "unins" not in e.name.lower()
                ]
                for cand_exe in better:
                    if extract_icon_png(str(cand_exe), 0):
                        return str(cand_exe), 0
            except OSError:
                pass
        return path, idx

    # 2. Clave Installer\Products (MSI: MongoDB, MySQL Workbench, SDK, etc.)
    msi_raw = _msi_product_icons().get(program.name.strip().casefold())
    if msi_raw:
        mpath, midx = _parse_icon_spec(msi_raw)
        if mpath:
            return mpath, midx

    # 3. Intentar extraer ejecutable del UninstallString si no es msiexec
    if program.uninstall_string:
        try:
            parts = shlex.split(program.uninstall_string, posix=False)
        except ValueError:
            parts = []
        if parts:
            cand = os.path.expandvars(parts[0].strip().strip('"'))
            if (
                os.path.isfile(cand)
                and cand.lower().endswith((".exe", ".ico"))
                and "msiexec" not in os.path.basename(cand).lower()
            ):
                return cand, 0

    # 3. Buscar un ejecutable principal en install_location
    if program.install_location and os.path.isdir(program.install_location):
        loc = Path(program.install_location)
        try:
            exes = [
                e
                for e in loc.iterdir()
                if e.is_file()
                and e.suffix.lower() == ".exe"
                and "unins" not in e.name.lower()
            ]
            if exes:
                return str(exes[0]), 0
        except OSError:
            pass
    return None, 0


@lru_cache(maxsize=256)
def extract_icon_png(file_path: str, icon_index: int = 0) -> bytes | None:
    """Extrae el ícono de 32×32 píxeles de un `.exe`/`.ico`/`.dll` como PNG."""
    if sys.platform != "win32" or wintypes is None:
        return None
    if not file_path or not os.path.isfile(file_path):
        return None
    try:
        shell32 = ctypes.WinDLL("shell32")
        user32 = ctypes.WinDLL("user32")
        gdi32 = ctypes.WinDLL("gdi32")

        shell32.ExtractIconExW.argtypes = [
            wintypes.LPCWSTR,
            ctypes.c_int,
            ctypes.POINTER(wintypes.HICON),
            ctypes.POINTER(wintypes.HICON),
            wintypes.UINT,
        ]
        shell32.ExtractIconExW.restype = wintypes.UINT
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL
        user32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(_ICONINFO)]
        user32.GetIconInfo.restype = wintypes.BOOL
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int

        large = wintypes.HICON(0)
        count = shell32.ExtractIconExW(
            file_path, icon_index, ctypes.byref(large), None, 1
        )
        if count == 0 or not large.value:
            return None

        try:
            info = _ICONINFO()
            if not user32.GetIconInfo(large, ctypes.byref(info)):
                return None
            try:
                if not info.hbmColor:
                    return None
                size = 32
                bmi = _BITMAPINFO()
                bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.bmiHeader.biWidth = size
                bmi.bmiHeader.biHeight = -size  # top-down DIB
                bmi.bmiHeader.biPlanes = 1
                bmi.bmiHeader.biBitCount = 32
                bmi.bmiHeader.biCompression = 0  # BI_RGB

                buf = (ctypes.c_ubyte * (size * size * 4))()
                hdc = user32.GetDC(None)
                try:
                    lines = gdi32.GetDIBits(
                        hdc, info.hbmColor, 0, size, buf, ctypes.byref(bmi), 0
                    )
                finally:
                    user32.ReleaseDC(None, hdc)

                if lines == 0:
                    return None

                raw = bytes(buf)
                # Convertir BGRA → RGBA; si el canal alfa viene todo en 0, forzar 255
                has_alpha = any(raw[i + 3] != 0 for i in range(0, len(raw), 4))
                rgba = bytearray(len(raw))
                for i in range(0, len(raw), 4):
                    b, g, r, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
                    rgba[i] = r
                    rgba[i + 1] = g
                    rgba[i + 2] = b
                    rgba[i + 3] = a if has_alpha else (255 if (r or g or b) else 0)
                return _rgba_to_png(size, size, bytes(rgba))
            finally:
                if info.hbmColor:
                    gdi32.DeleteObject(info.hbmColor)
                if info.hbmMask:
                    gdi32.DeleteObject(info.hbmMask)
        finally:
            user32.DestroyIcon(large)
    except OSError:
        return None
