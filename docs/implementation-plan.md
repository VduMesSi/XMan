# Implementation plan

## Phase 0 — Source and runtime audit

- Audit the current NAS pool manager source, runtime configuration, database schemas, and data paths.
- Audit the corrected Windows Xray Manager implementation as the behavior reference.
- Reconcile current runtime thresholds with repository defaults; do not assume they match.
- Record QNAP container IPv6 and port-binding constraints.

## Phase 1 — Domain model and pool migration

- Define normalized pool, candidate, quality-history, and active-egress models.
- Support the independent `ipv60` and `ipv6` pools.
- Copy and validate SQLite data without altering the legacy service.

## Phase 2 — Xray runtime and health

- Xray subprocess supervision and configuration validation.
- Atomic config apply with rollback and post-rollback proxy verification.
- TCP preflight and distinct IPv6 WAN, process, and egress health attribution.
- Rotation scheduler, retry/backoff, and quality feedback.

## Phase 3 — Client ingress and routing

- HTTP CONNECT ingress for iPadOS and compatible HTTP-proxy clients.
- Unauthenticated SOCKS5 ingress for Windows and compatible clients.
- GeoIP/GeoSite routing and DNS behavior validation.
- Android PAC support is excluded from the current deployment; PAC generation and server code were removed.

## Phase 4 — Web console

- System status, pool status, active egress, manual rotation, and health.
- Keep the dashboard aligned with the actual deployed HTTP/SOCKS5 listeners and management API.

## Phase 5 — QNAP validation and cutover

- Validate container IPv6 egress and inbound LAN reachability.
- Load and stability tests with the supported client devices.
- Compare pool behavior with the legacy service.
- Complete SQLite quality-history migration and validate row counts/checksums.
- Cut over only after explicit acceptance; retain a tested rollback path.


## Cloudflare profile consolidation

- Create CF12 and CFU from the existing NAS-mounted source templates; retain all source files as rollback copies.
- Preserve each source outbound's node-specific credentials and transport settings.
- Validate six semantic node tags per profile and native Round Robin routing before activation.
- Keep each CF domain group independently scheduled and persisted; a domain-only update must not rotate or penalize the active IP.
- Validate both merged profiles on QNAP before removing any legacy config from the active selection.
