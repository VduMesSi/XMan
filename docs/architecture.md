# Architecture

## Deployment model

Xray Manager runs on the QNAP NAS as one management API/dashboard process supervising one Xray process. Each proxy outbound in the active config receives a distinct IPv6 exit IP; HTTP and SOCKS5 clients share the same Xray runtime.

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

Xray Manager discovers all regular files matching `config_*.json` in the mounted `config` directory at process startup. The suffix (case-insensitive) is the config key. Names beginning with `cf` use the `lax` pool; names beginning with `g` use the `jpn` pool. The dashboard lists the discovered templates dynamically. Adding, removing, or renaming a template requires restarting Xray Manager. No fixed four-config list is maintained in application code.

### Unified Cloudflare profiles

Two merged Cloudflare profiles are supported:

- `config_CF12.json` (`cf12`): six nodes, three copied from the first three proxy outbounds in each of the legacy CF1 and CF2 templates. Node tags are `cf12-cf1-1..3` and `cf12-cf2-1..3`.
- `config_CFU.json` (`cfu`): six nodes, two copied from each of the legacy CF5X, CF6X, and CF7X templates. Node tags are `cfu-5x-1..2`, `cfu-6x-1..2`, and `cfu-7x-1..2`.

The Config Manager merge actions create these files from the NAS-mounted legacy templates without deleting or modifying the source templates. CF12 retains independent CF1 and CF2 domain pools; CFU retains independent CF5X, CF6X, and CF7X domain pools. Both profiles use the existing `lax` pool and a native Xray `roundRobin` balancer across all six nodes. Each proxy outbound is allocated a distinct candidate from the selected pool; duplicates within one config are rejected, while different configs may reuse an IP. Every candidate is checked individually with TCP/443 before activation. Scheduled IP rotation replaces one outbound at a time, and the dashboard exposes a per-node refresh action; all other outbound IPs remain unchanged. Domain-only rotations update one group while preserving all per-outbound IP assignments and the other domain groups. G profiles continue to use their `jpn` pool.

Merged profiles read their domain candidate lists and per-group rotation interval from the existing `settings.yaml` sections named `cf1`, `cf2`, `cf5x`, `cf6x`, and `cf7x`. These sections remain external NAS configuration and are not overwritten by the image.


The current flat VLESS outbound format is supported: `settings.address`, `settings.port`, `settings.email`, `settings.id`, and `settings.encryption` are stored directly under `settings`. XMan changes only `settings.address` to the selected pool IP; it preserves the template's TLS, WebSocket, mux, identity, and encryption settings. Legacy VLESS/VMess `settings.vnext` templates remain supported during migration. For legacy WebSocket+TLS templates only, the existing HTTP/1.1 ALPN workaround remains in effect. The flat VLESS format does not have ALPN injected by XMan.

Templates are external NAS-mounted files, not committed source files. Update each active `config_*.json` template on the NAS to the flat VLESS format before switching production templates to it.

## Routing baseline

The common routing JSON is stored under `config/config-manager/source/routing.json` and propagated to all templates by Config Manager. Existing China/private direct rules are retained. For CF12 and CFU, proxy-target rules are rewritten to the profile's native Xray balancer (`cf12-balancer` or `cfu-balancer`), which selects among all six semantic outbound tags using `roundRobin`. Other profiles retain their existing outbound routing behavior.

GeoIP and GeoSite assets are provisioned locally and checked by `GeoManager`; Xray Manager does not download or update them.

## Core components

- `app/main.py`: FastAPI management endpoints, startup discovery of `config_<name>.json` templates, bootstrap, health checks, and rotation scheduler.
- `app/core/pool.py`: read-only legacy JSON pool snapshots plus a separate feedback overlay.
- `app/core/selector.py`: weighted candidate selection without replacement for per-outbound unique IP allocation.
- `app/core/runtime_state.py`: persisted per-outbound IP assignments and update timestamps, legacy primary-IP compatibility, and per-config domain-group selections.
- `app/proxy/config_builder.py`: applies a distinct IP and optional domain to each proxy outbound, and generates HTTP/SOCKS5 inbounds and optional Round Robin balancers.
- `app/services/xray_process.py`: Xray process supervision, config testing, proxy verification, and rollback.
- `app/services/geo_manager.py`: validates locally provisioned GeoIP/GeoSite files.
- `app/web/index.html`: browser dashboard for status and manual pool rotation.

## Migration boundary

- The unified Compose file coordinates deployment only; the two codebases and images remain independent.
- IP Pool Manager owns `/data` read/write; on first startup its idempotent migration renames legacy family directories/files and quality-database family labels to `lax` / `jpn`. Xray Manager mounts the same directory read-only.
- The rename migration preserves the current per-family quality databases and normalizes their family labels. Import of the separate 1,341 older IPv6 daily quality records remains out of scope and must be handled separately.
- Legacy CFST scanning and pool-refresh scheduling migration status remains subject to separate validation.
- Production cutover remains pending QNAP validation and explicit acceptance.

## Security

- Keep management and proxy listeners restricted to trusted LAN clients using NAS firewall rules.
- HTTP proxy access requires its configured username/password.
- SOCKS5 is unauthenticated; limit its source addresses at the NAS firewall.
- Both management APIs require their respective API tokens.
- Keep secrets out of Git; commit example configuration only.
