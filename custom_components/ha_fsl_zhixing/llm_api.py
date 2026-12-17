"""Group control execution helpers and Home Assistant LLM API for FSL lights."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field as dc_field
from typing import Any, override

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar, llm
from homeassistant.util.json import JsonObjectType

from .const import (
    DOMAIN,
    GROUP_ACTION_TURN_OFF,
    GROUP_ACTION_TURN_ON,
    MAX_KELVIN,
    MIN_KELVIN,
)
from .coordinator import FSLDataUpdateCoordinator, FSLGroupControlResult

try:
    import probatio
except ImportError:  # pragma: no cover - fallback for older HA versions
    probatio = None  # type: ignore[assignment]

LLM_API_ID = DOMAIN
LLM_API_NAME = "FSL"
API_PROMPT = (
    "Tools for inspecting and simultaneously controlling groups of FSL BLE smart "
    "lights using gateway temporary groups (Type 19 + Type 13). Use "
    "fsl_list_lights to discover light entity_ids, areas, and short_addrs, and "
    "use fsl_group_control_lights whenever turning on, turning off, dimming, or "
    "recoloring multiple specific FSL lights together so they actuate in sync."
)

_USE_PROBATIO = probatio is not None and isinstance(
    getattr(llm.Tool, "parameters", None), probatio.Schema
)


def _get_loaded_entries(
    hass: HomeAssistant, entry_id: str | None = None
) -> list[ConfigEntry[FSLDataUpdateCoordinator]]:
    """Return loaded FSL config entries, validated against an optional entry_id."""
    if entry_id is not None:
        entry = hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            raise ServiceValidationError(f"FSL config entry {entry_id} is not loaded")
        return [entry]

    entries: list[ConfigEntry[FSLDataUpdateCoordinator]] = (
        hass.config_entries.async_loaded_entries(DOMAIN)
    )
    if not entries:
        raise ServiceValidationError("No loaded FSL gateway entries found")
    return entries


def _resolve_area(hass: HomeAssistant, area_ref: str) -> ar.AreaEntry | None:
    """Resolve an area by exact HA area_id or case-insensitive area name."""
    area_reg = ar.async_get(hass)
    area = area_reg.async_get_area(area_ref)
    if area is not None:
        return area
    area = area_reg.async_get_area_by_name(area_ref)
    if area is not None:
        return area
    normalized = area_ref.strip().lower()
    for candidate in area_reg.async_list_areas():
        if candidate.name.strip().lower() == normalized:
            return candidate
    return None


def _ensure_area_groups_fresh(coordinator: FSLDataUpdateCoordinator) -> None:
    """Ensure coordinator entity/area lookup maps are populated before resolving."""
    if coordinator.data and not coordinator._addr_by_entity_id:  # noqa: SLF001
        coordinator.async_refresh_area_groups()


def async_list_fsl_lights(
    hass: HomeAssistant,
    *,
    area: str | None = None,
    entry_id: str | None = None,
) -> list[dict[str, Any]]:
    """List available FSL lights with entity_id, area, short_addr, and state."""
    entries = _get_loaded_entries(hass, entry_id)
    area_reg = ar.async_get(hass)

    target_area_id: str | None = None
    if area is not None and area.strip():
        resolved_area = _resolve_area(hass, area.strip())
        if resolved_area is None:
            raise ServiceValidationError(f"Unknown area: {area}")
        target_area_id = resolved_area.id

    lights: list[dict[str, Any]] = []
    for entry in entries:
        coordinator = entry.runtime_data
        _ensure_area_groups_fresh(coordinator)
        for short_addr, device in sorted(coordinator.data.items()):
            entity_id = coordinator.entity_id_for_addr(short_addr)
            if entity_id is None:
                continue
            resolved_area_id = coordinator.area_id_for_addr(short_addr)
            if target_area_id is not None and resolved_area_id != target_area_id:
                continue
            area_entry = (
                area_reg.async_get_area(resolved_area_id)
                if resolved_area_id is not None
                else None
            )
            cached_state = coordinator.states.get(short_addr)
            ha_state = hass.states.get(entity_id)
            state_str = (
                ha_state.state
                if ha_state is not None
                else (
                    ("on" if cached_state.is_on else "off")
                    if cached_state is not None
                    else "unknown"
                )
            )
            item: dict[str, Any] = {
                "entity_id": entity_id,
                "name": device.name,
                "short_addr": short_addr,
                "entry_id": entry.entry_id,
                "area_id": resolved_area_id,
                "area_name": area_entry.name if area_entry is not None else None,
                "state": state_str,
                "supported_color_modes": sorted(
                    str(mode) for mode in device.spec.supported_color_modes
                ),
            }
            if cached_state is not None:
                if cached_state.brightness_ha is not None:
                    item["brightness"] = cached_state.brightness_ha
                if cached_state.color_temp_kelvin is not None:
                    item["color_temp_kelvin"] = cached_state.color_temp_kelvin
                if cached_state.rgb_color is not None:
                    item["rgb_color"] = list(cached_state.rgb_color)
            lights.append(item)

    return lights


async def async_execute_group_control(
    hass: HomeAssistant,
    *,
    action: str,
    entity_ids: Iterable[str] | None = None,
    short_addrs: Iterable[int] | None = None,
    area_ids: Iterable[str] | None = None,
    brightness: int | None = None,
    brightness_pct: int | None = None,
    color_temp_kelvin: int | None = None,
    rgb_color: Iterable[int] | None = None,
    transition: float | None = None,
    entry_id: str | None = None,
) -> dict[str, Any]:
    """Validate targets and send Type 19 + Type 13 temporary group control."""
    if action not in (GROUP_ACTION_TURN_ON, GROUP_ACTION_TURN_OFF):
        raise ServiceValidationError(
            f"Invalid action '{action}': expected '{GROUP_ACTION_TURN_ON}' or "
            f"'{GROUP_ACTION_TURN_OFF}'"
        )
    is_on = action == GROUP_ACTION_TURN_ON

    if brightness is not None and brightness_pct is not None:
        raise ServiceValidationError(
            "Specify either brightness or brightness_pct, not both"
        )
    if brightness_pct is not None:
        if not 1 <= brightness_pct <= 100:
            raise ServiceValidationError(
                f"brightness_pct must be between 1 and 100, got {brightness_pct}"
            )
        brightness = max(1, min(255, round(brightness_pct * 255 / 100)))
    elif brightness is not None and not 1 <= brightness <= 255:
        raise ServiceValidationError(
            f"brightness must be between 1 and 255, got {brightness}"
        )

    normalized_rgb: tuple[int, int, int] | None = None
    if rgb_color is not None:
        rgb_list = [int(channel) for channel in rgb_color]
        if len(rgb_list) != 3 or any(not 0 <= ch <= 255 for ch in rgb_list):
            raise ServiceValidationError(
                "rgb_color must contain exactly 3 integers between 0 and 255"
            )
        normalized_rgb = (rgb_list[0], rgb_list[1], rgb_list[2])

    if color_temp_kelvin is not None and normalized_rgb is not None:
        raise ServiceValidationError(
            "Specify either color_temp_kelvin or rgb_color, not both"
        )
    if color_temp_kelvin is not None and not MIN_KELVIN <= color_temp_kelvin <= MAX_KELVIN:
        raise ServiceValidationError(
            f"color_temp_kelvin must be between {MIN_KELVIN} and {MAX_KELVIN}, "
            f"got {color_temp_kelvin}"
        )
    if transition is not None and transition < 0:
        raise ServiceValidationError(
            f"transition must be non-negative, got {transition}"
        )
    if not is_on and (
        brightness is not None
        or color_temp_kelvin is not None
        or normalized_rgb is not None
    ):
        raise ServiceValidationError(
            "brightness, color_temp_kelvin, and rgb_color are only valid when action is 'turn_on'"
        )

    raw_entities = [entity_ids] if isinstance(entity_ids, str) else (entity_ids or ())
    raw_areas = [area_ids] if isinstance(area_ids, str) else (area_ids or ())
    entity_list = [eid.strip().lower() for eid in raw_entities if str(eid).strip()]
    area_list = [aid.strip() for aid in raw_areas if str(aid).strip()]
    addr_list = [int(addr) for addr in (short_addrs or ())]

    if not entity_list and not area_list and not addr_list:
        raise ServiceValidationError(
            "At least one of entity_id(s), area_id(s), or short_addrs must be provided"
        )

    entries = _get_loaded_entries(hass, entry_id)
    entry_by_id = {entry.entry_id: entry for entry in entries}
    for entry in entries:
        _ensure_area_groups_fresh(entry.runtime_data)

    targets_by_entry: dict[str, set[int]] = {}

    for target_entity_id in entity_list:
        matched_entry_id: str | None = None
        matched_addr: int | None = None
        for entry in entries:
            addr = entry.runtime_data.short_addr_for_entity_id(target_entity_id)
            if addr is not None:
                matched_entry_id = entry.entry_id
                matched_addr = addr
                break
        if matched_entry_id is None or matched_addr is None:
            raise ServiceValidationError(
                f"Unknown or non-FSL light entity: {target_entity_id}"
            )
        targets_by_entry.setdefault(matched_entry_id, set()).add(matched_addr)

    for area_ref in area_list:
        resolved_area = _resolve_area(hass, area_ref)
        if resolved_area is None:
            raise ServiceValidationError(f"Unknown area: {area_ref}")
        found_any = False
        for entry in entries:
            area_addrs = entry.runtime_data.area_groups.get(resolved_area.id)
            if area_addrs:
                targets_by_entry.setdefault(entry.entry_id, set()).update(area_addrs)
                found_any = True
        if not found_any:
            raise ServiceValidationError(
                f"No FSL lights found in area '{resolved_area.name}'"
            )

    for addr in addr_list:
        if not 1 <= addr <= 0xFFFF:
            raise ServiceValidationError(
                f"Short address must be between 1 and 65535, got {addr}"
            )
        matches = [entry for entry in entries if addr in entry.runtime_data.data]
        if not matches:
            raise ServiceValidationError(f"Unknown FSL light short address: {addr}")
        if len(matches) > 1:
            raise ServiceValidationError(
                f"Short address {addr} exists on multiple FSL gateways; "
                "specify entry_id or use entity_id"
            )
        targets_by_entry.setdefault(matches[0].entry_id, set()).add(addr)

    ordered_entry_ids = sorted(targets_by_entry)

    async def _run_entry(eid: str) -> tuple[str, FSLGroupControlResult]:
        coordinator = entry_by_id[eid].runtime_data
        result = await coordinator.async_group_control_lights(
            targets_by_entry[eid],
            is_on=is_on,
            brightness=brightness,
            color_temp_kelvin=color_temp_kelvin,
            rgb_color=normalized_rgb,
            transition=transition,
            update_optimistic=True,
        )
        return eid, result

    results = await asyncio.gather(*(_run_entry(eid) for eid in ordered_entry_ids))

    controlled_entities: set[str] = set()
    all_short_addrs: list[int] = []
    groups_summary: list[dict[str, Any]] = []
    for eid, result in results:
        coordinator = entry_by_id[eid].runtime_data
        for addr in result.short_addrs:
            all_short_addrs.append(addr)
            if ent_id := coordinator.entity_id_for_addr(addr):
                controlled_entities.add(ent_id)
        groups_summary.append(
            {
                "entry_id": eid,
                "group_id": result.group_id,
                "short_addrs": list(result.short_addrs),
            }
        )

    return {
        "action": action,
        "controlled_entities": sorted(controlled_entities),
        "short_addrs": sorted(set(all_short_addrs)),
        "groups": groups_summary,
    }


def _wrap_tool_result(data: JsonObjectType) -> Any:
    """Wrap tool output in llm.ToolResult on HA versions that provide it."""
    if hasattr(llm, "ToolResult"):
        return llm.ToolResult(data=data)
    return data


def _build_list_lights_schema() -> Any:
    """Build parameter schema for fsl_list_lights (probatio or voluptuous)."""
    if _USE_PROBATIO and probatio is not None:
        return probatio.Schema(
            {
                probatio.Optional(
                    "area",
                    description="Optional Home Assistant area ID or area name to filter lights.",
                ): str,
                probatio.Optional(
                    "entry_id",
                    description="Optional FSL gateway config entry ID.",
                ): str,
            }
        )
    return vol.Schema(
        {
            vol.Optional("area"): str,
            vol.Optional("entry_id"): str,
        }
    )


def _build_group_control_schema() -> Any:
    """Build parameter schema for fsl_group_control_lights (probatio or voluptuous)."""
    if _USE_PROBATIO and probatio is not None:
        return probatio.Schema(
            {
                probatio.Required(
                    "action",
                    description="Action to execute on all selected FSL lights ('turn_on' or 'turn_off').",
                ): probatio.In([GROUP_ACTION_TURN_ON, GROUP_ACTION_TURN_OFF]),
                probatio.Optional(
                    "entity_ids",
                    description="List of Home Assistant FSL light entity IDs to control together.",
                ): [str],
                probatio.Optional(
                    "short_addrs",
                    description="List of FSL BLE short addresses (integers, e.g. [1, 3, 4]) to control together.",
                ): [probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=0xFFFF))],
                probatio.Optional(
                    "area_ids",
                    description="List of Home Assistant area IDs or area names whose FSL lights should be controlled together.",
                ): [str],
                probatio.Optional(
                    "brightness",
                    description="Target brightness (1-255). Valid only with action 'turn_on'.",
                ): probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=255)),
                probatio.Optional(
                    "brightness_pct",
                    description="Target brightness percentage (1-100). Valid only with action 'turn_on'.",
                ): probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=100)),
                probatio.Optional(
                    "color_temp_kelvin",
                    description=f"Target color temperature in Kelvin ({MIN_KELVIN}-{MAX_KELVIN}). Valid only with action 'turn_on'.",
                ): probatio.All(
                    probatio.Coerce(int),
                    probatio.Range(min=MIN_KELVIN, max=MAX_KELVIN),
                ),
                probatio.Optional(
                    "rgb_color",
                    description="Target RGB color as [red, green, blue] (0-255 each). Valid only with action 'turn_on'.",
                ): probatio.All(
                    [probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=255))],
                    probatio.Length(min=3, max=3),
                ),
                probatio.Optional(
                    "transition",
                    description="Optional fade transition in seconds (0 for instant, >0 for smooth fade when supported).",
                ): probatio.All(probatio.Coerce(float), probatio.Range(min=0)),
                probatio.Optional(
                    "entry_id",
                    description="Optional FSL gateway config entry ID (useful when multiple gateways share short addresses).",
                ): str,
            }
        )
    return vol.Schema(
        {
            vol.Required("action"): vol.In([GROUP_ACTION_TURN_ON, GROUP_ACTION_TURN_OFF]),
            vol.Optional("entity_ids"): [str],
            vol.Optional("short_addrs"): [
                vol.All(vol.Coerce(int), vol.Range(min=1, max=0xFFFF))
            ],
            vol.Optional("area_ids"): [str],
            vol.Optional("brightness"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=255)
            ),
            vol.Optional("brightness_pct"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=100)
            ),
            vol.Optional("color_temp_kelvin"): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_KELVIN, max=MAX_KELVIN)
            ),
            vol.Optional("rgb_color"): vol.All(
                [vol.All(vol.Coerce(int), vol.Range(min=0, max=255))],
                vol.Length(min=3, max=3),
            ),
            vol.Optional("transition"): vol.All(vol.Coerce(float), vol.Range(min=0)),
            vol.Optional("entry_id"): str,
        }
    )


def _validate_tool_args(schema: Any, raw_args: dict[str, Any]) -> dict[str, Any]:
    """Validate LLM tool arguments and convert schema errors into HomeAssistantError."""
    error_types: tuple[type[Exception], ...] = (
        (vol.Invalid, probatio.Invalid) if probatio is not None else (vol.Invalid,)
    )
    try:
        validated: dict[str, Any] = schema(raw_args)
    except error_types as err:
        raise ServiceValidationError(str(err)) from err
    return validated


class FSLListLightsTool(llm.Tool):
    """LLM tool listing available FSL lights, their Areas, and short addresses."""

    name = "fsl_list_lights"
    title = "List FSL lights"
    description = (
        "List available FSL smart lights with their entity_id, name, area, "
        "short_addr, current state, and supported color modes."
    )
    integration = DOMAIN

    def __init__(self) -> None:
        """Initialize tool schema and annotations."""
        self.parameters = _build_list_lights_schema()
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(
                read_only=True,
                destructive=False,
                idempotent=True,
                open_world=False,
            )

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        """Return matching FSL light descriptors."""
        args = _validate_tool_args(self.parameters, dict(tool_input.tool_args))
        lights = async_list_fsl_lights(
            hass,
            area=args.get("area"),
            entry_id=args.get("entry_id"),
        )
        return _wrap_tool_result({"lights": lights, "count": len(lights)})


class FSLGroupControlLightsTool(llm.Tool):
    """LLM tool creating a Type 19 temporary group and sending Type 13 control."""

    name = "fsl_group_control_lights"
    title = "Group control FSL lights"
    description = (
        "Simultaneously control one or more FSL smart lights by creating an "
        "ephemeral gateway temporary group (Type 19) and sending a single group "
        "control command (Type 13). Specify targets using entity_ids, "
        "short_addrs (e.g. [1, 3, 4]), and/or area_ids."
    )
    integration = DOMAIN

    def __init__(self) -> None:
        """Initialize tool schema and annotations."""
        self.parameters = _build_group_control_schema()
        if hasattr(llm, "ToolAnnotations"):
            self.annotations = llm.ToolAnnotations(
                read_only=False,
                destructive=False,
                idempotent=True,
                open_world=False,
            )

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        """Create a temporary group for selected FSL lights and send group control."""
        args = _validate_tool_args(self.parameters, dict(tool_input.tool_args))
        result = await async_execute_group_control(
            hass,
            action=args["action"],
            entity_ids=args.get("entity_ids"),
            short_addrs=args.get("short_addrs"),
            area_ids=args.get("area_ids"),
            brightness=args.get("brightness"),
            brightness_pct=args.get("brightness_pct"),
            color_temp_kelvin=args.get("color_temp_kelvin"),
            rgb_color=args.get("rgb_color"),
            transition=args.get("transition"),
            entry_id=args.get("entry_id"),
        )
        return _wrap_tool_result(result)


@dataclass(kw_only=True)
class FSLLLMAPI(llm.API):
    """Home Assistant LLM API exposing FSL temporary group control tools."""

    _tools: list[llm.Tool] = dc_field(init=False)

    def __post_init__(self) -> None:
        """Build tool instances once for reuse across conversation turns."""
        self._tools = [FSLListLightsTool(), FSLGroupControlLightsTool()]

    @override
    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return an API instance with FSL group control tools."""
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=self._tools,
        )


@callback
def async_register_llm_api(hass: HomeAssistant) -> CALLBACK_TYPE:
    """Register the FSL LLM API and return a callback to unregister it."""
    try:
        return llm.async_register_api(
            hass,
            FSLLLMAPI(
                hass=hass,
                id=LLM_API_ID,
                name=LLM_API_NAME,
            ),
        )
    except HomeAssistantError:
        # Already registered (e.g. concurrent setup of multiple gateways).
        return lambda: None
