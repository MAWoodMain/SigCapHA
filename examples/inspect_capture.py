"""Validate a downloaded SigCapHA event and optionally join its raw I,V pairs."""

import argparse
import json
import math
import sys
from contextlib import nullcontext
from pathlib import Path
from zipfile import BadZipFile

import numpy as np


def check_time(actual, expected):
    # Independent Unix time calculations can round differently at the last bit.
    if not math.isclose(actual, expected, abs_tol=1e-6, rel_tol=0):
        raise ValueError(f"Timeline mismatch at {actual}, expected {expected}")


def inspect_event(folder: Path, output: Path | None = None):
    """Read one part at a time. Only a successful return certifies the whole set."""
    event = json.loads((folder / "event.json").read_text(encoding="utf-8"))
    if event["schema"] != 1 or event["result"] not in (
        "complete",
        "limited",
        "interrupted",
    ):
        raise ValueError("Expected a closed SigCapHA schema 1 event")
    rate = event["rate"]
    if rate not in (20000, 40000, 80000) or not event["parts"]:
        raise ValueError("Invalid rate or empty recording")

    count = 0
    header = None
    with output.open("xb") if output else nullcontext() as dest:
        for index, part in enumerate(event["parts"]):
            name = f"part-{index:05d}.npz"
            path = folder / name
            if part["file"] != name or path.stat().st_size != part["size_bytes"]:
                raise ValueError(f"Unexpected part name or size at {name}")
            with np.load(path, allow_pickle=False) as pack:
                i_codes, v_codes = pack["i_codes"], pack["v_codes"]
                meta = json.loads(pack["metadata_json"].item())
            if any(
                a.dtype != "<u2" or a.ndim != 1 or not a.size or a.size != part["pairs"]
                for a in (i_codes, v_codes)
            ):
                raise ValueError(f"Invalid raw channels in {name}")
            if (
                meta["schema"] != 1
                or meta["sample_rate_hz"] != rate
                or meta["dropped_samples"]
                or meta["gap_indices"]
            ):
                raise ValueError(f"Unexpected format, rate or discontinuity in {name}")
            if index == 0:
                header = meta["header"]
            if (
                meta["header"] != header
                or header["achieved_rate_hz"] != rate
                or header["cal_valid"] != event["calibrated"]
            ):
                raise ValueError(f"Inconsistent stream header in {name}")
            expected = event["start"] + count / rate
            check_time(part["start"], expected)
            check_time(meta["start_time_s"], expected)
            if dest is not None:
                np.column_stack((i_codes, v_codes)).astype("<u2", copy=False).tofile(
                    dest
                )
            count += i_codes.size
        if count != event["pairs"]:
            raise ValueError("Manifest pair total does not match")
        check_time(event["end"], event["start"] + count / rate)
        if dest is not None and dest.tell() != 4 * count:
            raise ValueError("Incomplete output")
    return {
        "event_id": event["event_id"],
        "result": event["result"],
        "pairs": count,
        "rate": rate,
        "duration_s": count / rate,
        "parts": len(event["parts"]),
        "full_lead": event["full_lead"],
        "calibrated": event["calibrated"],
        "utc_uncertain": event["utc_uncertain"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "folder", type=Path, help="Local directory containing event.json"
    )
    parser.add_argument(
        "--raw",
        type=Path,
        help="New output file, interleaved little-endian uint16 I,V. Ignore partial output on error.",
    )
    args = parser.parse_args()
    try:
        print(json.dumps(inspect_event(args.folder, args.raw)))
    except (OSError, ValueError, KeyError, TypeError, BadZipFile, EOFError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
