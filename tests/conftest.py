"""Shared fixtures and mock UDP gateway simulator for FSL tests."""

import asyncio
import base64
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterator, Mapping
from contextlib import suppress
import functools
import inspect
import json
from pathlib import Path
import struct
from types import MappingProxyType
from typing import Any, TypeVar
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import aiohttp
import pytest

from homeassistant import config_entries, loader
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    device_registry as dr,
    entity_registry as er,
    floor_registry as fr,
    frame,
    issue_registry as ir,
    label_registry as lr,
    restore_state,
    translation,
)

from custom_components.ha_fsl_zhixing.const import (
    CONF_CLIENT_MAC,
    CONF_GATEWAY_MAC,
    DEFAULT_CLIENT_MAC,
    DEFAULT_UDP_PORT,
    DOMAIN,
    MSG_DATA_REPORT_REQ,
    MSG_DATA_REPORT_RESP,
    MSG_DEV_URL_REQ,
    MSG_DEV_URL_RESP,
    MSG_GROUP_CTRL_REQ,
    MSG_GROUP_CTRL_RESP,
    MSG_HEARTBEAT_REQ,
    MSG_HEARTBEAT_RESP,
    MSG_PROBE_REQ,
    MSG_PROBE_RESP,
    MSG_SCENE_CTRL_REQ,
    MSG_SCENE_CTRL_RESP,
    MSG_SHORT_CTRL_REQ,
    MSG_SHORT_CTRL_RESP,
    MSG_STATUS_TRIGGER_REQ,
    MSG_STATUS_TRIGGER_RESP,
    MSG_TEMP_GROUP_REQ,
    MSG_TEMP_GROUP_RESP,
)
from custom_components.ha_fsl_zhixing.transport import pack_frame, parse_mac_bytes, unpack_frame

_T = TypeVar("_T")


class _AsyncRunnerHolder:
    """Lazily create a per-test asyncio.Runner shared by async fixtures and tests."""

    def __init__(self) -> None:
        self._runner: asyncio.Runner | None = None

    def run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        """Execute a coroutine on this test's dedicated event loop."""
        if self._runner is None:
            self._runner = asyncio.Runner()
            self._runner.__enter__()
        return self._runner.run(coro)

    def close(self) -> None:
        """Close the event loop if one was created for this test."""
        if self._runner is not None:
            self._runner.__exit__(None, None, None)
            self._runner = None


class _LocalAsyncioPlugin:
    """Minimal asyncio runner for async fixtures/tests when pytest-asyncio is absent."""

    @pytest.hookimpl(tryfirst=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> None:
        """Wrap async coroutine/generator fixtures so pytest runs them synchronously."""
        orig_func = fixturedef.func
        if inspect.isasyncgenfunction(orig_func):

            @functools.wraps(orig_func)
            def _sync_gen_wrapper(*args: Any, **kwargs: Any) -> Iterator[Any]:
                holder: _AsyncRunnerHolder = kwargs.pop("_async_runner")
                agen = orig_func(*args, **kwargs)
                yielded = False
                try:
                    value = holder.run(agen.__anext__())
                    yielded = True
                    yield value
                finally:

                    async def _finish() -> None:
                        try:
                            if yielded:
                                with suppress(StopAsyncIteration):
                                    await agen.__anext__()
                        finally:
                            await agen.aclose()

                    holder.run(_finish())

            fixturedef.func = _sync_gen_wrapper
            if "_async_runner" not in fixturedef.argnames:
                fixturedef.argnames = ("_async_runner", *fixturedef.argnames)

        elif inspect.iscoroutinefunction(orig_func):

            @functools.wraps(orig_func)
            def _sync_coro_wrapper(*args: Any, **kwargs: Any) -> Any:
                holder: _AsyncRunnerHolder = kwargs.pop("_async_runner")
                return holder.run(orig_func(*args, **kwargs))

            fixturedef.func = _sync_coro_wrapper
            if "_async_runner" not in fixturedef.argnames:
                fixturedef.argnames = ("_async_runner", *fixturedef.argnames)

    @pytest.hookimpl(tryfirst=True)
    def pytest_pyfunc_call(self, pyfuncitem: pytest.Function) -> bool | None:
        """Execute async test functions on the test's shared event loop."""
        if not inspect.iscoroutinefunction(pyfuncitem.obj):
            return None
        holder: _AsyncRunnerHolder = pyfuncitem._request.getfixturevalue(  # noqa: SLF001
            "_async_runner"
        )
        testargs = {
            arg: pyfuncitem.funcargs[arg]
            for arg in pyfuncitem._fixtureinfo.argnames  # noqa: SLF001
            if arg in pyfuncitem.funcargs
        }
        holder.run(pyfuncitem.obj(**testargs))
        return True


def pytest_configure(config: pytest.Config) -> None:
    """Register local asyncio support when pytest-asyncio is not installed."""
    if not config.pluginmanager.hasplugin("asyncio"):
        config.pluginmanager.register(_LocalAsyncioPlugin(), name="fsl_local_asyncio")


@pytest.fixture(autouse=True)
def _async_runner() -> Iterator[_AsyncRunnerHolder]:
    """Provide a lazy per-test asyncio.Runner torn down after all other fixtures."""
    holder = _AsyncRunnerHolder()
    try:
        yield holder
    finally:
        holder.close()


class MockConfigEntry(ConfigEntry[Any]):
    """Lightweight standalone ConfigEntry helper replacing HA core's tests.common."""

    def __init__(
        self,
        *,
        domain: str = DOMAIN,
        data: Mapping[str, Any] | None = None,
        options: Mapping[str, Any] | None = None,
        version: int = 1,
        minor_version: int = 1,
        title: str = "Mock Title",
        source: str = SOURCE_USER,
        unique_id: str | None = None,
        entry_id: str | None = None,
        state: ConfigEntryState = ConfigEntryState.NOT_LOADED,
    ) -> None:
        """Initialize a test ConfigEntry with sensible defaults."""
        super().__init__(
            data=dict(data or {}),
            discovery_keys=MappingProxyType({}),
            domain=domain,
            entry_id=entry_id or uuid.uuid4().hex,
            minor_version=minor_version,
            options=dict(options) if options is not None else None,
            source=source,
            state=state,
            subentries_data=None,
            title=title,
            unique_id=unique_id,
            version=version,
        )

    def add_to_hass(self, hass: HomeAssistant) -> None:
        """Register this entry directly in hass.config_entries."""
        hass.config_entries._entries[self.entry_id] = self  # noqa: SLF001

    async def start_reconfigure_flow(self, hass: HomeAssistant) -> ConfigFlowResult:
        """Start a reconfigure config flow for this entry."""
        return await hass.config_entries.flow.async_init(
            self.domain,
            context={"source": SOURCE_RECONFIGURE, "entry_id": self.entry_id},
        )

GATEWAY_IP = "192.168.1.50"
GATEWAY_MAC = "ec:0b:ae:a3:ea:15"
GATEWAY_DID = "00000000000000000000ec0baea3ea15"
MANIFEST_URL = "192.168.1.50:50397/family.dat"


def make_spid(dev_t: int) -> str:
    """Build a 16-byte BroadLink SPID hex string encoding dev_t in LE bytes 12-13."""
    return "00" * 12 + dev_t.to_bytes(2, "little").hex() + "0000"


def decode_mask_addrs(start_addr: int, mask: bytes) -> list[int]:
    """Decode a 13-byte Type 17/19 bitmask back into target short addresses."""
    addrs: list[int] = []
    for byte_idx, byte_val in enumerate(mask):
        for bit_idx in range(8):
            if byte_val & (1 << bit_idx):
                addrs.append(start_addr + byte_idx * 8 + bit_idx)
    return addrs


def make_telemetry_chunk(short_addr: int, dev_payload: bytes) -> bytes:
    """Build a single Type 15 length-prefixed telemetry chunk (standard or > 255)."""
    padded = (dev_payload + b"\x00" * 15)[:15]
    addr_mode = 0xC0 | ((short_addr >> 8) & 0x0F)
    addr_lsb = short_addr & 0xFF
    chunk = bytes([addr_mode, 0xF1, 0x5E, 0xF5, addr_lsb, 0x00, 0x60]) + padded
    return bytes([len(chunk)]) + chunk


def make_sample_scenelist() -> list[dict[str, Any]]:
    """Build sample Whole House and room-scoped scenes including ALL ON / ALL OFF."""
    return [
        {
            "moduleid": "1",
            "name": "Turn All On",
            "image": "icon_scene_all_on",
            "room": "Whole House",
            "roomId": 0,
            "ignoreflag": False,
            "moduledev": [],
        },
        {
            "moduleid": "2",
            "name": "Turn All Off",
            "image": "icon_scene_all_off",
            "room": "Whole House",
            "roomId": 0,
            "ignoreflag": False,
            "moduledev": [],
        },
        {
            "moduleid": "65537",
            "name": "Turn All On",
            "image": "icon_scene_all_on",
            "room": "Living Room",
            "roomId": 1,
            "ignoreflag": False,
            "moduledev": [
                {"did": GATEWAY_DID, "sdid": "sdid_332", "content": "{}"},
                {"did": GATEWAY_DID, "sdid": "sdid_301", "content": "{}"},
            ],
        },
        {
            "moduleid": "65538",
            "name": "Turn All Off",
            "image": "icon_scene_all_off",
            "room": "Living Room",
            "roomId": 1,
            "ignoreflag": False,
            "moduledev": [
                {"did": GATEWAY_DID, "sdid": "sdid_332", "content": "{}"},
                {"did": GATEWAY_DID, "sdid": "sdid_301", "content": "{}"},
            ],
        },
        {
            "moduleid": "65539",
            "name": "Cozy",
            "image": "icon_scene_cozy",
            "room": "Living Room",
            "roomId": 1,
            "ignoreflag": False,
            "moduledev": [
                {"did": GATEWAY_DID, "sdid": "sdid_301", "content": "{}"},
            ],
        },
        {
            "moduleid": "131073",
            "name": "全开",
            "image": "",
            "room": "Bedroom",
            "roomId": 2,
            "ignoreflag": False,
            "moduledev": [],
        },
        {
            "moduleid": "131074",
            "name": "全关",
            "image": "",
            "room": "Bedroom",
            "roomId": 2,
            "ignoreflag": False,
            "moduledev": [],
        },
        {
            "moduleid": "131075",
            "name": "Ignored Scene",
            "image": "icon_scene_custom",
            "room": "Bedroom",
            "roomId": 2,
            "ignoreflag": True,
            "moduledev": [],
        },
    ]


def encode_manifest(
    devlist: list[dict[str, Any]],
    roomlist: list[dict[str, Any]] | None = None,
    scenelist: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Encode devlist, familyInfo, and scenelist into the Type 6 gateway JSON manifest."""
    rooms = roomlist if roomlist is not None else [
        {"roomId": 0, "roomName": "Whole House"},
        {"roomId": 1, "roomName": "Living Room"},
        {"roomId": 2, "roomName": "Bedroom"},
    ]
    scenes = scenelist if scenelist is not None else make_sample_scenelist()
    dev_b64 = base64.b64encode(json.dumps(devlist).encode("utf-8")).decode("ascii")
    family_b64 = base64.b64encode(
        json.dumps({"name": "Test Home", "roomlist": rooms, "updateTime": 1}).encode(
            "utf-8"
        )
    ).decode("ascii")
    scene_b64 = base64.b64encode(json.dumps(scenes).encode("utf-8")).decode("ascii")
    return {
        "status": 0,
        "data": [
            {
                "did": "family_1",
                "dataList": [
                    {"mtag": "devlist", "data": dev_b64},
                    {"mtag": "familyInfo", "data": family_b64},
                    {"mtag": "scenelist", "data": scene_b64},
                ],
            }
        ],
    }


def make_sample_devlist() -> list[dict[str, Any]]:
    """Build a mixed device list covering all 10 lighting types, gateways, and ignored."""
    return [
        {
            "did": GATEWAY_DID,
            "pid": make_spid(43500),
            "devname": "FSL Main Gateway",
            "room": "Whole House",
            "roomId": 0,
            "version": "1.0.0",
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_332",
            "shortaddr": "1",
            "spid": make_spid(43049),
            "type_no": 332,
            "blecatetory": "LIGHT",
            "devname": "White Bulb",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.15",
            "ignoreflag": False,
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_301",
            "shortaddr": "2",
            "spid": make_spid(43051),
            "type_no": 301,
            "dev_version": "1",
            "blecatetory": "CWLIGHT",
            "devname": "Main Ceiling",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.58",
            "ignoreflag": False,
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_352",
            "shortaddr": "3",
            "spid": make_spid(43168),
            "type_no": 352,
            "blecatetory": "RGBLIGHT",
            "devname": "RGB Strip",
            "room": "Bedroom",
            "roomId": 2,
            "version": "4.1.0.2056.58",
            "ignoreflag": False,
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_331",
            "shortaddr": "264",
            "spid": make_spid(43050),
            "type_no": 331,
            "blecatetory": "RGBCWLIGHT",
            "devname": "Extended RGBCW Lamp",
            "room": "Bedroom",
            "roomId": 2,
            "version": "4.1.0.2056.60",
            "ignoreflag": False,
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_ignored",
            "shortaddr": "10",
            "spid": make_spid(43051),
            "type_no": 304,
            "blecatetory": "CWLIGHT",
            "devname": "Ignored Spotlight",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.15",
            "ignoreflag": True,
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_radar_338",
            "shortaddr": "11",
            "spid": make_spid(44876),
            "type_no": 338,
            "blecatetory": "LIGHT",
            "devname": "Out of Scope Radar",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.80",
            "ignoreflag": False,
        },
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_sensor",
            "shortaddr": "12",
            "spid": make_spid(43505),
            "blecatetory": "DOOR_SENSOR",
            "devname": "Door Sensor",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.15",
            "ignoreflag": False,
        },
    ]


class MockDatagramTransport(asyncio.DatagramTransport):
    """In-memory datagram transport forwarding frames to MockUdpGateway."""

    def __init__(
        self,
        gateway: MockUdpGateway,
        protocol: asyncio.DatagramProtocol,
        remote_addr: tuple[str, int] | None,
    ) -> None:
        """Initialize mock datagram transport."""
        super().__init__()
        self._gateway = gateway
        self._protocol = protocol
        self._remote_addr = remote_addr
        self._closing = False

    def is_closing(self) -> bool:
        """Return whether the mock transport is closing."""
        return self._closing

    def close(self) -> None:
        """Close the mock transport and notify protocol."""
        if not self._closing:
            self._closing = True
            self._gateway.unregister_protocol(self._protocol)
            self._protocol.connection_lost(None)

    def abort(self) -> None:
        """Abort the mock transport."""
        self.close()

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        """Return extra transport metadata."""
        return default

    def sendto(
        self, data: bytes | bytearray | memoryview, addr: tuple[str, int] | None = None
    ) -> None:
        """Forward outgoing datagram bytes to the mock gateway."""
        target = addr or self._remote_addr or (self._gateway.ip, self._gateway.port)
        self._gateway.handle_outgoing(bytes(data), target, self._protocol)


class MockUdpGateway:
    """In-memory FASTCON BLE Gateway simulator operating without real OS sockets."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        ip: str = GATEWAY_IP,
        port: int = DEFAULT_UDP_PORT,
        mac: str = GATEWAY_MAC,
    ) -> None:
        """Initialize the simulated gateway."""
        self.loop = loop
        self.ip = ip
        self.port = port
        self.mac = mac
        self.mac_bytes = parse_mac_bytes(mac)

        self.protocols: list[asyncio.DatagramProtocol] = []
        self.endpoint_calls: list[dict[str, Any]] = []
        self.sent_frames: list[tuple[bytes, tuple[str, int]]] = []
        self.received_by_type: dict[int, list[tuple[int, bytes]]] = defaultdict(list)
        self.control_commands: list[tuple[int, bytes]] = []
        self.scene_commands: list[int] = []
        self.temp_group_commands: list[tuple[int, int, int, bytes]] = []
        self.group_control_commands: list[tuple[int, int, bytes]] = []
        self.status_triggers: list[tuple[int, int, bytes]] = []
        self.telemetry_acks: list[int] = []
        self.telemetry_ack_addrs: list[tuple[str, int]] = []

        self.respond_probe = True
        self.drop_heartbeats = 0
        self.drop_all_heartbeats = False
        self.drop_url_requests = False
        self.drop_control = False
        self.drop_scene = False
        self.drop_temp_group = False
        self.drop_group_control = False
        self.drop_status_trigger = False
        self.url_factory: Callable[[int], str] = lambda seq: f"{MANIFEST_URL}?seq={seq}"

    def unregister_protocol(self, protocol: asyncio.DatagramProtocol) -> None:
        """Remove a closed protocol instance."""
        if protocol in self.protocols:
            self.protocols.remove(protocol)

    async def create_datagram_endpoint(
        self,
        protocol_factory: Callable[[], asyncio.DatagramProtocol],
        local_addr: tuple[str, int] | None = None,
        remote_addr: tuple[str, int] | None = None,
        allow_broadcast: bool = False,
        **kwargs: Any,
    ) -> tuple[asyncio.DatagramTransport, asyncio.DatagramProtocol]:
        """Bind a protocol to an in-memory MockDatagramTransport."""
        self.endpoint_calls.append(
            {
                "local_addr": local_addr,
                "remote_addr": remote_addr,
                "allow_broadcast": allow_broadcast,
            }
        )
        protocol = protocol_factory()
        transport = MockDatagramTransport(self, protocol, remote_addr)
        self.protocols.append(protocol)
        protocol.connection_made(transport)
        return transport, protocol

    def handle_outgoing(
        self, data: bytes, addr: tuple[str, int], protocol: asyncio.DatagramProtocol
    ) -> None:
        """Record outgoing client packet and schedule simulated gateway reply."""
        self.sent_frames.append((data, addr))
        msg_type, seq, payload = unpack_frame(data)
        self.received_by_type[msg_type].append((seq, payload))

        if msg_type == MSG_PROBE_REQ and self.respond_probe:
            self._reply(protocol, pack_frame(MSG_PROBE_RESP, seq, self.mac_bytes))
        elif msg_type == MSG_HEARTBEAT_REQ:
            if self.drop_all_heartbeats:
                return
            if self.drop_heartbeats > 0:
                self.drop_heartbeats -= 1
                return
            self._reply(protocol, pack_frame(MSG_HEARTBEAT_RESP, seq, self.mac_bytes))
        elif msg_type == MSG_DEV_URL_REQ and not self.drop_url_requests:
            url_bytes = self.url_factory(seq).encode("utf-8")
            self._reply(protocol, pack_frame(MSG_DEV_URL_RESP, seq, url_bytes))
        elif msg_type == MSG_SHORT_CTRL_REQ:
            short_addr = struct.unpack_from("<H", payload, 0)[0]
            self.control_commands.append((short_addr, payload[2:]))
            if not self.drop_control:
                self._reply(protocol, pack_frame(MSG_SHORT_CTRL_RESP, seq))
        elif msg_type == MSG_SCENE_CTRL_REQ:
            scene_id = int.from_bytes(payload[:3], "big")
            self.scene_commands.append(scene_id)
            if not self.drop_scene:
                self._reply(protocol, pack_frame(MSG_SCENE_CTRL_RESP, seq))
        elif msg_type == MSG_GROUP_CTRL_REQ:
            group_id, category_pid = struct.unpack_from(">BH", payload, 0)
            self.group_control_commands.append((group_id, category_pid, payload[3:]))
            if not self.drop_group_control:
                self._reply(protocol, pack_frame(MSG_GROUP_CTRL_RESP, seq))
        elif msg_type == MSG_TEMP_GROUP_REQ:
            group_id, start_addr, cookie = struct.unpack_from("<BHH", payload, 0)
            self.temp_group_commands.append((group_id, start_addr, cookie, payload[5:]))
            if not self.drop_temp_group:
                self._reply(protocol, pack_frame(MSG_TEMP_GROUP_RESP, seq))
        elif msg_type == MSG_STATUS_TRIGGER_REQ:
            delay_max, start_addr = struct.unpack_from(">BH", payload, 0)
            self.status_triggers.append((delay_max, start_addr, payload[3:]))
            if not self.drop_status_trigger:
                self._reply(protocol, pack_frame(MSG_STATUS_TRIGGER_RESP, seq))
        elif msg_type == MSG_DATA_REPORT_RESP:
            self.telemetry_acks.append(seq)
            self.telemetry_ack_addrs.append(addr)

    def _reply(self, protocol: asyncio.DatagramProtocol, frame: bytes) -> None:
        self.loop.call_soon(protocol.datagram_received, frame, (self.ip, self.port))

    def push_telemetry(
        self,
        seq: int,
        chunks: list[tuple[int, bytes]],
        *,
        source_addr: tuple[str, int] | None = None,
    ) -> None:
        """Push a Type 15 telemetry frame to active client protocols."""
        payload = b"".join(
            make_telemetry_chunk(short_addr, dev_payload)
            for short_addr, dev_payload in chunks
        )
        frame = pack_frame(MSG_DATA_REPORT_REQ, seq, payload)
        sender = source_addr or (self.ip, self.port)
        for protocol in list(self.protocols):
            protocol.datagram_received(frame, sender)


def build_http_response(
    result: object, *, status: int = 200, error: Exception | None = None
) -> MagicMock:
    """Create a mock aiohttp ClientResponse for Type 6 manifest downloads."""
    mocked_response = MagicMock(spec=aiohttp.ClientResponse)
    mocked_response.status = status
    mocked_response.json = AsyncMock(return_value=result)
    mocked_response.raise_for_status.side_effect = error
    return mocked_response


def wrap_http_request(mocked_response: MagicMock) -> MagicMock:
    """Wrap a mock ClientResponse in an async context manager."""
    mocked_request = MagicMock()
    mocked_request.__aenter__.return_value = mocked_response
    return mocked_request


@pytest.fixture
async def hass(tmp_path: Path) -> AsyncGenerator[HomeAssistant]:
    """Provide an isolated HomeAssistant instance with custom_components enabled."""
    hass_instance = HomeAssistant(str(tmp_path))
    hass_instance.config.skip_pip = True
    loader.async_setup(hass_instance)
    frame.async_setup(hass_instance)
    hass_instance.config_entries = config_entries.ConfigEntries(hass_instance, {})
    dr.async_setup(hass_instance)
    translation.async_setup(hass_instance)

    await loader.async_get_custom_components(hass_instance)
    await asyncio.gather(
        ar.async_load(hass_instance, load_empty=True),
        cr.async_load(hass_instance, load_empty=True),
        dr.async_load(hass_instance, load_empty=True),
        er.async_load(hass_instance, load_empty=True),
        fr.async_load(hass_instance, load_empty=True),
        ir.async_load(hass_instance, load_empty=True),
        lr.async_load(hass_instance, load_empty=True),
        restore_state.async_load(hass_instance, load_empty=True),
        hass_instance.config_entries.async_initialize(),
    )
    hass_instance.set_state(CoreState.running)

    try:
        yield hass_instance
    finally:
        for entry in list(hass_instance.config_entries.async_entries()):
            if entry.state is ConfigEntryState.LOADED:
                await hass_instance.config_entries.async_unload(entry.entry_id)
        await hass_instance.async_stop(force=True)


@pytest.fixture
def area_registry(hass: HomeAssistant) -> ar.AreaRegistry:
    """Return the Home Assistant area registry."""
    return ar.async_get(hass)


@pytest.fixture
def device_registry(hass: HomeAssistant) -> dr.DeviceRegistry:
    """Return the Home Assistant device registry."""
    return dr.async_get(hass)


@pytest.fixture
def entity_registry(hass: HomeAssistant) -> er.EntityRegistry:
    """Return the Home Assistant entity registry."""
    return er.async_get(hass)


@pytest.fixture
def mock_gateway(hass: HomeAssistant) -> Iterator[MockUdpGateway]:
    """Patch loop.create_datagram_endpoint with an in-memory MockUdpGateway."""
    gateway = MockUdpGateway(hass.loop)
    with patch.object(
        hass.loop,
        "create_datagram_endpoint",
        side_effect=gateway.create_datagram_endpoint,
    ):
        yield gateway


@pytest.fixture
def mock_session() -> MagicMock:
    """Provide an isolated aiohttp ClientSession serving a sample manifest."""
    session = MagicMock(spec=aiohttp.ClientSession)
    manifest = encode_manifest(make_sample_devlist())
    session.get.return_value = wrap_http_request(build_http_response(manifest))
    return session


@pytest.fixture
def fsl_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Create a v2 FSL config entry added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=GATEWAY_MAC,
        title="FSL",
        data={
            CONF_HOST: GATEWAY_IP,
            CONF_PORT: DEFAULT_UDP_PORT,
            CONF_CLIENT_MAC: DEFAULT_CLIENT_MAC,
            CONF_GATEWAY_MAC: GATEWAY_MAC,
        },
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def setup_fsl(
    hass: HomeAssistant,
    mock_gateway: MockUdpGateway,
    mock_session: MagicMock,
    fsl_entry: MockConfigEntry,
) -> AsyncGenerator[MockConfigEntry]:
    """Set up the full FSL integration with mocked UDP and HTTP layers."""
    with patch("custom_components.ha_fsl_zhixing.async_get_clientsession", return_value=mock_session):
        assert await hass.config_entries.async_setup(fsl_entry.entry_id)
        await hass.async_block_till_done()
        yield fsl_entry
        await hass.config_entries.async_unload(fsl_entry.entry_id)
        await hass.async_block_till_done()
