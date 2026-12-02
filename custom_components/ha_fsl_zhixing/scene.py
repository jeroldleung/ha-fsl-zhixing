"""Scene platform for the FSL integration."""

from typing import Any, override

from homeassistant.components.scene import Scene
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FSLConfigEntry
from .catalog import FSLScene
from .const import SCENE_KIND_ALL_OFF, SCENE_KIND_ALL_ON
from .coordinator import FSLDataUpdateCoordinator

PARALLEL_UPDATES = 0

__all__ = ["FSLSceneEntity", "async_setup_entry"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FSLConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up FSL scenes and dynamically register scenes added on reload."""
    coordinator = entry.runtime_data
    known_scene_ids: set[int] = set()

    @callback
    def async_add_new_scenes() -> None:
        entities: list[FSLSceneEntity] = []
        for scene_id in coordinator.scenes:
            if scene_id not in known_scene_ids:
                known_scene_ids.add(scene_id)
                entities.append(FSLSceneEntity(coordinator, scene_id))
        if entities:
            async_add_entities(entities)

    async_add_new_scenes()
    entry.async_on_unload(coordinator.async_add_listener(async_add_new_scenes))


class FSLSceneEntity(CoordinatorEntity[FSLDataUpdateCoordinator], Scene):
    """Representation of an FSL gateway scene triggered via UDP Type 11/12."""

    def __init__(
        self,
        coordinator: FSLDataUpdateCoordinator,
        scene_id: int,
    ) -> None:
        """Initialize an FSL scene entity."""
        super().__init__(coordinator)
        self._scene_id = scene_id
        scene = coordinator.scenes[scene_id]
        self._fallback_scene = scene
        self._synced_area_id: str | None = None

        gw_key = coordinator.gateway.mac or coordinator.gateway.did or coordinator.host
        self._attr_unique_id = f"{gw_key}_scene_{scene_id}"

    @property
    def scene(self) -> FSLScene:
        """Return the latest scene metadata from the coordinator."""
        return self.coordinator.scenes.get(self._scene_id, self._fallback_scene)

    @property
    @override
    def name(self) -> str:
        """Return the display name prefixed with its room name when distinct."""
        scene = self.scene
        if scene.room_name and not scene.name.lower().startswith(
            scene.room_name.lower()
        ):
            return f"{scene.room_name} {scene.name}"
        return scene.name

    @property
    @override
    def icon(self) -> str | None:
        """Return a descriptive icon for ALL ON / ALL OFF scenes."""
        kind = self.scene.kind
        if kind == SCENE_KIND_ALL_ON:
            return "mdi:lightbulb-group"
        if kind == SCENE_KIND_ALL_OFF:
            return "mdi:lightbulb-group-off"
        return None

    @property
    @override
    def available(self) -> bool:
        """Return whether the gateway session and scene are active."""
        return (
            super().available
            and self.coordinator.gateway_available
            and self._scene_id in self.coordinator.scenes
        )

    @override
    async def async_added_to_hass(self) -> None:
        """Assign the scene entity to its room Area in the Entity Registry."""
        await super().async_added_to_hass()
        self._async_sync_area()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Refresh area assignment and entity state after manifest reloads."""
        self._async_sync_area()
        super()._handle_coordinator_update()

    @callback
    def _async_sync_area(self) -> None:
        """Place room-scoped scenes into their corresponding Home Assistant Area."""
        if not self.entity_id:
            return
        scene = self.scene
        ent_reg = er.async_get(self.hass)
        ent_entry = ent_reg.async_get(self.entity_id)
        if ent_entry is None:
            return

        if scene.room_id != 0 and scene.room_name:
            area_reg = ar.async_get(self.hass)
            area = area_reg.async_get_area_by_name(scene.room_name)
            if area is None:
                area = area_reg.async_get_or_create(scene.room_name)
            if ent_entry.area_id is None or ent_entry.area_id == self._synced_area_id:
                if ent_entry.area_id != area.id:
                    ent_reg.async_update_entity(self.entity_id, area_id=area.id)
                self._synced_area_id = area.id
        elif (
            self._synced_area_id is not None
            and ent_entry.area_id == self._synced_area_id
        ):
            ent_reg.async_update_entity(self.entity_id, area_id=None)
            self._synced_area_id = None

    @override
    async def async_activate(self, **kwargs: Any) -> None:
        """Activate this scene on the FSL gateway via UDP Type 11/12."""
        await self.coordinator.async_activate_scene(self._scene_id)
