"""A single continuous stream per armed entry. No samples enter HA's state machine."""

import asyncio
import logging
import math
from collections import deque
from contextlib import aclosing, suppress
from pathlib import Path
from uuid import uuid4

from aiohttp import ClientError
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .archive import Archive, recent
from .rules import ENTRY, FPS, HOST, Condition
from .storage import KEY
from .waveform import frames

_LOGGER = logging.getLogger(__name__)
EVENT = "sigcap_capture"
PART_FRAMES = 30 * FPS


class StorageError(Exception):
    """Stop instead of repeatedly retrying a full or unwritable disk."""


class Recorder:
    """Own the stream, control requests and capture history for one device."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.mac = entry.unique_id
        self.settings = hass.data[KEY]
        self.root = Path(hass.config.path("sigcap_captures", self.mac))
        self.host = entry.options.get(HOST)
        self.task = None
        self.stop = asyncio.Event()
        self.config = None
        self.phase = "disarmed"
        self.updating = False
        self.last = None
        self.error = None
        self.pending = None
        self.active_id = None
        self.interruptions = 0
        self.buffer_seconds = 0
        self.peak_lag = self.clock_shift = 0.0
        self.listeners = set()

    def status(self):
        return {
            ENTRY: self.entry.entry_id,
            "mac": self.mac,
            "configured": bool(self.host),
            "firmware_updating": self.updating,
            "storage_limits": self.settings.values(self.mac),
            "state": self.phase,
            "config": self.config,
            "pending": self.pending,
            "event_id": self.active_id,
            "last_capture": self.last,
            "buffer_seconds": self.buffer_seconds,
            "interruptions": self.interruptions,
            "error": self.error,
            "peak_delivery_lag_s": round(self.peak_lag, 4),
            "peak_clock_shift_s": round(self.clock_shift, 4),
        }

    def _publish(self, phase, **details):
        self.phase = phase
        for listener in tuple(self.listeners):
            listener()
        self.hass.bus.async_fire(
            EVENT,
            {
                ENTRY: self.entry.entry_id,
                "mac": self.mac,
                "state": phase,
                "event_id": self.active_id,
                **details,
            },
        )

    def link(self, event_id):
        return f"/api/sigcap/captures/{self.entry.entry_id}/{event_id}/event.json"

    async def captures(self, limit):
        summaries = await self.hass.async_add_executor_job(recent, self.root, limit)
        for item in summaries:
            item["manifest_url"] = self.link(item["event_id"])
        return summaries

    def arm(self, config):
        if self.updating:
            raise ServiceValidationError("Firmware installation is in progress")
        if not self.host:
            raise ServiceValidationError(
                "Set the capture IPv4 address in the SigCap integration options first"
            )
        if self.task and not self.task.done():
            if config == self.config and not self.stop.is_set():
                return
            raise ServiceValidationError("Disarm before changing the capture rules")
        self.config = config
        self.start_rule = Condition.from_config(config, "start")
        self.end_rule = Condition.from_config(config, "end")
        self.pre = math.ceil(config["pre_seconds"] * FPS)
        self.start_frames = max(1, math.ceil(self.start_rule.hold * FPS))
        self.end_frames = max(1, math.ceil(self.end_rule.hold * FPS))
        self.post = math.ceil(config["post_seconds"] * FPS)
        self.limit = math.ceil(config["max_seconds"] * FPS)
        self.interruptions = 0
        self.error = None
        self._reset_stream()
        self.stop.clear()
        self._publish("connecting")
        self.task = self.entry.async_create_background_task(
            self.hass, self._run(), f"SigCap waveform {self.mac}", eager_start=False
        )

    def request(self, command):
        if self.pending == command:
            return
        if (
            self.stop.is_set()
            or self.pending
            or (command == "start" and self.active_id is not None)
            or self.phase
            not in (
                ("priming", "armed", "waiting_clear")
                if command == "start"
                else ("recording", "post_trigger")
            )
        ):
            raise ServiceValidationError(f"Cannot {command} while {self.phase}")
        self.pending = command

    async def disarm(self):
        self.stop.set()
        if self.task and not self.task.done():
            await asyncio.shield(self.task)
        if self.phase != "disarmed":
            self._publish("disarmed")

    async def _run(self):
        failures = memory_errors = 0
        try:
            while not self.stop.is_set():
                try:
                    await self._stream()
                except (ValueError, OSError, ClientError) as exc:
                    self.interruptions += 1
                    self.error = (str(exc) or type(exc).__name__)[:250]
                    if self.count >= FPS * 60:
                        failures = memory_errors = 0
                    failures += 1
                    memory_errors = (
                        memory_errors + 1 if "ESP_ERR_NO_MEM" in self.error else 0
                    )
                    await self._finish("interrupted", self.error)
                    self.history.clear()
                    self.buffer_seconds = 0
                    self.pending = None
                    if memory_errors >= 3:
                        self.error = (
                            "Three consecutive allocation failures (ESP_ERR_NO_MEM)"
                        )
                        break
                    delay = min(300, 15 * 2 ** min(5, failures - 1))
                    self._publish("retrying", reason=self.error, retry_seconds=delay)
                    await self._wait_for_retry(delay)
                    if not self.stop.is_set():
                        self._reset_stream()
                        self._publish("connecting")
        except StorageError as exc:
            self.error = str(exc)
            _LOGGER.error("SigCap %s capture stopped: %s", self.mac, self.error)
        except Exception as exc:
            self.error = type(exc).__name__
            _LOGGER.exception("Unexpected SigCap capture failure")
        finally:
            try:
                await self._finish(
                    "interrupted",
                    "disarmed" if self.stop.is_set() else self.error or "shutdown",
                )
            except StorageError as exc:
                self.error = str(exc)
            self.history.clear()
            self.buffer_seconds = 0
            self.pending = None
            self._publish(
                "disarmed" if self.stop.is_set() else "error", reason=self.error
            )

    async def _wait_for_retry(self, delay):
        with suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), timeout=delay)

    def _reset_stream(self):
        self.count = self.high = self.low = 0
        self.peak_lag = self.clock_shift = 0.0
        self.history = deque(maxlen=self.pre + self.start_frames)
        self.buffer_seconds = 0
        self.archive = None
        self.part = []
        self.blocked = False
        self.tail = None

    async def _reader(self, queue):
        """Read independently of disk writes and snapshot HA states on receipt."""
        stream = frames(
            async_get_clientsession(self.hass), self.host, self.mac, self.config["rate"]
        )
        try:
            async with aclosing(stream):
                async for frame in stream:
                    start = self.start_rule.matches(self.hass, frame)
                    end = self.end_rule.matches(self.hass, frame)
                    await queue.put((frame, start, end))
            raise ValueError("Stream ended")
        except Exception as exc:  # noqa: BLE001 - pass the reader exception to the owning task
            await queue.put(exc)

    async def _stream(self):
        queue = asyncio.Queue(maxsize=FPS * 5)
        reader = asyncio.create_task(self._reader(queue))
        try:
            while not self.stop.is_set():
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.5)
                except TimeoutError:
                    if reader.done():
                        raise ValueError("Stream stopped")
                    continue
                if isinstance(item, Exception):
                    raise item
                await self._feed(*item)
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader

    def _idle(self):
        phase = (
            "waiting_clear"
            if self.blocked
            else "armed"
            if self.count >= self.pre
            else "priming"
        )
        if phase != self.phase:
            self._publish(phase)

    async def _feed(self, frame, start, end):
        if not self.count:
            self.origin = frame.wall - 1 / FPS
            self.monotonic = frame.mono - 1 / FPS
            self.error = None
        self.count += 1
        self.history.append(frame.raw)
        self.buffer_seconds = min(self.count, self.pre) / FPS
        elapsed = frame.mono - self.monotonic
        self.peak_lag = max(self.peak_lag, elapsed - self.count / FPS)
        self.clock_shift = max(
            self.clock_shift, abs(frame.wall - self.origin - elapsed)
        )
        if self.archive is None:
            if start is False:
                self.blocked = False
            self.high = self.high + 1 if start and not self.blocked else 0
            if self.pending == "start" or self.high >= self.start_frames:
                await self._begin(frame)
            else:
                self._idle()
            return

        self.part.append(frame.raw)
        self.low = self.low + 1 if end else 0
        if self.pending == "stop":
            self.pending = None
            await self._finish("complete", "manual")
        elif self.count - self.onset >= self.limit:
            await self._finish("limited", "max_seconds")
        elif self.tail is not None:
            if self.count >= self.tail:
                await self._finish("complete", "condition")
        elif self.low >= self.end_frames:
            if self.post:
                self.tail = self.count + self.post
                self._publish("post_trigger")
            else:
                await self._finish("complete", "condition")
        if self.archive and len(self.part) >= PART_FRAMES:
            await self._write("recording")
        if self.archive is None:
            self.blocked = start is not False and self.start_rule.source != "manual"
            self._idle()

    async def _begin(self, frame):
        manual = self.pending == "start"
        self.pending = None
        held = 1 if manual else self.start_frames
        self.onset = self.count - held
        self.first = max(0, self.onset - self.pre)
        self.part = list(self.history)[-(self.count - self.first) :]
        self.high = self.low = 0
        self.tail = None
        self.saved_part = False
        self.active_id = uuid4().hex
        metadata = {
            "schema": 1,
            ENTRY: self.entry.entry_id,
            "mac": self.mac,
            "config": self.config,
            "start": self.origin + self.first / FPS,
            "onset": self.origin + self.onset / FPS,
            "trigger": "manual" if manual else self.start_rule.source,
            "trigger_seq": frame.seq,
            "trigger_received": frame.wall,
            "lead_seconds": (self.onset - self.first) / FPS,
            "full_lead": self.onset >= self.pre,
            "rate": self.config["rate"],
            "calibrated": frame.header["cal_valid"],
            "timing": "UTC estimated from first frame receipt and sample count",
        }
        self.archive = Archive(
            self.root, self.active_id, metadata, frame.header, frame.osr
        )
        await self._write("recording")
        self._publish(
            "recording",
            full_lead=metadata["full_lead"],
            manifest_url=self.link(self.active_id),
        )

    async def _write(self, result, reason=None):
        updates = {
            "result": result,
            "reason": reason,
            "end": self.origin + self.count / FPS,
            "peak_delivery_lag_s": self.peak_lag,
            "peak_clock_shift_s": self.clock_shift,
            "utc_uncertain": max(self.peak_lag, self.clock_shift) > 2,
        }
        raw = b"".join(self.part)
        self.part.clear()
        try:
            write = self.hass.async_add_executor_job(
                self.archive.write, raw, updates, self.settings.limits(self.mac)
            )
            try:
                result = await asyncio.shield(write)
            except asyncio.CancelledError:
                # Never finalise a manifest while its previous part is still writing.
                await write
                raise
            self.saved_part = True
            return result
        except OSError as err:
            self.error = f"Capture storage failed: {err.strerror or type(err).__name__}"
            if self.saved_part:
                # Keep the end time of the last successfully published part.
                with suppress(OSError):
                    await self.hass.async_add_executor_job(
                        self.archive.write,
                        b"",
                        {"result": "interrupted", "reason": "storage_error"},
                        self.settings.limits(self.mac),
                    )
            self.archive = None
            self.active_id = None
            raise StorageError(self.error) from err

    async def _finish(self, result, reason):
        if self.archive is None:
            return
        event = await self._write(result, reason)
        self.last = {
            k: event[k]
            for k in (
                "event_id",
                "start",
                "end",
                "pairs",
                "result",
                "reason",
                "full_lead",
                "utc_uncertain",
            )
        }
        self.last["manifest_url"] = self.link(self.active_id)
        self.archive = None
        self.active_id = None
        self._publish("finished", **self.last)
