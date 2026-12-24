"""Plan whole-recording eviction on the HA executor, never on the event loop."""

import errno
import json
import logging
import math
import os
import re
import shutil
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path

MIB = 1024**2
RESERVE_BYTES = 2 * 1024**3
DEFAULT_GLOBAL = 8192
DEFAULT_DEVICE = 4096
DEFAULT_COUNT = 100

# All devices in this HA process share the same budget. Hold across the
# inventory, eviction and atomic publication so writers cannot double-spend.
ARCHIVE_LOCK = threading.Lock()
_MAC = re.compile("[A-F0-9]{12}")
_ID = re.compile("[0-9a-f]{32}")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Limits:
    global_bytes: int = DEFAULT_GLOBAL * MIB
    device_bytes: int = DEFAULT_DEVICE * MIB
    captures: int = DEFAULT_COUNT


@dataclass(frozen=True)
class Candidate:
    folder: Path
    start: float
    size: int
    files: dict[str, tuple[int, int, int, int]]


@dataclass
class Inventory:
    total: int = 0
    device: int = 0
    captures: int = 0
    closed: list[Candidate] = field(default_factory=list)


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _closed(folder, files):
    """Only accept intact final archives matching the SigCapHA writer schema."""
    if "event.json" not in files or files["event.json"][2] > MIB:
        return None
    try:
        data = json.loads((folder / "event.json").read_bytes())
        if (
            not isinstance(data, dict)
            or data.get("schema") != 1
            or data.get("event_id") != folder.name
            or data.get("mac") != folder.parent.name
        ):
            return None
        if data.get("result") not in ("complete", "limited", "interrupted"):
            return None
        start = data["start"]
        end = data["end"]
        if (
            not all(type(t) in (int, float) and math.isfinite(t) for t in (start, end))
            or end < start
        ):
            return None
        parts = data["parts"]
        if not isinstance(parts, list) or not parts or len(parts) + 1 != len(files):
            return None
        pairs = 0
        for i, part in enumerate(parts):
            name = f"part-{i:05d}.npz"
            if (
                part["file"] != name
                or files[name][2] != part["size_bytes"]
                or type(part["pairs"]) is not int
                or part["pairs"] <= 0
                or files[name][2] < part["pairs"] * 4
            ):
                return None
            pairs += part["pairs"]
        if data["pairs"] != pairs:
            return None
        return Candidate(folder, start, sum(f[2] for f in files.values()), files)
    except ValueError, TypeError, KeyError, OverflowError, RecursionError:
        return None


def _inventory(root: Path) -> Inventory:
    """Count even unrecognised files but never select them for deletion."""
    base = root.parent
    if base.is_symlink() or root.is_symlink():
        raise OSError("Refusing a symlinked SigCap capture directory")
    usage = Inventory()
    if not base.exists():
        return usage

    def scan(folder, depth, device):
        files = {}
        clean = True
        for path in folder.iterdir():
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                clean = False
                mac = path.name if depth == 0 else device
                if depth == 1 and mac == root.name and _ID.fullmatch(path.name):
                    usage.captures += 1
                scan(path, depth + 1, mac)
            elif stat.S_ISREG(info.st_mode):
                usage.total += info.st_size
                if device == root.name:
                    usage.device += info.st_size
                clean = clean and info.st_nlink == 1
                files[path.name] = _fingerprint(info)
            else:
                clean = False
        if (
            depth == 2
            and clean
            and _MAC.fullmatch(device)
            and _ID.fullmatch(folder.name)
        ) and (candidate := _closed(folder, files)):
            usage.closed.append(candidate)

    scan(base, 0, None)
    usage.closed.sort(key=lambda c: (c.start, c.folder))
    return usage


def storage_usage(root: Path, limits: Limits):
    with ARCHIVE_LOCK:
        usage = _inventory(root)
        return {
            "global_used_bytes": usage.total,
            "global_limit_bytes": limits.global_bytes,
            "device_used_bytes": usage.device,
            "device_limit_bytes": limits.device_bytes,
            "device_captures": usage.captures,
            "capture_limit": limits.captures,
            "free_bytes": shutil.disk_usage(
                root
                if root.exists()
                else root.parent
                if root.parent.exists()
                else root.parent.parent
            ).free,
            "reserve_bytes": RESERVE_BYTES,
        }


def _remove(candidate: Candidate):
    """Recheck before unlinking and never recursively delete a directory."""
    folder = candidate.folder
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(folder.parent, flags)
    try:
        fd = os.open(folder.name, flags, dir_fd=parent)
        try:
            if set(os.listdir(fd)) != candidate.files.keys():
                raise OSError("Capture changed during cleanup")
            for name, expected in candidate.files.items():
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (
                    info.st_nlink != 1
                    or not stat.S_ISREG(info.st_mode)
                    or _fingerprint(info) != expected
                ):
                    raise OSError("Capture changed during cleanup")
            for name in candidate.files:
                if name != "event.json":
                    os.unlink(name, dir_fd=fd)
            os.unlink("event.json", dir_fd=fd)
        finally:
            os.close(fd)
        os.rmdir(folder.name, dir_fd=parent)
    finally:
        os.close(parent)
    _LOGGER.info(
        "Removed old SigCap capture %s/%s (%d bytes)",
        folder.parent.name,
        folder.name,
        candidate.size,
    )


def make_room(folder: Path, limits: Limits, growth: int, temporary: int):
    """Caller holds ARCHIVE_LOCK. Plan first, including the new event directory."""
    root = folder.parent
    usage = _inventory(root)
    local_need = usage.device + growth - limits.device_bytes
    count_need = usage.captures - limits.captures
    shared_need = usage.total + growth - limits.global_bytes
    disk_need = RESERVE_BYTES + temporary - shutil.disk_usage(root).free
    victims = []
    remaining = []
    for item in usage.closed:
        if item.folder == folder:
            continue
        if item.folder.parent == root and (local_need > 0 or count_need > 0):
            victims.append(item)
            local_need -= item.size
            count_need -= 1
            shared_need -= item.size
            disk_need -= item.size
        else:
            remaining.append(item)
    if local_need > 0 or count_need > 0:
        raise OSError(errno.ENOSPC, "SigCap device quota exceeded")
    for item in remaining:
        if shared_need <= 0 and disk_need <= 0:
            break
        victims.append(item)
        shared_need -= item.size
        disk_need -= item.size
    if shared_need > 0:
        raise OSError(errno.ENOSPC, "SigCap global quota exceeded")
    if disk_need > 0:
        raise OSError(errno.ENOSPC, "Low disk space for SigCap capture")
    for item in victims:
        _remove(item)
    if shutil.disk_usage(root).free < RESERVE_BYTES + temporary:
        raise OSError(errno.ENOSPC, "Low disk space for SigCap capture")
