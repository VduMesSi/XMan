# Architecture

## Deployment model

Xray Manager runs on the QNAP NAS as one management API/dashboard process supervising one Xray process. Both client access methods share one active IPv6 exit IP.

The deployment is managed as one Docker Compose project in this repository, with two independent services and images:

- `ip-pool-manager`: owns and updates the IP pool data.
- `xray-manager`: reads the pool data and manages the Xray runtime.

The services remain independently restartable and updatable. They do not call each other's APIs and have no startup dependency.

## Docker networking and listeners

Both services use Docker host networking on the tested QNAP deployment. Xray host networking is required because the default Compose bridge did not provide working outbound IPv6 connectivity for candidate TCP/443 checks. No `ports:` mapping is used.

Xray Manager exposes:

| Client | Protocol | NAS listener | Authentication |
|---|---|---:|---|
| iPad and HTTP-proxy clients | HTTP CONNECT | TCP 7578 | Username/password |
| Windows and SOCKS5 clients | SOCKS5 | TCP 7579 | None |
| Management dashboard/API | HTTP | TCP 7580 | Bearer token for management API |

Host networking means listeners bind directly to the NAS network stack. NAS firewall rules must restrict TCP 7578, 7579, and 7580 to trusted LAN clients. SOCKS5 is unauthenticated and must not be exposed to untrusted networks.

## Shared data boundary

The unified Compose project mounts the existing IP Pool Manager data directory into both services:

- IP Pool Manager mounts `/data` read/write and remains the sole owner of pool updates.
- Xray Manager mounts the same `/data` read-only and consumes the existing pool snapshots.
- Xray's config, runtime state, Geo assets, and Xray binary remain in the existing Xray Manager directory.

The shared directory is selected with `IP_POOL_HOME` in the project-level `.env`. No data migration or schema change is part of this deployment change. Xray feedback/state remains under its own data directory.

## Runtime config templates

Xray Manager discovers all regular files matching `config_*.json` in the mounted `config` directory at process startup. The suffix (case-insensitive) is the config key. Names beginning with `cf` use the `ipv60` pool; names beginning with `g` use the `ipv6` pool. The dashboard lists the discovered templates dynamically. Adding, removing, or renaming a template requires restarting Xray Manager. No fixed four-config list is maintained in application code.

The current flat VLESS outbound format is supported: `settings.address`, `settings.port`, `settings.email`, `settings.id`, and `settings.encryption` are stored directly under `settings`. XMan changes only `settings.address` to the selected pool IP; it preserves the template's TLS, WebSocket, mux, identity, and encryption settings. Legacy VLESS/VMess `settings.vnext` templates remain supported during migration. For legacy WebSocket+TLS templates only, the existing HTTP/1.1 ALPN workaround remains in effect. The flat VLESS format does not have ALPN injected by XMan.

Templates are external NAS-mounted files, not committed source files. Update each active `config_*.json` template on the NAS to the flat VLESS format before switching production templates to it.

## Routing baseline

The application generates the routing rules in `app/proxy/config_builder.py`:

1. `geosite:cn` -> DIRECT.
2. `geoip:private` and `geoip:cn` -> DIRECT.
3. Remaining TCP/UDP -> the selected VLESS/VMess proxy outbound.

These rules are currently fixed in code; the example YAML does not expose routing overrides. GeoIP and GeoSite assets are provisioned locally and checked by `GeoManager`; Xray Manager does not download or update them.

## Core components

- `app/main.py`: FastAPI management endpoints, startup discovery of `config_<name>.json` templates, bootstrap, health checks, and rotation scheduler.
- `app/core/pool.py`: read-only legacy JSON pool snapshots plus a separate feedback overlay.
- `app/core/selector.py`: weighted candidate selection.
- `app/core/runtime_state.py`: persisted active-family/IP state.
- `app/proxy/config_builder.py`: generates HTTP and SOCKS5 inbounds and fixed routing rules from the selected outbound template.
- `app/services/xray_process.py`: Xray process supervision, config testing, proxy verification, and rollback.
- `app/services/geo_manager.py`: validates locally provisioned GeoIP/GeoSite files.
- `app/web/index.html`: browser dashboard for status and manual pool rotation.

## Migration boundary

- The unified Compose file coordinates deployment only; the two codebases and images remain independent.
- The legacy IP pool JSON data remains in place and is mounted read-only by Xray Manager.
- SQLite quality-history import, including the 1,341 older IPv6 daily records, is not yet migrated.
- Legacy CFST scanning and pool-refresh scheduling migration status remains subject to separate validation.
- Production cutover remains pending QNAP validation and explicit acceptance.

## Security

- Keep management and proxy listeners restricted to trusted LAN clients using NAS firewall rules.
- HTTP proxy access requires its configured username/password.
- SOCKS5 is unauthenticated; limit its source addresses at the NAS firewall.
- Both management APIs require their respective API tokens.
- Keep secrets out of Git; commit example configuration only.
