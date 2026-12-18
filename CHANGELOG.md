# Changelog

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
