# Architecture

## Goals

- Run the management plane and Xray runtime on the QNAP NAS.
- Keep the existing `ip-pool-manager` operational during migration.
- Integrate the existing dual IPv6 pools (`ipv60` and `ipv6`) without depending on the legacy service API at runtime.
- Expose HTTP, SOCKS5, and PAC access for three LAN devices.
- Keep routing policy, egress selection, health checks, and IP rotation centrally managed.

## Device ingress

| Device | Ingress | Client-side configuration |
|---|---|---|
| Android | PAC | PAC URL hosted by NAS |
| iPadOS | HTTP proxy | NAS address and HTTP port; HTTPS via CONNECT |
| Windows | SOCKS5 | NAS address and SOCKS5 port |

All ingress paths must converge on the same managed routing and egress policy. Ingress listeners must be LAN-only and protected by per-device credentials or equivalent access controls.

## Routing baseline

1. Private and LAN destinations: DIRECT.
2. `geosite:cn`: DIRECT.
3. `geoip:cn`: DIRECT.
4. Remaining traffic: PROXY.

The Xray router is authoritative for GeoIP and GeoSite routing. Android PAC is a domain-based approximation generated from the same policy; PAC does not provide a reliable GeoIP lookup. DNS behavior must be designed and tested to avoid inconsistent routing and DNS leaks.

## Core components

- Web/API management plane.
- Pool repository and SQLite quality history.
- IPv6 candidate selector and active-egress protection.
- Xray process supervisor and configuration validator.
- Health monitor with WAN/Xray/egress fault attribution.
- Rotation scheduler with backoff and rollback.
- HTTP and SOCKS5 ingress.
- PAC generator and static file service.
- GeoIP/GeoSite asset updater with validation and rollback.

## Migration safety

- Do not modify or stop the legacy `ip-pool-manager` during development.
- Copy source data; never move or delete the legacy data during migration.
- Verify schema, row counts, checksums, and representative pool results before cutover.
- Protect addresses referenced by active Xray outbounds until a safe replacement is applied.
- Do not publish production Docker networking assumptions until IPv6 connectivity on the target QNAP has been tested.

## Security

- No public-WAN listener by default.
- Separate management access from proxy ingress.
- Per-device credentials, revocation, and least-privilege access.
- Keep secrets out of Git; provide example configuration only.
