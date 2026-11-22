# Architecture

## Deployment model

Xray Manager runs on the QNAP NAS as one management API/dashboard process supervising one Xray process. Both client inbounds use the same active IPv6 exit address and the same routing policy.

The current deployment exposes:

| Client | Protocol | NAS listener | Authentication |
|---|---|---:|---|
| iPad and HTTP-proxy clients | HTTP CONNECT | TCP 7578 | Username/password |
| Windows and SOCKS5 clients | SOCKS5 | TCP 7579 | None |
| Management dashboard/API | HTTP | TCP 7580 | Bearer token for management API |

Android PAC access is intentionally out of scope. There is no PAC generator, PAC server, or TCP 7577 listener.

## Docker networking

The main service uses Docker host networking on the tested QNAP deployment because the Compose bridge network did not provide working outbound IPv6 connectivity for candidate TCP/443 checks. The listeners bind directly to the NAS network stack; Docker port publishing is not used.

Host networking removes Docker port-publishing isolation. NAS firewall rules must therefore restrict TCP 7578, 7579, and 7580 to trusted LAN clients. SOCKS5 has no authentication and must not be exposed to untrusted networks.

## Routing baseline

The application generates the routing rules in `app/proxy/config_builder.py`:

1. `geosite:cn` -> DIRECT.
2. `geoip:private` and `geoip:cn` -> DIRECT.
3. Remaining TCP/UDP -> the selected VLESS/VMess proxy outbound.

These rules are currently fixed in code; the example YAML does not expose routing overrides. GeoIP and GeoSite assets are provisioned locally and checked by `GeoManager`; Xray Manager does not download or update them.

## Core components

- `app/main.py`: FastAPI management endpoints, bootstrap, health checks, and rotation scheduler.
- `app/core/pool.py`: read-only legacy JSON pool snapshots plus a separate feedback overlay.
- `app/core/selector.py`: weighted candidate selection.
- `app/core/runtime_state.py`: persisted active-family/IP state.
- `app/proxy/config_builder.py`: generates HTTP and SOCKS5 inbounds and fixed routing rules from the selected outbound template.
- `app/services/xray_process.py`: Xray process supervision, config testing, proxy verification, and rollback.
- `app/services/geo_manager.py`: validates locally provisioned GeoIP/GeoSite files.
- `app/web/index.html`: browser dashboard for status and manual pool rotation.

The example YAML currently configures only proxy bind/ports and HTTP credentials. Management/API ports, pool families, routing rules, Geo asset paths, Xray binary path, and outbound template paths are supplied by application defaults or environment variables rather than YAML settings.

## Current migration boundary

- The legacy `ip-pool-manager` remains operational during development.
- Source pool JSON is mounted read-only; feedback is written to a separate overlay.
- SQLite quality-history import, including the 1,341 older IPv6 daily records, is not yet migrated.
- Legacy CFST scanning and pool-refresh scheduling are not yet migrated.
- Production cutover remains pending QNAP validation and explicit acceptance.

## Security

- Keep management and proxy listeners restricted to trusted LAN clients using NAS firewall rules.
- HTTP proxy access requires its configured username/password.
- SOCKS5 is unauthenticated; limit its source addresses at the NAS firewall.
- Management API endpoints require `XMAN_API_TOKEN`.
- Keep secrets out of Git; commit example configuration only.
