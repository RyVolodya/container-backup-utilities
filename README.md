# Container Backup Utilities (CBU)

**Backup. Restore. Migrate.**

Self-hosted Docker backup and recovery project. **v0.1.0 is the inventory foundation, not a backup utility yet.** It provides a web UI and authenticated read-only inventory of a local Docker Engine. Backup, restore and conflict detection are planned for later releases.

## Features in 0.1.0

- Dashboard: container states, image/network/volume counts, Docker Engine and host information.
- Containers: running and stopped containers, search, state filter, published ports, IPv4/IPv6, mounts, runtime settings, Compose project/service labels.
- Networks: drivers, IPAM subnets and gateways, IPv6, network attachments.
- Volumes: named/anonymous volume inventory, driver, mountpoint, and containers referencing the volume.
- Administrator sign-in, salted PBKDF2-SHA256 password hashes, SQLite-backed sessions, login throttling, password changes, CSRF checks, HTTP security headers.
- Responsive English web UI, light/dark theme, manual refresh.
- Docker Compose deployment in one application container. No separate database server.

## Requirements

- Linux host with Docker Engine and Docker Compose v2; a local Unix socket at `/var/run/docker.sock`.
- Network access to Docker Hub, npm and PyPI for the first image build.
- Python and Node.js are not required on the host when building through Docker.
- Intended for Ubuntu/Debian and Linux amd64/arm64; actual platform compatibility must be confirmed on the target host. Rootless Docker, Docker Desktop, remote Docker daemons and Swarm-wide inventory are not supported/tested in this release.

## Installation

Unzip the project and run:

```bash
cd container-backup-utilities
cp .env.example .env
chmod 600 .env
nano .env
```

Set `CBU_ADMIN_PASSWORD` to a unique password of at least 12 characters. For example, generate a random value using `openssl rand -hex 24`. Do not use the literal example as your password. Default username: `admin`.

Default `CBU_BIND_IP=127.0.0.1` keeps the service on the Docker host. If using a remote browser, the recommended initial access is an SSH tunnel from your workstation:

```bash
ssh -L 8090:127.0.0.1:8090 user@DOCKER_SERVER_IP
```

Alternatively, bind to a specific management interface IP in `.env`, or set `CBU_BIND_IP=0.0.0.0` only on a trusted isolated management network with appropriate firewall rules. Plain HTTP does not protect credentials or session cookies on untrusted networks. Use HTTPS for remote access.

Build and start:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f cbu
```

Open <http://127.0.0.1:8090> (local or tunnel), or the configured management IP/port. Sign in as `admin` using your chosen password. The default container name is `container-backup-utilities`.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `CBU_ADMIN_PASSWORD` | empty | Initial password; required for a new SQLite database (12–256 characters). |
| `CBU_BIND_IP` | `127.0.0.1` | Host address for the published web port. |
| `CBU_PORT` | `8090` | Host TCP port; internal port is always 8090. |
| `CBU_SECURE_COOKIE` | `false` | Set to `true` when serving the application over HTTPS only. |
| `TZ` | `Europe/Kyiv` | Container timezone environment; displayed dates use the browser's timezone. |

Once the database has been initialized, remove the value of `CBU_ADMIN_PASSWORD` from `.env` and recreate the application container to remove the bootstrap password from its current environment:

```bash
docker compose up -d --force-recreate
```

The stored admin password does not change when the bootstrap environment value changes. Use Settings to change the password; all existing sessions will be revoked. The application stores its own configuration in the `cbu_data` named volume. Do not remove that volume unless you intend to reset the application and its credentials.

## Security and scope

- The API implementation only uses Docker GET operations. The Docker socket is mounted with `:ro`, **but this does NOT enforce a read-only Docker API**: any compromised process with access to the socket can gain administrative control of the host. Do not expose CBU directly to the Internet. Use a protected management network, HTTPS and a strong password. Preserve the external `Host` header when reverse proxying and enable `CBU_SECURE_COOKIE=true` under HTTPS.
- Environment variable values, arbitrary label values, raw command arguments and volume driver options are not returned by the UI. Inventory still contains sensitive infrastructure metadata, including mount paths, IPs, names and selected Compose labels.
- Only one administrator account exists in 0.1.0. Operator roles and advanced audit logging are future work.
- No container stop/start, image export, filesystem copy, archive generation, backup/restore or network mutation is implemented. No volume contents are read. Dashboard counts come from a sequence of live API requests, not a single atomic snapshot.
- `Stopped` counts exited, created and dead containers; paused/restarting states are shown separately in the state list. Image count includes locally listed images. Network/volume usage reflects this local Docker daemon.
- The health endpoint checks the application process, not Docker connectivity. Docker failures return an explicit error in the inventory views.

## Local development and tests

Backend:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt pytest httpx
PYTHONPATH=backend pytest -q
```

Frontend:

```bash
cd frontend
npm install
npm run build
```

The GitHub Actions workflow runs backend tests, the TypeScript/Vite build, a Docker Compose build and an authenticated inventory smoke test against the runner's Docker Engine.

## Roadmap

- **0.1.0:** Docker inventory and basic security.
- **0.2.0:** Full container backup, image/writable layer, volumes, bind mounts and portable archive.
- **0.3.0:** Restore engine, target preflight checks and user-approved conflict resolution for ports, names, IPs, networks and storage.
- **0.4.0:** Compose stack backup/restore.
- **0.5.0:** Scheduling, retention, storage and encryption.
- **0.6.0:** Direct server-to-server migration.

## License

GPL-3.0. See [LICENSE](LICENSE).
