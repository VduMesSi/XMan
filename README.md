# Xray Manager

NAS-hosted Xray management service: one Xray process with HTTP/SOCKS5 access; every proxy outbound receives its own distinct IPv6 exit IP within the active config.

## Deployment

The unified Docker Compose project is maintained in this repository and contains two independent services:

- `ip-pool-manager`: maintains the IP pool.
- `xray-manager`: consumes the pool and manages the Xray runtime.

The services use separate images and containers, share the existing IP Pool data directory (read/write for IP Pool Manager, read-only for Xray Manager), and can be updated or restarted independently. See [the unified Compose trial guide](docs/unified-compose-trial.md) before deployment.

## Docker networking on QNAP

Both services use Docker host networking. This is required on the tested QNAP setup because the default Compose bridge network did not provide working outbound IPv6 connectivity for the Xray TCP/443 candidate precheck.

With host networking, do not configure a `ports:` section: listeners bind directly on the NAS network stack. Keep the NAS firewall restricted to trusted LAN clients because host-network listeners are not isolated by Docker port publishing.

## Client listeners

- HTTP CONNECT proxy: TCP 7578, username/password authentication.
- SOCKS5 proxy: TCP 7579, no authentication.
- Management dashboard/API: TCP 7580, API token.

Android PAC access is intentionally out of scope. There is no PAC generator, PAC server, or TCP 7577 listener.

## Configuration

Use `.env.example` as a template for a separate `.env.unified` file. Retain the existing API token values from the two current services and set `IP_POOL_HOME` to the existing IP Pool Manager directory. Keep the original `.env` unchanged for rollback, and do not commit secrets. Run the unified project with `docker compose --env-file .env.unified ...`.

See [architecture](docs/architecture.md) for service boundaries and runtime details.
