[中文](README.md) | [English](README.en.md)

# Virtual Library — Virtual Media Library

Virtual Library registers Emby media libraries as a virtual film library, giving you a clean, curated browsing experience with three mounting modes, multi-user support, and smart playlists — installed in one Docker command.

| | |
|---|---|
| **Docker image** | `ghcr.io/theone-668/virtual-library:latest` |
| **Telegram bot** | [@vl_668_bot](https://t.me/vl_668_bot) |
| **Telegram group** | [t.me/+hX2jJ9iDkwk2Yjdi](https://t.me/+hX2jJ9iDkwk2Yjdi) |

## Overview

Virtual Library lets you register your own Emby media libraries and present them to viewers as a **virtual film library** — an organized, browsable catalogue built on top of your real media. No files are moved or copied: the virtual library is a layer of organization over the libraries you already have.

- **Three mounting modes** — mount a whole library, a single folder, or a curated selection.
- **Multi-user** — multiple accounts, each with its own view of the library.
- **Smart playlists** — automatically curated collections that stay up to date.

## How it works

```mermaid
graph LR
    A["Your Emby libraries"] --> B["Register in Virtual Library"]
    B --> C{"Mounting mode"}
    C --> D["Whole library"]
    C --> E["Single folder"]
    C --> F["Curated selection"]
    D --> G["Virtual film library"]
    E --> G
    F --> G
    G --> H["Viewers browse & watch"]
```

```mermaid
graph TD
    A["Register an Emby library"] --> B["Choose a mounting mode"]
    B --> C["Add users"]
    C --> D["Create smart playlists"]
    D --> E["Library goes live for viewers"]
```

## Installation

```bash
docker run -d \
  --name virtual-library \
  -p 8080:8080 \
  -v vl-data:/data \
  ghcr.io/theone-668/virtual-library:latest
```

Then open the app in your browser, register your Emby libraries, and start building your virtual film library.

## System rules

- **Nothing is moved or copied.** The virtual library sits on top of your existing Emby libraries; your original files stay exactly where they are.
- **Mounting is selective.** Only the libraries, folders, or items you choose to mount appear in the virtual library.
- **Users see only their view.** Each user account sees the library as configured for them.
- **Playlists stay current.** Smart playlists update automatically as your libraries change.

---

*Virtual Library — your Emby libraries, organized as a virtual film library.*
