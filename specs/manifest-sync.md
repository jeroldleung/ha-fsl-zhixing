# Manifest & Area Synchronization

Capability: fetch gateway topology metadata, decode device/room/scene lists, and synchronize Home Assistant Areas, device inventory, and scene entities.

## Sync Flow (Type 5 / Type 6)

Triggered on initial connection and manually via the `fsl.reload_devices` service:

1. Send **Type 5** over UDP to request the gateway configuration URL.
2. Receive **Type 6** containing a single-use ephemeral HTTP/HTTPS URL (either a local gateway endpoint or a BroadLink cloud endpoint).
3. Immediately perform an HTTP/HTTPS `GET` to download the JSON manifest.
4. Base64-decode `devlist`, `familyInfo`, and `scenelist` from the manifest payload.
5. Map `roomlist` entries in `familyInfo` to Home Assistant **Areas**.
6. Register/update the parent gateway, supported lighting sub-devices, and room/home scene entities (see [device-catalog.md](./device-catalog.md), [brand.md](./brand.md), and [scene.md](./scene.md)).

## Edge Case: Single-Use Config URL Expiration & TLS Certificate Mismatch

- **Risk:** The Type 6 HTTP/HTTPS URL becomes invalid immediately after a single HTTP `GET` or after a short timeout. Some BroadLink/FSL gateways also return schemeless cloud hostnames (e.g. `device-gateway-*.ibroadlink.com/...`) whose HTTPS endpoint serves a certificate with a hostname mismatch.
- **Mitigation:**
  - Normalize schemeless Type 6 URLs using `https://` for domain hosts (and `:443`) and `http://` for IP literals or explicit non-443 ports; strip any bytes after a NUL terminator.
  - Issue the HTTP/HTTPS `GET` immediately upon receiving Type 6 with `Connection: close` and granular timeouts (`total=15 s`, `sock_connect=5 s`, `sock_read=10 s`).
  - Redact query parameters (such as single-use `authcode` tokens) from debug logs and error messages.
  - If verified TLS fails with an `aiohttp.ClientSSLError` before any HTTP request is sent, retry the **same** unconsumed Type 6 URL once with `ssl=False`.
  - If the download fails (timeout, HTTP 403/404, or invalid payload), pause briefly (`0.5 s`) and re-issue a fresh Type 5 request with an incremented `seq` for up to **3 retries**.
