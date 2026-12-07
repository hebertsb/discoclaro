"""Pruebas unitarias para el Módulo 09 (Particiones y DiscoDrop / Clonado)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from discoclaro.interfaces.api import create_app
from discoclaro.services import partitions_service as ps

GIB = 1024**3


def _fake_ps_payload() -> dict[str, object]:
    return {
        "disks": [
            {
                "Number": 0,
                "FriendlyName": "NVMe Pro SSD 1TB",
                "BusType": "NVMe",
                "PartitionStyle": "GPT",
                "Size": 500 * GIB,
                "IsSystem": True,
                "IsBoot": True,
                "IsRemovable": False,
                "HealthStatus": "Healthy",
            },
            {
                "Number": 1,
                "FriendlyName": "Portable USB SSD",
                "BusType": "USB",
                "PartitionStyle": "GPT",
                "Size": 250 * GIB,
                "IsSystem": False,
                "IsBoot": False,
                "IsRemovable": True,
                "HealthStatus": "Healthy",
            },
        ],
        "parts": [
            {
                "DiskNumber": 0,
                "PartitionNumber": 1,
                "DriveLetter": None,
                "Offset": 1024 * 1024,
                "Size": 300 * 1024 * 1024,
                "Type": "System",
            },
            {
                "DiskNumber": 0,
                "PartitionNumber": 2,
                "DriveLetter": "C",
                "Offset": 400 * 1024 * 1024,
                "Size": 400 * GIB,
                "Type": "Basic",
            },
            {
                "DiskNumber": 0,
                "PartitionNumber": 3,
                "DriveLetter": None,
                "Offset": 400 * GIB + 400 * 1024 * 1024,
                "Size": 1 * GIB,
                "Type": "Recovery",
            },
            {
                "DiskNumber": 1,
                "PartitionNumber": 1,
                "DriveLetter": "E",
                "Offset": 1024 * 1024,
                "Size": 200 * GIB,
                "Type": "Basic",
            },
        ],
        "vols": [
            {
                "DriveLetter": "C",
                "FileSystemLabel": "Windows",
                "FileSystem": "NTFS",
                "Size": 400 * GIB,
                "SizeRemaining": 120 * GIB,
            },
            {
                "DriveLetter": "E",
                "FileSystemLabel": "Portable",
                "FileSystem": "NTFS",
                "Size": 200 * GIB,
                "SizeRemaining": 150 * GIB,
            },
        ],
    }


def test_list_disks_detects_non_contiguous_block_and_portable_usb():
    ov = ps.list_disks_and_partitions(query_json=lambda _s: _fake_ps_payload())
    assert len(ov.disks) == 2

    disk0, disk1 = ov.disks
    c_seg = next(s for s in disk0.segments if s.drive_letter == "C")
    assert c_seg.kind == "system_os"
    assert c_seg.is_protected is True
    assert c_seg.can_shrink is True
    assert c_seg.can_extend_right is False
    assert c_seg.blocked_right_by is not None
    assert "Recovery" in c_seg.blocked_right_by

    assert disk1.is_removable is True
    e_seg = next(s for s in disk1.segments if s.drive_letter == "E")
    assert e_seg.can_extend_right is True
    assert e_seg.blocked_right_by is None
    assert any(s.kind == "unallocated" for s in disk1.segments)


def test_extend_non_contiguous_raises_clear_diagnostic():
    ov = ps.list_disks_and_partitions(query_json=lambda _s: _fake_ps_payload())
    with pytest.raises(ps.PartitionActionError) as exc:
        ps.extend_partition(
            "C",
            overview=lambda: ov,
            confirm=lambda _t, _m: True,
            run_ps=lambda _c: (True, "ok"),
        )
    assert exc.value.kind == "non_contiguous_space"
    assert "GParted" in exc.value.detail


def test_shrink_and_extend_respect_native_confirmation():
    ov = ps.list_disks_and_partitions(query_json=lambda _s: _fake_ps_payload())
    with pytest.raises(ps.PartitionActionError) as declined:
        ps.shrink_partition(
            "E",
            20,
            overview=lambda: ov,
            confirm=lambda _t, _m: False,
            run_ps=lambda _c: (True, "ok"),
        )
    assert declined.value.kind == "action_declined"

    ok_res = ps.extend_partition(
        "E",
        overview=lambda: ov,
        confirm=lambda _t, _m: True,
        run_ps=lambda _c: (True, "ok"),
    )
    assert ok_res.succeeded is True


def test_change_drive_letter_blocks_system_drive():
    ov = ps.list_disks_and_partitions(query_json=lambda _s: _fake_ps_payload())
    with pytest.raises(ps.PartitionActionError) as exc:
        ps.change_drive_letter(
            "C",
            "Z",
            overview=lambda: ov,
            confirm=lambda _t, _m: True,
            run_ps=lambda _c: (True, "ok"),
        )
    assert exc.value.kind == "protected_system_drive"


def test_clone_job_blocks_recursive_destination(tmp_path: Path):
    src = tmp_path / "origen"
    nested = src / "sub"
    nested.mkdir(parents=True)

    with pytest.raises(ps.PartitionActionError) as exc:
        ps.start_clone_job(
            str(src),
            str(nested),
            mode="mirror",
            confirm=lambda _t, _m: True,
        )
    assert exc.value.kind == "recursive_destination"


def test_api_partitions_and_clone_targets_routes(monkeypatch: pytest.MonkeyPatch):
    ov = ps.list_disks_and_partitions(query_json=lambda _s: _fake_ps_payload())
    orig_clone_targets = ps.list_clone_targets
    monkeypatch.setattr(ps, "list_disks_and_partitions", lambda **_kw: ov)
    monkeypatch.setattr(
        ps,
        "list_clone_targets",
        lambda: orig_clone_targets(overview=lambda: ov),
    )

    client = TestClient(create_app())
    r1 = client.get("/partitions", headers={"Host": "127.0.0.1:8347"})
    assert r1.status_code == 200
    body = r1.json()
    assert len(body["disks"]) == 2
    assert "D" in body["available_letters"]

    r2 = client.get("/clone/targets", headers={"Host": "127.0.0.1:8347"})
    assert r2.status_code == 200
    vols = r2.json()["volumes"]
    # El disco portable USB (E:) aparece primero que el interno (C:)
    assert vols[0]["drive"] == "E:"
    assert vols[0]["is_removable"] is True
