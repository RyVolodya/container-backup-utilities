# Changelog

## 0.1.0 — Inventory foundation

- Initial Docker Engine inventory via the local Unix socket.
- Dashboard, container details, networks and volumes.
- SQLite-backed administrator authentication, session revocation and password changes.
- English responsive interface with light/dark theme.
- Single-container Docker Compose deployment and GitHub Actions workflow.
- Backup and Restore sections are explicitly marked as not implemented.

### Verification status

- 9 backend tests passed locally (mock Docker inventory and a real Unix socket HTTP test server).
- TypeScript syntax/transpilation checks passed. Full dependency installation and Vite build were not completed in the authoring environment.
- Live Docker Engine and Docker image builds must be validated on the target host or in CI.
