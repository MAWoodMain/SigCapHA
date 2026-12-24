"""Storage contracts shared by HA, SigCapCLI and the capture download view."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from custom_components.sigcap import archive, retention

HEADER = {"format_version": 3, "i_zero_code": 32468.5, "cal_valid": True}
RAW = b"\x01\x02\xff\xff\x00\x00\x00\x80"


def writer(root, event_id="test", start=1000.0):
    return archive.Archive(
        root,
        event_id,
        {"start": start, "rate": 20000, "result": "recording"},
        HEADER,
        18,
    )


@pytest.fixture
def root(tmp_path, monkeypatch):
    disk = SimpleNamespace(free=10 * 1024**3)
    monkeypatch.setattr(retention.shutil, "disk_usage", lambda _: disk)
    return tmp_path / "001122334455"


def test_cli_format(root):
    capture = writer(root)
    assert not root.exists()
    first = capture.write(RAW, {})
    event = capture.write(RAW, {"result": "complete", "end": 1000.0002})
    assert first["pairs"] == 2
    assert event["pairs"] == 4
    assert json.loads((root / "test/event.json").read_text()) == event
    for i, part in enumerate(event["parts"]):
        start = 1000.0 + i * 2 / 20000
        path = root / "test" / f"part-{i:05d}.npz"
        assert part == {
            "file": path.name,
            "start": start,
            "pairs": 2,
            "size_bytes": path.stat().st_size,
        }
        with np.load(path, allow_pickle=False) as data:
            np.testing.assert_array_equal(data["i_codes"], [513, 0])
            np.testing.assert_array_equal(data["v_codes"], [65535, 32768])
            assert data["i_codes"].dtype == np.dtype("<u2")
            meta = json.loads(data["metadata_json"].item())
            assert meta["start_time_s"] == start
            assert meta["sample_rate_hz"] == 20000
            assert meta["eff_osr"] == 18
            assert meta["header"] == HEADER
            assert meta["crc_verified"] is False


def test_storage_failure_preserves_manifest(root):
    capture = writer(root)
    first = capture.write(RAW, {})
    path = root / "test/event.json"
    with (
        patch.object(archive.np, "savez", side_effect=OSError("full")),
        pytest.raises(OSError, match="full"),
    ):
        capture.write(RAW, {})
    assert json.loads(path.read_text()) == first
    assert sorted(p.name for p in path.parent.iterdir()) == [
        "event.json",
        "part-00000.npz",
    ]
    with pytest.raises(ValueError, match="Incomplete"):
        capture.write(RAW[1:], {})
    retention.shutil.disk_usage(root).free = retention.RESERVE_BYTES
    with pytest.raises(OSError, match="Low disk"):
        capture.write(RAW, {})
    stopped = capture.write(b"", {"result": "interrupted"})
    assert stopped == first | {"result": "interrupted"}
    assert json.loads(path.read_text()) == stopped


def test_quota_counts_existing_files_and_new_parts(root):
    writer(root, "existing").write(RAW * 10000, {})
    limits = retention.Limits(device_bytes=135000)
    capture = writer(root)
    capture.write(RAW * 5000, {}, limits)
    with pytest.raises(OSError, match="quota"):
        capture.write(RAW * 5000, {}, limits)
    assert (root / "existing/part-00000.npz").exists()
    assert capture.write(b"", {"result": "interrupted"})["pairs"] == 10000


def test_path_safety_and_collisions(root):
    for invalid in ("..", "../test", "/test", "a/b", "x\\y"):
        with pytest.raises(ValueError):
            writer(root, invalid)
    original = writer(root).write(RAW, {})
    with pytest.raises(FileExistsError):
        writer(root).write(RAW * 2, {})
    assert json.loads((root / "test/event.json").read_text()) == original
    (root / "link").symlink_to(root / "test", target_is_directory=True)
    with pytest.raises(OSError, match="symlink"):
        writer(root, "link").write(RAW, {})
    assert len(archive.recent(root)) == 1


def test_recent(root):
    assert archive.recent(root) == []
    writer(root, "last", start=10).write(RAW, {})
    writer(root, "first", start=30).write(RAW, {"result": "complete", "end": 31})
    for i, bad in enumerate(("{", "[]", "{}", "null", '{"start": 99}')):
        folder = root / f"bad{i}"
        folder.mkdir()
        (folder / "event.json").write_text(bad)
    recent = archive.recent(root)
    assert [row["event_id"] for row in recent] == ["first", "last"]
    assert recent[0]["part_count"] == 1
    assert recent[0]["end"] == 31
    assert "parts" not in recent[0]
    assert archive.recent(root, 1) == recent[:1]


def test_archive_directory_symlink(root):
    captures = root.parent / "sigcap_captures"
    captures.symlink_to(root.parent, target_is_directory=True)
    writer(root).write(RAW, {})
    redirected = captures / root.name
    with pytest.raises(OSError, match="symlink"):
        writer(redirected, "other").write(RAW, {})
    assert archive.recent(redirected) == []
    assert not (root / "other").exists()
