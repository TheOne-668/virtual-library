[中文](README.md) | [English](README.en.md)

![Virtual Library architecture](docs/images/architecture.jpg)

## Virtual Library — Project Highlights

More than a virtual media library: an independent, persistent, extensible personal film & TV asset management system.

Virtual Library registers, aggregates, and manages titles scattered across different Emby servers and libraries. It never stores or moves media files; instead it keeps an independent ledger of your collection, so resource management is no longer tied to a single server or directory layout.

### Core highlights

1. **Storage/compute separation, zero extra media storage** — files stay with Emby; Virtual Library only records resource info and access entry points.
2. **Multi-library aggregation** — unify movies, series, and multiple versions across Emby servers into one view.
3. **Automatic classification** — re-organize your collection with built-in category rules.
4. **Independent assets, long-term retention** — favorites, categories, and records live outside Emby, with scheduled backups.
5. **Virtual management, untouched layout** — no directory restructuring, no file moving or duplication.
6. **Multi-version management** — one title can link resources from different servers, qualities, and editions.
7. **History retention** — records survive even when a source temporarily or permanently disappears.

### Product architecture

* **Vidora**: personal film & TV center — favorites, playlists, ratings, watch history, user experience.
* **Virtual Library**: virtual resource ledger — title identity, resource aggregation, multi-version management, asset retention.
* **Emby / MoviePilot / other sources**: resource ingestion layer.

### Core idea

**Files belong to Emby, resource assets belong to Virtual Library, personal viewing experience belongs to Vidora.**

---

Register your Emby libraries into a virtual film & TV library: only IDs and metadata are stored, never files; sync is append-only, and the result is mapped back over the standard Emby protocol to players such as Vidora / SenPlayer / Infuse. Features include multi-server aggregation, smart playlists, watch history, watchlist/watching queues, midnight-library isolation, MoviePilot subscription center, Trakt sync, multi-user roles, level-aware covers (landscape for top level, portrait for sub level), and a virtual Emby server dashboard. Current version: v2.4.75.

> Open source under GPL-3.0 (see [LICENSE](LICENSE)). All features available — no activation, no trial period, no feature downgrade.

![Virtual Library design philosophy, ultimate experience and rules, illustrated](docs/images/guide-overview.png)

## Quick start

Requires Docker with Docker Compose v2. Two options:

### Option 1: prebuilt image

```bash
git clone https://github.com/TheOne-668/virtual-library.git
cd virtual-library
./install.sh
```

`install.sh` generates `.env` (random database password and API token, mode 600) and starts three containers: `vl-db` (PostgreSQL), `vl-app` (admin UI + virtual Emby server), and `vl-worker` (scheduled sync and backups), using `ghcr.io/theone-668/virtual-library:latest`.

Or manually: copy `.env.example` to `.env`, fill in secrets, then `docker compose pull && docker compose up -d`.

### Option 2: build from source

```bash
git clone https://github.com/TheOne-668/virtual-library.git
cd virtual-library
./install.sh            # generates .env and starts the stack
docker compose up -d --build
```

`docker-compose.yml` declares both `image` and `build: ./backend` for `vl-app` / `vl-worker`: `pull` uses the prebuilt image, `--build` builds from local source (`backend/Dockerfile`, python:3.12-slim) under the same image name.

Then open `http://<host-ip>:18097` and follow the nine-step first-run wizard: deployment check → network proxy (optional) → base Emby (optional) → MoviePilot (optional) → TMDB API key (optional) → Trakt (optional) → library mapping → first sync → player mount addresses. Skipped items can be filled in later under "Sync & Config".

**Base library note**: the open-source edition ships no metadata snapshot and starts empty; connect your base Emby to build the library. An optional self-made initial snapshot can be placed at `backend/app/data/initial_snapshot.json.gz` (or pointed to by `VL_INITIAL_SNAPSHOT`); a missing file does not affect startup.

## Player mounts

Each mode is a separate Emby-compatible server address in your player:

| Mode | Address |
|---|---|
| Regular (midnight hidden) | `http://<host-ip>:18097/regular` |
| Full (includes midnight) | `http://<host-ip>:18097/full` |
| Midnight only | `http://<host-ip>:18097/midnight` |

Default username `owner` (changeable in the wizard); password empty by default for LAN use (set one in the wizard or settings).

**Security: do not expose this service directly to the public internet.** Use Tailscale / WireGuard or an authenticated reverse proxy. See [SECURITY.md](SECURITY.md).

## Configuration

- Port: `VL_PORT` in `.env` (default 18097).
- Data: `./data/db`, `./data/posters`, `./data/backups`.
- Sync interval (default 6h), MoviePilot subscription sync (default 60min), sorting, and midnight isolation are adjustable in the admin UI.
- Proxy: set HTTP/HTTPS proxy in settings for outbound TMDB / Trakt / poster traffic.
- Mount-guide hosts: `VL_MOUNT_LAN_HOST` / `VL_MOUNT_TAILSCALE_HOST` (host:port) or the admin UI; empty means "use current access address".

## Upgrade

Prebuilt image: `docker compose pull && docker compose up -d`.
From source: `git pull && docker compose up -d --build`.
Data lives in `./data` and survives upgrades; run a manual backup in the admin UI first.

## Backup & restore

- Automatic JSONL asset snapshots every 24h, keeping 3, in `./data/backups`.
- Restore from the admin UI backup card (append-only merge, never deletes existing titles).
- Full migration: stop containers, move the whole directory (including `.env` and `data/`), `docker compose up -d`.

## Development & tests

```bash
docker run --rm -v "$PWD:/src" -w /src/backend python:3.12-slim \
  sh -c "pip install -q -r requirements.txt && cd /src && PYTHONPATH=backend python -m pytest tests -q"
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## FAQ

- **Emby unreachable in wizard**: the address must be reachable from inside the container; same-host Emby: `http://host.docker.internal:8096`. API keys are created in Emby Dashboard → Advanced → API Keys.
- **Player cannot add server**: include the mode suffix (`/regular` etc.), match the wizard username, and open the port in your firewall.
- **No posters**: usually missing TMDB key or blocked outbound network; add key/proxy in settings and wait for the next enrichment round.
- **`.env` changes not applied**: recreate with `docker compose up -d`; never change the database password against an existing data volume.

## Third-party components

- Fonts: cover generation uses Noto CJK (SIL Open Font License 1.1), installed in the Docker image via Debian `fonts-noto-cjk`; no font files are vendored in this repository. For local development you may drop `NotoSansSC.ttf` into `backend/app/static/fonts/` (git-ignored).
- Python dependencies: see `backend/requirements.txt`, each under its own license.
- TMDB / Trakt / MoviePilot / Emby are third-party services; metadata and API use must follow their terms. This project is not affiliated with them.

## License

Copyright (C) TheOne and contributors.

Licensed under the GNU General Public License v3.0, see [LICENSE](LICENSE).
