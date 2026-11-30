"""Data coordinator for the local-first FSL integration."""

import asyncio
import base64
from contextlib import suppress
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
    decode_light_state,
    parse_gateway_device,
    parse_light_device,
)
from .const import (
    CONF_CLIENT_MAC,
    CONF_FADE_TRANSITION,
    CONF_FILTER_IGNORED,
    CONF_GATEWAY_MAC,
    CONF_POLL_INTERVAL,
    DEFAULT_CLIENT_MAC,
    DEFAULT_FADE_TRANSITION,
    DEFAULT_FILTER_IGNORED,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_UDP_PORT,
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


class FSLDataUpdateCoordinator(DataUpdateCoordinator[dict[int, FSLLightDevice]]):
    """Coordinate local UDP transport, manifest sync, and Type 15/17 states."""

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
        self.poll_interval: int = poll_interval

        self.data: dict[int, FSLLightDevice] = {}
        self.states: dict[int, FSLLightState] = {}
        self.gateway = FSLGatewayInfo(
            mac=self.gateway_mac,
            ip=self.host,
            port=self.port,
        )
        self._gateway_available = True
        self._poll_lock = asyncio.Lock()
        self._recovery_task: asyncio.Task[None] | None = None
        self._poll_followup_task: asyncio.Task[None] | None = None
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
        for task_attr in ("_recovery_task", "_poll_followup_task"):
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

        self.states = {
            short_addr: state
            for short_addr, state in self.states.items()
            if short_addr in devices
        }
        self.async_set_updated_data(devices)
        return devices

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
