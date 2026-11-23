# Unified Compose trial

This repository is the deployment entry point for the two-service Compose project. It does not merge the IP Pool Manager and Xray Manager codebases or images.

## Existing QNAP directories

- IP Pool Manager: `/share/CACHEDEV1_DATA/Container/ip-pool-manager`
- Xray Manager: this repository's existing deployment directory, `/share/CACHEDEV1_DATA/Container/xray-manager`

The project-level `.env` must set `IP_POOL_HOME` to the existing IP Pool Manager directory and contain the existing API tokens copied from the two current deployments. Do not generate new tokens during this trial.

## Service boundaries

- `ip-pool-manager` keeps its own image, container, host network, configuration, and writable `/data` mount.
- `xray-manager` keeps its own image, container, host network, Xray config/state/Geo/binary mounts, and read-only `/data` mount to the pool directory.
- There is no `depends_on` or service-to-service API dependency. Each service can be updated, restarted, and inspected independently.

## Safe trial procedure

1. Back up both existing service directories and both existing `.env` files.
2. Place this repository's unified `docker-compose.yml` and a project-level `.env` in the existing Xray Manager deployment directory.
3. Copy the current IP Pool Manager token and Xray Manager token into the matching variables. Set `IP_POOL_HOME` to the existing IP Pool Manager path.
4. Validate the rendered configuration with `docker compose config -q` and inspect `docker compose config` to confirm all bind-mount source paths.
5. Do not start the unified project alongside the old projects. Both services preserve their existing container names and use host networking; duplicate containers/listeners will conflict.
6. During an approved cutover, stop the two old Compose projects, then start the unified project and verify both containers, listeners, mounts, and logs.

Do not move, rename, or delete either data directory as part of this trial.

## Independent operations

From the Xray Manager deployment directory:

- Update both images: `docker compose pull`
- Update only IP Pool Manager: `docker compose pull ip-pool-manager`
- Update only Xray Manager: `docker compose pull xray-manager`
- Restart only one service: `docker compose restart ip-pool-manager` or `docker compose restart xray-manager`
- View logs separately: `docker compose logs -f ip-pool-manager` or `docker compose logs -f xray-manager`

## Rollback

Stop the unified project, then start each original Compose project from its original directory and environment file. The original service directories and data remain untouched by the Compose change.
