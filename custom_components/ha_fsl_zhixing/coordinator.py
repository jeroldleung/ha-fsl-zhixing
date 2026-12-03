"""Data coordinator for the local-first FSL integration."""

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
import json
import logging
import re
import time
from typing import Any

import aiohttp

from homeassistant.components.light import ColorMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .catalog import (
    FSLGatewayInfo,
    FSLLightDevice,
    FSLLightState,
    FSLScene,
    decode_light_state,
    parse_gateway_device,
    parse_light_device,
    parse_scene,
)
from .const import (
    CONF_CLIENT_MAC,
    CONF_FADE_TRANSITION,
    CONF_FILTER_IGNORED,
    CONF_GATEWAY_MAC,
    CONF_POLL_INTERVAL,
    CONF_USE_SCENE_ALL_ON_OFF,
    DEFAULT_CLIENT_MAC,
    DEFAULT_FADE_TRANSITION,
    DEFAULT_FILTER_IGNORED,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_UDP_PORT,
    DEFAULT_USE_SCENE_ALL_ON_OFF,
    DOMAIN,
    MANIFEST_FETCH_MAX_RETRIES,
    MANIFEST_FETCH_RETRY_DELAY,
    MANIFEST_HTTP_CONNECT_TIMEOUT,
    MANIFEST_HTTP_READ_TIMEOUT,
    MANIFEST_HTTP_TIMEOUT,
    POLL_CHUNK_COOLDOWN,
    POLL_FAST_DELAY_MAX,
    POLL_FAST_MAX_DEVICES,
    POLL_ROUND1_WAIT,
    POLL_ROUND2_WAIT,
    POLL_SINGLE_DELAY_MAX,
    POLL_SWEEP_DELAY_MAX,
    SCENE_KIND_ALL_OFF,
    SCENE_KIND_ALL_ON,
    SCENE_STATUS_POLL_DELAY,
)
from .transport import (
    FSLTransportError,
    FSLUdpClient,
    build_status_trigger_payloads,
    redact_url,
)

_LOGGER = logging.getLogger(__name__)
_SENSITIVE_QUERY_RE = re.compile(r"(authcode=)[^&\s,'\"]+", re.IGNORECASE)


def _format_error(err: Exception | None) -> str:
    """Format an exception with its class name so empty messages remain visible."""
    if err is None:
        return "unknown error"
    detail = _SENSITIVE_QUERY_RE.sub(r"\1<redacted>", str(err).strip())
    return f"{type(err).__name__}: {detail}" if detail else type(err).__name__


def _decode_b64_json(encoded: str) -> Any:
    """Base64-decode a UTF-8 JSON string from the gateway family manifest."""
    raw = base64.b64decode(encoded).decode("utf-8")
    return json.loads(raw)


def _merge_light_state(
    prev: FSLLightState | None, incoming: FSLLightState
) -> FSLLightState:
    """Merge an incoming state snapshot with cached attributes."""
    if prev is None:
        return incoming
    return FSLLightState(
        is_on=incoming.is_on,
        brightness_ha=(
            incoming.brightness_ha
            if incoming.brightness_ha is not None
            else prev.brightness_ha
        ),
        color_temp_kelvin=(
            incoming.color_temp_kelvin
            if incoming.color_temp_kelvin is not None
            else prev.color_temp_kelvin
        ),
        rgb_color=(
            incoming.rgb_color if incoming.rgb_color is not None else prev.rgb_color
        ),
        color_mode=(
            incoming.color_mode if incoming.color_mode is not None else prev.color_mode
        ),
    )


@dataclass(slots=True)
class _PowerBatchItem:
    """Single pending light power request awaiting batch scene coalescing."""

    short_addr: int
    payload: bytes
    future: asyncio.Future[None]


class FSLDataUpdateCoordinator(DataUpdateCoordinator[dict[int, FSLLightDevice]]):
    """Coordinate local UDP transport, manifest/scene sync, and Type 15/17 states."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        session: aiohttp.ClientSession,
    ) -> None:
        """Initialize the FSL local coordinator."""
        poll_interval = int(
            config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=(
                timedelta(seconds=poll_interval) if poll_interval > 0 else None
            ),
        )
        self._entry = config_entry
        self._session = session
        self.host: str = config_entry.data[CONF_HOST]
        self.port: int = int(config_entry.data.get(CONF_PORT, DEFAULT_UDP_PORT))
        self.client_mac: str = config_entry.data.get(CONF_CLIENT_MAC, DEFAULT_CLIENT_MAC)
        self.gateway_mac: str = config_entry.data.get(CONF_GATEWAY_MAC, "")

        self.fade_transition: bool = bool(
            config_entry.options.get(CONF_FADE_TRANSITION, DEFAULT_FADE_TRANSITION)
        )
        self.filter_ignored: bool = bool(
            config_entry.options.get(CONF_FILTER_IGNORED, DEFAULT_FILTER_IGNORED)
        )
        self.use_scene_all_on_off: bool = bool(
            config_entry.options.get(
                CONF_USE_SCENE_ALL_ON_OFF, DEFAULT_USE_SCENE_ALL_ON_OFF
            )
        )
        self.poll_interval: int = poll_interval

        self.data: dict[int, FSLLightDevice] = {}
        self.states: dict[int, FSLLightState] = {}
        self.scenes: dict[int, FSLScene] = {}
        self._all_on_scenes: dict[int, FSLScene] = {}
        self._all_off_scenes: dict[int, FSLScene] = {}
        self.gateway = FSLGatewayInfo(
            mac=self.gateway_mac,
            ip=self.host,
            port=self.port,
        )
        self._gateway_available = True
        self._poll_lock = asyncio.Lock()
        self._recovery_task: asyncio.Task[None] | None = None
        self._poll_followup_task: asyncio.Task[None] | None = None
        self._scene_poll_task: asyncio.Task[None] | None = None
        self._power_batches: dict[tuple[str, bool], list[_PowerBatchItem]] = {}
        self._power_batch_tasks: set[asyncio.Task[None]] = set()
        self._active_poll_responded: set[int] | None = None
        self._active_poll_event: asyncio.Event | None = None

        self.client = FSLUdpClient(
            hass.loop,
            self.host,
            self.port,
            self.client_mac,
            on_telemetry=self._handle_telemetry,
            on_availability_changed=self._handle_availability_changed,
        )

    @property
    def gateway_available(self) -> bool:
        """Return whether the gateway keep-alive session is currently reachable."""
        return self._gateway_available

    async def async_start(self) -> None:
        """Connect to the gateway, synchronize manifest, and run initial poll."""
        try:
            await self.client.async_connect()
            try:
                await self.client.async_probe()
            except FSLTransportError as err:
                _LOGGER.debug(
                    "Unicast Type 1 probe failed during startup for %s:%s (%s); continuing with Type 3 heartbeat",
                    self.host,
                    self.port,
                    err,
                )
            mac = await self.client.async_heartbeat()
        except FSLTransportError as err:
            await self.client.async_close()
            raise ConfigEntryNotReady(
                f"Unable to reach FSL gateway at {self.host}:{self.port}: {err}"
            ) from err

        if mac and not self.gateway_mac:
            self.gateway_mac = mac
            self.gateway.mac = mac

        self.client.start_heartbeat()

        try:
            await self.async_sync_manifest()
        except FSLTransportError as err:
            await self.client.async_close()
            raise ConfigEntryNotReady(
                f"Failed to download FSL device manifest: {err}"
            ) from err

        try:
            await self.async_poll_device_statuses(schedule_retry=True)
        except FSLTransportError as err:
            _LOGGER.warning("Initial Type 17 status poll failed: %s", err)

    async def async_shutdown(self) -> None:
        """Cancel background tasks and close the UDP client."""
        for key, items in list(self._power_batches.items()):
            self._power_batches.pop(key, None)
            for item in items:
                if not item.future.done():
                    item.future.cancel()
        for batch_task in list(self._power_batch_tasks):
            batch_task.cancel()
            with suppress(asyncio.CancelledError):
                await batch_task
        self._power_batch_tasks.clear()

        for task_attr in ("_recovery_task", "_poll_followup_task", "_scene_poll_task"):
            task: asyncio.Task[None] | None = getattr(self, task_attr)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                setattr(self, task_attr, None)
        await self.client.async_close()
        await super().async_shutdown()

    async def _async_update_data(self) -> dict[int, FSLLightDevice]:
        """Run periodic Type 17 status polling when enabled in options."""
        if not self._gateway_available:
            raise UpdateFailed("FSL gateway heartbeat timed out")
        try:
            await self.async_poll_device_statuses(schedule_retry=True)
        except FSLTransportError as err:
            raise UpdateFailed(f"Failed to poll FSL devices: {err}") from err
        return self.data

    async def _async_download_manifest_url(self, url: str) -> Any:
        """Download and parse JSON from a Type 6 URL, retrying without SSL verify on cert error."""
        headers = {"Connection": "close"}
        timeout = aiohttp.ClientTimeout(
            total=MANIFEST_HTTP_TIMEOUT,
            sock_connect=MANIFEST_HTTP_CONNECT_TIMEOUT,
            sock_read=MANIFEST_HTTP_READ_TIMEOUT,
        )
        try:
            async with self._session.get(
                url,
                headers=headers,
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                return await response.json(content_type=None)
        except aiohttp.ClientSSLError as err:
            _LOGGER.debug(
                "TLS verification failed for Type 6 manifest URL %s (%s); "
                "retrying without SSL verification",
                redact_url(url),
                _format_error(err),
            )
            async with self._session.get(
                url,
                headers=headers,
                ssl=False,
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                return await response.json(content_type=None)

    async def _async_fetch_manifest_json(self) -> dict[str, Any]:
        """Request a single-use Type 6 URL and download its JSON, retrying up to 3x."""
        last_err: Exception | None = None
        for attempt in range(1, MANIFEST_FETCH_MAX_RETRIES + 1):
            if attempt > 1:
                await asyncio.sleep(MANIFEST_FETCH_RETRY_DELAY)
            url: str | None = None
            try:
                url = await self.client.async_get_device_url()
                _LOGGER.debug(
                    "Type 5/6 manifest fetch attempt %d/%d downloading %s",
                    attempt,
                    MANIFEST_FETCH_MAX_RETRIES,
                    redact_url(url),
                )
                payload = await self._async_download_manifest_url(url)
            except (
                FSLTransportError,
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
            ) as err:
                last_err = err
                _LOGGER.debug(
                    "Type 5/6 manifest fetch attempt %d/%d failed (url=%s): %s",
                    attempt,
                    MANIFEST_FETCH_MAX_RETRIES,
                    redact_url(url) if url else "<none>",
                    _format_error(err),
                )
                continue

            if isinstance(payload, dict) and payload.get("status", 0) == 0:
                return payload
            status_val = (
                payload.get("status")
                if isinstance(payload, dict)
                else type(payload).__name__
            )
            last_err = FSLTransportError(
                f"Gateway returned invalid manifest payload (status={status_val})"
            )
            _LOGGER.debug(
                "Type 5/6 manifest fetch attempt %d/%d failed (url=%s): %s",
                attempt,
                MANIFEST_FETCH_MAX_RETRIES,
                redact_url(url),
                _format_error(last_err),
            )

        raise FSLTransportError(
            f"Exhausted {MANIFEST_FETCH_MAX_RETRIES} attempts fetching manifest: "
            f"{_format_error(last_err)}"
        ) from last_err

    async def async_sync_manifest(self) -> dict[int, FSLLightDevice]:
        """Fetch Type 5/6 manifest, sync areas & gateway, and update light inventory."""
        manifest = await self._async_fetch_manifest_json()

        tags: dict[str, str] = {}
        data_entries = manifest.get("data")
        if isinstance(data_entries, list):
            for family in data_entries:
                if not isinstance(family, dict):
                    continue
                for item in family.get("dataList") or []:
                    if isinstance(item, dict) and isinstance(item.get("mtag"), str):
                        if isinstance(item.get("data"), str):
                            tags[item["mtag"]] = item["data"]

        raw_devlist: list[dict[str, Any]] = []
        if "devlist" in tags:
            try:
                decoded_devs = _decode_b64_json(tags["devlist"])
            except (ValueError, UnicodeDecodeError) as err:
                raise FSLTransportError(f"Invalid devlist encoding: {err}") from err
            if isinstance(decoded_devs, list):
                raw_devlist = [d for d in decoded_devs if isinstance(d, dict)]

        family_info: dict[str, Any] = {}
        if "familyInfo" in tags:
            try:
                decoded_family = _decode_b64_json(tags["familyInfo"])
            except (ValueError, UnicodeDecodeError) as err:
                raise FSLTransportError(f"Invalid familyInfo encoding: {err}") from err
            if isinstance(decoded_family, dict):
                family_info = decoded_family

        raw_scenelist: list[dict[str, Any]] = []
        if "scenelist" in tags:
            try:
                decoded_scenes = _decode_b64_json(tags["scenelist"])
            except (ValueError, UnicodeDecodeError) as err:
                raise FSLTransportError(f"Invalid scenelist encoding: {err}") from err
            if isinstance(decoded_scenes, list):
                raw_scenelist = [s for s in decoded_scenes if isinstance(s, dict)]

        room_map = self._sync_areas(family_info)

        gateway_mac = self.gateway_mac or self.client.gateway_mac or ""
        self.gateway = parse_gateway_device(
            raw_devlist,
            gateway_mac=gateway_mac,
            host=self.host,
            port=self.port,
        )
        self._register_gateway_device()

        devices: dict[int, FSLLightDevice] = {}
        for raw_dev in raw_devlist:
            light = parse_light_device(
                raw_dev, room_map, filter_ignored=self.filter_ignored
            )
            if light is not None:
                devices[light.short_addr] = light

        scenes: dict[int, FSLScene] = {}
        area_reg = ar.async_get(self.hass)
        for raw_scene in raw_scenelist:
            scene = parse_scene(
                raw_scene, room_map, filter_ignored=self.filter_ignored
            )
            if scene is not None:
                scenes[scene.scene_id] = scene
                if scene.room_id != 0 and scene.room_name:
                    area_reg.async_get_or_create(scene.room_name)

        self.scenes = scenes
        self._rebuild_power_scene_index()

        self.states = {
            short_addr: state
            for short_addr, state in self.states.items()
            if short_addr in devices
        }
        self.async_set_updated_data(devices)
        return devices

    def _rebuild_power_scene_index(self) -> None:
        """Index room-scoped and Whole House ALL ON / ALL OFF scenes by room_id."""
        all_on: dict[int, FSLScene] = {}
        all_off: dict[int, FSLScene] = {}

        def _priority(scene: FSLScene) -> tuple[int, int]:
            img = scene.image.lower().replace("-", "_")
            has_icon = "all_on" in img or "allon" in img or "all_off" in img or "alloff" in img
            return (0 if has_icon else 1, scene.scene_id)

        for scene in sorted(self.scenes.values(), key=_priority):
            if scene.kind == SCENE_KIND_ALL_ON and scene.room_id not in all_on:
                all_on[scene.room_id] = scene
            elif scene.kind == SCENE_KIND_ALL_OFF and scene.room_id not in all_off:
                all_off[scene.room_id] = scene

        self._all_on_scenes = all_on
        self._all_off_scenes = all_off

    def _sync_areas(self, family_info: dict[str, Any]) -> dict[int, str]:
        """Synchronize FSL rooms to Home Assistant Areas and return id->name map."""
        room_map: dict[int, str] = {}
        area_reg = ar.async_get(self.hass)
        for room in family_info.get("roomlist") or []:
            if not isinstance(room, dict):
                continue
            room_id = room.get("roomId")
            room_name = str(room.get("roomName") or "").strip()
            if isinstance(room_id, int) and room_name:
                room_map[room_id] = room_name
                if room_id != 0:
                    area_reg.async_get_or_create(room_name)
        return room_map

    def _register_gateway_device(self) -> None:
        """Register the parent FSL gateway in the Home Assistant Device Registry."""
        if not self.gateway.mac:
            return
        dev_reg = dr.async_get(self.hass)
        dev_reg.async_get_or_create(
            config_entry_id=self._entry.entry_id,
            identifiers={(DOMAIN, self.gateway.mac)},
            connections={(dr.CONNECTION_NETWORK_MAC, self.gateway.mac)},
            manufacturer="FSL",
            model=self.gateway.model,
            name=self.gateway.name,
            sw_version=self.gateway.version or None,
        )

    async def async_poll_device_statuses(
        self,
        short_addrs: list[int] | None = None,
        *,
        delay_max: int | None = None,
        schedule_retry: bool = False,
    ) -> None:
        """Send rate-limited Type 17 status queries across up to 104 devices per chunk."""
        targets = sorted(
            {addr for addr in (short_addrs if short_addrs is not None else self.data) if addr > 0}
        )
        effective_delay = delay_max
        if effective_delay is None and schedule_retry:
            if len(targets) == 1:
                effective_delay = POLL_SINGLE_DELAY_MAX
            elif len(targets) <= POLL_FAST_MAX_DEVICES:
                effective_delay = POLL_FAST_DELAY_MAX
            else:
                effective_delay = POLL_SWEEP_DELAY_MAX

        payloads = build_status_trigger_payloads(targets, delay_max=effective_delay)
        if not payloads:
            _LOGGER.debug("Skipping Type 17 status poll: no target devices")
            return

        responded: set[int] | None = None
        event: asyncio.Event | None = None
        if schedule_retry:
            if self._poll_followup_task is not None and not self._poll_followup_task.done():
                self._poll_followup_task.cancel()
            responded = set()
            event = asyncio.Event()
            self._active_poll_responded = responded
            self._active_poll_event = event

        _LOGGER.debug(
            "Polling status for %d FSL device(s) in %d Type 17 chunk(s) (delay_max=%s): %s",
            len(targets),
            len(payloads),
            effective_delay if effective_delay is not None else "default",
            targets,
        )
        try:
            async with self._poll_lock:
                for idx, payload in enumerate(payloads):
                    if idx > 0:
                        await asyncio.sleep(POLL_CHUNK_COOLDOWN)
                    await self.client.async_trigger_status_report(payload)
        except Exception:
            if responded is not None and self._active_poll_responded is responded:
                self._active_poll_responded = None
                self._active_poll_event = None
            raise

        if schedule_retry and responded is not None and event is not None:
            self._poll_followup_task = self.hass.async_create_background_task(
                self._async_poll_followup(targets, responded, event),
                name=f"{DOMAIN}_status_poll_followup",
            )

    async def _async_wait_for_poll_responses(
        self,
        targets: list[int],
        responded: set[int],
        event: asyncio.Event,
        duration: float,
    ) -> list[int]:
        """Wait up to duration seconds for all target short_addrs to report Type 15."""
        deadline = time.monotonic() + duration
        while True:
            missing = [addr for addr in targets if addr not in responded]
            if not missing:
                return []
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return missing
            event.clear()
            try:
                await asyncio.wait_for(event.wait(), timeout=remaining)
            except TimeoutError:
                return [addr for addr in targets if addr not in responded]

    async def _async_poll_followup(
        self,
        targets: list[int],
        responded: set[int],
        event: asyncio.Event,
    ) -> None:
        """Wait for round-1 Type 15 responses and run a round-2 retry for missing devices."""
        try:
            missing = await self._async_wait_for_poll_responses(
                targets, responded, event, POLL_ROUND1_WAIT
            )
            if not missing:
                _LOGGER.debug(
                    "All %d polled FSL device(s) responded in round 1", len(targets)
                )
                return

            _LOGGER.debug(
                "Round 1 missing Type 15 status from %s; sending round 2 (delay_max=%d)",
                missing,
                POLL_SWEEP_DELAY_MAX,
            )
            try:
                await self.async_poll_device_statuses(
                    missing, delay_max=POLL_SWEEP_DELAY_MAX
                )
            except FSLTransportError as err:
                _LOGGER.debug("Round 2 Type 17 status retry failed: %s", err)
                return

            still_missing = await self._async_wait_for_poll_responses(
                missing, responded, event, POLL_ROUND2_WAIT
            )
            if still_missing:
                _LOGGER.debug(
                    "No Type 15 status received after 2 poll rounds for short_addrs=%s",
                    still_missing,
                )
            else:
                _LOGGER.debug(
                    "All %d polled FSL device(s) responded after round 2", len(targets)
                )
        finally:
            if self._active_poll_responded is responded:
                self._active_poll_responded = None
                self._active_poll_event = None

    async def async_control_light(self, short_addr: int, payload: bytes) -> None:
        """Send a Type 9 unicast lighting control payload to a sub-device."""
        try:
            await self.client.async_send_short_control(short_addr, payload)
        except FSLTransportError as err:
            raise HomeAssistantError(
                f"Failed to send command to FSL light {short_addr}: {err}"
            ) from err

    def _scene_target_short_addrs(self, scene: FSLScene | None) -> list[int]:
        """Return the light short addresses affected by a gateway scene."""
        if scene is None:
            return []
        if scene.room_id == 0:
            return sorted(self.data)

        targets = {
            short_addr
            for short_addr, device in self.data.items()
            if device.room_id == scene.room_id
        }
        if scene.device_sdids:
            sdid_set = set(scene.device_sdids)
            for short_addr, device in self.data.items():
                if device.sdid in sdid_set or str(short_addr) in sdid_set:
                    targets.add(short_addr)
        return sorted(targets)

    def _schedule_scene_status_poll(self, target_addrs: list[int]) -> None:
        """Schedule a short delayed Type 17 poll to sync light states after a scene."""
        if not target_addrs:
            return
        if self._scene_poll_task is not None and not self._scene_poll_task.done():
            self._scene_poll_task.cancel()
        self._scene_poll_task = self.hass.async_create_background_task(
            self._async_delayed_scene_poll(target_addrs),
            name=f"{DOMAIN}_scene_status_poll",
        )

    async def _async_delayed_scene_poll(self, target_addrs: list[int]) -> None:
        """Wait briefly for BLE mesh scene actuation, then trigger a Type 17 poll."""
        if SCENE_STATUS_POLL_DELAY > 0:
            await asyncio.sleep(SCENE_STATUS_POLL_DELAY)
        try:
            await self.async_poll_device_statuses(target_addrs, schedule_retry=True)
        except FSLTransportError as err:
            _LOGGER.debug("Post-scene Type 17 status poll failed: %s", err)

    async def async_activate_scene(
        self,
        scene_id: int,
        *,
        update_optimistic: bool = True,
        schedule_poll: bool = True,
    ) -> None:
        """Send a Type 11 scene command, update optimistic power state, and sync."""
        scene = self.scenes.get(scene_id)
        scene_label = scene.name if scene is not None else f"0x{scene_id:06x}"
        try:
            await self.client.async_activate_scene(scene_id)
        except FSLTransportError as err:
            raise HomeAssistantError(
                f"Failed to activate FSL scene {scene_label}: {err}"
            ) from err

        target_addrs = self._scene_target_short_addrs(scene)
        if (
            update_optimistic
            and scene is not None
            and scene.kind in (SCENE_KIND_ALL_ON, SCENE_KIND_ALL_OFF)
            and target_addrs
        ):
            is_on = scene.kind == SCENE_KIND_ALL_ON
            for short_addr in target_addrs:
                self.update_optimistic_state(short_addr, is_on=is_on)
            self.async_update_listeners()

        if schedule_poll and target_addrs:
            self._schedule_scene_status_poll(target_addrs)

    async def async_control_light_power(
        self,
        short_addr: int,
        *,
        is_on: bool,
        payload: bytes,
        context_id: str | None = None,
    ) -> None:
        """Control light power, optionally coalescing ALL ON/OFF calls to Type 11 scenes."""
        scene_map = self._all_on_scenes if is_on else self._all_off_scenes
        if not self.use_scene_all_on_off or not context_id or not scene_map:
            await self.async_control_light(short_addr, payload)
            return

        key = (context_id, is_on)
        future: asyncio.Future[None] = self.hass.loop.create_future()
        item = _PowerBatchItem(short_addr=short_addr, payload=payload, future=future)
        batch = self._power_batches.get(key)
        if batch is None:
            self._power_batches[key] = [item]
            self.hass.loop.call_soon(self._schedule_power_batch_flush, key)
        else:
            batch.append(item)

        await future

    @callback
    def _schedule_power_batch_flush(self, key: tuple[str, bool]) -> None:
        """Flush a coalesced power batch on the next event-loop turn."""
        if key not in self._power_batches:
            return
        task = self.hass.async_create_task(
            self._async_flush_power_batch(key),
            name=f"{DOMAIN}_power_batch_flush",
        )
        self._power_batch_tasks.add(task)
        task.add_done_callback(self._power_batch_tasks.discard)

    async def _async_flush_power_batch(self, key: tuple[str, bool]) -> None:
        """Match coalesced light power calls to Type 11 ALL ON/OFF scenes or Type 9."""
        items = self._power_batches.pop(key, None)
        if not items:
            return

        _, is_on = key
        scene_map = self._all_on_scenes if is_on else self._all_off_scenes
        items_by_addr: dict[int, list[_PowerBatchItem]] = {}
        for item in items:
            items_by_addr.setdefault(item.short_addr, []).append(item)

        requested_addrs = set(items_by_addr)
        remaining_addrs = set(requested_addrs)
        all_addrs = set(self.data)
        matched_scenes: list[tuple[FSLScene, set[int]]] = []

        def _all_known_off(addrs: set[int]) -> bool:
            return all(
                (state := self.states.get(addr)) is not None and state.is_on is False
                for addr in addrs
            )

        # 1. Exact Whole House match (room_id == 0).
        if 0 in scene_map and len(all_addrs) >= 2 and requested_addrs >= all_addrs:
            matched_scenes.append((scene_map[0], set(remaining_addrs)))
            remaining_addrs.clear()
        else:
            # 2. Per-room matches (room_id > 0).
            room_lights: dict[int, set[int]] = {}
            for addr, dev in self.data.items():
                if dev.room_id > 0:
                    room_lights.setdefault(dev.room_id, set()).add(addr)

            for room_id in sorted(room_lights):
                scene = scene_map.get(room_id)
                if scene is None:
                    continue
                room_addrs = room_lights[room_id]
                if len(room_addrs) < 2:
                    continue
                in_batch = room_addrs & remaining_addrs
                if not in_batch:
                    continue
                missing_in_room = room_addrs - in_batch
                if not missing_in_room or (
                    not is_on and len(in_batch) >= 2 and _all_known_off(missing_in_room)
                ):
                    matched_scenes.append((scene, set(in_batch)))
                    remaining_addrs -= in_batch

            # 3. Multi-room ALL OFF fallback when all untouched lights are already off.
            if (
                not is_on
                and 0 in scene_map
                and len(remaining_addrs) >= 2
                and len(all_addrs) >= 2
            ):
                remaining_rooms = {
                    self.data[addr].room_id
                    for addr in remaining_addrs
                    if addr in self.data
                }
                untouched = all_addrs - requested_addrs
                if len(remaining_rooms) >= 2 and _all_known_off(untouched):
                    matched_scenes.append((scene_map[0], set(remaining_addrs)))
                    remaining_addrs.clear()

        async def _run_scene(scene: FSLScene, covered_addrs: set[int]) -> None:
            _LOGGER.debug(
                "Coalesced %d light %s command(s) into Type 11 scene '%s' (scene_id=0x%06x)",
                len(covered_addrs),
                "ON" if is_on else "OFF",
                scene.name,
                scene.scene_id,
            )
            try:
                await self.async_activate_scene(
                    scene.scene_id,
                    update_optimistic=False,
                    schedule_poll=is_on,
                )
            except Exception as err:  # noqa: BLE001
                for addr in covered_addrs:
                    for batch_item in items_by_addr[addr]:
                        if not batch_item.future.done():
                            batch_item.future.set_exception(err)
            else:
                for addr in covered_addrs:
                    for batch_item in items_by_addr[addr]:
                        if not batch_item.future.done():
                            batch_item.future.set_result(None)

        async def _run_single(addr: int) -> None:
            addr_items = items_by_addr[addr]
            try:
                await self.async_control_light(addr, addr_items[0].payload)
            except Exception as err:  # noqa: BLE001
                for batch_item in addr_items:
                    if not batch_item.future.done():
                        batch_item.future.set_exception(err)
            else:
                for batch_item in addr_items:
                    if not batch_item.future.done():
                        batch_item.future.set_result(None)

        coros = [
            *(_run_scene(scene, covered) for scene, covered in matched_scenes),
            *(_run_single(addr) for addr in sorted(remaining_addrs)),
        ]
        try:
            if coros:
                await asyncio.gather(*coros)
        finally:
            for item in items:
                if not item.future.done():
                    item.future.cancel()

    def update_optimistic_state(
        self,
        short_addr: int,
        *,
        is_on: bool,
        brightness_ha: int | None = None,
        color_temp_kelvin: int | None = None,
        rgb_color: tuple[int, int, int] | None = None,
        color_mode: ColorMode | None = None,
    ) -> None:
        """Update cached state optimistically after a confirmed Type 10 ACK."""
        self.states[short_addr] = _merge_light_state(
            self.states.get(short_addr),
            FSLLightState(
                is_on=is_on,
                brightness_ha=brightness_ha,
                color_temp_kelvin=color_temp_kelvin,
                rgb_color=rgb_color,
                color_mode=color_mode,
            ),
        )

    @callback
    def _handle_telemetry(self, chunks: list[tuple[int, bytes]]) -> None:
        """Apply parsed Type 15 telemetry updates and notify entity listeners."""
        updated = False
        for short_addr, dev_payload in chunks:
            device = self.data.get(short_addr)
            if device is None:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug(
                        "Ignoring Type 15 telemetry for unknown short_addr=%d (known=%s, payload=%s)",
                        short_addr,
                        sorted(self.data),
                        dev_payload.hex(" "),
                    )
                continue
            decoded = decode_light_state(dev_payload, device.spec)
            if decoded is None:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug(
                        "Failed to decode Type 15 payload for short_addr=%d (%s): %s",
                        short_addr,
                        device.name,
                        dev_payload.hex(" "),
                    )
                continue
            merged = _merge_light_state(self.states.get(short_addr), decoded)
            self.states[short_addr] = merged
            if self._active_poll_responded is not None:
                self._active_poll_responded.add(short_addr)
                if self._active_poll_event is not None:
                    self._active_poll_event.set()
            _LOGGER.debug(
                "Updated state for short_addr=%d (%s): is_on=%s bri=%s cct=%s rgb=%s mode=%s",
                short_addr,
                device.name,
                merged.is_on,
                merged.brightness_ha,
                merged.color_temp_kelvin,
                merged.rgb_color,
                merged.color_mode,
            )
            updated = True

        if updated:
            self.async_update_listeners()

    @callback
    def _handle_availability_changed(self, available: bool) -> None:
        """Mark entities unavailable after 5 missed heartbeats and resync on recovery."""
        self._gateway_available = available
        self.async_update_listeners()
        if available and (self._recovery_task is None or self._recovery_task.done()):
            self._recovery_task = self.hass.async_create_task(
                self._async_recover_statuses()
            )

    async def _async_recover_statuses(self) -> None:
        """Refresh light statuses once the gateway recovers from a timeout."""
        try:
            await self.async_poll_device_statuses(schedule_retry=True)
        except FSLTransportError as err:
            _LOGGER.debug("Post-recovery Type 17 status poll failed: %s", err)
