"""Gestor de Particiones de Windows y Motor DiscoDrop / Clonador Multihilo.

- Inspecciona discos físicos, particiones y espacio sin asignar en modo solo
  lectura (PowerShell `Get-Disk` / `Get-Partition` / `Get-Volume`, sin UAC).
- Ejecuta operaciones seguras de partición en caliente (`shrink`, `extend`,
  `create`, `change_letter`) con confirmación nativa de Windows (`TaskDialogIndirect`)
  y elevación UAC puntual vía `windows.run_elevated`, bloqueando particiones
  protegidas del sistema (`EFI`, `MSR`, `Recovery`, borrado de `C:`).
- Motor **DiscoDrop / Clonador** basado en `robocopy.exe` multihilo (`/MT:16 /Z`)
  para clonar o mover carpetas y discos de datos hacia discos portables USB con
  progreso en tiempo real y cancelación segura.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

if sys.platform == "win32":
    from ctypes import create_unicode_buffer, windll
else:
    create_unicode_buffer = None  # type: ignore[assignment]
    windll = None  # type: ignore[assignment]

from discoclaro.domain.formatting import format_bytes, safe_text
from discoclaro.platform import windows


def _limit(text: str, max_len: int) -> str:
    return text if len(text) <= max_len else text[: max_len - 1] + "…"

GIB = 1024**3
MIB = 1024**2
MIN_UNALLOCATED_BYTES = 32 * MIB
MIN_FREE_SYSTEM_BYTES = 10 * GIB
MIN_FREE_DATA_BYTES = 2 * GIB

_PROTECTED_TYPES = frozenset(
    {"system", "reserved", "recovery", "efi", "unknown", "ldm metadata"}
)
_LABEL_RE = re.compile(r"^[A-Za-z0-9 _\-]{1,32}$")
_LETTER_RE = re.compile(r"^[A-Z]$")


class PartitionActionError(Exception):
    """Error controlado en operaciones de particiones o clonado."""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail


@dataclass(frozen=True, slots=True)
class PartitionSegment:
    """Una partición o hueco de espacio sin asignar dentro de un disco físico."""

    disk_number: int
    partition_number: int | None
    drive_letter: str | None
    label: str
    file_system: str
    kind: str  # "system_os" | "data" | "protected" | "unallocated"
    type_name: str
    offset_bytes: int
    size_bytes: int
    free_bytes: int | None
    is_protected: bool
    can_shrink: bool
    can_extend_right: bool
    blocked_right_by: str | None


@dataclass(frozen=True, slots=True)
class PhysicalDiskLayout:
    """Mapa completo de un disco físico y sus particiones ordenadas por offset."""

    disk_number: int
    friendly_name: str
    bus_type: str
    partition_style: str
    size_bytes: int
    allocated_bytes: int
    unallocated_bytes: int
    is_removable: bool
    is_system: bool
    health_status: str
    segments: tuple[PartitionSegment, ...]


@dataclass(frozen=True, slots=True)
class PartitionsOverview:
    """Vista global de todos los discos físicos y particiones."""

    disks: tuple[PhysicalDiskLayout, ...]
    available_letters: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PartitionOpResult:
    """Resultado de una operación de partición."""

    operation: str
    succeeded: bool
    message: str


@dataclass(frozen=True, slots=True)
class CloneTargetVolume:
    """Unidad disponible como destino u origen de DiscoDrop / clonado."""

    drive: str
    root: str
    label: str
    file_system: str
    bus_type: str
    is_removable: bool
    total_bytes: int
    free_bytes: int


@dataclass(frozen=True, slots=True)
class QuickSourceFolder:
    """Carpeta común sugerida para clonar rápido a un disco portable."""

    id: str
    name: str
    path: str


@dataclass(frozen=True, slots=True)
class CloneTargetsOverview:
    """Destinos de clonado (destacando discos portables USB) y orígenes rápidos."""

    volumes: tuple[CloneTargetVolume, ...]
    quick_sources: tuple[QuickSourceFolder, ...]


@dataclass
class CloneJobState:
    """Estado mutable en vivo de un trabajo de clonación `robocopy`."""

    job_id: str
    mode: str  # "mirror" | "move_verified"
    source_path: str
    destination_path: str
    status: str = "running"  # "running" | "completed" | "cancelled" | "error"
    files_copied: int = 0
    bytes_copied: int = 0
    current_item: str = ""
    exit_code: int | None = None
    message: str = "Iniciando transferencia multihilo..."
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _proc: subprocess.Popen[str] | None = field(default=None, repr=False)


_clone_jobs_lock = threading.Lock()
_clone_jobs: dict[str, CloneJobState] = {}


def _powershell_exe() -> str:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    return str(
        Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )


def _robocopy_exe() -> str:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    return str(Path(windir) / "System32" / "robocopy.exe")


def _run_ps_json(script: str, *, timeout_s: float = 15.0) -> object:
    ps = _powershell_exe()
    if not os.path.isfile(ps):
        return []
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout_s,
        "errors": "replace",
    }
    if windows.CREATE_NO_WINDOW:
        kwargs["creationflags"] = windows.CREATE_NO_WINDOW
    try:
        completed = subprocess.run(  # noqa: S603
            [ps, "-NoProfile", "-NonInteractive", "-Command", script],
            **kwargs,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    raw = (completed.stdout or "").strip()
    if not raw:
        return []
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return []


def _as_list(value: object) -> list[dict[str, object]]:
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _to_int(val: object, default: int = 0) -> int:
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _build_disk_layout(
    raw_disk: dict[str, object],
    raw_parts: list[dict[str, object]],
    vol_by_letter: dict[str, dict[str, object]],
    sys_drive_letter: str,
) -> PhysicalDiskLayout:
    disk_num = _to_int(raw_disk.get("Number"))
    disk_size = max(0, _to_int(raw_disk.get("Size")))
    bus_type = str(raw_disk.get("BusType") or "Desconocido")
    is_removable = bool(raw_disk.get("IsRemovable")) or bus_type.upper() == "USB"
    is_system = bool(raw_disk.get("IsSystem")) or bool(raw_disk.get("IsBoot"))

    parts_sorted = sorted(raw_parts, key=lambda p: _to_int(p.get("Offset")))
    prelim: list[dict[str, object]] = []
    cursor = 0
    allocated = 0

    for p in parts_sorted:
        offset = max(cursor, _to_int(p.get("Offset")))
        size = max(0, _to_int(p.get("Size")))
        if size == 0:
            continue
        if offset - cursor >= MIN_UNALLOCATED_BYTES:
            prelim.append(
                {
                    "is_gap": True,
                    "offset": cursor,
                    "size": offset - cursor,
                }
            )
        prelim.append({"is_gap": False, "raw": p, "offset": offset, "size": size})
        cursor = offset + size
        allocated += size

    if disk_size - cursor >= MIN_UNALLOCATED_BYTES:
        prelim.append(
            {
                "is_gap": True,
                "offset": cursor,
                "size": disk_size - cursor,
            }
        )

    segments: list[PartitionSegment] = []
    for idx, entry in enumerate(prelim):
        offset = int(entry["offset"])
        size = int(entry["size"])
        if entry["is_gap"]:
            segments.append(
                PartitionSegment(
                    disk_number=disk_num,
                    partition_number=None,
                    drive_letter=None,
                    label="Espacio sin asignar",
                    file_system="",
                    kind="unallocated",
                    type_name="Unallocated",
                    offset_bytes=offset,
                    size_bytes=size,
                    free_bytes=size,
                    is_protected=False,
                    can_shrink=False,
                    can_extend_right=False,
                    blocked_right_by=None,
                )
            )
            continue

        raw = entry["raw"]
        if not isinstance(raw, dict):
            continue
        pnum = _to_int(raw.get("PartitionNumber"))
        letter_raw = str(raw.get("DriveLetter") or "").strip().upper()
        letter = letter_raw if _LETTER_RE.match(letter_raw) else None
        ptype = str(raw.get("Type") or "Basic")
        ptype_low = ptype.lower()

        vol = vol_by_letter.get(letter, {}) if letter else {}
        label = str(vol.get("FileSystemLabel") or "").strip()
        fs = str(vol.get("FileSystem") or "").strip()
        free_b = (
            _to_int(vol.get("SizeRemaining"))
            if vol and vol.get("SizeRemaining") is not None
            else None
        )

        is_os = letter == sys_drive_letter
        is_prot = (
            is_os
            or ptype_low in _PROTECTED_TYPES
            or "recovery" in ptype_low
            or "system" in ptype_low
            or "reserved" in ptype_low
            or "efi" in ptype_low
        )
        if is_os:
            kind = "system_os"
            if not label:
                label = "Windows (Sistema)"
        elif is_prot:
            kind = "protected"
            if not label:
                label = ptype
        else:
            kind = "data"
            if not label:
                label = f"Volumen ({letter}:)" if letter else ptype

        # ¿Qué hay inmediatamente a la derecha?
        right_entry = prelim[idx + 1] if idx + 1 < len(prelim) else None
        has_gap_later = any(
            bool(e["is_gap"]) for e in prelim[idx + 1 :]
        )
        can_extend = False
        blocked_by: str | None = None
        if letter and fs.upper() == "NTFS":
            if right_entry and bool(right_entry["is_gap"]):
                can_extend = True
            elif right_entry and not bool(right_entry["is_gap"]) and has_gap_later:
                r_raw = right_entry["raw"]
                r_type = (
                    str(r_raw.get("Type") or "Partición intermedia")
                    if isinstance(r_raw, dict)
                    else "Partición intermedia"
                )
                r_size = format_bytes(int(right_entry["size"]), ",")
                blocked_by = f"{r_type} ({r_size})"

        min_keep = MIN_FREE_SYSTEM_BYTES if is_os else MIN_FREE_DATA_BYTES
        can_shrink = bool(
            letter
            and fs.upper() == "NTFS"
            and free_b is not None
            and free_b > min_keep + GIB
        )

        segments.append(
            PartitionSegment(
                disk_number=disk_num,
                partition_number=pnum,
                drive_letter=letter,
                label=label,
                file_system=fs,
                kind=kind,
                type_name=ptype,
                offset_bytes=offset,
                size_bytes=size,
                free_bytes=free_b,
                is_protected=is_prot,
                can_shrink=can_shrink,
                can_extend_right=can_extend,
                blocked_right_by=blocked_by,
            )
        )

    unallocated = max(0, disk_size - allocated)
    return PhysicalDiskLayout(
        disk_number=disk_num,
        friendly_name=str(raw_disk.get("FriendlyName") or f"Disco #{disk_num}"),
        bus_type=bus_type,
        partition_style=str(raw_disk.get("PartitionStyle") or "GPT"),
        size_bytes=disk_size,
        allocated_bytes=allocated,
        unallocated_bytes=unallocated,
        is_removable=is_removable,
        is_system=is_system,
        health_status=str(raw_disk.get("HealthStatus") or "Healthy"),
        segments=tuple(segments),
    )


_PARTITIONS_CACHE_TTL_S = 60.0
_partitions_cache_lock = threading.Lock()
_partitions_cache: tuple[float, PartitionsOverview] | None = None


def invalidate_partitions_cache() -> None:
    """Invalida la caché en memoria de particiones tras cambios o recarga manual."""
    global _partitions_cache
    with _partitions_cache_lock:
        _partitions_cache = None


def _list_posix_disks() -> PartitionsOverview:
    """Lee discos y particiones en Linux (`lsblk -J -b`) o macOS (`diskutil`)."""
    disks: list[PhysicalDiskLayout] = []
    try:
        if sys.platform == "darwin":
            du = shutil.which("diskutil")
            if not du:
                return PartitionsOverview(disks=(), available_letters=())
            res = subprocess.run(  # noqa: S603
                [du, "list", "-plist"],
                capture_output=True,
                timeout=10.0,
            )
            if res.returncode != 0 or not res.stdout:
                return PartitionsOverview(disks=(), available_letters=())
            data = plistlib.loads(res.stdout)
            for idx, d in enumerate(data.get("AllDisksAndPartitions", [])):
                dev_id = str(d.get("DeviceIdentifier") or f"disk{idx}")
                total = int(d.get("Size") or 0)
                segs: list[PartitionSegment] = []
                offset = 0
                for p_idx, p in enumerate(d.get("Partitions", []), start=1):
                    psize = int(p.get("Size") or 0)
                    mp = str(p.get("MountPoint") or "")
                    content = str(p.get("Content") or "Partition")
                    label = str(p.get("VolumeName") or content or dev_id)
                    free_b = None
                    if mp and os.path.isdir(mp):
                        try:
                            free_b = shutil.disk_usage(mp).free
                        except OSError:
                            pass
                    is_sys = mp == "/" or "EFI" in content.upper()
                    segs.append(
                        PartitionSegment(
                            disk_number=idx,
                            partition_number=p_idx,
                            drive_letter=mp or None,
                            label=label,
                            file_system=content,
                            kind="system_os"
                            if mp == "/"
                            else ("protected" if is_sys else "data"),
                            type_name=content,
                            offset_bytes=offset,
                            size_bytes=psize,
                            free_bytes=free_b,
                            is_protected=is_sys,
                            can_shrink=False,
                            can_extend_right=False,
                            blocked_right_by=None,
                        )
                    )
                    offset += psize
                disks.append(
                    PhysicalDiskLayout(
                        disk_number=idx,
                        friendly_name=f"/dev/{dev_id}",
                        bus_type="macOS",
                        partition_style="GPT",
                        size_bytes=total,
                        allocated_bytes=offset,
                        unallocated_bytes=max(0, total - offset),
                        is_removable=False,
                        is_system=any(s.drive_letter == "/" for s in segs),
                        health_status="Healthy",
                        segments=tuple(segs),
                    )
                )
            return PartitionsOverview(disks=tuple(disks), available_letters=())

        lsblk = shutil.which("lsblk")
        if not lsblk:
            return PartitionsOverview(disks=(), available_letters=())
        res = subprocess.run(  # noqa: S603
            [
                lsblk,
                "-J",
                "-b",
                "-o",
                "NAME,MODEL,SIZE,TYPE,MOUNTPOINT,FSTYPE,LABEL,TRAN",
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if res.returncode != 0 or not res.stdout:
            return PartitionsOverview(disks=(), available_letters=())
        data = json.loads(res.stdout)
        for idx, blk in enumerate(data.get("blockdevices", [])):
            if blk.get("type") != "disk":
                continue
            total = int(blk.get("size") or 0)
            tran = str(blk.get("tran") or "Disk").upper()
            segs = []
            offset = 0
            for p_idx, ch in enumerate(blk.get("children") or [], start=1):
                psize = int(ch.get("size") or 0)
                mp = str(ch.get("mountpoint") or "")
                fs = str(ch.get("fstype") or "")
                label = str(ch.get("label") or ch.get("name") or "")
                free_b = None
                if mp and os.path.isdir(mp):
                    try:
                        free_b = shutil.disk_usage(mp).free
                    except OSError:
                        pass
                is_sys = mp in ("/", "/boot", "/boot/efi")
                segs.append(
                    PartitionSegment(
                        disk_number=idx,
                        partition_number=p_idx,
                        drive_letter=mp or None,
                        label=label or f"/dev/{ch.get('name', '')}",
                        file_system=fs,
                        kind="system_os"
                        if mp == "/"
                        else ("protected" if is_sys else "data"),
                        type_name=str(ch.get("type") or "part"),
                        offset_bytes=offset,
                        size_bytes=psize,
                        free_bytes=free_b,
                        is_protected=is_sys,
                        can_shrink=False,
                        can_extend_right=False,
                        blocked_right_by=None,
                    )
                )
                offset += psize
            disks.append(
                PhysicalDiskLayout(
                    disk_number=idx,
                    friendly_name=str(blk.get("model") or blk.get("name") or ""),
                    bus_type=tran,
                    partition_style="GPT",
                    size_bytes=total,
                    allocated_bytes=offset,
                    unallocated_bytes=max(0, total - offset),
                    is_removable=tran == "USB",
                    is_system=any(s.drive_letter == "/" for s in segs),
                    health_status="Healthy",
                    segments=tuple(segs),
                )
            )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return PartitionsOverview(disks=(), available_letters=())
    return PartitionsOverview(disks=tuple(disks), available_letters=())


def list_disks_and_partitions(
    *,
    query_json: Callable[[str], object] = _run_ps_json,
    force_refresh: bool = False,
) -> PartitionsOverview:
    """Lee el mapa físico de discos, particiones y espacio sin asignar.

    Usa una caché en memoria de 60 s cuando consulta el sistema real para que
    abrir el Módulo 09 sea instantáneo (<5 ms) en lugar de esperar a PowerShell.
    """
    global _partitions_cache
    use_cache = query_json is _run_ps_json
    if use_cache and not force_refresh:
        with _partitions_cache_lock:
            if _partitions_cache is not None:
                ts, cached = _partitions_cache
                if time.monotonic() - ts < _PARTITIONS_CACHE_TTL_S:
                    return cached

    if sys.platform != "win32" and use_cache:
        overview = _list_posix_disks()
        with _partitions_cache_lock:
            _partitions_cache = (time.monotonic(), overview)
        return overview

    ps_script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$disks = @(Get-Disk | Select-Object Number,FriendlyName,BusType,"
        "PartitionStyle,Size,IsSystem,IsBoot,IsRemovable,HealthStatus); "
        "$parts = @(Get-Partition | Select-Object DiskNumber,PartitionNumber,"
        "DriveLetter,Offset,Size,Type); "
        "$vols = @(Get-Volume | Where-Object { $_.DriveLetter } | "
        "Select-Object DriveLetter,FileSystemLabel,FileSystem,Size,SizeRemaining); "
        "@{ disks=$disks; parts=$parts; vols=$vols } | ConvertTo-Json -Depth 4"
    )
    payload = query_json(ps_script)
    if not isinstance(payload, dict):
        return PartitionsOverview(disks=(), available_letters=())

    raw_disks = _as_list(payload.get("disks"))
    raw_parts = _as_list(payload.get("parts"))
    raw_vols = _as_list(payload.get("vols"))

    vol_by_letter: dict[str, dict[str, object]] = {}
    used_letters: set[str] = set()
    for v in raw_vols:
        dl = str(v.get("DriveLetter") or "").strip().upper()
        if _LETTER_RE.match(dl):
            vol_by_letter[dl] = v
            used_letters.add(dl)

    parts_by_disk: dict[int, list[dict[str, object]]] = {}
    for p in raw_parts:
        dn = _to_int(p.get("DiskNumber"), -1)
        if dn >= 0:
            parts_by_disk.setdefault(dn, []).append(p)
            dl = str(p.get("DriveLetter") or "").strip().upper()
            if _LETTER_RE.match(dl):
                used_letters.add(dl)

    sys_letter = windows.system_drive().rstrip(":\\/").upper() or "C"
    layouts = [
        _build_disk_layout(
            d,
            parts_by_disk.get(_to_int(d.get("Number")), []),
            vol_by_letter,
            sys_letter,
        )
        for d in sorted(raw_disks, key=lambda x: _to_int(x.get("Number")))
        if _to_int(d.get("Size")) > 0
    ]
    avail = tuple(
        chr(c) for c in range(ord("D"), ord("Z") + 1) if chr(c) not in used_letters
    )
    result = PartitionsOverview(disks=tuple(layouts), available_letters=avail)
    if use_cache:
        with _partitions_cache_lock:
            _partitions_cache = (time.monotonic(), result)
    return result


def _run_elevated_ps(ps_code: str, *, timeout_s: float = 90.0) -> tuple[bool, str]:
    """Ejecuta un script PowerShell puntual elevado (UAC) y devuelve (ok, salida)."""
    ps = _powershell_exe()
    if not os.path.isfile(ps):
        return False, "No se encontró PowerShell en el sistema."

    with tempfile.TemporaryDirectory(prefix="discoclaro_part_") as tmp:
        script_path = Path(tmp) / "op.ps1"
        out_path = Path(tmp) / "out.txt"
        wrapped = (
            "$ErrorActionPreference='Stop'\n"
            "try {\n"
            f"{ps_code}\n"
            f"  'OK' | Set-Content -LiteralPath '{out_path}' -Encoding UTF8\n"
            "} catch {\n"
            f"  ('ERR: ' + $_.Exception.Message) | Set-Content "
            f"-LiteralPath '{out_path}' -Encoding UTF8\n"
            "  exit 1\n"
            "}\n"
        )
        script_path.write_text(wrapped, encoding="utf-8")
        try:
            code = windows.run_elevated(
                ps,
                [
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script_path),
                ],
                tmp,
                timeout_s,
            )
        except windows.ElevationDeclined:
            raise PartitionActionError("action_declined") from None
        except TimeoutError as err:
            raise PartitionActionError("partition_timeout", str(err)) from err
        except OSError as err:
            raise PartitionActionError("partition_failed", str(err)) from err

        msg = (
            out_path.read_text(encoding="utf-8", errors="replace").strip()
            if out_path.is_file()
            else ""
        )
        if code != 0 or msg.startswith("ERR:"):
            return False, msg.removeprefix("ERR:").strip() or f"Código {code}"
        return True, "Operación completada correctamente."


def shrink_partition(
    drive_letter: str,
    shrink_gb: float,
    *,
    overview: Callable[[], PartitionsOverview] = list_disks_and_partitions,
    confirm: Callable[[str, str], bool] = windows.confirm_native_dialog,
    run_ps: Callable[[str], tuple[bool, str]] = _run_elevated_ps,
) -> PartitionOpResult:
    """Reduce una partición NTFS en `shrink_gb` GB dejando espacio sin asignar."""
    dl = drive_letter.strip().rstrip(":\\/").upper()
    if not _LETTER_RE.match(dl):
        raise PartitionActionError("invalid_drive_letter", dl)
    if shrink_gb < 1 or shrink_gb > 10_000:
        raise PartitionActionError("invalid_size_gb", str(shrink_gb))

    ov = overview()
    target = next(
        (seg for d in ov.disks for seg in d.segments if seg.drive_letter == dl),
        None,
    )
    if target is None:
        raise PartitionActionError("partition_not_found", dl)
    if target.file_system.upper() != "NTFS":
        raise PartitionActionError("unsupported_filesystem", target.file_system)

    shrink_bytes = int(shrink_gb * GIB)
    min_keep = (
        MIN_FREE_SYSTEM_BYTES if target.kind == "system_os" else MIN_FREE_DATA_BYTES
    )
    if target.free_bytes is None or target.free_bytes - shrink_bytes < min_keep:
        raise PartitionActionError("insufficient_free_space", dl)

    new_size = target.size_bytes - shrink_bytes
    dialog_msg = (
        f"Reducir partición {dl}: ({target.label})\n\n"
        f"Tamaño actual: {format_bytes(target.size_bytes, ',')}\n"
        f"Espacio a liberar: {shrink_gb:.1f} GB\n"
        f"Tamaño final estimado: {format_bytes(new_size, ',')}\n\n"
        "No borra tus archivos. El espacio liberado quedará como «Sin asignar» "
        "a la derecha para crear una nueva partición."
    )
    if not confirm("DiscoClaro — Reducir partición", dialog_msg):
        raise PartitionActionError("action_declined", dl)

    ps_code = (
        f"$sup = Get-PartitionSupportedSize -DriveLetter '{dl}'\n"
        f"$target = [uint64]{new_size}\n"
        "if ($target -lt $sup.SizeMin) { "
        "throw 'El sistema tiene archivos fijos que impiden reducir tanto. "
        "Prueba un monto menor.' }\n"
        f"Resize-Partition -DriveLetter '{dl}' -Size $target"
    )
    ok, msg = run_ps(ps_code)
    if not ok:
        raise PartitionActionError("partition_failed", msg)
    return PartitionOpResult(
        operation="shrink",
        succeeded=True,
        message=f"Partición {dl}: reducida en {shrink_gb:.1f} GB correctamente.",
    )


def extend_partition(
    drive_letter: str,
    *,
    overview: Callable[[], PartitionsOverview] = list_disks_and_partitions,
    confirm: Callable[[str, str], bool] = windows.confirm_native_dialog,
    run_ps: Callable[[str], tuple[bool, str]] = _run_elevated_ps,
) -> PartitionOpResult:
    """Extiende una partición NTFS ocupando el espacio contiguo sin asignar."""
    dl = drive_letter.strip().rstrip(":\\/").upper()
    if not _LETTER_RE.match(dl):
        raise PartitionActionError("invalid_drive_letter", dl)

    ov = overview()
    target = next(
        (seg for d in ov.disks for seg in d.segments if seg.drive_letter == dl),
        None,
    )
    if target is None:
        raise PartitionActionError("partition_not_found", dl)
    if not target.can_extend_right:
        if target.blocked_right_by:
            raise PartitionActionError(
                "non_contiguous_space",
                "Hay espacio sin asignar en el disco, pero "
                f"«{target.blocked_right_by}» está en medio. Windows no permite "
                "mover particiones activas en caliente; para unir bloques no "
                "contiguos se requiere GParted Live.",
            )
        raise PartitionActionError("no_unallocated_space", dl)

    dialog_msg = (
        f"Extender partición {dl}: ({target.label})\n\n"
        "Se absorberá todo el espacio sin asignar contiguo a la derecha "
        "sin perder archivos ni reiniciar."
    )
    if not confirm("DiscoClaro — Extender partición", dialog_msg):
        raise PartitionActionError("action_declined", dl)

    ps_code = (
        f"$max = (Get-PartitionSupportedSize -DriveLetter '{dl}').SizeMax\n"
        f"Resize-Partition -DriveLetter '{dl}' -Size $max"
    )
    ok, msg = run_ps(ps_code)
    if not ok:
        raise PartitionActionError("partition_failed", msg)
    return PartitionOpResult(
        operation="extend",
        succeeded=True,
        message=f"Partición {dl}: extendida al tamaño máximo disponible.",
    )


def create_partition(
    disk_number: int,
    *,
    size_gb: float | None = None,
    label: str = "NuevoVolumen",
    file_system: str = "NTFS",
    overview: Callable[[], PartitionsOverview] = list_disks_and_partitions,
    confirm: Callable[[str, str], bool] = windows.confirm_native_dialog,
    run_ps: Callable[[str], tuple[bool, str]] = _run_elevated_ps,
) -> PartitionOpResult:
    """Crea y formatea una nueva partición en el espacio sin asignar del disco."""
    fs = file_system.strip().upper()
    if fs not in ("NTFS", "EXFAT"):
        raise PartitionActionError("unsupported_filesystem", fs)
    fs_ps = "NTFS" if fs == "NTFS" else "exFAT"

    clean_label = safe_text(label).strip() or "NuevoVolumen"
    if not _LABEL_RE.match(clean_label):
        raise PartitionActionError("invalid_label", clean_label)

    ov = overview()
    disk = next((d for d in ov.disks if d.disk_number == disk_number), None)
    if disk is None:
        raise PartitionActionError("disk_not_found", str(disk_number))
    if disk.unallocated_bytes < 100 * MIB:
        raise PartitionActionError("no_unallocated_space", str(disk_number))

    if size_gb is not None:
        if size_gb < 0.2 or int(size_gb * GIB) > disk.unallocated_bytes:
            raise PartitionActionError("invalid_size_gb", str(size_gb))
        size_arg = f"-Size ([uint64]{int(size_gb * GIB)})"
        size_desc = f"{size_gb:.1f} GB"
    else:
        size_arg = "-UseMaximumSize"
        unalloc_str = format_bytes(disk.unallocated_bytes, ",")
        size_desc = f"Todo el espacio libre ({unalloc_str})"

    dialog_msg = (
        f"Crear nueva partición en Disco #{disk_number} ({disk.friendly_name})\n\n"
        f"Etiqueta: {clean_label}\n"
        f"Sistema de archivos: {fs_ps}\n"
        f"Tamaño: {size_desc}\n\n"
        "Se asignará automáticamente una letra disponible."
    )
    if not confirm("DiscoClaro — Crear nueva partición", dialog_msg):
        raise PartitionActionError("action_declined", str(disk_number))

    ps_code = (
        f"$p = New-Partition -DiskNumber {int(disk_number)} "
        f"{size_arg} -AssignDriveLetter\n"
        f"Format-Volume -Partition $p -FileSystem {fs_ps} "
        f"-NewFileSystemLabel '{clean_label}' -Confirm:$false | Out-Null"
    )
    ok, msg = run_ps(ps_code)
    if not ok:
        raise PartitionActionError("partition_failed", msg)
    return PartitionOpResult(
        operation="create",
        succeeded=True,
        message=f"Partición «{clean_label}» ({fs_ps}) creada en Disco #{disk_number}.",
    )


def change_drive_letter(
    current_letter: str,
    new_letter: str,
    *,
    overview: Callable[[], PartitionsOverview] = list_disks_and_partitions,
    confirm: Callable[[str, str], bool] = windows.confirm_native_dialog,
    run_ps: Callable[[str], tuple[bool, str]] = _run_elevated_ps,
) -> PartitionOpResult:
    """Cambia la letra de una partición de datos (nunca la unidad del sistema)."""
    old = current_letter.strip().rstrip(":\\/").upper()
    new = new_letter.strip().rstrip(":\\/").upper()
    if not _LETTER_RE.match(old) or not _LETTER_RE.match(new):
        raise PartitionActionError("invalid_drive_letter", f"{old}->{new}")

    sys_letter = windows.system_drive().rstrip(":\\/").upper() or "C"
    if old == sys_letter or new == sys_letter:
        raise PartitionActionError("protected_system_drive", old)

    ov = overview()
    if new not in ov.available_letters:
        raise PartitionActionError("letter_in_use", new)

    dialog_msg = (
        f"Cambiar letra de unidad {old}: → {new}:\n\n"
        "Los accesos directos que apunten a la letra anterior deberán actualizarse."
    )
    if not confirm("DiscoClaro — Cambiar letra de unidad", dialog_msg):
        raise PartitionActionError("action_declined", old)

    ps_code = f"Set-Partition -DriveLetter '{old}' -NewDriveLetter '{new}'"
    ok, msg = run_ps(ps_code)
    if not ok:
        raise PartitionActionError("partition_failed", msg)
    return PartitionOpResult(
        operation="change_letter",
        succeeded=True,
        message=f"Letra cambiada correctamente: {old}: → {new}:.",
    )


# ───────────────────────── DiscoDrop / Clonador Multihilo ─────────────────────────


def _fast_posix_volumes() -> list[CloneTargetVolume]:
    """Enumera volúmenes montados en Linux y macOS en <5 ms."""
    from discoclaro.adapters.volumes import _posix_mount_roots

    vols: list[CloneTargetVolume] = []
    for root in _posix_mount_roots():
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        if usage.total <= 0:
            continue
        is_rem = root != "/" and (
            root.startswith("/Volumes/")
            or root.startswith("/media/")
            or root.startswith("/run/media/")
            or root.startswith("/mnt/")
        )
        label = "Sistema (/)" if root == "/" else Path(root).name
        vols.append(
            CloneTargetVolume(
                drive=root,
                root=root,
                label=label,
                file_system="APFS" if sys.platform == "darwin" else "POSIX",
                bus_type="USB" if is_rem else "Local",
                is_removable=is_rem,
                total_bytes=usage.total,
                free_bytes=usage.free,
            )
        )
    return vols


def _fast_win32_volumes() -> list[CloneTargetVolume]:
    """Enumera unidades montadas (fijas y USB extraíbles) en <3 ms usando Win32
    puro (`GetDriveTypeW` + `GetVolumeInformationW` + `shutil.disk_usage`)."""
    if sys.platform != "win32" or windll is None or create_unicode_buffer is None:
        return _fast_posix_volumes()
    k32 = windll.kernel32
    vols: list[CloneTargetVolume] = []
    for root in os.listdrives():
        drive_type = int(k32.GetDriveTypeW(root))
        # 2 = DRIVE_REMOVABLE (USB/SD), 3 = DRIVE_FIXED (SSD/HDD interno o USB HDD)
        if drive_type not in (2, 3):
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        if usage.total <= 0:
            continue
        vol_buf = create_unicode_buffer(261)
        fs_buf = create_unicode_buffer(261)
        label = ""
        fs_name = ""
        try:
            ok = k32.GetVolumeInformationW(
                root, vol_buf, 261, None, None, None, fs_buf, 261
            )
            if ok:
                label = vol_buf.value.strip()
                fs_name = fs_buf.value.strip()
        except OSError:
            pass
        drive = root.rstrip("\\/")
        is_rem = drive_type == 2
        vols.append(
            CloneTargetVolume(
                drive=drive,
                root=root,
                label=label or f"Volumen ({drive})",
                file_system=fs_name or "NTFS",
                bus_type="USB" if is_rem else "Local",
                is_removable=is_rem,
                total_bytes=usage.total,
                free_bytes=usage.free,
            )
        )
    return vols


def list_clone_targets(
    *,
    overview: Callable[[], PartitionsOverview] | None = None,
    environ: Mapping[str, str] | None = None,
) -> CloneTargetsOverview:
    """Lista unidades destino (priorizando portables USB) y carpetas rápidas.

    Usa enumeración Win32 instantánea (<3 ms) cuando no se inyecta `overview`
    en pruebas, enriqueciendo con `bus_type` si la caché de particiones ya está
    caliente.
    """
    vols: list[CloneTargetVolume] = []
    if overview is not None:
        ov = overview()
        for d in ov.disks:
            for seg in d.segments:
                if seg.drive_letter and seg.size_bytes > 0:
                    vols.append(
                        CloneTargetVolume(
                            drive=f"{seg.drive_letter}:",
                            root=f"{seg.drive_letter}:\\",
                            label=seg.label,
                            file_system=seg.file_system,
                            bus_type=d.bus_type,
                            is_removable=d.is_removable,
                            total_bytes=seg.size_bytes,
                            free_bytes=seg.free_bytes or 0,
                        )
                    )
    else:
        vols = _fast_win32_volumes()
        # Si ya tenemos el mapa de discos en caché, enriquecer bus_type/removable
        with _partitions_cache_lock:
            cached_ov = _partitions_cache[1] if _partitions_cache else None
        if cached_ov is not None:
            meta_by_drive: dict[str, tuple[str, bool]] = {}
            for d in cached_ov.disks:
                for seg in d.segments:
                    if seg.drive_letter:
                        meta_by_drive[f"{seg.drive_letter}:"] = (
                            d.bus_type,
                            d.is_removable,
                        )
            enriched: list[CloneTargetVolume] = []
            for v in vols:
                bus, rem = meta_by_drive.get(v.drive, (v.bus_type, v.is_removable))
                enriched.append(
                    CloneTargetVolume(
                        drive=v.drive,
                        root=v.root,
                        label=v.label,
                        file_system=v.file_system,
                        bus_type=bus,
                        is_removable=rem,
                        total_bytes=v.total_bytes,
                        free_bytes=v.free_bytes,
                    )
                )
            vols = enriched
    # Discos portables / USB primero, luego por mayor espacio libre
    vols.sort(key=lambda v: (not v.is_removable, -v.free_bytes))

    env = os.environ if environ is None else environ
    profile = env.get("USERPROFILE", "")
    quick: list[QuickSourceFolder] = []
    if profile:
        base = Path(profile)
        candidates = (
            ("documents", "Documentos", base / "Documents"),
            ("downloads", "Descargas", base / "Downloads"),
            ("desktop", "Escritorio", base / "Desktop"),
            ("videos", "Videos", base / "Videos"),
            ("pictures", "Imágenes", base / "Pictures"),
        )
        for cid, cname, cpath in candidates:
            if cpath.is_dir():
                quick.append(QuickSourceFolder(id=cid, name=cname, path=str(cpath)))
    return CloneTargetsOverview(volumes=tuple(vols), quick_sources=tuple(quick))


def _is_protected_move_source(path_norm: str) -> bool:
    low = path_norm.rstrip("\\/").lower()
    if len(low) <= 2 and low.endswith(":"):
        return True
    sys_drive = (windows.system_drive() or "C:").lower()
    protected = (
        f"{sys_drive}\\windows",
        f"{sys_drive}\\program files",
        f"{sys_drive}\\program files (x86)",
        f"{sys_drive}\\programdata",
        f"{sys_drive}\\users",
    )
    return (
        any(low == p or low.startswith(p + "\\") for p in protected[:4])
        or low == protected[4]
    )


@dataclass(frozen=True, slots=True)
class BrowseEntry:
    """Una carpeta o archivo visible en el explorador integrado de DiscoDrop."""

    name: str
    path: str
    is_dir: bool
    size_bytes: int


@dataclass(frozen=True, slots=True)
class BrowseResult:
    """Listado instantáneo de una carpeta para elegir qué clonar o mover."""

    current_path: str
    parent_path: str | None
    entries: tuple[BrowseEntry, ...]


_BROWSE_SKIP_NAMES = frozenset(
    {"$recycle.bin", "system volume information", "recovery", "config.msi"}
)


def browse_directory(path: str, *, limit: int = 250) -> BrowseResult:
    """Lista carpetas y archivos de `path` para seleccionar sin escribir rutas."""
    raw = (path or "").strip()
    if len(raw) == 2 and raw[1] == ":":
        raw += "\\"
    norm = os.path.normpath(raw) if raw else ""
    if not norm or not os.path.isdir(norm):
        raise PartitionActionError("source_not_found", raw)

    p_obj = Path(norm)
    parent = str(p_obj.parent) if p_obj.parent != p_obj else None

    folders: list[BrowseEntry] = []
    files: list[BrowseEntry] = []
    try:
        with os.scandir(norm) as it:
            for entry in it:
                low_name = entry.name.lower()
                if low_name in _BROWSE_SKIP_NAMES:
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    size = (
                        0
                        if is_dir
                        else entry.stat(follow_symlinks=False).st_size
                    )
                except OSError:
                    continue
                item = BrowseEntry(
                    name=entry.name,
                    path=entry.path,
                    is_dir=is_dir,
                    size_bytes=size,
                )
                if is_dir:
                    folders.append(item)
                else:
                    files.append(item)
    except OSError as err:
        raise PartitionActionError("source_not_found", str(err)) from err

    folders.sort(key=lambda e: e.name.lower())
    files.sort(key=lambda e: e.name.lower())
    combined = (folders + files)[:limit]
    return BrowseResult(
        current_path=norm,
        parent_path=parent,
        entries=tuple(combined),
    )


def start_clone_job(
    source_path: str | None = None,
    destination_root: str = "",
    *,
    source_paths: Sequence[str] | None = None,
    mode: str = "mirror",
    subfolder_name: str | None = None,
    confirm: Callable[[str, str], bool] = windows.confirm_native_dialog,
) -> CloneJobState:
    """Inicia un clonado/DiscoDrop multihilo con `robocopy.exe` en segundo plano.

    Acepta una sola ruta (`source_path`) o una lista mixta de carpetas y archivos
    específicos (`source_paths`).
    """
    if mode not in ("mirror", "move_verified"):
        raise PartitionActionError("invalid_clone_mode", mode)

    raw_sources: list[str] = []
    if source_paths:
        raw_sources.extend(s.strip() for s in source_paths if s and s.strip())
    elif source_path and source_path.strip():
        raw_sources.append(source_path.strip())

    if not raw_sources:
        raise PartitionActionError("source_not_found", "")

    normalized_sources: list[str] = []
    for s in raw_sources:
        if len(s) == 2 and s[1] == ":":
            s += "\\"
        norm_s = os.path.normpath(s)
        if not os.path.exists(norm_s):
            raise PartitionActionError("source_not_found", norm_s)
        normalized_sources.append(norm_s)

    dst_raw = destination_root.strip()
    if len(dst_raw) == 2 and dst_raw[1] == ":":
        dst_raw += "\\"
    dst_base = os.path.normpath(dst_raw)
    if not dst_base or not os.path.isdir(dst_base):
        raise PartitionActionError("destination_not_found", dst_base)

    dst_real = os.path.normcase(os.path.abspath(dst_base))

    default_name = (
        Path(normalized_sources[0]).name or f"Disco_{normalized_sources[0][0].upper()}"
        if len(normalized_sources) == 1
        else f"Seleccion_{len(normalized_sources)}_elementos"
    )
    base_name = (
        safe_text(subfolder_name).strip()
        if subfolder_name and subfolder_name.strip()
        else default_name
    )
    base_name = re.sub(r'[<>:"/\\|?*]+', "_", base_name).strip(" .") or "Respaldo"
    final_dst = os.path.normpath(
        os.path.join(dst_base, "DiscoClaro_Clon", base_name)
    )
    final_dst_real = os.path.normcase(os.path.abspath(final_dst))

    for norm_s in normalized_sources:
        src_real = os.path.normcase(os.path.abspath(norm_s))
        if final_dst_real == src_real or final_dst_real.startswith(src_real + os.sep):
            raise PartitionActionError("recursive_destination", final_dst)
        if dst_real == src_real:
            raise PartitionActionError("recursive_destination", dst_base)
        if mode == "move_verified" and _is_protected_move_source(norm_s):
            raise PartitionActionError("protected_system_drive", norm_s)

    mode_label = (
        "Clonar sin borrar el origen (Espejo seguro)"
        if mode == "mirror"
        else "Mover y liberar espacio tras verificar"
    )
    preview_src = "\n".join(
        f"• {_limit(safe_text(s), 90)}" for s in normalized_sources[:6]
    )
    if len(normalized_sources) > 6:
        preview_src += f"\n… y {len(normalized_sources) - 6} elemento(s) más"

    dialog_msg = (
        f"DiscoDrop — {mode_label}\n\n"
        f"Elementos ({len(normalized_sources)}):\n{preview_src}\n\n"
        f"Destino:\n{_limit(safe_text(final_dst), 220)}\n\n"
        "Usa Robocopy multihilo (16 hilos) con reanudación automática."
    )
    if not confirm("DiscoClaro — Confirmar clonado de disco/archivos", dialog_msg):
        raise PartitionActionError("action_declined", normalized_sources[0])

    if sys.platform != "win32":
        return _start_posix_clone_job(
            normalized_sources=normalized_sources,
            final_dst=final_dst,
            mode=mode,
        )

    robocopy = _robocopy_exe()
    if not os.path.isfile(robocopy):
        raise PartitionActionError("robocopy_not_found")

    job_id = uuid.uuid4().hex[:12]
    state = CloneJobState(
        job_id=job_id,
        mode=mode,
        source_path=", ".join(normalized_sources[:3]),
        destination_path=final_dst,
    )
    with _clone_jobs_lock:
        _clone_jobs[job_id] = state

    def _run_robocopy(args: list[str]) -> int:
        kwargs: dict[str, object] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "errors": "replace",
            "bufsize": 1,
        }
        if windows.CREATE_NO_WINDOW:
            kwargs["creationflags"] = windows.CREATE_NO_WINDOW
        proc = subprocess.Popen(args, **kwargs)  # noqa: S603
        state._proc = proc
        if proc.stdout is not None:
            for line in proc.stdout:
                txt = line.strip()
                if not txt:
                    continue
                parts = [p.strip() for p in line.split("\t") if p.strip()]
                if len(parts) >= 2 and parts[-2].isdigit():
                    state.files_copied += 1
                    state.bytes_copied += int(parts[-2])
                    state.current_item = _limit(parts[-1], 120)
                    state.message = (
                        f"Copiados {state.files_copied:,} archivos "
                        f"({format_bytes(state.bytes_copied, ',')})..."
                    )
        return proc.wait()

    def _worker() -> None:
        os.makedirs(final_dst, exist_ok=True)
        last_rc = 0
        try:
            for item in normalized_sources:
                if state.status == "cancelled":
                    break
                if os.path.isdir(item):
                    target_dir = (
                        final_dst
                        if len(normalized_sources) == 1
                        else os.path.join(
                            final_dst,
                            Path(item).name or f"Disco_{item[0].upper()}",
                        )
                    )
                    os.makedirs(target_dir, exist_ok=True)
                    args = [
                        robocopy,
                        item,
                        target_dir,
                        "/E",
                        "/MT:16",
                        "/Z",
                        "/R:1",
                        "/W:2",
                        "/NP",
                        "/NDL",
                        "/BYTES",
                        "/XD",
                        "$RECYCLE.BIN",
                        "System Volume Information",
                    ]
                    if mode == "move_verified":
                        args.append("/MOVE")
                else:
                    parent_dir = str(Path(item).parent)
                    fname = Path(item).name
                    args = [
                        robocopy,
                        parent_dir,
                        final_dst,
                        fname,
                        "/Z",
                        "/R:1",
                        "/W:2",
                        "/NP",
                        "/NDL",
                        "/BYTES",
                    ]
                    if mode == "move_verified":
                        args.append("/MOV")
                rc = _run_robocopy(args)
                last_rc = max(last_rc, rc)
                if rc > 7:
                    break

            state.exit_code = last_rc
            state.finished_at = time.time()
            if state.status == "cancelled":
                state.message = (
                    f"Cancelado tras copiar {state.files_copied:,} archivos."
                )
            elif last_rc <= 7:
                state.status = "completed"
                state.message = (
                    f"Completado: {state.files_copied:,} archivos transferidos "
                    f"({format_bytes(state.bytes_copied, ',')})."
                )
            else:
                state.status = "error"
                state.message = f"Robocopy finalizó con errores (código {last_rc})."
        except OSError as err:
            state.status = "error"
            state.message = f"Error ejecutando Robocopy: {err}"
            state.finished_at = time.time()
        finally:
            state._proc = None

    threading.Thread(target=_worker, daemon=True).start()
    return state


def _start_posix_clone_job(
    *,
    normalized_sources: list[str],
    final_dst: str,
    mode: str,
) -> CloneJobState:
    """Motor DiscoDrop en Linux y macOS usando `rsync` (o `shutil` como respaldo)."""
    job_id = uuid.uuid4().hex[:12]
    state = CloneJobState(
        job_id=job_id,
        mode=mode,
        source_path=", ".join(normalized_sources[:3]),
        destination_path=final_dst,
    )
    with _clone_jobs_lock:
        _clone_jobs[job_id] = state

    def _worker() -> None:
        os.makedirs(final_dst, exist_ok=True)
        rsync = shutil.which("rsync")
        try:
            for item in normalized_sources:
                if state.status == "cancelled":
                    break
                name = Path(item).name or "origen"
                target = (
                    final_dst
                    if len(normalized_sources) == 1 and os.path.isdir(item)
                    else os.path.join(final_dst, name)
                )
                state.current_item = _limit(item, 120)
                if rsync:
                    src_arg = item.rstrip("/") + "/" if os.path.isdir(item) else item
                    dst_arg = target if os.path.isdir(item) else final_dst
                    if os.path.isdir(item):
                        os.makedirs(dst_arg, exist_ok=True)
                    args = [rsync, "-a"]
                    if mode == "move_verified":
                        args.append("--remove-source-files")
                    args.extend([src_arg, dst_arg])
                    proc = subprocess.Popen(  # noqa: S603
                        args,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                    state._proc = proc
                    rc = proc.wait()
                    if rc != 0:
                        state.exit_code = rc
                        state.status = "error"
                        state.message = f"rsync finalizó con código {rc}."
                        state.finished_at = time.time()
                        return
                    state.files_copied += 1
                else:
                    if os.path.isdir(item):
                        shutil.copytree(item, target, dirs_exist_ok=True)
                        if mode == "move_verified":
                            shutil.rmtree(item, ignore_errors=True)
                    else:
                        shutil.copy2(item, os.path.join(final_dst, name))
                        if mode == "move_verified":
                            os.unlink(item)
                    state.files_copied += 1
            state.exit_code = 0
            state.finished_at = time.time()
            if state.status != "cancelled":
                state.status = "completed"
                state.message = (
                    f"Completado: {state.files_copied:,} elementos transferidos."
                )
        except OSError as err:
            state.status = "error"
            state.message = f"Error transfiriendo archivos: {err}"
            state.finished_at = time.time()
        finally:
            state._proc = None

    threading.Thread(target=_worker, daemon=True).start()
    return state


def get_clone_job(job_id: str) -> CloneJobState | None:
    """Devuelve el estado actual de un trabajo de clonado."""
    with _clone_jobs_lock:
        return _clone_jobs.get(job_id)


def cancel_clone_job(job_id: str) -> CloneJobState | None:
    """Detiene limpiamente un proceso `robocopy` en curso."""
    with _clone_jobs_lock:
        state = _clone_jobs.get(job_id)
    if state is None:
        return None
    if state.status == "running" and state._proc is not None:
        state.status = "cancelled"
        try:
            state._proc.terminate()
        except OSError:
            pass
    return state
