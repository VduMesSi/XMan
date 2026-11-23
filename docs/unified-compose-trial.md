# Unified Compose trial

This repository is the deployment entry point for the two-service Compose project. It does not merge the IP Pool Manager and Xray Manager codebases or images.

## Existing QNAP directories

- IP Pool Manager: `/share/CACHEDEV1_DATA/Container/ip_pool_manager`
- Xray Manager: `/share/CACHEDEV1_DATA/Container/xray-manager`

The unified Compose file must be placed in the existing Xray Manager deployment directory so its relative mounts (`./config`, `./data`, `./geo`, and `./bin/xray`) continue to point to the existing Xray files.

## Service boundaries

- `ip-pool-manager` keeps its own image, container, host network, and writable `/data` mount.
- `xray-manager` keeps its own image, container, host network, Xray config/state/Geo/binary mounts, and read-only `/data` mount to the pool directory.
- There is no `depends_on` or service-to-service API dependency. Each service can be updated, restarted, and inspected independently.

## Safe trial procedure

1. Do not modify either data directory. Back up the current Xray `docker-compose.yml` as `docker-compose.legacy.yml` and retain its existing `.env`. Keep the IP Pool Manager's original Compose file and `.env` in its own directory.
2. Put the unified Compose file from this repository in the existing Xray Manager deployment directory as `docker-compose.yml`.
3. Create a separate `.env.unified` in that same directory using `.env.example` as a template. Set `IP_POOL_HOME=/share/CACHEDEV1_DATA/Container/ip_pool_manager`; copy the current IP Pool Manager token from its existing `.env` into `IP_POOL_API_TOKEN`; copy the current Xray token into `XMAN_API_TOKEN`. Do not replace or overwrite the original `.env`, and do not generate new tokens.
4. Validate with `docker compose --env-file .env.unified config -q`. Then inspect the rendered config (redact token values before sharing) and confirm the bind-mount sources resolve to the existing directories and Xray files.
5. Do not start the unified project alongside the old projects. Both services preserve their existing container names and use host networking; duplicate containers/listeners will conflict.
6. During an approved cutover, stop the old Xray project using its saved file: `docker compose --env-file .env -f docker-compose.legacy.yml down` from the Xray Manager directory. Stop IP Pool Manager with `docker compose down` from its original directory. Then, from the Xray Manager directory, run `docker compose --env-file .env.unified up -d`. Verify both containers, listeners, mounts, and logs.

## Independent operations

From the Xray Manager deployment directory, always include `--env-file .env.unified` when operating the unified project:

- Update both images: `docker compose --env-file .env.unified pull`
- Update only IP Pool Manager: `docker compose --env-file .env.unified pull ip-pool-manager`
- Update only Xray Manager: `docker compose --env-file .env.unified pull xray-manager`
- Restart only one service: `docker compose --env-file .env.unified restart ip-pool-manager` or `docker compose --env-file .env.unified restart xray-manager`
- View logs separately: `docker compose --env-file .env.unified logs -f ip-pool-manager` or `docker compose --env-file .env.unified logs -f xray-manager`

## Rollback

Run `docker compose --env-file .env.unified down` from the Xray Manager directory. Restore `docker-compose.legacy.yml` as `docker-compose.yml`, then start the original Xray project with `docker compose --env-file .env up -d`. Start IP Pool Manager from its original directory with `docker compose up -d` and its unchanged `.env`. The original data directories and secrets remain untouched by the unified Compose change.
