# Xray Manager

NAS-hosted, web-managed Xray gateway and IPv6 address-pool manager.

## Device access

- Android: PAC URL served by Xray Manager.
- iPadOS: HTTP proxy with HTTPS CONNECT.
- Windows: SOCKS5 proxy.
- All three ingress methods share the same routing policy and managed Xray egress.

## Routing baseline

1. Private/LAN destinations -> DIRECT.
2. `geosite:cn` -> DIRECT.
3. `geoip:cn` -> DIRECT.
4. Remaining traffic -> PROXY.

Android PAC implements domain-based selection; GeoIP fallback is enforced by the NAS-side Xray router for traffic that reaches the proxy. PAC cannot reliably perform IP geolocation.

## Development status

This repository currently contains the initial project scaffold and architecture decisions. Runtime integration, pool migration, proxy listeners, PAC generation, and deployment are not yet implemented.

See [architecture](docs/architecture.md) and [implementation plan](docs/implementation-plan.md).
