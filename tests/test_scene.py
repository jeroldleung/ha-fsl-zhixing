"""Tests for FSL scene synchronization, area placement, and ALL ON/OFF coalescing."""

from unittest.mock import MagicMock, patch

import pytest

from homeassistant.components.light import ATTR_BRIGHTNESS, DOMAIN as LIGHT_DOMAIN
from homeassistant.components.scene import DOMAIN as SCENE_DOMAIN
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er

from custom_components.ha_fsl_zhixing.catalog import (
    classify_power_scene,
    encode_manifest_scene_id,
    parse_scene,
)
from custom_components.ha_fsl_zhixing.const import (
    CONF_USE_SCENE_ALL_ON_OFF,
    DOMAIN,
    SCENE_KIND_ALL_OFF,
    SCENE_KIND_ALL_ON,
    SERVICE_RELOAD_DEVICES,
)

from .conftest import (
    GATEWAY_DID,
    MockConfigEntry,
    MockUdpGateway,
    build_http_response,
    decode_mask_addrs,
    encode_manifest,
    make_sample_devlist,
    make_sample_scenelist,
    make_spid,
    wrap_http_request,
)


@pytest.mark.parametrize(
    ("name", "image", "expected_kind"),
    [
        pytest.param("Turn All On", "icon_scene_all_on", SCENE_KIND_ALL_ON, id="icon-all-on"),
        pytest.param("Turn All Off", "icon_scene_all_off", SCENE_KIND_ALL_OFF, id="icon-all-off"),
        pytest.param("全开", "", SCENE_KIND_ALL_ON, id="zh-all-on"),
        pytest.param("灯光全关", "", SCENE_KIND_ALL_OFF, id="zh-lights-all-off"),
        pytest.param("All On", "custom", SCENE_KIND_ALL_ON, id="en-all-on"),
        pytest.param("All Lights Off", "", SCENE_KIND_ALL_OFF, id="en-all-lights-off"),
        pytest.param("Cozy", "icon_scene_cozy", None, id="custom-scene"),
    ],
)
def test_classify_power_scene(
    name: str, image: str, expected_kind: str | None
) -> None:
    """Identify ALL ON / ALL OFF scenes by icon tag and normalized English/Chinese names."""
    assert classify_power_scene(name, image) == expected_kind


def test_parse_scene_and_scene_id_encoding() -> None:
    """Encode both pre-shifted (65537) and unshifted (moduleid=1, roomId=1) scene IDs."""
    assert encode_manifest_scene_id(1, 0) == 0x000001
    assert encode_manifest_scene_id(65537, 1) == 0x010001
    assert encode_manifest_scene_id(1, 1) == 0x010001
    assert encode_manifest_scene_id(0, 0) is None
    assert encode_manifest_scene_id(0x1000000, 0) is None

    room_map = {0: "Whole House", 1: "Living Room"}
    parsed = parse_scene(
        {
            "moduleid": "2",
            "name": "Turn All Off",
            "image": "icon_scene_all_off",
            "roomId": 1,
            "ignoreflag": False,
            "moduledev": [{"did": GATEWAY_DID, "sdid": "sdid_332"}],
        },
        room_map,
    )
    assert parsed is not None
    assert parsed.scene_id == 0x010002
    assert parsed.room_name == "Living Room"
    assert parsed.kind == SCENE_KIND_ALL_OFF
    assert parsed.device_sdids == ("sdid_332",)

    assert (
        parse_scene(
            {"moduleid": "3", "name": "Hidden", "roomId": 1, "ignoreflag": True},
            room_map,
            filter_ignored=True,
        )
        is None
    )


async def test_scenes_created_and_placed_in_areas(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    area_registry: ar.AreaRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Create HA scene entities from scenelist and assign each room scene to its Area."""
    living_room = area_registry.async_get_area_by_name("Living Room")
    bedroom = area_registry.async_get_area_by_name("Bedroom")
    assert living_room is not None
    assert bedroom is not None
    assert area_registry.async_get_area_by_name("Whole House") is None

    # Whole House scenes exist at home level without an Area.
    whole_on = entity_registry.async_get("scene.whole_house_turn_all_on")
    whole_off = entity_registry.async_get("scene.whole_house_turn_all_off")
    assert whole_on is not None
    assert whole_off is not None
    assert whole_on.area_id is None
    assert whole_off.area_id is None

    # Room scenes are placed in their corresponding Areas.
    lr_on = entity_registry.async_get("scene.living_room_turn_all_on")
    lr_off = entity_registry.async_get("scene.living_room_turn_all_off")
    lr_cozy = entity_registry.async_get("scene.living_room_cozy")
    assert lr_on is not None and lr_on.area_id == living_room.id
    assert lr_off is not None and lr_off.area_id == living_room.id
    assert lr_cozy is not None and lr_cozy.area_id == living_room.id

    br_scenes = [
        entry
        for entry in entity_registry.entities.values()
        if entry.domain == SCENE_DOMAIN and entry.area_id == bedroom.id
    ]
    assert len(br_scenes) == 2

    # Ignored scene (131075) is filtered out when filter_ignored=True.
    assert entity_registry.async_get("scene.bedroom_ignored_scene") is None


async def test_scene_activation_sends_type11_updates_state_and_polls(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
) -> None:
    """Activating an FSL scene sends Type 11, updates optimistic state, and triggers poll."""
    coordinator = setup_fsl.runtime_data
    mock_gateway.scene_commands.clear()
    mock_gateway.status_triggers.clear()

    with patch("custom_components.ha_fsl_zhixing.coordinator.SCENE_STATUS_POLL_DELAY", 0):
        await hass.services.async_call(
            SCENE_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: "scene.living_room_turn_all_on"},
            blocking=True,
        )
        assert coordinator._scene_poll_task is not None  # noqa: SLF001
        await coordinator._scene_poll_task  # noqa: SLF001
        await hass.async_block_till_done()

    assert mock_gateway.scene_commands == [0x010001]
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    assert hass.states.get("light.living_room_main_ceiling").state == STATE_ON
    # Bedroom lights should remain untouched by Living Room scene.
    assert hass.states.get("light.bedroom_rgb_strip").state != STATE_ON
    assert len(mock_gateway.status_triggers) >= 1

    # Activating Whole House Turn All Off updates all lights optimistically to OFF.
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        SCENE_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: "scene.whole_house_turn_all_off"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x000002]
    assert hass.states.get("light.living_room_white_bulb").state == STATE_OFF
    assert hass.states.get("light.living_room_main_ceiling").state == STATE_OFF
    assert hass.states.get("light.bedroom_rgb_strip").state == STATE_OFF
    assert hass.states.get("light.bedroom_extended_rgbcw_lamp").state == STATE_OFF

    # Transport timeout surfaces as HomeAssistantError.
    mock_gateway.drop_scene = True
    with (
        patch("custom_components.ha_fsl_zhixing.transport.REQUEST_TIMEOUT", 0.01),
        pytest.raises(HomeAssistantError, match="Failed to activate FSL scene"),
    ):
        await hass.services.async_call(
            SCENE_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: "scene.living_room_cozy"},
            blocking=True,
        )


async def test_default_light_all_on_off_uses_group_control_when_scene_option_disabled(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
    area_registry: ar.AreaRegistry,
) -> None:
    """Use Type 19 + Type 13 group control (not Type 11 scenes) when use_scene_all_on_off is False."""
    assert setup_fsl.runtime_data.use_scene_all_on_off is False
    living_room = area_registry.async_get_area_by_name("Living Room")
    assert living_room is not None

    # Whole House ALL ON sends Type 19 + Type 13 group control, not Type 11 scenes or Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: "all"}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == []
    assert mock_gateway.control_commands == []
    assert len(mock_gateway.group_control_commands) == 1
    group_id, category_pid, ctrl = mock_gateway.group_control_commands[0]
    assert category_pid == 0x2AA8
    assert ctrl == b"\x80"
    grouped_addrs = sorted(
        addr
        for tg_gid, start_addr, _cookie, mask in mock_gateway.temp_group_commands
        if tg_gid == group_id
        for addr in decode_mask_addrs(start_addr, mask)
    )
    assert grouped_addrs == [1, 2, 3, 264]

    # Area ALL OFF sends Type 19 + Type 13 group 0x00 command, not Type 11 scene or Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    mock_gateway.temp_group_commands.clear()
    mock_gateway.group_control_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_OFF, {ATTR_AREA_ID: living_room.id}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == []
    assert mock_gateway.control_commands == []
    assert len(mock_gateway.temp_group_commands) == 1
    tg_gid, start_addr, _cookie, mask = mock_gateway.temp_group_commands[0]
    assert decode_mask_addrs(start_addr, mask) == [1, 2]
    assert mock_gateway.group_control_commands == [(tg_gid, 0x2AA8, b"\x00")]


async def test_default_light_all_on_off_matches_whole_house_and_area_scenes(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_gateway: MockUdpGateway,
    area_registry: ar.AreaRegistry,
) -> None:
    """Coalesce HA light ALL ON / ALL OFF calls to Type 11 scenes when option is enabled."""
    setup_fsl.runtime_data.use_scene_all_on_off = True
    living_room = area_registry.async_get_area_by_name("Living Room")
    assert living_room is not None

    # 1. Whole House ALL ON (entity_id="all") -> 1 Type 11 (0x000001), 0 Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: "all"}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x000001]
    assert mock_gateway.control_commands == []
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    assert hass.states.get("light.bedroom_extended_rgbcw_lamp").state == STATE_ON

    # 2. Whole House ALL OFF (entity_id="all") -> 1 Type 11 (0x000002), 0 Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: "all"}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x000002]
    assert mock_gateway.control_commands == []
    assert hass.states.get("light.living_room_white_bulb").state == STATE_OFF
    assert hass.states.get("light.bedroom_rgb_strip").state == STATE_OFF

    # 3. Area ALL ON (area_id=living_room.id) -> 1 Type 11 (0x010001), 0 Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_AREA_ID: living_room.id}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x010001]
    assert mock_gateway.control_commands == []
    assert hass.states.get("light.living_room_white_bulb").state == STATE_ON
    assert hass.states.get("light.living_room_main_ceiling").state == STATE_ON
    assert hass.states.get("light.bedroom_rgb_strip").state == STATE_OFF

    # 4. Area ALL OFF while Bedroom is already OFF -> STILL Living Room scene (0x010002), NOT Whole House.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_OFF, {ATTR_AREA_ID: living_room.id}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x010002]
    assert mock_gateway.control_commands == []
    assert hass.states.get("light.living_room_white_bulb").state == STATE_OFF
    assert hass.states.get("light.living_room_main_ceiling").state == STATE_OFF

    # 5. Parameterized Area turn_on (brightness=128) -> bypasses scene, uses Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_AREA_ID: living_room.id, ATTR_BRIGHTNESS: 128},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == []
    assert sorted(addr for addr, _ in mock_gateway.control_commands) == [1, 2]

    # 6. Single-light turn_off -> uses Type 9, not Type 11 scene.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: "light.living_room_white_bulb"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == []
    assert mock_gateway.control_commands == [(1, b"\x00")]


async def test_partial_room_off_coalescing_and_fallback(
    hass: HomeAssistant,
    mock_gateway: MockUdpGateway,
    mock_session: MagicMock,
    fsl_entry: MockConfigEntry,
) -> None:
    """Coalesce partial room OFF only when remaining room lights are already OFF."""
    three_lr_lights = [
        *make_sample_devlist(),
        {
            "did": GATEWAY_DID,
            "sdid": "sdid_lr_3",
            "shortaddr": "4",
            "spid": make_spid(43051),
            "type_no": 304,
            "dev_version": "4",
            "blecatetory": "CWLIGHT",
            "devname": "Third Lamp",
            "room": "Living Room",
            "roomId": 1,
            "version": "4.1.0.2056.58",
            "ignoreflag": False,
        },
    ]
    # Omit Whole House scenes to also verify per-room scene fallback on entity_id="all".
    room_only_scenes = [s for s in make_sample_scenelist() if s["roomId"] != 0]
    manifest = encode_manifest(three_lr_lights, scenelist=room_only_scenes)
    mock_session.get.return_value = wrap_http_request(build_http_response(manifest))
    hass.config_entries.async_update_entry(
        fsl_entry, options={CONF_USE_SCENE_ALL_ON_OFF: True}
    )

    with patch(
        "custom_components.ha_fsl_zhixing.async_get_clientsession",
        return_value=mock_session,
    ):
        assert await hass.config_entries.async_setup(fsl_entry.entry_id)
        await hass.async_block_till_done()

    # Turn ALL ON without Whole House scene -> coalesces to Room 1 + Room 2 Type 11 scenes.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: "all"}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x010001, 0x020001]
    assert mock_gateway.control_commands == []

    # Turn off 2 of 3 Living Room lights while 3rd is still ON -> falls back to Type 9.
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {
            ATTR_ENTITY_ID: [
                "light.living_room_white_bulb",
                "light.living_room_main_ceiling",
            ]
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == []
    assert sorted(addr for addr, _ in mock_gateway.control_commands) == [1, 2]
    assert hass.states.get("light.living_room_third_lamp").state == STATE_ON

    # Now turn on 1 & 2, turn off 3 -> turning off [1, 2] while 3 is already OFF uses Room 1 ALL OFF scene!
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: "light.living_room_third_lamp"},
        blocking=True,
    )
    mock_gateway.control_commands.clear()
    mock_gateway.scene_commands.clear()
    await hass.services.async_call(
        LIGHT_DOMAIN,
        SERVICE_TURN_OFF,
        {
            ATTR_ENTITY_ID: [
                "light.living_room_white_bulb",
                "light.living_room_main_ceiling",
            ]
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    assert mock_gateway.scene_commands == [0x010002]
    assert mock_gateway.control_commands == []


async def test_reload_devices_adds_new_scenes_and_assigns_area(
    hass: HomeAssistant,
    setup_fsl: MockConfigEntry,
    mock_session: MagicMock,
    area_registry: ar.AreaRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Reloading manifest via fsl.reload_devices adds new scenes and preserves manual area."""
    living_room = area_registry.async_get_area_by_name("Living Room")
    bedroom = area_registry.async_get_area_by_name("Bedroom")
    assert living_room is not None and bedroom is not None

    # Manually reassign one scene to Bedroom to verify reload preserves manual override.
    entity_registry.async_update_entity(
        "scene.living_room_cozy", area_id=bedroom.id
    )

    updated_scenes = [
        *make_sample_scenelist(),
        {
            "moduleid": "196609",
            "name": "Cooking",
            "image": "icon_scene_custom",
            "room": "Kitchen",
            "roomId": 3,
            "ignoreflag": False,
            "moduledev": [],
        },
    ]
    updated_manifest = encode_manifest(
        make_sample_devlist(),
        roomlist=[
            {"roomId": 0, "roomName": "Whole House"},
            {"roomId": 1, "roomName": "Living Room"},
            {"roomId": 2, "roomName": "Bedroom"},
            {"roomId": 3, "roomName": "Kitchen"},
        ],
        scenelist=updated_scenes,
    )
    mock_session.get.return_value = wrap_http_request(
        build_http_response(updated_manifest)
    )

    assert entity_registry.async_get("scene.kitchen_cooking") is None
    await hass.services.async_call(
        DOMAIN, SERVICE_RELOAD_DEVICES, blocking=True
    )
    await hass.async_block_till_done()

    kitchen = area_registry.async_get_area_by_name("Kitchen")
    assert kitchen is not None
    kitchen_scene = entity_registry.async_get("scene.kitchen_cooking")
    assert kitchen_scene is not None
    assert kitchen_scene.area_id == kitchen.id
    # User manual area override on Living Room Cozy was preserved.
    assert entity_registry.async_get("scene.living_room_cozy").area_id == bedroom.id
