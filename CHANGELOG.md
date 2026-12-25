# Changelog

## v1.1.10

- Select Consistent or Live backup for container and Compose project schedules, including Run now. Existing schedules remain consistent.
- Add manual Live project backups without stopping or restarting sources; show mode in history and preserve it in both outer and member manifests.
- Preserve project membership, identity and mount checks. Live capture is not database-consistent or atomic across containers.
- Respect longer Docker stop timeouts and configurable CBU_STOP_TIMEOUT; report exit code, running state, OOM status and grace time on unclean shutdown. No automatic downgrade to Live.
- Prepare writable private restore directories in Docker CI and add Live schedule regressions.

## 1.1.9 — Standard Compose commands after restore

- Generate a default compose.yaml with the restored project identity for standard Compose ps, stop, start, restart and down commands without file or project flags.
- Preserve archived source trees and .env byte-for-byte in original-source/ when generating the active file; keep generated and original configuration private.
- Support independent Compose management for standalone containers and runtime-only Project archives; preserve incremental shared-stack restores and allow an explicitly independent single-container restore.
- Show the active Compose directory, original source directory and project name in GUI restore history.
- Extend regression and Docker CI smoke tests to verify default discovery, stop/start and down/recreate with existing data.

## 1.1.8 — Compose source files in single-container backups

- Capture original Compose files, .env and other approved project source files in .cbu archives using the isolated reader.
- Preview files before single-container backups and automatically export them during restore when enabled.
- Generate an adapted Compose management file for eligible one-member stacks; preserve partial-stack and incremental restore behavior.
- Validate source bundles and checksums, preserve legacy archives, and keep source contents out of the web API.

## 1.1.7 — Archive password dialog

- Prompt for the original archive password in a modal when selecting an upload or importing a local or remote backup.
- Display incorrect password and archive validation errors inside the dialog; support retry and cancel, and show transfer progress.
- Recheck passwords on Prepare restore for newly verified encrypted imports using a private salted verifier; retain compatibility with older imported archives.
- Remove persistent archive password fields from Restore and Storage.

## 1.1.6 — Compose management of restored projects

- Preserve original Compose sources and write a separate private, target-adapted Compose management file when restoring a supported project with source files enabled.
- Link restored containers to the actual project name, working directory and management file via Compose labels.
- Reuse restored volumes and networks as external resources, preserve actual container/image names, bind paths, published ports and configured static addresses.
- Display the management path and status in restore history; safely re-backup linked projects from the configured restored-project directory.
- Document Compose management with no recreation or image pulling; warn when settings cannot be represented, and keep original source files unmodified.

## 1.1.5 — Isolated project source reader and private backup staging

- Use a verified short-lived CBU helper for Compose source previews and capture, including protected source directories on standard rootful Docker. Keep the web application capabilities unchanged. Mount only the configured read-only parent and private output; disallow overlapping CBU configuration/storage, symlinks and unsafe paths.
- Create separate private `backup-project` and `backup-container` staging directories inside the existing /data volume. Clean temporary data and recover interrupted helpers, including legacy staging.
- Keep previews metadata-only, preserve encrypted single-file archives and restore behavior. If a previously available source capture fails, restart original containers and fail the backup instead of silently ignoring source files.
- Extend CI with a protected source directory and regression tests for helper isolation, successful encrypted source capture and cleanup.

## 1.1.4 — CBU helper image validation and backup error diagnostics

- Verify that the exact image of the running CBU container is available before source shutdown or restore. If its ID cannot be resolved, permit the original tag only when its identity matches, and verify the actual helper before starting it. Otherwise report how to rebuild/pull and recreate CBU without deleting its data.
- Resolve snapshots by their unique tag when commit ID lookup fails; verify both the commit identity and inspection metadata against the saved image.
- Preserve the failed backup stage in history and logs, including project member and operation. Include Docker HTTP 404 resource/operation in errors without disclosing daemon bodies, query arguments or container configuration.
- Distinguish a local backup failure from a remote transfer failure; never report that a local archive was retained when none completed.
- Add regression tests for missing and changed helper images, snapshot lookup, safe diagnostics and remote-copy behavior.

## 1.1.3 — Single-file archives, explicit recovery passwords and Compose preflight

- Add optional per-backup encryption password with the configured/generated default as fallback; schedules use the default. Encrypted local, uploaded and remote archives always require an explicitly entered recovery password, including on the same host.
- Store new backups in a single .cbu/.cbp file under the displayed filename, including embedded bounded non-secret catalog metadata and encrypted payload checksum. Remote copies use the exact same file without a separate JSON marker; verify the full uploaded file and retain support for older repository markers.
- Display project source root, Compose filenames, source tree, estimated byte size and missing/skipped-file warnings before backup. No source contents cross the API.
- Restore original project files automatically when requested (enabled by default in the web interface), with a selectable new folder name and destination in Restore history. Preserve separate export and Docker runtime conflict handling.
- Update CI smoke scenarios and security/compatibility regression tests.

## 1.1.2 — Confidential API and protected archive transfers

- Disable plaintext project source reads through the API, including for administrators; preserve source file listing, exact host export, optional write-only replacements and runtime restore.
- Block plaintext legacy archive downloads and new remote copies; add an asynchronous Encrypt copy action with checksum verification, keeping the original archive and history unchanged.
- Limit API response fields for remote storage profiles, Docker IPAM and restore planning; avoid returning raw Docker volume warnings and unexpected exception details.
- Keep existing encryption, cross-server restore, schedules and SFTP/SMB/NFS/S3 support; add regression tests.

## 1.1.0 — Encrypted archives and Compose source files

- Encrypt newly created .cbu and .cbp backups with authenticated libsodium secretstream and Argon2id password derivation, including automatic schedules and remote copies. Preserve imports of legacy archives.
- Generate a persistent independent archive-recovery password by default or use CBU_ARCHIVE_PASSWORD. Prompt for source password on cross-server file, local and remote imports; do not persist import passwords in jobs.
- Capture accessible original Compose project source folders under an explicit read-only host mount; archive original YAML, .env, Dockerfiles and other regular files with validated paths and checksums. Preview, edit and export to a new protected source folder independently of Docker runtime restore.
- Add encryption, cross-host and remote import, source tree, export and traversal tests; update Docker CI smoke fixtures.

## 1.0.4 — Dashboard card icons

- Reuse the exact sidebar icons for Containers and Networks on the Dashboard cards. Use a matching layered Docker image icon for Images (no Images navigation tab).

## 1.0.3 — Dashboard overview

- Replace the container state list and backup capacity details with responsive donut charts. Show total containers, running, stopped, errors, and other/paused states when applicable.
- Display total, used and free filesystem capacity; report backup archive size separately. Place both charts and Docker host details in one desktop row.
- Remove Recently created containers from the Dashboard while retaining the legacy API field. Keep the v1.0.2 SFTP CI fixture race fix.

## 1.0.2 — Unified Backup and Restore

- Move Compose project backup and restore into Backups and Restore; remove the separate Projects tab. Automatically recognize .cbu and .cbp imports, display their type and filter unified histories.
- Add confirmed deletion of finished restore, scheduled-run, remote copy and remote import history entries while retaining archives, Docker resources and internal provenance/retention metadata. Preserve existing explicit local archive deletion and active-operation safeguards.
- Use recognizable container, network and backup navigation icons. Keep existing PID namespace migration, remote storage and CI behavior.

## 1.0.1 — Project PID namespace support

- Support complete backups/restores of project containers sharing a private PID namespace, including Simple NetFlow Server collector, backend and spool guard.
- Infer required startup dependencies from Docker PID references, stop dependents before owners, restart in dependency order and map old references to newly created container IDs. Resume suspended PID owners before graceful shutdown.
- Reject missing, ambiguous, external, chained and cyclic PID dependencies; keep other container namespace/link/VolumesFrom protections.
- Add unit and Docker integration coverage, retain previous CI fixes and document installation and limitations. Archive formats remain unchanged.

## 1.0.0 — First stable release

- Promote the working v0.6.2 baseline to the first stable release, preserving container and project backup/restore, stack identity, scheduled backups, retention, Telegram notifications and remote storage (SFTP, SMB, NFS and S3).
- Preserve SFTP password/private-key authentication and SMB compatibility improvements. No backup format or data migration changes.
- Set CBU_BIND_IP=0.0.0.0 in the example environment; existing installations retain their configured bind address.
- Run backend, frontend and Docker end-to-end CI on GitHub Actions, including on demand; require CI success before publishing stable or pre-release Docker packages.
- Verify release version consistency across frontend, backend, Compose and lockfile.

## 0.6.2 — SFTP password and key authentication (pre-release)

- New explicit Authentication selector: Password (default) or SSH private key with optional passphrase. Password mode never uses a client key, agent or local key files.
- Retrieve a candidate server host-key fingerprint directly from Storage without authenticating or sending credentials; require explicit selection and preserve pinned host-key verification.
- Clarify password versus server identity fingerprint, and remove inactive credentials when switching authentication methods. Existing SSH profiles remain compatible.
- Add authorization, secret redaction, credential-mode, and real SFTP handshake/password/key roundtrip regression tests. Preserve the SMB improvements from v0.6.1.

## 0.6.1 — SMB compatibility and diagnostics (pre-release)

- Select Auto or a specific SMB2/3 dialect and independently require encryption/signing. Existing security defaults are preserved; no automatic downgrade or guest/SMB1 support.
- Honor server-required encryption when client encryption is not forced, accept SMB share-root paths, and diagnose connection/authentication, share, file and permission errors with safe NTSTATUS details.
- Correct handling of missing remote objects; use a verified exclusive-copy fallback for servers that reject same-directory rename without overwriting existing objects.
- Display negotiated SMB connection parameters during storage tests. Add RouterOS configuration guidance, regression tests and a real loopback SMB2 archive upload/import test.

## 0.6.0 — Remote backup storage (pre-release)

- Add Storage profiles for SFTP (pinned SSH host keys), SMB (signing, optional encryption), host-mounted NFS and verified HTTPS S3 endpoints.
- Add Local + Remote destinations to container/project backups and schedules; copy existing completed local archives.
- Background uploads, durable transfer status, retry/reconciliation, SHA-256 read-back verification and committed remote catalog.
- Browse, explicitly delete or import remote archives on any CBU installation; existing Restore conflict resolution and archive formats are preserved.
- Apply retention only to successful remote archives from the same schedule and CBU installation; retain local copies after transfer failures.
- Redact credentials, reject unmounted NFS paths and preserve v0.5.0 local-only behavior. Centralized inter-server CBU connections are not included.
- Add regression tests for remote profiles, transfer integrity, import, restart, retention and API authorization.

## 0.5.0 — Backup automation (pre-release)

- New Schedules page: daily/weekly consistent container and project backups, local time zone, Run now, enable/pause, and persistent run history.
- Serialize scheduled operations with existing manual backup, restore, recovery and import handling; skip expired runs and reconcile interrupted jobs after restart.
- Per-schedule retention after successful backups, protecting manual archives and active downloads/imports.
- Storage totals, free space, archive sizes/counts, and low-space warning.
- Optional Telegram result notifications and test delivery; keep the bot token out of API responses and logs.
- Preserve existing archive formats, original image tags, Compose stack identity and all v0.4.5 restore behavior.
- Add scheduler, retention, restart and authenticated API regression tests.

## 0.4.5 — Incremental stack restore (pre-release)

- Restore individual container archives from a matching source project into one CBU-restored Compose stack, including a previously renamed stack.
- Preserve source Docker Engine fingerprint and network identity; legacy archives with no matching identity require explicit confirmation before joining.
- Reuse the matching restored network and completed shared volume without re-extracting or overwriting existing data; keep unrelated resources isolated.
- Recheck resource ownership and stack identity during restore. Existing split stacks are not modified automatically.
- Retain original image tag behavior and archive compatibility from v0.4.4.
- Add regression coverage for three sequential restores, identity/rename conflicts, legacy confirmation and a real Docker CI smoke scenario.


## 0.4.4 — Unified restore identity (pre-release)

- Use the verified full snapshot as the original image repository/tag on both single-container and project restores when the target is available.
- Add editable target image tags and alternate proposals for existing tags or multiple project members using the same source image. Verify tag and container image identity before startup; do not substitute registry images.
- Preserve original Compose stack/service identity during single-container restore, propose a new stack on conflicts, and preserve the original dependency metadata without claiming missing services.
- Retain project grouping, conflict checks, data/configuration restore, and .cbu/.cbp compatibility. No automatic relabeling or replacement of previously restored containers.
- Extend automated tests and Docker CI smoke checks for image and stack identity, including collision handling.

## 0.4.3 — Project stack identity (pre-release)

- Restore standard Compose project and service identity labels on project members so Portainer can discover the restored group as an external stack.
- Use the selected destination project name (including conflict-driven renames) and preserve the service identity; keep CBU project labels and DNS aliases.
- Reserve project names on existing containers, networks and volumes; keep stale Compose paths/configuration hashes and Swarm metadata masked. Standalone restore remains isolated.
- Original Compose YAML and Portainer stack registration remain outside the runtime archive scope. Existing restored containers are not changed in place.
- Preserve existing .cbu/.cbp formats and the backup consistency fixes from 0.4.2.

## 0.4.2 — Project backup mount verification (pre-release)

- Fixed false project consistency errors when Docker Inspect returns the same mount descriptors in a different order, particularly for services with multiple mounts.
- Report real added, removed or modified mount destinations/fields separately from external writable container users and unexpected source restarts.
- Recheck project membership, runtime start/finish markers and mount configurations before finalizing the coordinated backup; preserve source restart recovery.
- Added regression tests for reordered mounts, real mount changes, concurrent external writers and unexpected source restarts.
- Retain image-store compatibility from v0.4.1 and existing .cbu/.cbp archive formats.

## 0.4.1 — Docker image store compatibility (pre-release)

- Fixed false rejection of Docker containerd snapshot IDs during Project Backup and single-container backup/import.
- Verify the config SHA-256 and linked OCI manifest/index descriptors, including referenced blob digests; retain the single-image/single-tag restriction.
- Preserve the source Engine ID and record the portable configuration digest. Restore accepts equivalent classic/OCI IDs or re-exports a target image to verify its actual config when an Engine generates another ID.
- Retain existing snapshot-tag collision protection, archive checksums and v0.2.0–v0.4.0 import compatibility.
- Add regression tests for classic/OCI identities, nested indexes, altered blobs, unrelated tags, cross-store restore and project backup.
- Run Docker CI smoke tests with classic and containerd image stores on isolated hosted runners.

## 0.4.0 — Deployed Compose project migration (pre-release)

- Added Projects inventory and coordinated consistent backup for up to 64 deployed Compose or CBU-managed containers. Source shutdown uses reverse dependency order, with a persistent restart journal.
- Added portable .cbp project bundles with verified .cbu member archives, consistent shared data capture, SHA-256 and validated import.
- Added group restore with editable name, shared volumes and isolated networks, member ports and static IPv4/IPv6; cross-member duplicate/conflict checks.
- Restores shared data once, preserves service DNS aliases and recreates deployed services as a CBU-managed project. Original Compose YAML and source tree are not collected.
- Creates all members before starting them in dependency order, with health/completion condition checks where labels exist. Added member progress and runtime status, actual addresses and ports.
- Preserved single-container backup and restore formats, database, Compose deployment, and latest/pre-release package workflow.
- Added mock project tests and Docker Compose integration smoke test to CI. Validate on real Docker hosts before stable release.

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
