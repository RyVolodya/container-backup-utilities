# Container Backup Utilities (CBU)

**Backup. Restore. Migrate.**

An open-source, self-hosted Docker backup and recovery project. **v0.4.3 is an experimental container and project migration release** for local Linux Docker Engines. Install CBU on both servers, make a backup on the source, download the .cbu container or .cbp project archive, import it on the destination, review the target configuration and restore the resources.

## Features

- Authenticated Docker inventory: Dashboard, Containers, Networks, Volumes.
- Consistent (stop/copy/restart) and Live backup, image snapshot including writable layer, volume and bind-mounted data, full Docker inspect metadata, SHA-256.
- Restore: upload a verified .cbu or import a local backup; preview and edit name, published ports, network mapping, static IPv4/IPv6, volume names and external bind paths.
- Projects: coordinated backup of deployed Compose services, verified .cbp bundles, shared volume/bind and network mapping, project-wide conflict detection and dependency-aware startup.
- Source and target remain separate. Existing containers and volumes are never intentionally overwritten.
- Isolated helper containers copy mount data and check host ports and external host paths.
- Visible progress, persistent operation history, actual restored ports and IPs.
- Light/dark English UI, SQLite administrator authentication.
- Single-container Docker Compose deployment, GitHub Actions CI and GHCR latest/pre-release publication.

## Install

Linux rootful Docker Engine and Compose v2, local Docker Unix socket, sufficient free disk space, registry access for the build. Linux amd64 and arm64 are build targets. Cross-architecture restore, remote Docker, Swarm, rootless Docker, Docker Desktop and user namespace remapping are not validated.

    cd container-backup-utilities
    cp .env.example .env
    chmod 600 .env
    nano .env

Set CBU_ADMIN_PASSWORD to a unique password of 12–256 characters on first startup. Username: admin. Keep the management service on localhost or a restricted management network; use HTTPS for remote access.

    docker compose up -d --build
    docker compose ps
    docker compose logs -f cbu

Open http://127.0.0.1:8090 locally or with an SSH tunnel:

    ssh -L 8090:127.0.0.1:8090 user@DOCKER_SERVER_IP

### GHCR installation / upgrade

For an already published test package set the service image in compose.yaml to:

    image: ghcr.io/ryvolodya/container-backup-utilities:pre-release

Remove the build line. For a published stable package use latest; for a specific release use its exact version tag. Then:

    docker compose pull
    docker compose up -d --no-build

When upgrading an existing installation, keep the same Compose project/directory, .env and existing cbu_data volume. Do not use docker compose down -v or delete the existing data volume. No password reset or user database migration is needed. Do not restart during a backup/restore operation.

| Variable | Default |
|---|---|
| CBU_ADMIN_PASSWORD | empty; required when auth DB is new |
| CBU_BIND_IP | 127.0.0.1 |
| CBU_PORT | 8090 |
| CBU_SECURE_COOKIE | false; true for HTTPS |
| CBU_RESTORED_BIND_HOST_DIR | /var/lib/container-backup-utilities/restored-binds; host storage for restored bind data |
| CBU_SELF_CONTAINER | container-backup-utilities; change if renamed |
| TZ | Europe/Kyiv |

## Source server: Create backup

1. Open Backups, select the container.
2. Review preflight details and choose Consistent or Live.
3. Confirm and create the backup.
4. Download the .cbu archive and retain its SHA-256.

**Consistent:** stops a running source (up to 90 seconds), snapshots image and persistent data, restarts the source before image export/compression. A stopped source remains stopped. Detected concurrent writers to normal shared data block consistent backup. Exit code 137 is treated as a failed graceful stop. External host writers, other containers not detected by Docker metadata and distributed applications are not guaranteed consistent. Use application-native database backups as an additional protection.

**Live:** Docker can pause the source briefly during snapshot. Mounted data can change during copying, creating an inconsistent backup. Do not treat it as a transactional online database backup.

**External references:** recognized system bind mounts (/proc, /sys, /dev, /run, /var/run, host root, /var/lib/docker itself, Docker container log directories and /lib/modules) and root socket/device/FIFO binds are saved as references rather than contents. Host runtime, kernel data and socket endpoints cannot be moved. The destination must provide these resources. tmpfs configuration is retained, not its ephemeral contents. Unsupported mount types, volume subpaths, and unsupported special nodes inside ordinary data trees are rejected. CBU cannot back up itself, auto-remove containers, Swarm tasks or ordinary mounts overlapping its own storage.

## Destination server: Restore

1. Install CBU v0.4.3, open **Restore**.
2. Upload the .cbu from the source server or choose an existing local backup. The import verifies outer paths, each SHA-256, mount TAR safety and image config digest. Backups from v0.2.0 (format 1) are supported; backups from v0.3.0 onward use format 2.
3. Select **Prepare restore**, inspect the proposed configuration and any warnings.
4. Edit the desired name, port, host IP, network name, static addresses, volume name and external bind source path. Use **Check configuration** to revalidate changes.
5. Select whether to start the container, explicitly confirm the trusted archive and restore configuration, then select **Restore container**.
6. Observe job progress, actual mapped ports/IPs, container state and any reported health check state. Verify application behavior and logs.

### Conflict resolution

| Conflict | Behavior |
|---|---|
| Container name | Suggest an unused name with -restored suffix; editable |
| Host port | Check Docker-published ports and host TCP listening / UDP-bound ports via a short-lived host-network helper. Suggest auto-allocation (blank or 0); edit to a specific port. |
| Host IP binding | Probe explicit host bind IPs. If old address cannot be bound, suggest loopback rather than expose on all interfaces. Edit/confirm a suitable IP. |
| Static IPv4/IPv6 | Check subnet, gateway and Docker network endpoints. Propose another available address or automatic allocation. |
| Network | Reuse a compatible existing target network or create a missing supported network. For conflicting bridge subnets propose nonoverlapping Docker subnets. |
| Named/anonymous volume | Create a new local volume; propose a distinct name when occupied. Never write into a pre-existing named volume. |
| Bind data | Copy to a new isolated host path under the separate CBU-managed restored-bind host directory, preserve the in-container destination and read-only setting. Report the actual host path. |
| System/external bind | Do not copy the system data. Reattach the same or user-edited host path after checking mount availability. |
| CPU architecture/OS | Block incompatible image architecture/OS. |

Static IP checks cover Docker network endpoints and IPAM, not all physical network hosts. Macvlan/ipvlan creation retains driver settings and allows editing the parent; verify external LAN addresses and parent interfaces yourself. Default bridge dynamic IPs and dynamic addresses on custom networks may change. Docker is the final authority during network creation, container creation and startup: preflight cannot reserve names, ports or IP addresses against concurrent changes. Host-network applications can have application-level port conflicts not visible in Docker mappings. If a restore fails, new resources are retained and listed for review; no existing resources are removed. Resolve the error before retrying.

### What is retained

Image and writable filesystem, regular mounted data, preserved modes/owner/group/symlinks/hardlinks, requested ACL/xattrs when applicable and supported, environment values, command/entrypoint, user/hostname, exposed ports, DNS, restart policy, CPU/RAM restrictions, healthcheck, security/capabilities, device configuration and other supported Docker HostConfig options. The original complete inspect metadata remains in the archive.

A standalone restore omits Compose/Swarm orchestration labels to avoid attaching to a live orchestration project. Original Compose YAML, other containers and independent services are not part of the backup. Namespace sharing, legacy links and VolumesFrom require dependencies and are rejected. Volume-driver options are archived, but volume data is restored to fresh local volumes rather than reconnecting and overwriting original shared/NFS/plugin storage. Bind host paths change for copied data to avoid overwriting host files; the original path remains in the archive. Host-specific drivers, devices, SELinux/AppArmor configuration, hard-coded addresses, external databases and application dependencies can require manual configuration. CBU does not transfer process memory or whole-host state.

## Docker image-store compatibility (v0.4.1)

CBU supports single-platform snapshot exports from both the classic Docker image store and containerd-backed Docker Engines. The Engine image ID may represent the image configuration or a linked OCI manifest/index; CBU verifies the actual descriptor content and config digest, and records both the source Engine ID and the portable config digest. During restore it accepts only verified equivalent identities. If a target Engine derives a new manifest digest, CBU temporarily exports the loaded or existing snapshot to verify its configuration digest against the backup. This may need additional temporary storage and time. A mismatched or unverifiable existing image is not overwritten.

The container (.cbu) and project (.cbp) archive format versions are unchanged. Restore older archives with v0.4.1 as well. No changes to the Docker daemon or migration of its image store are required for this fix. The GitHub Actions Docker smoke tests now run against both image-store configurations on separate ephemeral runners.

## Project migration (v0.4.0)

### Backup on the source

1. Open **Projects → Project backup**, select a deployed Compose project (detected by Docker labels) or a previously restored CBU-managed project.
2. Review all members, dependency order and any shared-storage errors. Stop external writers first.
3. Confirm coordinated downtime and create the backup. Running members are stopped in reverse dependency order, all member configurations, images and attached data are captured, and the originally running members are restarted in startup order. Originally stopped containers stay stopped.
4. Download the completed **.cbp** archive.

Project backups are consistent-mode only, limited to 64 deployed containers. Since v0.4.2, mount verification compares all mount descriptors without considering Docker Inspect list order. Real changes, external writable container users and unexpected runtime changes still block a consistent backup; the error identifies the member and cause. All members are rechecked before source restart and archive finalization. The project remains stopped during member capture, image export and member compression; large projects can incur significant downtime. Plan a maintenance window. The restart journal is durable: if CBU is restarted during backup it attempts source recovery, and failed recovery can be retried in the UI. Source restart is dependency-ordered but does not wait for health; verify the original project after backup.

Exact shared volume names and bind source paths use one captured dataset and are recreated only once on restore. The bundle contains independently verifiable member .cbu archives, which may duplicate shared data and image layers, so sufficient staging and archive space is required. Distinct nested/overlapping data paths are rejected rather than silently restored as unrelated directories. External writable storage users block backup. Host processes writing to storage are not detected.

### Restore on the destination

1. Install CBU v0.4.3. Open **Projects → Project restore** and upload the .cbp or select a local completed project backup.
2. Select **Prepare restore**. Every member archive and its checksums are verified. Shared data signatures and network definitions must agree between members.
3. Review project name, shared networks and storage, each service's container name, host port, host IP, internal static IPv4/IPv6 and whether to start the member. Changes to shared resource names apply to every member using that resource.
4. Select **Check configuration** after edits, then confirm the archive and select **Restore project**.
5. Monitor per-container progress and the actual IPs, published ports, health and runtime state in the project restore history.

Existing custom networks are not reused for project restore by default or by name override: a new isolated network is required to avoid joining the original application's service DNS aliases. Existing volume and container names are never overwritten. The plan reserves proposed static addresses, published ports and resource names across the whole group. New bridge subnets are proposed when they overlap target Docker subnets; parent interfaces and external LAN addresses require review. Docker validates resources again during creation and startup.

All target containers and their shared resources are created before starting any service. When dependency labels are available, service_started, service_healthy and service_completed_successfully are supported, with up to 180 seconds of waiting for a required condition. An archived successful completed service is not rerun unless selected; it may have side effects if rerun. Without dependency information, stable container-name order is used. Stopped members stay stopped by default. Failed restores retain newly created resources for manual inspection.

**Scope:** This migrates the **deployed runtime project**, not the original Compose source tree. The original Compose YAML, build context, .env files, unmounted secrets/config files, undeployed profiles, unattached volumes and independent external services are not collected. Runtime environment values and mounted regular data are included. Restored project containers receive both CBU project labels and standard Docker Compose project/service identity labels, using the final project name selected in the restore plan. They retain service DNS aliases and are discoverable in CBU Projects for future backups and in Portainer as an external stack (limited control). Existing project names, including names on orphan Docker networks/volumes, are reserved to prevent accidental grouping. CBU does not register a Portainer-managed stack or restore the original Compose YAML. Do not invoke Compose up/down on a restored project without reviewing its deployment configuration. Labels are assigned only when creating new containers; updating CBU does not relabel earlier restores. Single-container restores continue to omit project identity. Namespace sharing, legacy links, VolumesFrom, unsupported network drivers and some external/custom network layouts require manual handling. Test application recovery before production use.

## Storage and protection

Backups are saved under /data/backups; verified imports and restore history under /data/restores. The supplied Compose configuration stores restored bind data in /var/lib/container-backup-utilities/restored-binds on the host (CBU_RESTORED_BIND_HOST_DIR), independent of the CBU configuration volume. With an older Compose file, it falls back to /data/restored-binds; update compose.yaml to use the separate host storage for new restores. Keep the CBU data volume and any restored bind directories. Deleting an imported archive does not delete restored containers or persistent data. Copies and staging may require substantial space; streamed backup/upload/extraction staging keeps a 256 MiB reserve, but image load and mounted volume extraction may need additional space on Docker's own filesystem. Check capacity before copying large databases. Upload using direct CBU or configure any reverse proxy for large binary requests and sufficient timeouts.

Archives are gzip-compressed TAR, unencrypted, containing passwords, keys and private configuration. Only import archives from trusted sources and use protected connections. SHA-256 detects corruption, not malicious substitution. Docker socket access confers administrative host privileges even if the socket bind is marked read-only. The Docker restore plan can preserve privileged mode, capabilities, device access and external host mounts; review before confirmation. Limit CBU to a protected management network.

A single backup or restore (container or project) can run at a time. Interrupted source backups have a recovery journal for source restart and helper/snapshot cleanup. Interrupted restores are marked failed and newly created resources are retained for manual review. This release is a pre-release: do not rely on CBU as your only disaster recovery mechanism until actual application recovery has been tested.

## Tests

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r backend/requirements.txt pytest httpx
    PYTHONPATH=backend pytest -q
    cd frontend
    npm ci
    npm run build

GitHub Actions includes Docker build, authenticated API smoke tests and an end-to-end backup/import/restore test with Alpine, a persistent named volume, writable-layer file, bind-mounted config file and external Docker socket; it verifies name, port and volume conflicts and compares restored file contents and environment. Run it on an isolated Docker host. Unit tests and production frontend build are verified in the authoring environment, which does not have a live Docker Engine.

## Roadmap

- 0.1.0: inventory and authentication.
- 0.2.0: container backup.
- 0.3.0: standalone restore, cross-server migration and conflict detection.
- 0.4.0: deployed Compose project backup and restore (implemented).
- 0.5.0: scheduled backups, retention, storage and encryption.
- 0.6.0: direct transfer between CBU installations.

## License

GPL-3.0. See [LICENSE](LICENSE).
