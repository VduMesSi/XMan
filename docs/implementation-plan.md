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
- Add tests for weighted selection, eligibility, cooldown, and active-address protection.

## Phase 2 — Xray runtime and health

- Xray subprocess supervision and configuration validation.
- Atomic config apply with rollback.
- TCP preflight and distinct WAN, process, and egress health attribution.
- Rotation scheduler, retry/backoff, and quality feedback.

## Phase 3 — Device ingress and routing

- HTTP CONNECT ingress for iPadOS.
- SOCKS5 ingress for Windows.
- Generated PAC for Android.
- GeoIP/GeoSite routing, DNS behavior, and rule asset updates.

## Phase 4 — Web console and device management

- System status, pool status, active egress, rotation, and health.
- Per-device credentials, enable/disable, and connection telemetry.
- PAC URL and client configuration display.

## Phase 5 — QNAP validation and cutover

- Validate container IPv6 egress and inbound LAN reachability.
- Load and stability tests with the three target devices.
- Compare pool behavior with the legacy service.
- Cut over only after explicit acceptance; retain a tested rollback path.
