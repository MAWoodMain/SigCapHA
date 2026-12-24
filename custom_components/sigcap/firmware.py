"""Fetch a stable release and authenticate one SigCap OTA trial."""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass

import aiohttp
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .rules import local_host

REPOSITORY = "MAWoodMain/SigCapFW"
LATEST = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASES = f"https://github.com/{REPOSITORY}/releases"
MAX_IMAGE = 0x1D0000
PAIRED = "ota_paired"
KEY_FIELD = "ota_key"
FORGET = "ota_forget"
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,6})(?:\.(?:0|[1-9][0-9]{0,6})){2}")
HEX64 = re.compile("[0-9a-f]{64}")


class UpdateError(Exception):
    """A failed update that the operator can act on."""


def credentials(hass, entry_id):
    return Store(hass, 1, f"{DOMAIN}.ota.{entry_id}", private=True)


def version_tuple(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise UpdateError("Expected a stable three-part firmware version")
    return tuple(map(int, value.split(".")))


@dataclass(frozen=True)
class Release:
    version: str
    size: int
    digest: str
    notes: str

    @property
    def url(self):
        return f"{RELEASES}/tag/v{self.version}"

    @classmethod
    def parse(cls, data):
        tag = data["tag_name"]
        if data["draft"] or data["prerelease"] or not tag.startswith("v"):
            raise UpdateError("No stable SigCap release")
        version_tuple(tag[1:])
        assets = [a for a in data["assets"] if a["name"] == "sigcap.bin"]
        if len(assets) != 1:
            raise UpdateError("Expected exactly one SigCap application image")
        asset = assets[0]
        size = asset["size"]
        digest = asset.get("digest") or ""
        if not (
            type(size) is int
            and 288 <= size <= MAX_IMAGE
            and re.fullmatch("sha256:[0-9a-f]{64}", digest)
        ):
            raise UpdateError("Missing release checksum or invalid image size")
        return cls(tag[1:], size, digest[7:], (data.get("body") or "")[:12000])

    def verify(self, blob):
        if len(blob) != self.size or hashlib.sha256(blob).hexdigest() != self.digest:
            raise UpdateError("Release size or SHA-256 mismatch")
        # ESP32-S3 image header, first segment header and esp_app_desc_t.
        if (
            blob[0] != 0xE9
            or blob[12:14] != b"\x09\x00"
            or blob[32:36] != bytes.fromhex("3254cdab")
            or blob[80:112].split(b"\0")[0] != b"sigcap"
            or blob[48:80].split(b"\0")[0] != self.version.encode()
        ):
            raise UpdateError("Wrong application, chip or embedded version")
        return blob[176:208].hex()


async def bounded(response, limit):
    try:
        await response.content.readexactly(limit + 1)
    except asyncio.IncompleteReadError as exc:
        return exc.partial
    raise UpdateError("Response exceeds expected length")


async def github(session, url, limit):
    # GitHub serves binaries through a temporary HTTPS asset redirect.
    for _ in range(3):
        async with session.get(
            url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=45)
        ) as response:
            if response.status in (301, 302, 303, 307, 308):
                target = response.headers.get("Location", "")
                if not target.startswith(
                    (
                        "https://release-assets.githubusercontent.com/",
                        "https://objects.githubusercontent.com/",
                    )
                ):
                    raise UpdateError("Unexpected GitHub redirect")
                url = target
                continue
            if response.status != 200:
                raise UpdateError(f"GitHub returned HTTP {response.status}")
            return await bounded(response, limit)
    raise UpdateError("Too many GitHub redirects")


async def latest_release(session):
    try:
        return Release.parse(json.loads(await github(session, LATEST, 512 * 1024)))
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise UpdateError("Unexpected release metadata") from exc


async def application(session, release):
    url = f"{RELEASES}/download/v{release.version}/sigcap.bin"
    blob = await github(session, url, release.size)
    return blob, release.verify(blob)


class Instrument:
    """The credential never leaves the controller. No HTTP redirects or URL overrides."""

    def __init__(self, session, host, mac, key):
        if not host or not isinstance(key, str) or not HEX64.fullmatch(key):
            raise UpdateError("Pair this instrument over USB first")
        self.url = f"http://{local_host(host)}/api/ota"
        self.session = session
        self.mac = mac
        self.key = bytes.fromhex(key)

    def sign(self, data):
        return hmac.digest(self.key, data, "sha256").hex()

    async def status(self):
        nonce = secrets.token_hex(16)
        async with self.session.get(
            self.url,
            headers={"X-SigCap-Client": nonce},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=6),
        ) as response:
            if response.status != 200:
                raise UpdateError(
                    f"OTA status HTTP {response.status}. Check USB migration and pairing"
                )
            body = await bounded(response, 1024)
            proof = response.headers.get("X-SigCap-Proof", "")
            if not HEX64.fullmatch(proof) or not hmac.compare_digest(
                self.sign(f"status:{nonce}:".encode() + body), proof
            ):
                raise UpdateError("Device authentication failed. Check the pairing key")
        try:
            status = json.loads(body)
            if (
                status["mac"] != self.mac.lower()
                or status["slot"] not in ("ota_0", "ota_1")
                or not HEX64.fullmatch(status["image"])
                or not re.fullmatch("[0-9a-f]{32}", status["challenge"])
                or type(status["pending"]) is not bool
            ):
                raise UpdateError("Wrong device identity or OTA layout")
            version_tuple(status["version"])
            return status
        except (ValueError, TypeError, KeyError) as exc:
            raise UpdateError("Invalid OTA status response") from exc

    async def send(self, status, blob=None, progress=None):
        upload = blob is not None
        operation = "upload" if upload else "confirm"
        length = len(blob) if upload else 0
        digest = hashlib.sha256(blob).hexdigest() if upload else status["image"]
        signed = f"{operation}:{status['challenge']}:{length}:{digest}".encode()
        headers = {
            "X-SigCap-Auth": self.sign(signed),
            "Content-Length": str(length),
            "Content-Type": "application/octet-stream",
        }
        if upload:
            headers["X-SigCap-SHA256"] = digest

        async def chunks():
            for offset in range(0, length, 32768):
                yield blob[offset : offset + 32768]
                if progress:
                    progress(10 + int(65 * min(offset + 32768, length) / length))

        async with self.session.post(
            self.url + ("" if upload else "/confirm"),
            headers=headers,
            data=chunks() if upload else b"",
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=135 if upload else 6),
        ) as response:
            if response.status != (202 if upload else 200):
                raise UpdateError(
                    f"Device refused {operation} (HTTP {response.status})"
                )
            await bounded(response, 256)

    async def install(self, release, blob, progress):
        image = release.verify(blob)
        previous = await self.status()
        if previous["pending"] or version_tuple(previous["version"]) >= version_tuple(
            release.version
        ):
            raise UpdateError(
                "Trial pending or version already installed. Refresh before retrying"
            )
        try:
            await self.send(previous, blob, progress)
        except aiohttp.ClientConnectionError, TimeoutError:
            # A reboot can close the socket before the acceptance reply arrives.
            # Never resend the image after an ambiguous timeout.
            pass
        progress(80)
        try:
            async with asyncio.timeout(110):
                while True:
                    await asyncio.sleep(2)
                    try:
                        current = await self.status()
                        if current["slot"] == previous["slot"]:
                            continue
                        if (
                            current["version"] != release.version
                            or current["image"] != image
                        ):
                            raise UpdateError(
                                "Unexpected trial image. Withholding confirmation"
                            )
                        if current["pending"]:
                            progress(95)
                            await self.send(current)
                            continue
                        progress(100)
                        return current["version"]
                    except aiohttp.ClientConnectionError, TimeoutError:
                        continue
        except TimeoutError as exc:
            raise UpdateError(
                "Boot could not be confirmed. Allow rollback and check device status"
            ) from exc
