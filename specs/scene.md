# Scene Platform & ALL ON / ALL OFF Synchronization

Home Assistant platform: `scene` (`custom_components/ha_fsl_zhixing/scene.py`)

Capability: synchronize FSL gateway scenes from the Type 5/6 manifest (`scenelist`), expose them as native Home Assistant `scene` entities placed into each room's Area, execute them locally via UDP **Type 11 / Type 12**, and coalesce Home Assistant default light ALL ON / ALL OFF commands onto matching gateway ALL ON / ALL OFF scenes.

## Manifest Parsing (`scenelist`)

Decode the Base64 `scenelist` entry from the Type 5/6 manifest:

- **Scene ID (`3`-byte Big-Endian `[GroupID, 0x00, SceneSeq]`):**
  - If `moduleid` already encodes the full 24-bit Scene ID (`> 0xFF`, e.g., `65537 = 0x010001` for Room `1`, Scene `1`), use it directly.
  - If `moduleid` is an 8-bit sequence number (`1–255`) with `roomId > 0`, encode `((roomId & 0xFF) << 16) | (moduleid & 0xFF)`.
  - If `roomId == 0` (Whole House), encode `moduleid` directly (e.g., `1 -> 00 00 01`).
- **Ignored Scenes:** Respect the `filter_ignored` option (`ignoreflag: true` scenes are excluded when filtering is enabled).
- **ALL ON / ALL OFF Classification:**
  - Match by `image` tag first (e.g., `icon_scene_all_on` -> `all_on`, `icon_scene_all_off` -> `all_off`).
  - Fall back to exact normalized English/Chinese scene names (e.g., `Turn All On`, `All On`, `全开`, `灯光全开`, `Turn All Off`, `All Off`, `全关`, `灯光全关`).

## Home Assistant Entity & Area Placement

- Expose each parsed scene as an `FSLSceneEntity` belonging to the FSL config entry (without attaching to the gateway device so entity IDs and Area assignments stay room-scoped rather than gateway-prefixed).
- **Naming:** Prefix with the room name when not already present (e.g., `Living Room Turn All On`, `Whole House Turn All On`) so identical scene names across rooms remain distinguishable and receive unique entity IDs.
- **Area Placement:**
  - For room-scoped scenes (`roomId != 0`), ensure the room's Home Assistant Area exists and assign the scene entity's `area_id` in the Entity Registry (preserving manual user area overrides on subsequent reloads).
  - For home-level scenes (`roomId == 0`, Whole House), leave `area_id` unset and do not create a `Whole House` Area.
- **Icons:** Use `mdi:lightbulb-group` for `all_on` scenes and `mdi:lightbulb-group-off` for `all_off` scenes.

## Scene Execution (Type 11 / Type 12) & State Sync

1. Transmit UDP **Type 11 (`0x000B`)** carrying the 3-byte Big-Endian Scene ID and await **Type 12 (`0x000C`)** ACK.
2. Surface transport errors as `HomeAssistantError`.
3. For `all_on` / `all_off` scenes, immediately apply an optimistic `is_on` update to all lights in the scene's scope (`roomId == 0` -> all gateway lights; `roomId > 0` -> lights in `roomId`) so the UI reflects power state without delay.
4. Schedule a short delayed (`0.5 s`) background **Type 17** status poll for the scene's target lights to synchronize exact brightness, color temperature, and RGB values from the BLE mesh.

## Default Light ALL ON / ALL OFF Scene Coalescing (Optional)

Controlled by the **`use_scene_all_on_off`** integration option (see [config-flow.md](./config-flow.md)):

- **Disabled (default, `false`):** Gateway Type 11 ALL ON/OFF scenes are not substituted automatically; Area and Whole House light ALL ON/OFF calls instead use synchronized **Type 19 + Type 13** temporary group control (see [group-control.md](./group-control.md)). Synchronized `scene.*` entities remain available for manual activation.
- **Enabled (`true`):** When Home Assistant invokes plain `light.turn_on` or `light.turn_off` (no `brightness`, `color_temp_kelvin`, `rgb_color`, or `transition` overrides) across multiple FSL lights in the same service call context (for example, an Area card toggle, Overview "Lights" header toggle, `light.turn_on(area_id=...)`, `light.turn_off(entity_id="all")`, or a Home Assistant Light Group):

1. Coalesce concurrent plain power calls sharing `(context_id, is_on)` on the next event-loop tick (`call_soon`, zero timer delay).
2. **Whole House Exact Match:** If a `roomId == 0` `all_on` / `all_off` scene exists, the gateway has `>= 2` lights, and the batch covers all gateway lights, send a single **Type 11** Whole House scene instead of per-device Type 9/10 packets.
3. **Per-Room Match:** For each room (`roomId > 0`) with `>= 2` lights and a matching `all_on` / `all_off` scene, if the batch covers all lights in that room (or, for `all_off` only, covers `>= 2` lights in that room and every other light in that room is already known `off`), send a single **Type 11** Room scene.
4. **Whole House Already-Off Fallback:** For `all_off` only, if remaining unmatched lights span `>= 2` rooms, a `roomId == 0` `all_off` scene exists, and all other gateway lights are already known `off`, send a single **Type 11** Whole House `all_off` scene.
5. **Fallback:** Single-light requests, partial-room requests, parameterized light commands, or rooms without a matching ALL ON / ALL OFF scene always fall back to standard unicast **Type 9 / Type 10** control.
