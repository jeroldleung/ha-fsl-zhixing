# FSL Smart Lighting for Home Assistant

Local-first Home Assistant custom integration for **FSL** smart lights connected through a FSL BLE Gateway over LAN UDP.

## Prerequisites

- An FSL BLE Gateway on the same local network as Home Assistant with UDP **Server Mode** enabled.
- Your gateway's local IP address and UDP port (default: `51000`).

## Installation

1. Download or clone this repository.
2. Copy the `custom_components/ha_fsl_zhixing` directory into your Home Assistant configuration directory:

   ```text
   <HA config>/custom_components/ha_fsl_zhixing/
   ```

   For example:

   ```bash
   cp -r custom_components/ha_fsl_zhixing /path/to/homeassistant/config/custom_components/ha_fsl_zhixing
   ```

3. Restart Home Assistant.

## Configuration

1. In Home Assistant, go to **Settings → Devices & Services → Add Integration**.
2. Search for **FSL** and select it.
3. Choose a discovered gateway from the list, or select **Enter gateway manually** (this form opens automatically if no gateway is discovered via LAN broadcast):
   - **Host**: Local IP address of your FSL gateway (e.g. `192.168.1.50`).
   - **UDP port**: Gateway UDP Server Mode port (default: `51000`).
   - **Client MAC address** *(optional)*: 6-byte hex MAC identifier used by Home Assistant (default: `02:00:00:00:00:54`).
4. Click **Submit**. Home Assistant will connect to the gateway, import your rooms and supported lights, and poll their initial states.

## Options & Services

- **Options** (**Settings → Devices & Services → FSL → Configure**):
  - **Enable smooth fade transitions (FW >= 58)**: Toggle firmware fade transitions on supported lights.
  - **Filter ignored devices**: Exclude devices and scenes marked as ignored in the gateway manifest.
  - **Replace light ALL ON / ALL OFF with gateway scenes**: When enabled, replace Home Assistant default light ALL ON / ALL OFF calls with matching gateway Type 11/12 ALL ON / ALL OFF scenes (disabled by default; when disabled, Area and Whole House ALL ON / ALL OFF uses synchronized Type 19 + Type 13 temporary group control).
  - **Status polling interval**: Periodic status poll interval in seconds (`0` to disable, or `30`–`86400`).
- **Area group control**: Home Assistant automatically tracks which FSL lights belong to each Home Assistant Area (updating immediately whenever lights are added, removed, or moved between Areas). Clicking ALL ON / ALL OFF for an Area with 2+ FSL lights creates a temporary group (Type 19) and sends a single synchronized group control command (Type 13).
- **Group control action (`fsl.group_control`)**: Control any arbitrary subset of FSL lights simultaneously (by `entity_id`, `area_id`, and/or `short_addrs` such as `[1, 3, 4]`) via Type 19 + Type 13 with optional `brightness`, `brightness_pct`, `color_temp_kelvin`, `rgb_color`, and `transition`. Returns structured JSON when invoked with a response.
- **AI Agent / LLM API (`FSL`)**: Automatically registers a Home Assistant LLM API (`fsl`) exposing `fsl_list_lights` and `fsl_group_control_lights` tools for Assist / Conversation Agents and the Home Assistant MCP Server.
- **Reload devices**: Call the `fsl.reload_devices` action in **Developer Tools → Actions** after adding or renaming lights in the gateway.
