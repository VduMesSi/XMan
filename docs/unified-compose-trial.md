# Unified Compose deployment

This repository is the single deployment entry point for the two-service Compose project. It does not merge the IP Pool Manager and Xray Manager codebases or images.

## Formal QNAP directory layout

- IP Pool Manager: `/share/CACHEDEV1_DATA/Container/ip-pool-manager`
- Xray Manager and Compose project: `/share/CACHEDEV1_DATA/Container/xray-manager`

The unified Compose file belongs in the Xray Manager deployment directory. Its relative mounts (`./config`, `./data`, `./geo`, and `./bin/xray`) intentionally resolve from that directory. Put Xray templates in `./config` using the `config_<name>.json` naming convention. Names beginning with `cf` select the `ipv60` pool; names beginning with `g` select the `ipv6` pool. The dashboard discovers them at Xray Manager startup.

If upgrading an existing NAS installation whose IP Pool directory is still named `ip_pool_manager`, first stop both old services and make a backup. Rename the directory to `ip-pool-manager` without changing its contents, then set `IP_POOL_HOME=/share/CACHEDEV1_DATA/Container/ip-pool-manager` in the unified environment file. Do not rename the directory while either service is running.

## Service boundaries

- `ip-pool-manager` keeps its own image, container, host network, and writable `/data` mount.
- `xray-manager` keeps its own image, container, host network, Xray config/state/Geo/binary mounts, and read-only `/data` mount to the pool directory.
- There is no `depends_on` or service-to-service API dependency. Each service can be updated, restarted, and inspected independently.

## Deployment and cutover

1. Back up the current Xray Manager Compose file and retain its existing `.env`. Keep the IP Pool Manager's original Compose file and `.env` until the unified deployment has been verified. Never overwrite the original secret files.
2. Place this repository's `docker-compose.yml` in `/share/CACHEDEV1_DATA/Container/xray-manager`.
3. Create `.env.unified` in that directory using `.env.example` as a template. Set `IP_POOL_HOME=/share/CACHEDEV1_DATA/Container/ip-pool-manager`; copy the existing IP Pool Manager token into `IP_POOL_API_TOKEN` and the existing Xray token into `XMAN_API_TOKEN`. Do not generate new tokens merely for the migration.
4. Before cutover, validate with `docker compose --env-file .env.unified config -q`. Inspect the rendered bind mounts and verify every source exists. Never share rendered output without redacting token values.
5. Stop both old containers/projects before starting the unified project. Both services retain their existing container names and use host networking, so the old and new projects cannot run side by side.
6. From `/share/CACHEDEV1_DATA/Container/xray-manager`, start the unified project with `docker compose --env-file .env.unified up -d`.
7. Verify both containers, management pages, listeners, logs, shared pool access, and SOCKS5/HTTP proxy connectivity before removing any backups or trial files.

## Independent operations

From the Xray Manager deployment directory, always include `--env-file .env.unified`:

- Update both images: `docker compose --env-file .env.unified pull`
- Update only IP Pool Manager: `docker compose --env-file .env.unified pull ip-pool-manager`
- Update only Xray Manager: `docker compose --env-file .env.unified pull xray-manager`
- Restart only one service: `docker compose --env-file .env.unified restart ip-pool-manager` or `docker compose --env-file .env.unified restart xray-manager`
- View logs separately: `docker compose --env-file .env.unified logs -f ip-pool-manager` or `docker compose --env-file .env.unified logs -f xray-manager`

## Rollback

1. From the Xray Manager directory, stop the unified project with `docker compose --env-file .env.unified down`.
2. Restore the saved original Xray Compose file and start the original Xray project with its unchanged `.env`.
3. Restore the IP Pool directory name to its prior name only if required by the original deployment, then start IP Pool Manager from its original directory with its unchanged Compose file and `.env`.
4. Do not delete or overwrite either service's data directories during rollback.
