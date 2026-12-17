"""Tests for Area group control, dynamic Area updates, fsl.group_control, and LLM API."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import probatio
import pytest
import yaml

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    DOMAIN as LIGHT_DOMAIN,
    ColorMode,
)
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_ENTITY_ID,
    CONF_HOST,
    CONF_PORT,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    llm,
    service as ha_service,
)

from custom_components.ha_fsl_zhixing.catalog import build_group_light_control_payload
from custom_components.ha_fsl_zhixing.const import (
    CONF_CLIENT_MAC,
    CONF_GATEWAY_MAC,
    DEFAULT_CLIENT_MAC,
    DEFAULT_UDP_PORT,
    DOMAIN,
    LIGHT_CATEGORY_PID,
    MSG_GROUP_CTRL_REQ,
    MSG_TEMP_GROUP_REQ,
    SERVICE_GROUP_CONTROL,
    SERVICE_RELOAD_DEVICES,
    TEMP_GROUP_ID_MAX,
    TEMP_GROUP_ID_MIN,
)
from custom_components.ha_fsl_zhixing.transport import unpack_frame

from .conftest import (
    GATEWAY_DID,
    MockConfigEntry,
    MockUdpGateway,
    build_http_response,
    decode_mask_addrs,
    encode_manifest,
    make_sample_devlist,
    make_spid,
    wrap_http_request,
)


def _extract_tool_data(result: Any) -> dict[str, Any]:
    """Extract JSON payload from either llm.ToolResult or a raw dict."""
    return result.data if hasattr(result, "data") else result


def _make_llm_context() -> llm.LLMContext:
    """Create a standard LLMContext for testing FSL LLM tools."""
    return llm.LLMContext(
        platform="test",
        context=Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


def test_build_group_light_control_payload() -> None:
    """Verify Type 13 group lighting payload encoding across power, bri, CCT, RGB, fade."""
    assert build_group_light_control_payload(is_on=False) == b"\x00"
    assert build_group_light_control_payload(is_on=True) == b"\x80"
    # Brightness-only omits color bytes so mixed lights keep existing CCT/RGB.
    assert build_group_light_control_payload(is_on=True, brightness=255) == bytes([0xFF])
    assert build_group_light_control_payload(is_on=True, brightness=128) == bytes(
        [0x80 | 63]
    )
    assert build_group_light_control_payload(
        is_on=True, brightness=255, color_temp_kelvin=6500
    ) == bytes([0xFF, 0, 0, 0, 0, 255])
    assert build_group_light_control_payload(
        is_on=True, rgb_color=(10, 20, 30)
    ) == bytes([0x80, 30, 10, 20, 0, 0])
    # Fade transition prefix applied only when all targets support FW >= 58.
    assert build_group_light_control_payload(
        is_on=True, transition=1.0, fade_supported=True, fade_enabled=True
    ) == b"\x80\x80"
    assert build_group_light_control_payload(
        is_on=False, transition=0.0, fade_supported=True, fade_enabled=True
    ) == b"\x00\x00"
    assert build_group_light_control_payload(
        is_on=True, transition=1.0, fade_supported=False, fade_enabled=True
    ) == b"\x80"


async def test_area_all_on_off_uses_temp_group_and_handles_extended_addrs(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
    area_registry: ar.AreaRegistry,
) -> None:
    """Area ALL ON/OFF sends Type 19 + Type 13, chunking > 104 spans with shared cookie."""
    living_room = area_registry.async_get_area_by_name("Living Room")
    bedroom = area_registry.async_get_area_by_name("Bedroom")
    assert living_room is not None and bedroom is not None

    coordinator = setup_fsl.runtime_data
    assert coordinator.area_groups[living_room.id] == frozenset({1, 2})
    assert coordinator.area_groups[bedroom.id] == frozenset({3, 264})

    # 1. Living Room ALL ON -> 1 Type 19 chunk ([1, 2]) followed by 1 Type 13 (0x80).
    mock_gateway.sent_frames.clear()
    mock_gateway.control_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()

    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_AREA_ID: living_room.id}, blocking=True
    )
    await hass.async_block_till_done()

    assert mock_gateway.control_commands == []
    assert len(mock_gateway.temp_group_commands) == 1
    gid1, start1, cookie1, mask1 = mock_gateway.temp_group_commands[0]
    assert TEMP_GROUP_ID_MIN <= gid1 <= TEMP_GROUP_ID_MAX
    assert decode_mask_addrs(start1, mask1) == [1, 2]
    assert mock_gateway.group_control_commands == [(gid1, LIGHT_CATEGORY_PID, b"\x80")]

    # Wire ordering: Type 19 strictly precedes Type 13.
    frame_types = [
        unpack_frame(frame)[0]
        for frame, _ in mock_gateway.sent_frames
        if unpack_frame(frame)[0] in (MSG_TEMP_GROUP_REQ, MSG_GROUP_CTRL_REQ)
    ]
    assert frame_types == [MSG_TEMP_GROUP_REQ, MSG_GROUP_CTRL_REQ]
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    assert hass.states.get("light.living_room_main_ceiling").state == STATE_ON

    # 2. Bedroom ALL ON ([3, 264] spans > 104) -> 2 Type 19 chunks sharing group_id & cookie + 1 Type 13.
    mock_gateway.sent_frames.clear()
    mock_gateway.control_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()

    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_AREA_ID: bedroom.id}, blocking=True
    )
    await hass.async_block_till_done()

    assert mock_gateway.control_commands == []
    assert len(mock_gateway.temp_group_commands) == 2
    chunk_a, chunk_b = mock_gateway.temp_group_commands
    assert chunk_a[0] == chunk_b[0]  # same group_id
    assert chunk_a[2] == chunk_b[2]  # same cookie across multi-chunk transaction
    assert chunk_a[0] != gid1  # rotating group_id
    assert chunk_a[2] != cookie1  # unique cookie
    assert decode_mask_addrs(chunk_a[1], chunk_a[3]) == [3]
    assert decode_mask_addrs(chunk_b[1], chunk_b[3]) == [264]
    assert mock_gateway.group_control_commands == [
        (chunk_a[0], LIGHT_CATEGORY_PID, b"\x80")
    ]
    assert hass.states.get("light.bedroom_rgb_strip").state == STATE_ON
    assert hass.states.get("light.bedroom_extended_rgbcw_lamp").state == STATE_ON

    # 3. Single-light toggle still uses Type 9 unicast (no Type 19 overhead).
    mock_gateway.control_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: "light.living_room_white_bulb"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert mock_gateway.temp_group_commands == []
    assert mock_gateway.group_control_commands == []
    assert mock_gateway.control_commands == [(1, b"\x00")]


async def test_area_group_updates_on_add_remove_move_override_and_disable(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Live Area groups update automatically when FSL lights are added, moved, removed, or disabled."""
    coordinator = setup_fsl.runtime_data
    living_room = area_registry.async_get_area_by_name("Living Room")
    bedroom = area_registry.async_get_area_by_name("Bedroom")
    assert living_room is not None and bedroom is not None

    # 1. Move Bedroom RGB Strip (addr=3) device into Living Room Area.
    rgb_entity = entity_registry.async_get("light.bedroom_rgb_strip")
    assert rgb_entity is not None and rgb_entity.device_id is not None
    device_registry.async_update_device(rgb_entity.device_id, area_id=living_room.id)
    await hass.async_block_till_done()

    assert coordinator.area_groups[living_room.id] == frozenset({1, 2, 3})
    assert coordinator.area_groups[bedroom.id] == frozenset({264})

    # Living Room ALL ON now creates a temporary group for [1, 2, 3]!
    mock_gateway.control_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_AREA_ID: living_room.id}, blocking=True
    )
    await hass.async_block_till_done()

    assert mock_gateway.control_commands == []
    assert len(mock_gateway.temp_group_commands) == 1
    gid, start_addr, _cookie, mask = mock_gateway.temp_group_commands[0]
    assert decode_mask_addrs(start_addr, mask) == [1, 2, 3]
    assert mock_gateway.group_control_commands == [(gid, LIGHT_CATEGORY_PID, b"\x80")]

    # Bedroom now has only 1 light (264) -> falls back to Type 9 unicast.
    mock_gateway.control_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_AREA_ID: bedroom.id}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.temp_group_commands == []
    assert mock_gateway.control_commands == [(264, b"\x80")]

    # 2. Remove White Bulb (addr=1) from Living Room (area_id=None).
    white_entity = entity_registry.async_get("light.living_room_white_bulb")
    assert white_entity is not None and white_entity.device_id is not None
    device_registry.async_update_device(white_entity.device_id, area_id=None)
    await hass.async_block_till_done()
    assert coordinator.area_groups[living_room.id] == frozenset({2, 3})

    # Living Room ALL OFF now targets only [2, 3]!
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_OFF, {ATTR_AREA_ID: living_room.id}, blocking=True
    )
    await hass.async_block_till_done()
    gid, start_addr, _cookie, mask = mock_gateway.temp_group_commands[0]
    assert decode_mask_addrs(start_addr, mask) == [2, 3]
    assert mock_gateway.group_control_commands == [(gid, LIGHT_CATEGORY_PID, b"\x00")]

    # 3. Create a brand-new HA Area ("Study") and assign devices + entity override onto it.
    study = area_registry.async_create("Study")
    ext_entity = entity_registry.async_get("light.bedroom_extended_rgbcw_lamp")
    assert ext_entity is not None and ext_entity.device_id is not None
    device_registry.async_update_device(ext_entity.device_id, area_id=study.id)
    # Give white bulb a custom entity name to also verify entity-level area_id override.
    entity_registry.async_update_entity(
        "light.living_room_white_bulb", name="Desk White Bulb", area_id=study.id
    )
    await hass.async_block_till_done()
    assert coordinator.area_groups[study.id] == frozenset({1, 264})
    assert bedroom.id not in coordinator.area_groups

    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_AREA_ID: study.id}, blocking=True
    )
    await hass.async_block_till_done()
    assert len(mock_gateway.temp_group_commands) == 2
    study_addrs = sorted(
        addr
        for _g, start, _c, m in mock_gateway.temp_group_commands
        for addr in decode_mask_addrs(start, m)
    )
    assert study_addrs == [1, 264]
    assert len(mock_gateway.group_control_commands) == 1

    # 4. Disabling an entity removes it from its Area group.
    entity_registry.async_update_entity(
        "light.living_room_white_bulb", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert coordinator.area_groups[study.id] == frozenset({264})


async def test_area_group_updates_after_reload_devices(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_session: MagicMock,
    area_registry: ar.AreaRegistry,
) -> None:
    """Reloading manifest via fsl.reload_devices adds new lights to Area groups."""
    coordinator = setup_fsl.runtime_data
    living_room = area_registry.async_get_area_by_name("Living Room")
    assert living_room is not None
    assert coordinator.area_groups[living_room.id] == frozenset({1, 2})

    updated_devlist = [
        *make_sample_devlist(),
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_lr_new",
            "shortaddr": "4",
            "spid": make_spid(43051),
            "type_no": 304,
            "dev_version": "4",
            "blecatetory": "CWLIGHT",
            "devname": "New Spot",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.58",
            "ignoreflag": False,
        },
    ]
    mock_session.get.return_value = wrap_http_request(
        build_http_response(encode_manifest(updated_devlist))
    )
    await hass.services.async_call(DOMAIN, SERVICE_RELOAD_DEVICES, blocking=True)
    await hass.async_block_till_done()

    assert coordinator.area_groups[living_room.id] == frozenset({1, 2, 4})


async def test_group_control_serialization_rotation_and_timeout_error(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
) -> None:
    """Serialize concurrent Type 19+13 transactions, wrap group_id 225..255, and handle errors."""
    coordinator = setup_fsl.runtime_data

    # 1. Concurrent group commands must not interleave Type 19 and Type 13 frames.
    mock_gateway.sent_frames.clear()
    res_a, res_b = await asyncio.gather(
        coordinator.async_group_control_lights([1, 2], is_on=True),
        coordinator.async_group_control_lights([3, 264], is_on=False),
    )
    assert res_a.group_id != res_b.group_id
    assert res_a.cookie != res_b.cookie

    wire_seq = [
        unpack_frame(frame)[0]
        for frame, _ in mock_gateway.sent_frames
        if unpack_frame(frame)[0] in (MSG_TEMP_GROUP_REQ, MSG_GROUP_CTRL_REQ)
    ]
    # Either [19, 13, 19, 19, 13] or [19, 19, 13, 19, 13] — never interleaved!
    assert wire_seq in (
        [
            MSG_TEMP_GROUP_REQ,
            MSG_GROUP_CTRL_REQ,
            MSG_TEMP_GROUP_REQ,
            MSG_TEMP_GROUP_REQ,
            MSG_GROUP_CTRL_REQ,
        ],
        [
            MSG_TEMP_GROUP_REQ,
            MSG_TEMP_GROUP_REQ,
            MSG_GROUP_CTRL_REQ,
            MSG_TEMP_GROUP_REQ,
            MSG_GROUP_CTRL_REQ,
        ],
    )

    # 2. Rotating temporary group_id wraps cleanly from 255 back to 225.
    coordinator._temp_group_id_cursor = TEMP_GROUP_ID_MAX - 1  # noqa: SLF001
    assert coordinator._next_temp_group_id() == TEMP_GROUP_ID_MAX  # noqa: SLF001
    assert coordinator._next_temp_group_id() == TEMP_GROUP_ID_MIN  # noqa: SLF001

    # 3. Timeout on Type 19 raises HomeAssistantError without mutating light state.
    mock_gateway.drop_temp_group = True
    with (
        patch("custom_components.ha_fsl_zhixing.transport.REQUEST_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="Failed to send group command"),
    ):
        await coordinator.async_group_control_lights([1, 2], is_on=False)
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    mock_gateway.drop_temp_group = False

    # 4. Timeout on Type 13 raises HomeAssistantError without mutating light state.
    mock_gateway.drop_group_control = True
    with (
        patch("custom_components.ha_fsl_zhixing.transport.REQUEST_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="Failed to send group command"),
    ):
        await coordinator.async_group_control_lights([1, 2], is_on=False)
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON


async def test_group_control_service_for_separate_lights_and_validation(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
    area_registry: ar.AreaRegistry,
) -> None:
    """Verify fsl.group_control service (short_addrs, entities, areas, params, response, validation)."""
    # 1. Verify services.yaml parses and validates against Home Assistant's service schema.
    services_yaml = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "ha_fsl_zhixing"
        / "services.yaml"
    )
    parsed_services = ha_service._SERVICES_SCHEMA(  # noqa: SLF001
        yaml.safe_load(services_yaml.read_text(encoding="utf-8"))
    )
    assert SERVICE_GROUP_CONTROL in parsed_services

    # 2. Control arbitrary separate lights by short_addrs (e.g. lights 1, 3, 264) -> Type 19 + Type 13.
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GROUP_CONTROL,
        {
            "action": "turn_on",
            "short_addrs": [1, 3, 264],
            "brightness_pct": 50,
        },
        blocking=True,
        return_response=True,
    )
    assert response is not None
    assert response["action"] == "turn_on"
    assert response["short_addrs"] == [1, 3, 264]
    assert response["controlled_entities"] == [
        "light.bedroom_extended_rgbcw_lamp",
        "light.bedroom_rgb_strip",
        "light.living_room_white_bulb",
    ]
    assert len(response["groups"]) == 1
    used_gid = response["groups"][0]["group_id"]
    assert TEMP_GROUP_ID_MIN <= used_gid <= TEMP_GROUP_ID_MAX

    # 2 chunks: [1, 3] and [264], sharing group_id & cookie.
    assert len(mock_gateway.temp_group_commands) == 2
    c1, c2 = mock_gateway.temp_group_commands
    assert c1[0] == c2[0] == used_gid
    assert c1[2] == c2[2]
    assert decode_mask_addrs(c1[1], c1[3]) == [1, 3]
    assert decode_mask_addrs(c2[1], c2[3]) == [264]
    # 50% -> round(127.5)=128 -> ha_brightness_to_bl(128)=63 -> 0x80|63 = 0xBF (1-byte brightness!)
    assert mock_gateway.group_control_commands == [
        (used_gid, LIGHT_CATEGORY_PID, bytes([0x80 | 63]))
    ]
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    assert hass.states.get("light.living_room_white_bulb").attributes[ATTR_BRIGHTNESS] == 128
    assert hass.states.get("light.bedroom_rgb_strip").state == STATE_ON
    assert hass.states.get("light.bedroom_extended_rgbcw_lamp").state == STATE_ON
    # Untouched light 2 remains unaffected.
    assert hass.states.get("light.living_room_main_ceiling").state != STATE_ON

    # 3. Control FW >= 58 lights by entity_id with RGB + fade transition.
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_GROUP_CONTROL,
        {
            "action": "turn_on",
            ATTR_ENTITY_ID: [
                "light.bedroom_rgb_strip",
                "light.bedroom_extended_rgbcw_lamp",
            ],
            "brightness": 255,
            "rgb_color": [255, 10, 20],
            "transition": 1.5,
        },
        blocking=True,
    )
    assert len(mock_gateway.group_control_commands) == 1
    assert mock_gateway.group_control_commands[0][2] == bytes(
        [0x80, 0xFF, 20, 255, 10, 0, 0]
    )
    rgb_state = hass.states.get("light.bedroom_rgb_strip")
    assert rgb_state.attributes[ATTR_RGB_COLOR] == (255, 10, 20)
    ext_state = hass.states.get("light.bedroom_extended_rgbcw_lamp")
    assert ext_state.attributes[ATTR_COLOR_MODE] == ColorMode.RGB
    assert ext_state.attributes[ATTR_RGB_COLOR] == (255, 10, 20)

    # 4. Control by area_id with color_temp_kelvin (Living Room has White + CW: only CW gets CCT).
    living_room = area_registry.async_get_area_by_name("Living Room")
    assert living_room is not None
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_GROUP_CONTROL,
        {
            "action": "turn_on",
            ATTR_AREA_ID: [living_room.id],
            "color_temp_kelvin": 6500,
        },
        blocking=True,
    )
    assert mock_gateway.group_control_commands[0][2] == bytes(
        [0x80, 0, 0, 0, 0, 255]
    )
    assert (
        hass.states.get("light.living_room_main_ceiling").attributes[ATTR_COLOR_TEMP_KELVIN]
        == 6500
    )
    assert (
        ATTR_COLOR_TEMP_KELVIN
        not in hass.states.get("light.living_room_white_bulb").attributes
    )

    # 5. Validation errors.
    with pytest.raises(ServiceValidationError, match="At least one"):
        await hass.services.async_call(
            DOMAIN, SERVICE_GROUP_CONTROL, {"action": "turn_on"}, blocking=True
        )
    with pytest.raises(ServiceValidationError, match="not both"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {
                "action": "turn_on",
                "short_addrs": [1],
                "brightness": 100,
                "brightness_pct": 50,
            },
            blocking=True,
        )
    with pytest.raises(ServiceValidationError, match="not both"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {
                "action": "turn_on",
                "short_addrs": [1],
                "color_temp_kelvin": 4000,
                "rgb_color": [255, 0, 0],
            },
            blocking=True,
        )
    with pytest.raises(ServiceValidationError, match="only valid when action is 'turn_on'"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {"action": "turn_off", "short_addrs": [1], "brightness": 100},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError, match="Unknown or non-FSL"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {"action": "turn_on", ATTR_ENTITY_ID: ["light.does_not_exist"]},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError, match="Unknown FSL light short address"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {"action": "turn_on", "short_addrs": [999]},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError, match="Unknown area"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {"action": "turn_on", ATTR_AREA_ID: ["nonexistent_area"]},
            blocking=True,
        )


async def test_llm_api_registration_tools_and_lifecycle(
    hass: HomeAssistant,
    mock_gateway: MockUdpGateway,
    mock_session: MagicMock,
    fsl_entry: MockConfigEntry,
) -> None:
    """Register FSL LLM API on setup, execute list/group tools, and unregister on unload."""
    with patch(
        "custom_components.ha_fsl_zhixing.async_get_clientsession",
        return_value=mock_session,
    ):
        assert await hass.config_entries.async_setup(fsl_entry.entry_id)
        await hass.async_block_till_done()

    # LLM API is registered and discoverable.
    api_ids = [api.id for api in llm.async_get_apis(hass)]
    assert DOMAIN in api_ids

    llm_ctx = _make_llm_context()
    api_instance = await llm.async_get_api(hass, DOMAIN, llm_ctx)
    tools_by_name = {tool.name: tool for tool in api_instance.tools}
    assert set(tools_by_name) == {"fsl_list_lights", "fsl_group_control_lights"}

    # Schemas serialize cleanly to OpenAPI JSON Schema for LLMs / MCP servers.
    for tool in tools_by_name.values():
        assert tool.integration == DOMAIN
        openapi = probatio.to_openapi(tool.parameters)
        assert openapi["type"] == "object"

    # 1. fsl_list_lights returns all lights and supports filtering by area name.
    list_tool = tools_by_name["fsl_list_lights"]
    all_lights = _extract_tool_data(
        await list_tool.async_call(
            hass,
            llm.ToolInput(tool_name="fsl_list_lights", tool_args={}),
            llm_ctx,
        )
    )
    assert all_lights["count"] == 4
    assert [light["short_addr"] for light in all_lights["lights"]] == [1, 2, 3, 264]

    lr_lights = _extract_tool_data(
        await list_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="fsl_list_lights", tool_args={"area": "living room"}
            ),
            llm_ctx,
        )
    )
    assert lr_lights["count"] == 2
    assert [light["short_addr"] for light in lr_lights["lights"]] == [1, 2]

    # 2. fsl_group_control_lights turns on separate lights [1, 3, 264] via Type 19 + Type 13.
    group_tool = tools_by_name["fsl_group_control_lights"]
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    control_result = _extract_tool_data(
        await group_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="fsl_group_control_lights",
                tool_args={
                    "action": "turn_on",
                    "entity_ids": ["light.living_room_white_bulb"],
                    "short_addrs": [3, 264],
                },
            ),
            llm_ctx,
        )
    )
    assert control_result["short_addrs"] == [1, 3, 264]
    assert len(mock_gateway.temp_group_commands) == 2
    assert len(mock_gateway.group_control_commands) == 1
    assert mock_gateway.group_control_commands[0][2] == b"\x80"
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    assert hass.states.get("light.bedroom_rgb_strip").state == STATE_ON
    assert hass.states.get("light.bedroom_extended_rgbcw_lamp").state == STATE_ON

    # 3. fsl_group_control_lights by area name ("Living Room") turns off Living Room lights.
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    off_result = _extract_tool_data(
        await group_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="fsl_group_control_lights",
                tool_args={"action": "turn_off", "area_ids": ["Living Room"]},
            ),
            llm_ctx,
        )
    )
    assert off_result["short_addrs"] == [1, 2]
    assert mock_gateway.group_control_commands[0][2] == b"\x00"
    assert hass.states.get("light.living_room_white_bulb").state == STATE_OFF
    assert hass.states.get("light.living_room_main_ceiling").state == STATE_OFF

    # 4. Invalid tool args surface cleanly as ServiceValidationError.
    with pytest.raises(ServiceValidationError):
        await group_tool.async_call(
            hass,
            llm.ToolInput(
                tool_name="fsl_group_control_lights",
                tool_args={"action": "invalid_action", "short_addrs": [1]},
            ),
            llm_ctx,
        )

    # 5. Unloading the last FSL entry cleanly unregisters the LLM API.
    await hass.config_entries.async_unload(fsl_entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]


async def test_multi_gateway_group_control_and_llm_lifecycle(
    hass: HomeAssistant,
    mock_gateway: MockUdpGateway,
    mock_session: MagicMock,
    fsl_entry: MockConfigEntry,
) -> None:
    """Partition multi-gateway targets cleanly and keep LLM API alive until last entry unloads."""
    entry2 = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="aa:bb:cc:dd:ee:02",
        title="FSL Gateway 2",
        data={
            CONF_HOST: "192.168.1.51",
            CONF_PORT: DEFAULT_UDP_PORT,
            CONF_CLIENT_MAC: "02:00:00:00:00:55",
            CONF_GATEWAY_MAC: "aa:bb:cc:dd:ee:02",
        },
    )
    entry2.add_to_hass(hass)

    gw2_devlist = [
        {
            "did": "00000000000000000000aabbccddee02",
            "pid": make_spid(43500),
            "devname": "FSL Gateway 2",
            "room": "Whole House",
            "roomId": 0,
            "version": "1.0.0",
        },
        {
            "did": "00000000000000000000aabbccddee02",
            "sdid": "sdid_gw2_1",
            "shortaddr": "1",
            "spid": make_spid(43049),
            "type_no": 332,
            "blecatetory": "LIGHT",
            "devname": "Porch Lamp",
            "room": "Porch",
            "roomId": 1,
            "version": "4.1.0.2056.58",
            "ignoreflag": False,
        },
    ]
    manifest1 = encode_manifest(make_sample_devlist())
    manifest2 = encode_manifest(
        gw2_devlist,
        roomlist=[{"roomId": 0, "roomName": "Whole House"}, {"roomId": 1, "roomName": "Porch"}],
        scenelist=[],
    )
    mock_session.get.side_effect = [
        wrap_http_request(build_http_response(manifest1)),
        wrap_http_request(build_http_response(manifest2)),
    ]

    with patch(
        "custom_components.ha_fsl_zhixing.async_get_clientsession",
        return_value=mock_session,
    ):
        assert await hass.config_entries.async_setup(fsl_entry.entry_id)
        await hass.async_block_till_done()
        if entry2.state.name != "LOADED":
            assert await hass.config_entries.async_setup(entry2.entry_id)
            await hass.async_block_till_done()

    # Ambiguous short_addr=1 across two gateways raises a clear validation error without entry_id.
    with pytest.raises(ServiceValidationError, match="multiple FSL gateways"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            {"action": "turn_on", "short_addrs": [1]},
            blocking=True,
        )

    # Targeting entities spanning both gateways sends Type 19 + Type 13 to each gateway.
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    result = await hass.services.async_call(
        DOMAIN,
        SERVICE_GROUP_CONTROL,
        {
            "action": "turn_on",
            ATTR_ENTITY_ID: [
                "light.living_room_white_bulb",
                "light.porch_porch_lamp",
            ],
        },
        blocking=True,
        return_response=True,
    )
    assert result is not None
    assert len(result["groups"]) == 2
    assert len(mock_gateway.group_control_commands) == 2

    # Unloading entry2 keeps LLM API registered while fsl_entry is still loaded.
    await hass.config_entries.async_unload(entry2.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN in [api.id for api in llm.async_get_apis(hass)]

    # Unloading final entry unregisters LLM API.
    await hass.config_entries.async_unload(fsl_entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in [api.id for api in llm.async_get_apis(hass)]
