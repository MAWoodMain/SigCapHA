"""Exercise retention against real manifests and NPZ parts in temporary storage."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from custom_components.sigcap import retention
from custom_components.sigcap.archive import Archive
from custom_components.sigcap.retention import Limits, storage_usage


@pytest.fixture
def roots(tmp_path, monkeypatch):
    disk = SimpleNamespace(free=retention.RESERVE_BYTES + 100_000_000)
    monkeypatch.setattr(retention.shutil, "disk_usage", lambda _: disk)
    return tmp_path / "001122334455", tmp_path / "AABBCCDDEEFF"


def writer(root, idx, start=None):
    return Archive(
        root,
        f"{idx:032x}",
        {
            "schema": 1,
            "mac": root.name,
            "start": idx if start is None else start,
            "rate": 20000,
            "result": "recording",
        },
        {"format_version": 3},
        18,
    )


DEFAULT_LIMITS = Limits()


def finish(capture, limits=DEFAULT_LIMITS, size=20000, result="complete"):
    capture.write(bytes(size), {"end": 1000, "result": result}, limits)
    return capture.folder


def test_count_removes_whole_oldest_by_start_only_on_selected_device(roots):
    a, b = roots
    other = finish(writer(b, 1))
    recent = finish(writer(a, 2, start=9))
    old = writer(a, 3)
    old.write(bytes(4000), {})
    finish(old, result="limited")
    new = finish(writer(a, 4), Limits(captures=2))
    assert recent.exists() and other.exists() and new.exists()
    assert not old.folder.exists()
    assert storage_usage(a, Limits())["device_captures"] == 2


def test_global_across_devices_and_device_priority(roots):
    a, b = roots
    oldest = finish(writer(b, 1), result="interrupted")
    local = finish(writer(a, 2))
    kept = finish(writer(a, 3), Limits(captures=1, global_bytes=50000))
    assert oldest.exists() and not local.exists()
    new = finish(writer(a, 4), Limits(global_bytes=50000))
    assert not oldest.exists() and kept.exists() and new.exists()
    usage = storage_usage(a, Limits())
    assert usage["device_used_bytes"] == usage["global_used_bytes"] <= 50000
    assert storage_usage(b, Limits())["device_captures"] == 0


def test_growth_reclaims_space_between_parts(roots):
    a, b = roots
    other = finish(writer(b, 1))
    old = finish(writer(a, 2))
    current = writer(a, 3)
    limits = Limits(device_bytes=50000)
    current.write(bytes(20000), {}, limits)
    assert old.exists()
    finish(current, limits)
    assert not old.exists() and other.exists()
    assert len(list(current.folder.glob("*.npz"))) == 2


@pytest.mark.parametrize(
    "bad",
    ["active", "extra", "malformed", "symlink", "wrong_mac", "missing", "hardlink"],
)
def test_protected_archives_count_but_are_never_deleted(roots, bad):
    a, b = roots
    old = writer(a, 1)
    old.write(
        bytes(20000),
        {"end": 10, "result": "recording" if bad == "active" else "complete"},
    )
    manifest = old.folder / "event.json"
    part = old.folder / "part-00000.npz"
    if bad == "extra":
        (old.folder / "notes.txt").write_text("preserve")
    elif bad == "malformed":
        manifest.write_text("{")
    elif bad == "symlink":
        (old.folder / "link").symlink_to(part)
    elif bad == "wrong_mac":
        manifest.write_text(
            json.dumps(json.loads(manifest.read_text()) | {"mac": b.name})
        )
    elif bad == "missing":
        part.unlink()
    elif bad == "hardlink":
        (a / "copy").hardlink_to(part)
    before = storage_usage(a, Limits())
    with pytest.raises(OSError, match="device quota"):
        finish(writer(a, 2), Limits(captures=1))
    assert manifest.exists() and list(a.glob("*/event.json")) == [manifest]
    assert before == storage_usage(a, Limits()) and before["device_used_bytes"] > 0


def test_impossible_plan_leaves_all_history_intact(roots):
    a, b = roots
    old = finish(writer(a, 1))
    other = finish(writer(b, 2))
    (a.parent / "unrelated").write_bytes(bytes(40000))
    with pytest.raises(OSError, match="global quota"):
        finish(writer(a, 3), Limits(captures=1, global_bytes=50000))
    assert old.exists() and other.exists()
    assert storage_usage(a, Limits())["device_captures"] == 1


def test_low_disk(roots, monkeypatch):
    a, b = roots
    old = finish(writer(b, 1))

    def disk_usage(_):
        return SimpleNamespace(
            free=retention.RESERVE_BYTES + (0 if old.exists() else 20000)
        )

    monkeypatch.setattr(retention.shutil, "disk_usage", disk_usage)
    with pytest.raises(OSError, match="Low disk"):
        finish(writer(a, 2), size=40000)
    assert old.exists()
    assert finish(writer(a, 3), size=10000).exists()
    assert not old.exists()


def test_concurrent_writers_share_one_budget(roots):
    a, b = roots
    limits = Limits(global_bytes=50000)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: finish(writer(roots[i % 2], i), limits), range(1, 13)))
    usage = storage_usage(a, limits)
    assert usage["global_used_bytes"] <= limits.global_bytes
    assert usage["device_captures"] + storage_usage(b, limits)["device_captures"] == 2
