# Group Control & AI Agent Temporary Groups

Component files:
- `custom_components/ha_fsl_zhixing/transport.py` (Type 19/20 & Type 13/14 framing)
- `custom_components/ha_fsl_zhixing/coordinator.py` (live HA Area light group tracking & serialized Type 19 + Type 13 execution)
- `custom_components/ha_fsl_zhixing/llm_api.py` (shared group-control target resolver & Home Assistant LLM API)
- `custom_components/ha_fsl_zhixing/__init__.py` (`fsl.group_control` service & LLM API lifecycle)

## Architectural Decision: Unified On-Demand Temporary Groups

The FASTCON BLE Gateway UDP Open Interface does not expose a command to create permanent groups (`0–224`); it only provides **Type 19 (Set Temporary Group, `group_id` `225–255`)** and **Type 13 (Group Control)**.

This integration unifies **Area ALL ON/OFF group control** and **AI Agent ad-hoc multi-light control** on a single on-demand **Type 19 + Type 13** engine rather than pre-saving persistent temporary groups per Area on the gateway:

1. **Cookie eviction safety:** Per the FASTCON UDP specification, BLE sub-devices automatically drop their temporary group when a new `cookie` is encountered. Pre-saved Area temporary groups would be invalidated whenever an AI Agent creates an ad-hoc group or another Area is updated.
2. **Power-cycle & reboot resilience:** Ephemeral temporary groups reside in volatile device RAM; issuing Type 19 immediately before Type 13 is self-healing even after wall-switch power cycles, gateway reboots, or missed BLE broadcasts.
3. **Unlimited Areas:** Temporary group IDs are limited to 31 slots (`225–255`). Rotating IDs on demand supports arbitrary numbers of Home Assistant Areas.
4. **Atomic serialization:** Each `(Type 19 chunk(s) -> Type 13)` transaction runs under a per-coordinator `asyncio.Lock` with a rotating `group_id` (`225–255`) and non-zero session-unique `cookie` (`1–0xFFFF`) so concurrent Area or AI Agent commands never clobber one another.

## Wire Protocol (Type 19/20 & Type 13/14)

- **Type 19 (`0x0013`) Set Temporary Group Request -> Type 20 (`0x0014`) ACK:**
  - Packed 18-byte payload per chunk: `group_id` (`uint8`, `225–255`), `start_addr` (`uint16` **Little-Endian**), `cookie` (`uint16` **Little-Endian**), `mask[13]` (104-bit offset bitmask).
  - Target sets spanning `> 104` addresses (including extended addresses `> 255`) are split into multiple Type 19 chunks sharing the **same `group_id` and `cookie`**.
- **Type 13 (`0x000D`) Group Control Request -> Type 14 (`0x000E`) ACK:**
  - Payload: `group_id` (`uint8`) + Lighting Category Parent PID `0x2AA8` (`2A A8` Big-Endian) + BroadLink lighting control payload:
    - Turn Off: `0x00`
    - Turn On (restore): `0x80`
    - Brightness only: 1-byte `0x80 | Bri_BL` (preserves each light's CCT/RGB)
    - CCT or RGB: 6-byte `[0x80 | Bri_BL, B, R, G, W, C]`
    - Optional `0x80`/`0x00` fade transition prefix when `transition` is supplied and **all** targeted lights run FW `>= 58`.

## Live Home Assistant Area Group Tracking

- The coordinator maintains `area_groups: dict[str, frozenset[int]]` mapping each Home Assistant `area_id` to the active (enabled) FSL light `short_addr`s belonging to that Area (`entity_entry.area_id` override, falling back to `device_entry.area_id`).
- Subscribes to `entity_registry_updated` and `device_registry_updated` events (plus manifest reloads) so adding, removing, moving, disabling, or renaming an FSL light immediately updates its Area group.
- **Area / Whole House ALL ON/OFF Coalescing:**
  - Plain multi-light `light.turn_on` / `light.turn_off` calls sharing `(context_id, is_on)` coalesce on the next event-loop tick:
    1. When `use_scene_all_on_off` is enabled, matching gateway **Type 11** ALL ON/OFF scenes take priority.
    2. Remaining unmatched lights matching an HA Area's live FSL light group (`>= 2` lights, or Whole House `>= 2` lights) execute as a single synchronized **Type 19 + Type 13** group control command.
    3. Single-light calls, partial-Area calls (where other lights in the Area are still ON), and parameterized `light.turn_on` / `light.turn_off` calls fall back to standard **Type 9 / Type 10** unicast control.

## AI Agent Interfaces

Both interfaces share `async_execute_group_control(...)` and support targeting by Home Assistant `entity_id`s, `area_id`s (or Area names), and/or FSL `short_addrs` (e.g., `[1, 3, 4]`), with optional `brightness`, `brightness_pct`, `color_temp_kelvin`, `rgb_color`, and `transition`:

1. **Home Assistant Service / Action (`fsl.group_control`):**
   - Registered with `SupportsResponse.OPTIONAL` so automations, REST/WebSocket clients, and external AI Agents can invoke it and receive structured JSON results (`action`, `controlled_entities`, `short_addrs`, `groups`).
2. **Home Assistant Native LLM API (`FSL`, id `fsl`):**
   - Registered automatically via `llm.async_register_api` while at least one FSL config entry is loaded (and unregistered when the last entry unloads), making it directly selectable in Home Assistant Assist / Conversation Agents and exposed by the Home Assistant MCP Server.
   - Exposes two tools:
     - `fsl_list_lights`: Read-only discovery of available FSL lights (`entity_id`, `name`, `short_addr`, `area_id`, `area_name`, `state`, `supported_color_modes`).
     - `fsl_group_control_lights`: Creates a temporary group (Type 19) for arbitrary selected lights and sends a synchronized group control command (Type 13).
