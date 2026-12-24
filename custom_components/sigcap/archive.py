"""Local waveform storage. Call from an executor, serially per instrument."""

import errno
import heapq
import json
import math
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

RESERVE_BYTES = 2 * 1024**3
QUOTA_BYTES = 4 * 1024**3
_EVENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


@contextmanager
def _atomic(path: Path):
    """Publish only closed, complete files. Never follow a stale temporary link."""
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
        yield temp
        temp.flush()
        os.fsync(temp.fileno())
        temp.close()
        Path(temp.name).replace(path)


def _usage(root: Path) -> int:
    """Include orphan parts and unfinished writes in the device budget."""
    return sum(
        path.stat().st_size
        for folder in root.iterdir()
        if folder.is_dir(follow_symlinks=False)
        for path in folder.iterdir()
        if path.is_file(follow_symlinks=False)
    )


class Archive:
    """One capture directory containing SigCapCLI NPZ parts and a manifest."""

    def __init__(
        self, root: Path, event_id: str, metadata: dict, header: dict, osr: int
    ):
        if not _EVENT_ID.fullmatch(event_id):
            raise ValueError("Invalid capture ID")
        self.folder = root / event_id
        self._manifest = dict(metadata, event_id=event_id, parts=[], pairs=0)
        self._header = header
        self._osr = osr
        self._used = None
        self._manifest_size = 0

    def _part(self, raw: bytes) -> dict:
        pairs = np.frombuffer(raw, dtype="<u2").reshape(-1, 2)
        event = self._manifest
        start = event["start"] + event["pairs"] / event["rate"]
        path = self.folder / f"part-{len(event['parts']):05d}.npz"
        if path.exists():
            raise FileExistsError(path)
        meta = {
            "schema": 1,
            "start_time_s": start,
            "sample_rate_hz": event["rate"],
            "eff_osr": self._osr,
            "dropped_samples": 0,
            "gap_indices": [],
            "crc_verified": False,  # Stream CRC covers the header only.
            "source": "http",
            "header": self._header,
        }
        with _atomic(path) as output:
            np.savez(
                output,
                i_codes=pairs[:, 0],
                v_codes=pairs[:, 1],
                metadata_json=np.array(json.dumps(meta, allow_nan=False)),
            )
            size = output.tell()
            if self._used + size > QUOTA_BYTES:
                raise OSError(errno.ENOSPC, "SigCap device quota exceeded")
        self._used += size
        return {
            "file": path.name,
            "start": start,
            "pairs": len(pairs),
            "size_bytes": size,
        }

    def write(self, raw: bytes, updates: dict) -> dict:
        """Append complete little-endian I/V pairs, then publish the new manifest."""
        if len(raw) % 4:
            raise ValueError("Incomplete I/V pair")
        root = self.folder.parent
        if root.parent.is_symlink() or root.is_symlink() or self.folder.is_symlink():
            raise OSError("Refusing a symlinked SigCap capture directory")
        if self._used is None:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            used = _usage(root)
            self.folder.mkdir(mode=0o700)
            self._used = used

        event = self._manifest | updates
        if raw:
            # Leave room for NPZ headers and a final interruption marker, even
            # when the next part would exceed the storage budget.
            needed = len(raw) + 65536
            if self._used + needed > QUOTA_BYTES:
                raise OSError(errno.ENOSPC, "SigCap device quota exceeded")
            if (
                shutil.disk_usage(root).free
                < RESERVE_BYTES + needed + self._manifest_size
            ):
                raise OSError(errno.ENOSPC, "Low disk space for SigCap capture")
            part = self._part(raw)
            event["pairs"] = self._manifest["pairs"] + part["pairs"]
            event["parts"] = [*self._manifest["parts"], part]

        payload = json.dumps(event, allow_nan=False, indent=2).encode()
        total = self._used - self._manifest_size + len(payload)
        if total > QUOTA_BYTES:
            raise OSError(errno.ENOSPC, "SigCap device quota exceeded")
        with _atomic(self.folder / "event.json") as output:
            output.write(payload)
        self._used = total
        self._manifest_size = len(payload)
        self._manifest = event
        return event


def _summaries(root: Path):
    for folder in root.iterdir():
        if not _EVENT_ID.fullmatch(folder.name) or not folder.is_dir(
            follow_symlinks=False
        ):
            continue
        path = folder / "event.json"
        try:
            if not path.is_file(follow_symlinks=False) or path.stat().st_size > 1024**2:
                continue
            event = json.loads(path.read_bytes())
            if (
                not isinstance(event, dict)
                or event.get("event_id") != folder.name
                or not isinstance(event.get("parts"), list)
                or not isinstance(event.get("result"), str)
                or type(event.get("start")) not in (int, float)
                or not math.isfinite(event["start"])
            ):
                continue
            event["part_count"] = len(event.pop("parts"))
            yield event
        except OSError, ValueError, OverflowError, RecursionError:
            continue


def recent(root: Path, limit: int = 10) -> list[dict]:
    """Return newest manifests, omitting per-part data and unreadable captures."""
    if root.parent.is_symlink() or not root.is_dir(follow_symlinks=False):
        return []
    return heapq.nlargest(limit, _summaries(root), key=lambda event: event["start"])
