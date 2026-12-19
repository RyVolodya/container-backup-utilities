# Changelog

## 0.3.0 — Container restore & migration (pre-release)

- Added authenticated CBU archive import from another server or a local backup, with version and SHA-256 validation, safe member staging, mount tar validation and saved image digest verification.
- Added editable restore wizard with conflict proposals for container and volume names, published ports, target host bind IPs, networks and static IPv4/IPv6.
- Added Docker image loading, fresh volume creation and restoration, managed bind mount restoration, network creation/reuse, configuration reconstruction and optional startup.
- System/runtime bind mounts and tmpfs are now preserved as external/configuration-only references rather than blocking backup. The restore wizard checks external host paths.
- Added port probe for host processes; reports actual restored ports, addresses and runtime state.
- Preserved backward compatibility with CBU format-1 backups; new archives use format 2.
- Existing Docker resources are not overwritten intentionally. Failed restore resources are retained for investigation.
- Expanded CI with an isolated Docker end-to-end backup/import/restore smoke test. Real Docker Engine validation remains necessary before stable release.
- Preserved the existing SQLite database, data volume, and GHCR latest/pre-release workflow.

## 0.2.0 — Full Container Backup (pre-release)

- Added the Backup Engine with consistent (stop/restart) and live modes.
- Added an image snapshot including the writable filesystem layer, export of image layers, named/anonymous volumes, bind mounts and complete Docker configuration/network metadata.
- Added portable gzip-compressed .cbu archives with a versioned manifest, per-file SHA-256 and archive checksum.
- Added the Backups page, preflight checks, mode confirmation, background job progress, history, authenticated download and confirmed deletion.
- Added dashboard backup statistics and direct backup navigation from Container Details.
- Added temporary helper/snapshot cleanup and persistent interrupted-job recovery with source restart.
- Added shared-storage checks and a free-space guard for streamed data.
- Preserved v0.1.0 account database and Docker Compose volume, added npm lockfile and a Docker backup smoke test in CI.
- Included GitHub Packages publication workflow with distinct latest and pre-release channels.
- Restore engine is planned for 0.3.0. Archives are not encrypted yet. Real Docker smoke test must pass on a Docker host before using operationally.

## 0.1.0 — Inventory foundation

- Authenticated read-only Docker inventory, dashboard, container details, networks, volumes, SQLite accounts, responsive light/dark interface and Docker Compose deployment.
