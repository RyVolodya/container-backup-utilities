# Container Backup Utilities (CBU)

**Backup. Restore. Migrate.**

An open-source, self-hosted Docker backup and recovery project. **v1.0.0 is the first stable release** for local Linux Docker Engines, including scheduled backups and remote storage. Install CBU on both servers, make a backup on the source, download the .cbu container or .cbp project archive, import it on the destination, review the target configuration and restore the resources.

## Features

- Authenticated Docker inventory: Dashboard, Containers, Networks, Volumes.
- Consistent (stop/copy/restart) and Live backup, image snapshot including writable layer, volume and bind-mounted data, full Docker inspect metadata, SHA-256.
- Restore: upload a verified .cbu or import a local backup; preview and edit name, published ports, network mapping, static IPv4/IPv6, volume names and external bind paths.
- Projects: coordinated backup of deployed Compose services, verified .cbp bundles, shared volume/bind and network mapping, project-wide conflict detection and dependency-aware startup.
- Source and target remain separate. Existing containers and volumes are never intentionally overwritten.
- Isolated helper containers copy mount data and check host ports and external host paths.
- Visible progress, persistent operation history, actual restored ports and IPs.
- Scheduled daily and weekly container and Compose project backups, with IANA time zones, persistent history and per-schedule retention.
- Storage usage and low-space warning; optional Telegram completion, failure and skipped-run notifications.
- Remote storage repositories: SFTP, SMB 2/3, host-mounted NFS, AWS S3 and S3-compatible HTTPS endpoints.
- Local plus remote manual or scheduled backup, SHA-256 verified remote copies, remote archive management and import for normal restore on any CBU installation.
- Light/dark English UI, SQLite administrator authentication.
- Single-container Docker Compose deployment, GitHub Actions CI and GHCR latest/pre-release publication.

## Remote storage (v0.6.0)

In **Storage → Add storage**, choose a protocol and enter the destination details. Create the destination folder or bucket first; CBU does not provision external storage. Save the profile and select **Test** to check listing, writing, reading and deleting a temporary random test object. Profile endpoints/locations are fixed after creation; edit credentials in place or create a new profile for a different location.

| Protocol | Required settings |
|---|---|
| SFTP | Host, TCP port (default 22), username, password or RSA/ECDSA/Ed25519 private key and optional passphrase, absolute remote folder, verified SSH SHA256 host key fingerprint |
| SMB | Host, TCP port (default 445), share, relative folder, username (including DOMAIN\user when applicable), password. SMB signing required; SMB 3 encryption enabled by default. |
| NFS | Mount the NFS export on the Docker host, then enter its relative path below `/remote-storage`. |
| S3 | Existing bucket, region, access key ID, secret key, optional session token and object prefix. For S3-compatible services enter their HTTPS endpoint and choose path-style addressing if required. |

### NFS setup (Linux Docker host)

CBU does not mount NFS inside its container and does not require additional mount or privileged capabilities. Example for an export on `192.168.152.20` (replace the address/export):

    sudo apt install nfs-common
    sudo mkdir -p /var/lib/container-backup-utilities/remote-storage/nas
    sudo mount -t nfs -o vers=4.1 192.168.152.20:/exports/cbu /var/lib/container-backup-utilities/remote-storage/nas
    findmnt /var/lib/container-backup-utilities/remote-storage/nas
    docker compose up -d --force-recreate

Add a persistent host mount (for example through /etc/fstab) using appropriate network mount ordering. Configure the NFS export and directory permissions for the CBU host and mapped UID/GID; avoid disabling root squashing just to make backups work. Under Storage, add an NFS profile with folder `nas` (or an existing subdirectory). If using another host directory, set `CBU_REMOTE_MOUNTS_DIR` in .env. Mount exports **before** starting/recreating CBU. CBU checks that paths actually reside on an NFS filesystem and refuses accidental writes to an unmounted local folder. NFS security and authentication are managed by the host. A stalled hard NFS mount can block remote transfers; configure and monitor the host appropriately.

### SFTP, SMB and S3 security

- For SFTP select **Authentication → Password** (default), enter the username and password, and no client SSH private key is needed. Alternatively select **SSH private key** and supply an OpenSSH/PEM RSA, ECDSA or Ed25519 private key, with optional key passphrase. The inactive credential is removed when the profile is saved in a different authentication mode. Existing pre-0.6.2 profiles retain their original runtime behavior until edited.
- The **server identity fingerprint** is distinct from a client authentication key. Use **Get server fingerprint** to retrieve the host key over SSH without authenticating or sending credentials. Compare it with a trusted server-side or previously verified known-hosts fingerprint (for example run `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub -E sha256` on the SSH server when it uses that Ed25519 key). Click **Use verified fingerprint** only after checking it, or enter a trusted fingerprint manually. CBU pins it and rejects mismatches; discovery alone is not proof of server identity.
- Use a dedicated SMB account restricted to the backup share. Leave SMB 3 encryption and signing enabled where supported. If required, choose a specific SMB dialect and turn off forced encryption; CBU still honors server-required encryption. Mandatory signing may be explicitly disabled for compatibility on a trusted isolated network only. Guest and SMB1 remain unsupported; unencrypted or unsigned SMB traffic can expose backup content and reduce integrity protection.
- S3 verifies server certificates and requires HTTPS for custom endpoints. Install the private CA into the container image's trusted certificate bundle if needed; do not disable TLS verification. Use least-privilege credentials scoped to the bucket/prefix (ListBucket, GetObject, PutObject, DeleteObject and AbortMultipartUpload). AWS endpoints default to HTTPS; the optional custom endpoint supports HTTPS S3-compatible services such as MinIO.
- Profile credentials are saved in a private file under the CBU data volume (mode 0600), excluded from API responses and logs, but **not encrypted at rest**. Backups include application secrets; protect both the remote repository and local CBU data. SMB encryption, SFTP and HTTPS protect transport; NFS transport protection is host-managed. Restrict network access and manage encryption at rest on the storage server.

### SMB troubleshooting (RouterOS / NAS)

For a share such as `//192.168.0.1/backup/`, use:

- Server IP or hostname: `192.168.0.1`
- Port: `445`
- Share name: `backup`
- Remote folder: empty (the share root)
- Username/password: the dedicated SMB account; if the server requires a workgroup, use for example `MSHOME\user`.

Open **Storage → Edit** for the existing profile. Leave **Require SMB signing** checked first. Try Auto, then SMB 3.0 or SMB 2.1 (SMB 2.1 requires turning off forced encryption). If only signing compatibility is blocking the connection, explicitly disable mandatory signing only on an isolated, trusted network. There is no automatic security downgrade. Test shows the negotiated SMB dialect and session signing/encryption information and reports the failing stage and NTSTATUS where available.

RouterOS: verify the user is enabled, allowed by the share, and has write access (read-only=no on the user and share). The test must list, create, verify and delete a small file. Example diagnostic commands on the router:

    /ip/smb/print
    /ip/smb/shares/print detail
    /ip/smb/users/print

On the Docker host you can also test access with the Samba command-line client (install smbclient first, enter the password when prompted):

    smbclient //192.168.0.1/backup -U YOUR_SMB_USER -m SMB3 -c 'ls'

CBU 0.6.1 understands SMB's explicit file-not-found statuses, honors required server encryption, and can safely handle servers that reject same-directory rename: it uses an exclusive copy only when the original exists and destination is absent, then verifies the archive before publishing its catalog marker. A failed transfer retains the local archive. Missing, denied, or malformed paths are not treated as successful connections.

### Back up to remote storage

Choose **Local + [storage]** in Backups, Projects or Schedules. CBU first creates the normal local archive, then queues a background copy and reads the uploaded bytes back to verify size and SHA-256. No Docker container is kept stopped while its archive transfers. Original local archives remain in place. There is no remote-only streaming mode in this release: sufficient local staging and archive space is still required. For remote-only long-term retention, explicitly delete the local archive only after confirming the remote copy is verified and usable.

Use Storage → Copy an existing local backup to copy older completed backups, including v0.5.0 archives. Failed copies can be retried. Interrupted uploads are reconciled by archive ID and verified after restart; an incomplete transfer never appears as an available archive. File protocols stage a temporary object and rename it; S3 uses managed multipart uploads. Committed remote archives use unique IDs, and a small JSON manifest is published only after archive verification. Interrupted operations can leave orphan objects or multipart uploads; check repository administrative tools before cleaning them, and configure S3 incomplete multipart lifecycle cleanup if appropriate.

For a scheduled remote destination, the run is successful only when the remote archive is verified. Failed remote copies remain local and are not subject to automatic local retention. A successful run applies the schedule's keep count to its own verified remote copies as well as local backups; other installations, schedules and manually copied archives are excluded. Keep 0 retains all. Remote deletion is explicit from the repository browser; deleting local copies or removing a storage profile does not delete remote files. Retention cannot coordinate with a different CBU installation's simultaneous reads; avoid deleting an archive another server is importing.

### Restore on any Docker server

Install CBU v1.0.0, configure a profile pointing to the **same remote folder/bucket and prefix**, and open Storage → Browse. Select **Import for restore** on a verified archive. CBU downloads it, checks size and SHA-256, and uses the existing archive validation and staging workflow. When the import is Ready, go to Restore (container) or Projects → Project restore (project) and select the imported archive. Review conflicts, map ports, addresses, networks and volumes, then explicitly confirm Restore. Importing does not start or replace any Docker resources.

Only CBU-managed remote archives with valid metadata appear in the remote catalog; do not rename the archive object or its JSON manifest. To import a pre-existing .cbu/.cbp file lacking a remote manifest, download it from your storage and use the ordinary Restore upload. This design uses a shared storage repository, not CBU-to-CBU connection or centralized inter-server control.

## Scheduled backups (v0.5.0 and later)

Open **Schedules → New schedule**, select a container or Compose project, choose daily or weekly, local time and time zone (for example `Europe/Kyiv`). Set **Keep backups** to the desired count (default 7; 0 keeps all). Confirm the downtime and automatic retention, then save. Scheduled jobs use the same consistent backup engine and archive formats as manual jobs, including the source runtime and data checks. Running containers/services are stopped temporarily and restarted as in manual consistent backup. The target is selected by name, so a replacement container using that name will become the new target.

- **Run now** queues an immediate run using the schedule's retention rules, even if the schedule is paused. Pause or enable future automatic runs; delete a schedule without deleting its existing backup files. Wait for active runs to finish before editing or deleting.
- **Retention** runs after a successful scheduled backup. It removes only older completed archives created by that exact schedule, never manual backups, other schedules' archives, failed jobs, or backups being downloaded/imported. A changed retention count takes effect after the next successful run or an already-pending cleanup.
- **History** lists the latest 200 runs, including failed and skipped jobs, archive sizes, retention and Telegram status. Up to approximately 1,000 terminal runs are persisted, plus outstanding runs. An interrupted launch is reconciled with its existing backup job on restart; it is not blindly retried.
- Only one backup/restore/recovery operation runs at a time. A scheduled launch waits for other operations and incoming archive imports. A run more than 60 minutes overdue is marked skipped; multiple missed occurrences are coalesced. The scheduler runs only while CBU is running. Daylight saving time uses the first occurrence of a repeated local time and shifts a nonexistent local time forward.
- **Storage** shows total, used and free capacity of the filesystem containing backup archives, and completed archive size/count. Low-space warning appears below the larger of 1 GiB and 10% free. This is a warning, not a guarantee that a new backup fits; the existing backup storage guards still apply.
- **Telegram**: obtain a bot token through BotFather, start the bot or add it to the destination chat, enter the bot token and chat ID, save, enable notifications and use **Send test**. Only the target name and run result/ID are sent, not the contents of the backup or detailed error logs. Delivery is attempted once; delivery errors do not cause a backup failure. Tokens are stored in the private CBU data volume, never returned by the API, but are not encrypted at rest. Outbound HTTPS connectivity to Telegram is required.

Preserve the CBU data volume during upgrades: schedule state and configuration are saved under `/data/schedules`. Use one CBU instance/worker per data volume. Archives are not encrypted by CBU. Choose a remote storage profile for verified off-host copies and protect the repository with access controls and appropriate at-rest encryption.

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

The supplied .env.example listens on all IPv4 interfaces. Open http://DOCKER_SERVER_IP:8090 from a trusted management network. Restrict access with a firewall and prefer HTTPS; access to CBU grants control of the Docker host. Set CBU_BIND_IP=127.0.0.1 for local-only access or an SSH tunnel:

    ssh -L 8090:127.0.0.1:8090 user@DOCKER_SERVER_IP

### GHCR installation / upgrade

For a published stable package set the service image in compose.yaml to:

    image: ghcr.io/ryvolodya/container-backup-utilities:latest

Remove the build line. Use v1.0.0 to pin this release, or pre-release for the testing channel. Then:

    docker compose pull
    docker compose up -d --no-build

When upgrading an existing installation, keep the same Compose project/directory, .env and existing cbu_data volume. Do not use docker compose down -v or delete the existing data volume. No password reset or user database migration is needed. Do not restart during a backup/restore operation.

| Variable | Default |
|---|---|
| CBU_ADMIN_PASSWORD | empty; required when auth DB is new |
| CBU_BIND_IP | 0.0.0.0 in .env.example; 127.0.0.1 Compose fallback if unset |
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

1. Install CBU v1.0.0, open **Restore**.
2. Upload the .cbu from the source server or choose an existing local backup. The import verifies outer paths, each SHA-256, mount TAR safety and image config digest. Backups from v0.2.0 (format 1) are supported; backups from v0.3.0 onward use format 2.
3. Select **Prepare restore**, inspect the proposed configuration and any warnings.
4. Edit the desired container name, target image tag, stack name (if originally present), port, host IP, network name, static addresses, volume name and external bind source path. Use **Check configuration** to revalidate changes.
5. Select whether to start the container, explicitly confirm the trusted archive and restore configuration, then select **Restore container**.
6. Observe job progress, actual mapped ports/IPs, container state and any reported health check state. Verify application behavior and logs.

### Conflict resolution

| Conflict | Behavior |
|---|---|
| Container name | Suggest an unused name with -restored suffix; editable |
| Image tag | Assign the original tag to the verified local snapshot if unused or identical; propose an alternative if different or reserved by another member. Editable in both Restore and Projects. |
| Stack | Automatically join the matching CBU-created stack on sequential restores; propose a new name for unrelated projects. Require explicit confirmation for older archives with unverifiable origin. |
| Host port | Check Docker-published ports and host TCP listening / UDP-bound ports via a short-lived host-network helper. Suggest auto-allocation (blank or 0); edit to a specific port. |
| Host IP binding | Probe explicit host bind IPs. If old address cannot be bound, suggest loopback rather than expose on all interfaces. Edit/confirm a suitable IP. |
| Static IPv4/IPv6 | Check subnet, gateway and Docker network endpoints. Propose another available address or automatic allocation. |
| Network | Restore ordinary standalone networks as before. For a stack, reuse its previously restored matching network; isolate unrelated networks and propose nonoverlapping Docker subnets. |
| Named/anonymous volume | Create a new local volume, or reuse the matching volume of the same completed restored stack. Reuse retains existing data without extracting another archive into it. Unrelated volumes are never overwritten. |
| Bind data | Copy to a new isolated host path under the separate CBU-managed restored-bind host directory, preserve the in-container destination and read-only setting. Report the actual host path. |
| System/external bind | Do not copy the system data. Reattach the same or user-edited host path after checking mount availability. |
| CPU architecture/OS | Block incompatible image architecture/OS. |

Static IP checks cover Docker network endpoints and IPAM, not all physical network hosts. Macvlan/ipvlan creation retains driver settings and allows editing the parent; verify external LAN addresses and parent interfaces yourself. Default bridge dynamic IPs and dynamic addresses on custom networks may change. Docker is the final authority during network creation, container creation and startup: preflight cannot reserve names, ports or IP addresses against concurrent changes. Host-network applications can have application-level port conflicts not visible in Docker mappings. If a restore fails, new resources are retained and listed for review; no existing resources are removed. Resolve the error before retrying.

### What is retained

Image and writable filesystem, regular mounted data, preserved modes/owner/group/symlinks/hardlinks, requested ACL/xattrs when applicable and supported, environment values, command/entrypoint, user/hostname, exposed ports, DNS, restart policy, CPU/RAM restrictions, healthcheck, security/capabilities, device configuration and other supported Docker HostConfig options. The original complete inspect metadata remains in the archive.

Single-container restores preserve Compose project/service identity and incrementally join the matching CBU-created stack. New backups record a fingerprint of the source Docker Engine ID; legacy archives can match the original Docker network IDs. If provenance is unavailable, the user must explicitly confirm joining the compatible CBU-created stack. Conflicting native/foreign stacks are isolated under a different name. Previously restored stack network and volume mappings are retained using CBU ownership labels and the completed restore history. The first restored volume provides the shared data; later independent archives do not overwrite it. Original network identity changes are rejected instead of silently joining a different network.

For three sequential container archives from the same source project, restore each via Restore. The first creates the stack and isolated custom networks; subsequent members automatically join the same stack and reuse the matching network. If the first stack was renamed due to a conflict, subsequent members reuse that renamed instance. Keep the CBU restore data/history. On a legacy archive with no common network ID, explicitly confirm that the archive comes from the selected project's original server. This feature does not adopt earlier v0.4.4 stacks without ownership metadata, merge existing split stacks, or relabel containers in place. Test with a clean destination or a new unused stack name. Other services are not restored; original dependency information is retained as metadata without claiming those services are present. Use Projects to migrate all services and shared storage together. Stale Compose source paths, configuration hashes and Swarm labels are not restored. Portainer may display an external stack with limited control.

Both Restore and Projects assign the selected repository/tag to the verified committed snapshot, not a downloaded original base image. The snapshot includes the writable filesystem; two services using the same original image tag may need distinct restored tags. Digest-pinned or ID-only source references receive a generated tag because immutable digests cannot be reassigned. A tag matching the upstream name is still a **local customized snapshot**; pulling or redeploying from a registry can replace that reference. CBU rechecks tags before creating containers and verifies the created image ID before starting them. Docker does not provide atomic conditional tagging; avoid concurrent image loads/pulls/retags or stack deployments during restore. Temporary snapshot tags created by this restore are removed when safe; preexisting tags are retained. Do not delete existing working containers merely to change the displayed name. Original Compose YAML, other containers and independent services are not part of the backup. Namespace sharing, legacy links and VolumesFrom require dependencies and are rejected. Volume-driver options are archived, but volume data is restored to fresh local volumes rather than reconnecting and overwriting original shared/NFS/plugin storage. Bind host paths change for copied data to avoid overwriting host files; the original path remains in the archive. Host-specific drivers, devices, SELinux/AppArmor configuration, hard-coded addresses, external databases and application dependencies can require manual configuration. CBU does not transfer process memory or whole-host state.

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

1. Install CBU v1.0.0. Open **Projects → Project restore** and upload the .cbp or select a local completed project backup.
2. Select **Prepare restore**. Every member archive and its checksums are verified. Shared data signatures and network definitions must agree between members.
3. Review project name, shared networks and storage, each service's container name, target image tag, host port, host IP, internal static IPv4/IPv6 and whether to start the member. Changes to shared resource names apply to every member using that resource.
4. Select **Check configuration** after edits, then confirm the archive and select **Restore project**.
5. Monitor per-container progress and the actual IPs, published ports, health and runtime state in the project restore history.

Existing custom networks are not reused for project restore by default or by name override: a new isolated network is required to avoid joining the original application's service DNS aliases. Existing volume and container names are never overwritten. The plan reserves proposed static addresses, published ports and resource names across the whole group. New bridge subnets are proposed when they overlap target Docker subnets; parent interfaces and external LAN addresses require review. Docker validates resources again during creation and startup.

All target containers and their shared resources are created before starting any service. When dependency labels are available, service_started, service_healthy and service_completed_successfully are supported, with up to 180 seconds of waiting for a required condition. An archived successful completed service is not rerun unless selected; it may have side effects if rerun. Without dependency information, stable container-name order is used. Stopped members stay stopped by default. Failed restores retain newly created resources for manual inspection.

**Scope:** This migrates the **deployed runtime project**, not the original Compose source tree. The original Compose YAML, build context, .env files, unmounted secrets/config files, undeployed profiles, unattached volumes and independent external services are not collected. Runtime environment values and mounted regular data are included. Restored project containers receive both CBU project labels and standard Docker Compose project/service identity labels, using the final project name selected in the restore plan. They retain service DNS aliases and are discoverable in CBU Projects for future backups and in Portainer as an external stack (limited control). Existing project names, including names on orphan Docker networks/volumes, are reserved to prevent accidental grouping. CBU does not register a Portainer-managed stack or restore the original Compose YAML. Do not invoke Compose up/down on a restored project without reviewing its deployment configuration. Labels are assigned only when creating new containers; updating CBU does not relabel earlier restores. Single-container restores preserve stack identity when available and can incrementally join the same CBU-restored stack, but do not automatically migrate additional members. Project Restore continues to create an isolated whole-project instance. Namespace sharing, legacy links, VolumesFrom, unsupported network drivers and some external/custom network layouts require manual handling. Test application recovery before production use.

## Storage and protection

Backups are saved under /data/backups; verified imports and restore history under /data/restores. The supplied Compose configuration stores restored bind data in /var/lib/container-backup-utilities/restored-binds on the host (CBU_RESTORED_BIND_HOST_DIR), independent of the CBU configuration volume. With an older Compose file, it falls back to /data/restored-binds; update compose.yaml to use the separate host storage for new restores. Keep the CBU data volume and any restored bind directories. Deleting an imported archive does not delete restored containers or persistent data. Copies and staging may require substantial space; streamed backup/upload/extraction staging keeps a 256 MiB reserve, but image load and mounted volume extraction may need additional space on Docker's own filesystem. Check capacity before copying large databases. Upload using direct CBU or configure any reverse proxy for large binary requests and sufficient timeouts.

Archives are gzip-compressed TAR, unencrypted, containing passwords, keys and private configuration. Only import archives from trusted sources and use protected connections. SHA-256 detects corruption, not malicious substitution. Docker socket access confers administrative host privileges even if the socket bind is marked read-only. The Docker restore plan can preserve privileged mode, capabilities, device access and external host mounts; review before confirmation. Limit CBU to a protected management network.

A single backup or restore (container or project) can run at a time. Interrupted source backups have a recovery journal for source restart and helper/snapshot cleanup. Interrupted restores are marked failed and newly created resources are retained for manual review. Even with a stable release, verify actual application recovery and maintain independent off-host backup copies.

## Tests

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r backend/requirements.txt pytest httpx
    PYTHONPATH=backend pytest -q
    cd frontend
    npm ci
    npm run build

GitHub Actions includes Docker build, authenticated API smoke tests and an end-to-end backup/import/restore test with Alpine, a persistent named volume, writable-layer file, bind-mounted config file and external Docker socket; it verifies name, port and volume conflicts and compares restored file contents and environment. Run it on an isolated Docker host. Unit tests and production frontend build are verified in the authoring environment, which does not have a live Docker Engine.

## GitHub Actions

CI runs on pushes and pull requests and can be triggered manually from the Actions tab when the workflow is present on the default branch. It runs backend tests, frontend production compilation, Docker builds and end-to-end smoke tests using both classic and containerd image stores. Publishing a GitHub Release runs the same checks before pushing multi-platform images to GHCR. Stable releases update latest; pre-releases update pre-release. Both also publish the exact release tag. CI does not publish a package on an ordinary push or pull request.

## Roadmap

- 0.1.0: inventory and authentication.
- 0.2.0: container backup.
- 0.3.0: standalone restore, cross-server migration and conflict detection.
- 0.4.0: deployed Compose project backup and restore (implemented).
- 0.5.0: scheduled backups, retention, storage monitoring and Telegram notifications (implemented).
- 0.6.0: remote storage (SFTP, SMB, NFS, S3) and remote archive import (implemented).
- 1.0.0: first stable release with CI-gated package publication.
- Future: archive encryption and additional storage destinations.

## License

GPL-3.0. See [LICENSE](LICENSE).
