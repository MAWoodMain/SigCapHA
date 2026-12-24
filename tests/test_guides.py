"""Test the published instructions against the real schemas and archive writer."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from custom_components.sigcap import retention
from custom_components.sigcap.archive import Archive
from custom_components.sigcap.services import ACTIONS
from examples.inspect_capture import inspect_event

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "sigcap"


def blocks(filename, language):
    guide = (ROOT / filename).read_text(encoding="utf-8")
    return re.findall(rf"^```{language}\n(.*?)^```", guide, re.MULTILINE | re.DOTALL)


def test_guide_actions():
    guide = (ROOT / "CAPTURES.md").read_text(encoding="utf-8")
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text(encoding="utf-8"))
    assert set(services) == set(ACTIONS)
    assert all(f"| `{name}` |" in guide for name in ACTIONS)
    examples = {}
    for block in blocks("CAPTURES.md", "yaml"):
        item = yaml.safe_load(block)
        action = item["actions"][0] if "actions" in item else item
        domain, name = action["action"].split(".")
        assert domain == "sigcap"
        values = ACTIONS[name](action["data"])
        values.pop("config_entry_id")
        examples[values.get("start_source", name)] = values
    assert set(examples) == {"manual", "power", "entity", "set_storage_limits"}
    for filename, key in [
        ("heating", "power"),
        ("manual", "manual"),
        ("storage", None),
    ]:
        data = json.loads((ROOT / "examples" / f"{filename}.json").read_text())
        name = "arm_capture" if key else "set_storage_limits"
        values = ACTIONS[name]({"config_entry_id": "ENTRY_ID", **data})
        values.pop("config_entry_id")
        if key:
            assert examples[key] == values
    for doc in ("AGENT-API.md", "ANALYSIS.md"):
        for sample in blocks(doc, "json"):
            json.loads(sample)


def test_local_documentation_links():
    for path in ROOT.glob("*.md"):
        for url in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf-8")):
            if "://" in url:
                continue
            filename, _, anchor = url.partition("#")
            linked = ROOT / filename if filename else path
            assert linked.is_file(), url
            if anchor:
                headings = re.findall(
                    r"^#+ (.+)$", linked.read_text(encoding="utf-8"), re.MULTILINE
                )
                assert anchor in {h.lower().replace(" ", "-") for h in headings}, url


@pytest.fixture
def event(tmp_path, monkeypatch):
    monkeypatch.setattr(
        retention.shutil, "disk_usage", lambda _: SimpleNamespace(free=10 * 1024**3)
    )
    header = {"achieved_rate_hz": 20000, "cal_valid": True}
    writer = Archive(
        tmp_path / "00112233ABCD",
        "a" * 32,
        {
            "schema": 1,
            "start": 1700000000.0,
            "rate": 20000,
            "result": "recording",
            "calibrated": True,
            "full_lead": False,
            "utc_uncertain": False,
        },
        header,
        18,
    )
    writer.write(bytes.fromhex("0102ffff00800304"), {})
    writer.write(
        bytes.fromhex("ff000100"),
        {"result": "complete", "end": 1700000000.0 + 3 / 20000},
    )
    return writer.folder


def test_reconstruction(event, tmp_path):
    out = tmp_path / "joined.bin"
    result = inspect_event(event, out)
    assert result["pairs"] == 3 and not result["full_lead"]
    assert out.read_bytes() == bytes.fromhex("0102ffff00800304ff000100")
    with pytest.raises(FileExistsError):
        inspect_event(event, out)


@pytest.mark.parametrize(
    "damage", ["time", "part", "length", "pairs", "recording", "gap", "channel"]
)
def test_invalid_recording(event, damage):
    manifest = event / "event.json"
    data = json.loads(manifest.read_text())
    last = data["parts"][-1]
    if damage == "time":
        last["start"] += 1 / 20000
    elif damage == "part":
        last["file"] = "../other.npz"
    elif damage == "length":
        last["size_bytes"] += 1
    elif damage == "pairs":
        data["pairs"] += 1
    elif damage == "recording":
        data["result"] = "recording"
    else:
        path = event / last["file"]
        with np.load(path, allow_pickle=False) as pack:
            fields = dict(pack)
        if damage == "gap":
            meta = json.loads(fields["metadata_json"].item())
            meta["gap_indices"] = [0]
            fields["metadata_json"] = np.array(json.dumps(meta))
        else:
            fields["i_codes"] = fields["i_codes"].astype(np.float64)
        np.savez(path, **fields)
        last["size_bytes"] = path.stat().st_size
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        inspect_event(event)
