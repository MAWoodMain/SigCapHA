"""Call SigCap HA actions or download a closed event. Python 3.10+, stdlib only."""

import argparse
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the bearer token on the selected Home Assistant origin."""

    def redirect_request(self, *args):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "capture_status",
            "storage_status",
            "set_storage_limits",
            "arm_capture",
            "start_capture",
            "stop_capture",
            "list_captures",
            "disarm_capture",
            "download",
        ],
    )
    parser.add_argument("--entry", help="SigCap config_entry_id")
    parser.add_argument(
        "--rules",
        type=Path,
        help="Arm or storage parameters as JSON, excluding the entry",
    )
    parser.add_argument("--event", help="32-character event ID to download")
    parser.add_argument("--out", type=Path, default=Path("captures"))
    args = parser.parse_args()
    base = os.environ.get("HA_URL", "").rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    token = os.environ.get("HA_TOKEN")
    if (
        not token
        or not parsed.hostname
        or parsed.username is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        parser.error(
            "Set HA_URL to the Home Assistant origin and HA_TOKEN to an admin token"
        )
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        parser.error("Use verified HTTPS for a remote host")
    if args.action != "capture_status" and not args.entry:
        parser.error("--entry is required for this action")
    if bool(args.rules) != (args.action in ("arm_capture", "set_storage_limits")):
        parser.error(
            "Use --rules only and always with arm_capture or set_storage_limits"
        )
    if bool(args.event) != (args.action == "download"):
        parser.error("Use --event only and always with download")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(path, data=None):
        req = urllib.request.Request(
            base + path,
            data=json.dumps(data, allow_nan=False).encode()
            if data is not None
            else None,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        return opener.open(req, timeout=60)

    if args.action != "download":
        data = (
            json.loads(args.rules.read_text(encoding="utf-8-sig")) if args.rules else {}
        )
        if not isinstance(data, dict) or "config_entry_id" in data:
            parser.error("Rules must be a JSON object without config_entry_id")
        if args.entry:
            data["config_entry_id"] = args.entry
        with request(
            "/api/services/sigcap/" + args.action + "?return_response", data
        ) as response:
            return json.load(response)["service_response"]

    if not re.fullmatch(r"[0-9a-f]{32}", args.event) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", args.entry
    ):
        parser.error("Invalid entry or event ID")
    prefix = f"/api/sigcap/captures/{args.entry}/{args.event}/"
    with request(prefix + "event.json") as response:
        event = json.load(response)
    if (
        event["event_id"] != args.event
        or event["config_entry_id"] != args.entry
        or event["result"] not in ("complete", "limited", "interrupted")
    ):
        raise ValueError(
            "Event is still recording or its identity could not be verified"
        )
    folder = args.out / args.event
    folder.mkdir(parents=True, exist_ok=False)
    count = 0
    for i, part in enumerate(event["parts"]):
        name = f"part-{i:05d}.npz"
        if part["file"] != name:
            raise ValueError("Unexpected part name")
        with request(prefix + name) as response, (folder / name).open("xb") as dest:
            shutil.copyfileobj(response, dest)
            if dest.tell() != part["size_bytes"]:
                raise ValueError("Incomplete part")
        count += part["pairs"]
    if count != event["pairs"]:
        raise ValueError("Inconsistent sample count")
    # Write the local manifest last so consumers can recognise a complete download.
    (folder / "event.json").write_text(json.dumps(event, indent=2), encoding="utf-8")
    return {
        "folder": str(folder),
        "result": event["result"],
        "pairs": count,
        "full_lead": event["full_lead"],
    }


if __name__ == "__main__":
    try:
        print(json.dumps(main(), indent=2))
    except (OSError, ValueError, KeyError, TypeError) as err:
        print(json.dumps({"error": str(err)}), file=sys.stderr)
        sys.exit(1)
