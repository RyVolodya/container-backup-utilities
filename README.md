# Container Backup Utilities (CBU)

**Backup. Restore. Migrate.**

An open-source, self-hosted Docker backup and recovery project. **v0.2.0 is an experimental backup-engine release**: it creates portable, full single-container archives on a local Linux Docker Engine. In-app restore, conflict resolution and multi-container stacks are planned for later versions.

## Features

- Dashboard: container states, image/network/volume counts, Docker Engine information, backup count and storage.
- Containers: search, filter, IPv4/IPv6, ports, mounts, runtime settings, Compose project/service labels.
- Networks and volumes: IPAM configuration, attachments, volume references.
- **Backups:** source preflight, consistent and live modes, image snapshot/export, persistent mount archives, full inspect metadata, staged progress, automatic refresh, download, SHA-256, deletion, and interrupted-work recovery.
- Existing administrator authentication and SQLite database, password changes, light/dark theme, responsive English UI.
- Docker Compose single-container deployment, GitHub Actions CI and GHCR release workflow.

## Installation

Requirements: Linux Docker Engine with a local Unix socket at /var/run/docker.sock, Docker Compose v2, adequate free space, and access to image/build registries. Linux amd64/arm64 are build targets. Native Linux rootful Docker and local storage are the initial scope; rootless, user-namespace remapping, Docker Desktop, remote engines and Swarm are not validated.

    cd container-backup-utilities
    cp .env.example .env
    chmod 600 .env
    nano .env

Set a unique CBU_ADMIN_PASSWORD of 12–256 characters for the first startup (e.g. generate one using openssl rand -hex 24). Default username: admin. The default web bind is localhost. Use an SSH tunnel if accessing a remote server:

    ssh -L 8090:127.0.0.1:8090 user@DOCKER_SERVER_IP

Alternatively, configure the host's management IP via CBU_BIND_IP. Avoid exposing plain HTTP to untrusted networks. Use HTTPS for network access and set CBU_SECURE_COOKIE=true when HTTPS is enforced.

    docker compose up -d --build
    docker compose ps
    docker compose logs -f cbu

Open <http://127.0.0.1:8090> (local or via tunnel), or the configured management IP/port.

### Installation from GitHub Packages

After the associated GitHub Release build has successfully published, set the service image in compose.yaml to one of:

- ghcr.io/ryvolodya/container-backup-utilities:latest (stable release channel)
- ghcr.io/ryvolodya/container-backup-utilities:pre-release (test channel)
- ghcr.io/ryvolodya/container-backup-utilities:v0.2.0 (exact version tag, if published under that name)

Remove the build: . line, keep the other service/volume settings, and run:

    docker compose pull
    docker compose up -d --no-build

Public GHCR packages can be pulled anonymously; a private package requires authorized registry authentication. Creating a release in GitHub triggers the packaged workflow; no package is published by this source archive alone.

### Upgrade from v0.1.0

Keep the same Compose project/directory, .env file, and existing named cbu_data volume. Update the source and Compose configuration (or pull the desired published GHCR image) and recreate the CBU container. The existing SQLite users and sessions do not need migration. Backups are saved under /data/backups inside that same persistent volume.

    docker compose up -d --build
    # or, for GHCR:
    # docker compose pull
    # docker compose up -d --no-build

Never run docker compose down -v as an upgrade step. Do not upgrade/restart CBU during an active backup.

### Configuration

| Variable | Default | Description |
|---|---|---|
| CBU_ADMIN_PASSWORD | empty | Initial administrator password (12–256 characters). Required only when the auth database is new. |
| CBU_BIND_IP | 127.0.0.1 | Host address for published web port. |
| CBU_PORT | 8090 | External TCP port. |
| CBU_SECURE_COOKIE | false | Enable for HTTPS only. |
| CBU_SELF_CONTAINER | container-backup-utilities | Docker name/ID of CBU itself. Change when the Compose container name is changed. |
| TZ | Europe/Kyiv | Container timezone; GUI dates use browser time. |

After initial database creation, the bootstrap password may be removed from .env and the CBU container recreated. Use Settings to change the stored password.

## Backup operation

1. Open **Backups**, select a source container, or click **Create backup** in its container details.
2. CBU checks mount types, storage, container state and other running Docker containers with detected writable shared storage.
3. Select **Consistent backup** or **Live backup** and explicitly confirm.
4. Monitor stage and progress, then download the completed .cbu archive and record its SHA-256. Delete unwanted stored backups with confirmation.

**Consistent backup** (recommended for databases): CBU requests a normal shutdown for a running source (up to 90 seconds), creates a committed image, copies persistent mounts through short-lived helpers, and restarts the original running container before image export and compression. A source that was stopped before the backup stays stopped. A forced shutdown (exit code 137) is treated as a failure. Stop other writers manually before starting. The check is conservative and cannot detect all host processes, symlink/path aliases, remote volume writers or external application dependencies. Application-level consistency still depends on the application's shutdown behavior.

**Live backup:** Docker may briefly pause processes while committing the writable layer; persistent mount copies then happen while the source is running. These can represent different instants. Database or other actively changing data may be inconsistent or unrecoverable. A GNU tar read/change warning fails the backup rather than publishing a known incomplete result. This mode is not an online database backup tool.

### Storage and safety

- One backup operation at a time; job progress is stage-based, not a byte-level ETA.
- Backup staging and finished archives live inside /data/backups. Images, data, metadata and the compressed output need temporary disk space at the same time. Keep ample free space. Streamed writes preserve a 256 MiB free-space reserve on the backup filesystem; Docker's own image commit may require additional space in its separate storage root. This is a safeguard, not a guaranteed capacity estimate.
- Temporary helpers use the installed CBU image, mount the source read-only, write only to the job directory, disable networking, and are cleaned up after use. A random temporary image tag is removed without force after export.
- A persistent recovery journal records restart obligations and temporary resources. On startup after an interrupted job, CBU attempts recovery and marks the interrupted job failed. Check the original container if CBU reports failure; if needed, start it manually and use **Retry recovery**. CBU cannot restart a source while CBU/Docker/the host is unavailable.
- No automatic deletion or retention policy in this release. Deleting a backup removes only its local archive and job record, not the original container, volumes or images.

### Archive format v1

A .cbu is a gzip-compressed TAR archive and is **not encrypted**. It is self-contained for the supported source components; the image export contains all saved image layers.

| Path | Contents |
|---|---|
| manifest.json | Format and CBU versions, original name, image reference, mount mapping, per-file SHA-256 and byte size, warnings |
| container.json | Original Docker Inspect including full Config, HostConfig and NetworkSettings |
| image-original.json | Original image inspect |
| image-snapshot.json | Committed image inspect |
| images/image.tar | Docker image-save stream containing the image and writable-layer snapshot |
| networks.json | Attached network inspections |
| volumes.json | Named/anonymous volume inspections |
| mounts/NNN/data.tar | GNU PAX TAR of directory contents or one bind-mounted file |
| mounts/NNN/kind.json | Mount kind (directory or file) |

The archive deliberately includes environment variable values, labels, confidential configuration and persistent data. Keep it private, store it encrypted at rest externally if needed, and download it only over protected connections. SHA-256 detects corruption but is not a signature or encryption.

GNU tar preserves numeric owner/group IDs, modes, symlinks, hard links within each archive, sparse data and requests ACLs, extended attributes and SELinux metadata when accessible. Preservation of filesystem-specific attributes is subject to host security policy and filesystem support; devices, sockets, FIFOs, ephemeral tmpfs, volume subpaths and system/runtime bind mounts are rejected rather than silently skipped. A running CBU container, mounts overlapping its storage, auto-remove containers and Swarm tasks cannot be backed up. Single container backups do not include other containers, original Compose YAML or .env files, external applications, live process memory, physical devices or the host OS. These settings/dependencies may need manual configuration during future restoration.

**Restore is not yet implemented.** Archive creation and image loading can be tested, but do not rely on v0.2.0 as the only disaster recovery backup before validated restoration is available.

## Security

CBU connects to the Docker socket. Even when the socket is mounted with :ro, the Docker API can perform administrative host operations. Do not expose CBU directly to the public internet. Use a protected management network, strong credentials and HTTPS. API mutation endpoints require an authenticated administrator and CSRF request header; archive downloads also require authentication. Archive files are created with restrictive permissions. The single administrator has authority over all accessible Docker containers and backup contents.

## Testing

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r backend/requirements.txt pytest httpx
    PYTHONPATH=backend pytest -q
    cd frontend
    npm ci
    npm run build

The CI workflow builds the image, tests authenticated inventory and runs an end-to-end backup smoke test on a temporary Alpine container with a named volume, a bind-mounted config file and writable-layer data. It checks the final archive and SHA-256, verifies original-container restart and temporary cleanup, loads the snapshot image and validates its writable-layer contents. The real Docker smoke test must run on a Docker host or in GitHub Actions; the authoring environment had no Docker Engine.

## Roadmap

- **0.1.0:** Docker inventory and basic security.
- **0.2.0:** Full single-container backup and portable archive.
- **0.3.0:** Restore engine, target preflight and approved conflict resolution for ports, names, IPs, networks and storage.
- **0.4.0:** Compose stack backup/restore.
- **0.5.0:** Scheduling, retention, storage destinations and encryption.
- **0.6.0:** Direct server-to-server migration.

## License

GPL-3.0. See [LICENSE](LICENSE).
