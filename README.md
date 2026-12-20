<p align="center">
  <img src="frontend/src/logo.svg" alt="Container Backup Utilities logo" width="112" />
</p>

<h1 align="center">Container Backup Utilities (CBU)</h1>

<p align="center"><strong>Backup. Restore. Migrate.</strong></p>

[![Latest release](https://img.shields.io/github/v/release/RyVolodya/container-backup-utilities?label=stable%20release&color=brightgreen)](https://github.com/RyVolodya/container-backup-utilities/releases/latest)
[![CI](https://github.com/RyVolodya/container-backup-utilities/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/RyVolodya/container-backup-utilities/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://github.com/RyVolodya/container-backup-utilities/pkgs/container/container-backup-utilities)
[![Platforms](https://img.shields.io/badge/platform-linux%2Famd64%20%7C%20linux%2Farm64-0078D4)](#requirements)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](#technology-stack)
[![React](https://img.shields.io/badge/React-TypeScript-61DAFB?logo=react&logoColor=black)](#technology-stack)

Container Backup Utilities is a free, open-source, self-hosted application for backing up, restoring and migrating Docker containers and deployed Docker Compose projects. It preserves container snapshots, persistent data and supported runtime configuration, making it easier to recover applications or move them to another Docker server.

CBU runs as a single Docker container and provides a web interface with backup automation, conflict-aware recovery, storage management and support for remote backup repositories.

[**Installation**](#installation) · [**Features**](#features) · [**Screenshots**](#screenshots) · [**Releases**](https://github.com/RyVolodya/container-backup-utilities/releases) · [**Issues**](https://github.com/RyVolodya/container-backup-utilities/issues)

## Table of contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Web interface](#web-interface)
- [Installation](#installation)
  - [Requirements](#requirements)
  - [Install from GitHub Container Registry](#install-from-github-container-registry)
  - [Build from source](#build-from-source)
  - [Troubleshooting installation](#troubleshooting-installation)
  - [First login](#first-login)
  - [Configuration](#configuration)
  - [Updating CBU](#updating-cbu)
- [Backup and restore](#backup-and-restore)
  - [Container backup](#container-backup)
  - [Container restore and migration](#container-restore-and-migration)
  - [Docker Compose project migration](#docker-compose-project-migration)
  - [Scheduled backups](#scheduled-backups)
- [Remote storage](#remote-storage)
- [Security and limitations](#security-and-limitations)
- [Technology stack](#technology-stack)
- [GitHub Actions and Docker packages](#github-actions-and-docker-packages)
- [License](#license)

## Features

| Feature | Description |
| --- | --- |
| **Container backup** | Capture the committed image snapshot, writable filesystem, named and anonymous volumes, regular bind-mounted data and Docker runtime metadata. |
| **Container restore** | Restore a container on the same or another Docker server, including supported environment variables, commands, restart policy, health checks, resources, ports, networks and mount configuration. |
| **Compose project backup** | Back up a deployed stack together with its member containers, shared storage and network configuration in one project archive. |
| **Cross-server migration** | Transfer a backup to another CBU installation via download/upload or a shared remote storage repository. |
| **Conflict detection** | Review name, image tag, host port, host IP, network, static IPv4/IPv6 and volume conflicts before recovery. Select alternative mappings instead of overwriting existing resources. |
| **Stack identity** | Preserve Compose project and service labels. Sequential restores from a matching source stack can reuse the same restored project network and shared volumes. |
| **Backup automation** | Daily or weekly schedules, time zones, manual execution, retention policies and run history. |
| **Remote storage** | SFTP, SMB 2/3, host-mounted NFS, AWS S3 and S3-compatible HTTPS storage. |
| **Integrity verification** | SHA-256 archive validation, image identity checks and verified uploads/downloads to remote repositories. |
| **Monitoring and notifications** | Backup and restore progress, storage capacity, low-space warnings and optional Telegram notifications for scheduled runs. |
| **Web interface** | Administrator authentication, Docker inventory, light and dark themes, and a responsive browser-based management interface. |

## Screenshots

### Dashboard

Overview of the local Docker Engine, including summary cards for containers, images, networks and volumes. Two donut charts show the distribution of container states and the total, used and free backup filesystem capacity alongside Docker host details.

The container-state chart counts each container once: running, stopped/created (including normal exit and graceful SIGTERM), error (dead, restarting, unhealthy or abnormal exit), or other/paused when present. The storage chart shows total filesystem capacity and available space; used/unavailable capacity includes other files and reserved space, while actual backup archive bytes are displayed separately.

[![Dashboard — dark theme](screenshots/dashboard.png)](screenshots/dashboard.png)

## Web interface

### Containers

Browse running and stopped containers. Review their images, status, stack membership, networks, ports and persistent storage, and start a backup from the container details.

### Networks

Inspect Docker networks, drivers, IPv4/IPv6 subnets, IPAM configuration and connected containers.

### Volumes

View Docker volumes, their drivers, mountpoints, attached containers and associated stacks.

### Backups

Choose **Single container (.cbu)** or **Project / Docker Compose (.cbp)** to create a backup. Container backups offer consistent or live mode; projects use coordinated consistent mode. Review shared resources, progress, warnings and download or delete archive records in one history.

### Restore

Import either archive type from a file or a local backup, review the automatically selected container or project configuration, resolve conflicts and track all restore operations in a single history. Filter by archive type. Delete finished restore history entries without deleting the restored containers, networks or volumes.

### Schedules

Create daily or weekly backups for containers and projects, configure retention and notification options, run a schedule immediately and review or delete finished run history entries without removing the backup archives.

### Storage

Monitor local backup storage and configure SFTP, SMB, NFS or S3 repositories. Test connections, review remote transfer progress, copy completed backups, browse remote archives and import them for restore. Remove completed or failed remote copy/import history independently of the archives.

### Settings

Manage the administrator account, change the password and configure the interface theme.

### About

View the application version, technology information and project details.

## Installation

### Requirements

- Linux server running rootful Docker Engine and Docker Compose v2.
- A local Docker Unix socket at `/var/run/docker.sock`.
- AMD64 or ARM64 processor.
- Sufficient free storage for archives, temporary staging and restored images/volumes.
- Network access to the container registry and any configured remote storage repositories.

The classic Docker image store and containerd-backed image store are supported. Rootless Docker, Docker Desktop, Swarm, remote Docker APIs and cross-architecture restore are not validated.

### Install from GitHub Container Registry

**Recommended: download only two files from the repository root.** No Git clone or local image build is required.

**1. Download the configuration files**

```bash
mkdir -p container-backup-utilities
cd container-backup-utilities

curl -fsSL https://raw.githubusercontent.com/RyVolodya/container-backup-utilities/main/compose.yaml -o compose.yaml
curl -fsSL https://raw.githubusercontent.com/RyVolodya/container-backup-utilities/main/.env.example -o .env.example
```

**2. Automatically configure the prebuilt GHCR image**

```bash
sed -i '/^    build: \.$/d; s|^    image:.*|    image: ghcr.io/ryvolodya/container-backup-utilities:latest|' compose.yaml
```

This removes the local build directive and selects the published Docker image. No manual editing of the Compose file is necessary.

| Image tag | Channel |
| --- | --- |
| `latest` | Latest published stable release (recommended) |
| `v1.0.4` | Pinned stable release |
| `pre-release` | Testing channel |

To pin a version or use the testing channel, replace `latest` in the command above with the desired tag.

**3. Configure your password**

```bash
test -f .env || cp .env.example .env
chmod 600 .env
nano .env
```

Set `CBU_ADMIN_PASSWORD` to your own strong, unique password (12–256 characters). The password is required on first startup.

```dotenv
CBU_ADMIN_PASSWORD=
CBU_BIND_IP=0.0.0.0
CBU_PORT=8090
TZ=Europe/Kyiv
```

Fill in the empty password before starting CBU. The default template binds to all IPv4 interfaces. Restrict access to a trusted management network with a firewall, or set `CBU_BIND_IP=127.0.0.1` for local-only access. Existing `.env` files are preserved.

**4. Start CBU**

```bash
docker compose pull
docker compose up -d
docker compose ps
```

Open `http://DOCKER_SERVER_IP:8090` and log in as `admin`.

To view startup logs:

```bash
docker compose logs -f cbu
```

### Build from source

If you prefer to compile CBU locally, use a sparse Git checkout to obtain the backend, frontend and root project files. The `docs/`, `.github/`, `tests/` and screenshots directories are not needed for a production build and are excluded from the working tree.

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/RyVolodya/container-backup-utilities.git
cd container-backup-utilities
git sparse-checkout set backend frontend
cp .env.example .env
chmod 600 .env
nano .env
```

Set your administrator password and management bind address as described above. This method uses the original source-build `compose.yaml` in the repository root.

```bash
docker compose up -d --build
docker compose ps
```

### Troubleshooting installation

**Pull access denied for container-backup-utilities**

This message means Docker is trying to pull the unqualified local image name from Docker Hub; it is not a Linux directory permission error.

Check the image reference:

```bash
docker compose config --images
```

- **Source installation:** the root Compose file has a local image name and a build configuration. Do not run `docker compose pull` for that application image. Instead run `docker compose up -d --build` to build and start CBU.
- **Prebuilt installation:** follow the two-file installation above. Repeat the `sed` command if the Compose file still references the local image. The image reference must be `ghcr.io/ryvolodya/container-backup-utilities:latest` (or your selected version tag). Then run `docker compose pull` followed by `docker compose up -d`.

If the correct GHCR reference is rejected, check the package visibility, selected tag and registry access. A public package does not require a Docker login.

**Installation directory permissions**

The installation directory must be accessible to the account running the commands. Check the directory owner and file permissions:

```bash
id
ls -ld .
ls -l compose.yaml .env
```

If the current account owns the installation directory and files but its permissions are incorrect, restore access for that owner only:

```bash
chmod u+rwx .
chmod u+rw compose.yaml
chmod 600 .env
```

If another user owns the directory, perform the installation as the intended owner or ask the system administrator to correct ownership of the installation directory and configuration files. Do not recursively change permissions on Docker volumes or restored application data, and do not use `chmod 777`. The `.env` file may contain a sensitive administrator password.

Running the installation as `root` normally requires no additional folder permission changes. Directory permissions do not grant access to a container registry.

### First login

Open the web interface at:

```text
http://DOCKER_SERVER_IP:8090
```

- **Username:** `admin`
- **Password:** the value configured in `CBU_ADMIN_PASSWORD` during initial setup.

If using a different `CBU_PORT`, open that port instead. For local-only access, connect through an SSH tunnel:

```bash
ssh -L 8090:127.0.0.1:8090 user@DOCKER_SERVER_IP
```

Then open `http://127.0.0.1:8090` in your browser. The initial password is not reapplied on subsequent starts once the authentication database exists. Change it through Settings.

### Configuration

| Environment variable | Example/default | Purpose |
| --- | --- | --- |
| `CBU_ADMIN_PASSWORD` | Empty in template | Required unique admin password for first startup |
| `CBU_BIND_IP` | `0.0.0.0` in template | Web interface bind address; Compose falls back to `127.0.0.1` if unset |
| `CBU_PORT` | `8090` | Published web interface port |
| `CBU_SECURE_COOKIE` | `false` | Set `true` only when accessing CBU through HTTPS |
| `TZ` | `Europe/Kyiv` | Container time zone |
| `CBU_SELF_CONTAINER` | `container-backup-utilities` | CBU container name, used for safety checks |
| `CBU_RESTORED_BIND_HOST_DIR` | `/var/lib/container-backup-utilities/restored-binds` | Host directory for restored bind-mount data |
| `CBU_REMOTE_MOUNTS_DIR` | `/var/lib/container-backup-utilities/remote-storage` | Host directory containing mounted NFS exports |

The `cbu_data` Docker volume persists the account, backup archives, restore history, schedules and storage profiles. Restored bind data is stored separately on the host. Protect both locations and do not commit your real `.env` file to Git.

### Updating CBU

For installations using the published image:

```bash
docker compose pull
docker compose up -d
```

For source installations:

```bash
git pull
docker compose up -d --build
```

If using a pinned image tag, set the new version in the Compose `image:` line before pulling. Keep your existing `.env`, Compose project name and data volume. Never use `docker compose down -v` as part of an upgrade. Wait for active backup or restore operations to complete.

## Backup and restore

CBU uses portable, gzip-compressed backup archives:

| Format | Contents |
| --- | --- |
| `.cbu` | A single container snapshot, configuration and supported mounted data |
| `.cbp` | A deployed Compose project with its container archives and shared-resource metadata |

### Container backup

1. Open **Backups** and select a container.
2. Review the preflight information and select a backup mode.
3. Confirm the operation. Optionally choose a remote storage destination.
4. Wait for completion and download or retain the verified archive.

| Mode | Behavior |
| --- | --- |
| **Consistent** | Gracefully stops a running container, captures its snapshot and mounted data, and restarts it. A previously stopped source remains stopped. |
| **Live** | Captures a running container without a full application shutdown. Mounted data may change during capture, so this mode is not application-consistent. |

Use consistent backups for critical applications and plan a maintenance window. Keep application-native backups for databases as additional protection.

### Container restore and migration

1. Install CBU on the destination Docker server.
2. Download the source archive and upload it under **Restore**, select a completed local backup or import one from **Storage**.
3. Select **Prepare restore** and review the proposed container configuration.
4. Resolve conflicting container/image names, host ports, host IPs, networks, static addresses, volume names or external bind paths. Select alternative values as needed.
5. Recheck the configuration, confirm the trusted archive and start the restore.
6. Review the restored container, its actual ports and IPs, application logs and health status.

Existing unrelated containers and volumes are not overwritten. The target image is the verified customized snapshot, including the saved writable layer. Its original image tag can be retained when available. Pulling a registry image with that tag later may replace the reference.

### Docker Compose project migration

In **Backups**, choose **Project / Docker Compose (.cbp)** for applications consisting of multiple containers. In **Restore**, select or import a .cbp archive to configure all project members.

- **Project backup (Backups):** select the deployed stack, review its members and shared resources, confirm coordinated downtime and create a `.cbp` archive.
- **Project restore (Restore):** import the project archive on the destination, review the proposed stack name, shared networks and volumes, individual service settings and dependency order. Resolve conflicts and restore.
- **Incremental restore:** individual archives from the same source stack can join the matching CBU-restored stack, retaining previously mapped shared networks and volumes where compatible.

**Shared PID namespaces (since v1.0.1):** complete project backups support services using `pid: "service:collector"` or `container:<id/name>` to join a private PID namespace owned by another member of the same project (for example Simple NetFlow Server). CBU stops users before the owner, sends SIGCONT to a running owner before graceful shutdown (in case a service has suspended it), and restarts the owner before users. On restore the saved reference is mapped to the newly created owner container ID, even when names change. A running user requires a running owner. External live PID users, missing/ambiguous targets, self-references, chained PID sharing, host PID targets, and dependency cycles are blocked. Network/IPC sharing, legacy links and VolumesFrom remain unsupported. Use a full Project backup, not separate container archives, for this configuration.

CBU migrates the deployed runtime configuration, not the original Compose source tree. Keep the original Compose YAML, build context, unmounted environment files and external resources separately. Restored containers preserve Compose identity labels and may appear in Portainer as an external stack; CBU does not create a Portainer-managed stack or reconstruct its original YAML.

### History cleanup

- **Backup history:** the Delete action explicitly removes the local backup archive and its record (remote copies are unchanged). Running backups, active downloads/transfers and unresolved recoveries are protected.
- **Restore, scheduled backup, remote copy and remote import histories:** use Delete history and confirm. This removes the entry from the visible history, without deleting restored Docker resources, archive files, verified imports or schedules. Internal restore provenance and backup/retention records are retained where necessary. Active operations and pending scheduled notifications cannot be removed.

### Scheduled backups

1. Open **Schedules → New schedule**.
2. Select a container or Compose project, daily or weekly frequency, time and time zone.
3. Set backup retention and optionally select local plus remote storage.
4. Enable the schedule or choose **Run now** for immediate execution.

Scheduled operations use consistent backup mode. Retention removes only eligible older backups created by the same schedule after a successful run; manually created backups are protected. Set the keep count to `0` to keep all backups. The scheduler operates while CBU is running.

For Telegram notifications, configure a bot token and the destination chat ID, enable notifications and use **Send test**.

## Remote storage

Configure and test backup repositories in **Storage → Add storage**.

| Protocol | Connection settings |
| --- | --- |
| **SFTP** | Host, port (default 22), username, password or SSH private key with optional passphrase, absolute remote folder and verified host-key fingerprint |
| **SMB 2/3** | Host, port (default 445), share name, optional relative folder, credentials, dialect, signing and encryption options |
| **NFS** | Existing NFS export mounted on the Docker host below the configured remote mounts directory |
| **S3** | Bucket, region, credentials, optional session token, object prefix and HTTPS endpoint for S3-compatible storage |

For SFTP, the server host-key fingerprint verifies the server's identity; it is separate from the user's private key. Compare a discovered fingerprint against a trusted value before saving it. For SMB, keep signing and encryption enabled where supported; SMB1 and guest authentication are not supported.

For a share such as `//192.168.0.1/backup/`, enter the host `192.168.0.1`, share `backup`, and leave the folder empty to use the share root. If needed, select a compatible SMB dialect and review the negotiated connection parameters.

### NFS host mount example

On Debian or Ubuntu, adjust the server and export path for your environment:

```bash
sudo apt install nfs-common
sudo mkdir -p /var/lib/container-backup-utilities/remote-storage/nas
sudo mount -t nfs -o vers=4.1 192.168.0.10:/exports/cbu /var/lib/container-backup-utilities/remote-storage/nas
findmnt /var/lib/container-backup-utilities/remote-storage/nas
```

Mount the export before starting or recreating CBU. Configure folder `nas` in the NFS storage profile and test the connection. For permanent operation, configure a persistent host mount with appropriate network ordering and permissions. CBU does not mount NFS itself or write into an unmounted local fallback directory.

### Remote backup and recovery

- Select **Local + [storage]** for a manual or scheduled backup, or copy an existing completed backup from Storage.
- CBU first creates a local archive, transfers it in the background and verifies remote size and SHA-256.
- Connect another CBU installation to the same repository, browse verified archives and select **Import for restore**.
- Complete the import and restore using the normal container or project workflow.

Local staging space is still required; remote-only streaming is not supported in v1.0.4. A failed transfer retains the local archive. S3-compatible custom endpoints require HTTPS and certificate verification. CBU uses shared storage repositories rather than direct centralized management between CBU servers.

## Security and limitations

> **Important:** CBU accesses the Docker socket, which grants administrative control of the Docker host even when mounted read-only. Keep the web interface on a trusted management network, use strong credentials and prefer HTTPS.

- Archives include runtime environment values, application data and potentially sensitive secrets. They are not encrypted by CBU. Protect local storage, remote repositories, CBU profile credentials and transfer connections.
- System and device mounts (for example `/proc`, `/sys`, `/dev` or the Docker socket) are recorded as external references, not copied as regular data. Destination hosts must provide compatible resources.
- Running process memory, whole-host state, original Compose source files and independent external services are not backed up.
- A consistent backup cannot guarantee consistency against external host writers or distributed applications. Backup of CBU itself and certain unsupported Docker mount/network/namespace configurations is blocked.
- Port and static IP checks cannot reserve resources against concurrent changes or detect every conflict on a physical network. Review external network settings before restoring.
- Portainer labels are preserved where appropriate, but Portainer-managed stack definitions are not created.
- Only import trusted archives. SHA-256 detects corruption but is not proof of origin.

Test recovery before depending on a backup in production. Keep verified off-host copies and retain independent application-level backups of critical databases.

## Technology stack

| Component | Technology |
| --- | --- |
| Frontend | React, TypeScript and Vite |
| Backend | Python 3.12, FastAPI and Uvicorn |
| Configuration and jobs | SQLite and persistent files |
| Container engine | Local Docker Engine API |
| Deployment | Docker Compose, single CBU container |
| Repository protocols | SFTP, SMB 2/3, NFS and S3 |

## GitHub Actions and Docker packages

- [CI](https://github.com/RyVolodya/container-backup-utilities/actions/workflows/ci.yml) runs backend tests, frontend builds and Docker end-to-end smoke tests for container backups/restores, Compose projects (including shared PID namespaces), incremental stack recovery and scheduled backups on both classic and containerd image stores.
- [Releases](https://github.com/RyVolodya/container-backup-utilities/releases) contain stable and pre-release versions.
- [Docker packages](https://github.com/RyVolodya/container-backup-utilities/pkgs/container/container-backup-utilities) are published to GHCR by the release workflow after CI succeeds for Linux AMD64 and ARM64. Stable releases receive their version tag and `latest`; pre-releases receive their version tag and `pre-release`.
- See [CHANGELOG.md](CHANGELOG.md) for release history.

## License

Container Backup Utilities is released under the GNU General Public License v3.0. See [LICENSE](LICENSE) for full terms.
