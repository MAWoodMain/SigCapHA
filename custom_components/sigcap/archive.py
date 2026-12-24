"""Local waveform storage. Call from an executor, serially per instrument."""

import heapq
import json
import math
import os
import re
from contextlib import contextmanager, suppress
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from .retention import ARCHIVE_LOCK, Limits, make_room

_DEFAULT_LIMITS = Limits()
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
        self._started = False

    def _part(self, raw: bytes) -> tuple[dict, bytes]:
        pairs = np.frombuffer(raw, dtype="<u2").reshape(-1, 2)
        event = self._manifest
        start = event["start"] + event["pairs"] / event["rate"]
        path = self.folder / f"part-{len(event['parts']):05d}.npz"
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
        # Serialise before eviction so a failed conversion cannot destroy history.
        output = BytesIO()
        np.savez(
            output,
            i_codes=pairs[:, 0],
            v_codes=pairs[:, 1],
            metadata_json=np.array(json.dumps(meta, allow_nan=False)),
        )
        return {
            "file": path.name,
            "start": start,
            "pairs": len(pairs),
            "size_bytes": output.tell(),
        }, output.getvalue()

    def write(
        self, raw: bytes, updates: dict, limits: Limits = _DEFAULT_LIMITS
    ) -> dict:
        """Publish a part and its manifest against one cross-device budget."""
        if len(raw) % 4:
            raise ValueError("Incomplete I/V pair")
        event = self._manifest | updates
        part_data = b""
        if raw:
            part, part_data = self._part(raw)
            event["pairs"] = self._manifest["pairs"] + part["pairs"]
            event["parts"] = [*self._manifest["parts"], part]
        payload = json.dumps(event, allow_nan=False, indent=2).encode()
        with ARCHIVE_LOCK:
            root = self.folder.parent
            if (
                root.parent.is_symlink()
                or root.is_symlink()
                or self.folder.is_symlink()
            ):
                raise OSError("Refusing a symlinked SigCap capture directory")
            if not self._started:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.folder.mkdir(mode=0o700)
            try:
                manifest = self.folder / "event.json"
                if manifest.is_symlink():
                    raise OSError("Refusing a symlinked SigCap manifest")
                previous = manifest.stat().st_size if self._started else 0
                if raw:
                    dest = self.folder / part["file"]
                    if dest.exists() or dest.is_symlink():
                        raise FileExistsError(dest)
                # Leave space to mark an interruption even if the next part fails.
                # Finalising a failed write must never cause additional evictions.
                if raw or not self._started or updates.get("result") != "interrupted":
                    temporary = (
                        len(payload)
                        + len(part_data)
                        + (1024 if event["result"] == "recording" else 0)
                    )
                    make_room(self.folder, limits, temporary - previous, temporary)
                if raw:
                    with _atomic(dest) as output:
                        output.write(part_data)
                try:
                    with _atomic(manifest) as output:
                        output.write(payload)
                except OSError:
                    if raw:
                        dest.unlink(missing_ok=True)
                    raise
            finally:
                if not self._started:
                    with suppress(OSError):
                        self.folder.rmdir()  # Only remove an empty failed first write.
            self._manifest = event
            self._started = True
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
