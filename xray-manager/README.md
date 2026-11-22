# Xray Manager

NAS-hosted Xray management service: one Xray process and two authenticated client
access methods sharing one active IPv6 exit IP.

## Device access

- iPad and other HTTP-proxy clients: authenticated HTTP proxy `192.168.2.222:7578` (HTTPS CONNECT).
- Windows: unauthenticated SOCKS5 proxy `192.168.2.222:7579`.

The standalone PAC deployment has been removed. Android PAC access is not currently
supported by this deployment. PAC source code is retained for possible future use,
but no PAC service or TCP 7577 listener is deployed.

Both inbounds share one Xray process and the same active IPv6 exit IP.

## Docker networking on QNAP

The `xray-manager` service uses Docker host networking (`network_mode: host`).
This is required on the tested QNAP setup because the default Compose bridge network
did not provide working outbound IPv6 connectivity for the TCP/443 candidate precheck.
With host networking, do not configure a `ports:` section for the main service:
its listeners bind directly on the NAS network stack.

Keep the NAS firewall restricted to trusted LAN clients: host-network listeners are
not isolated by Docker port publishing.

## Routing

1. `geosite:cn` -> DIRECT.
2. `geoip:private` and `geoip:cn` -> DIRECT.
3. Remaining TCP/UDP -> the VLESS/VMess proxy outbound.

## Before deployment

1. Supply a Linux Xray binary compatible with NAS CPU architecture at
   `bin/xray`. Verify its version and config-test behavior.
2. Supply the two known-good VLESS/VMess outbound templates:
   - `config/config_CF1.json`: the CF1/CF2 template used by the `ipv60` pool.
   - `config/base-outbound-ipv6.json`: the non-CF template used by the `ipv6` pool.
   Each must contain a tagged outbound with `settings.vnext`. The manager
   preserves UUID, transport, TLS, SNI, fingerprint, Host and flow settings,
   and only replaces vnext server addresses. For TLS WebSocket outbounds, runtime
   generation enforces ALPN `http/1.1` because Xray's WebSocket transport does not
   support an HTTP/2 (`h2`) negotiated connection. Never point to a live legacy file.
3. Copy this example to `config/settings.yaml`; replace all `CHANGE_ME`
   credentials with unique values, or use the corresponding `XMAN_HTTP_*`
   and `XMAN_SOCKS_*` environment variables.
4. Set a long random `XMAN_API_TOKEN` in a private `.env` file; do not commit it.
5. Set `LEGACY_DATA_PATH` in `.env` to the old pool data directory. The
   container mounts it read-only and reads
   `ipv60/pool_state_ipv60.json` and `ipv6/pool_state_ipv6.json`. Feedback is
   written separately to `data/pool-feedback.json`.
6. Manually place a matched, trusted `geoip.dat` and `geosite.dat` pair
   in a directory under `geo/releases/<release-name>/`, then point
   `geo/current` to that directory. Both files must be at least 1 MB.
   Xray Manager only checks these local files; it has no Geo download/update feature.

Copy `.env.example` to `.env` and replace its token and data path. Example private `.env`:

```dotenv
XMAN_API_TOKEN=replace-with-a-long-random-token
LEGACY_DATA_PATH=/absolute/path/to/legacy-ip-pool-data
```

## Web dashboard

Open `http://192.168.2.222:7580/` for pool status and manual exit rotation.
The API token is held in the current browser tab session only. Management API/dashboard listens on TCP 7580.

## API

- `GET /health`: liveness only.
- `GET /api/v1/status`: Bearer token required.
- `GET /api/v1/pools/ipv60` and `GET /api/v1/pools/ipv6`: Bearer token required.
- `POST /api/v1/rotate/ipv60` or `POST /api/v1/rotate/ipv6`: weighted candidate
  selection, TCP/443 precheck, Xray config test, and apply with previous-config
  rollback.

On container boot the service attempts to restore the last-known-good runtime
configuration, or activates the configured default pool. Automatic exit rotation
uses a randomized 1–6 hour interval; proxy health checks run every randomized
8–20 minutes. WAN availability is checked before attributing failures to an IP.
The legacy CFST scanning and pool-refresh scheduler has not yet been migrated.
The agreed SQLite quality-history import (including the 1,341 older IPv6 daily
records) is also pending; this first increment reads only the current JSON pool
snapshots and keeps Xray feedback in a separate overlay. Do not switch production
over to this service yet.

## Safety and migration

- Keep the legacy `ip-pool-manager` container running during development.
- The old pool data mount is read-only; no source pool or SQLite data is changed.
- With host networking, NAS firewall rules must restrict management and proxy listener ports to trusted LAN devices.
- TCP 7580 is the management API/dashboard, TCP 7578 is the authenticated HTTP proxy, and TCP 7579 is the unauthenticated SOCKS5 proxy. No PAC listener is deployed.
- Management APIs require `XMAN_API_TOKEN`.
- Keep secrets out of Git; commit only example configuration.
