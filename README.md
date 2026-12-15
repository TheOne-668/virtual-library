# Virtual Library — Virtual Media Library

Virtual Library registers an existing Emby media library as a virtual film and TV library, so you can browse, classify, and share a clean virtual catalogue without reorganizing the underlying media files.

**In short:**

- **What it is:** A virtual media library layer built on top of an existing Emby library.
- **Core value:** Centralized registration, classification, playlists, and a tidy playback catalogue — the source media stays where it is.
- **Three modes:** Three mounting/mapping modes for different library structures and viewing habits (see "Three-Mode Mapping" below).
- **Multi-user:** Multi-user support with tiered permissions.
- **Trial:** Full-feature trial for 3 months.
- **Install:** `docker pull ghcr.io/theone-668/virtual-library:latest`
- **Support:** Telegram bot [@VirtualLibrarySupport_bot](https://t.me/VirtualLibrarySupport_bot)
- **Community:** [Telegram group](https://t.me/+zPvwa6XpIU5mYTk1)

---

## System Rules, Illustrated

This section explains how the system is put together and the rules that govern sync, classification, modes, playback, users, and authorization. It contains no private addresses, accounts, or keys.

### 1. Basic Composition

```mermaid
flowchart LR
    A["Source media library<br/>(existing Emby library)"] --> B["Virtual Library<br/>registration & sync"]
    B --> C["Classification & playlists<br/>(virtual views)"]
    B --> D["Three-mode mapping"]
    C --> E["Playback outlet<br/>(virtual library players browse)"]
    D --> E
    F["Users & permissions"] --> E
    G["Authorization / trial"] --> B
```

| Component | Role |
|---|---|
| Source media library | The existing Emby library that holds the actual media. Virtual Library reads/registers it; it does not replace it. |
| Registration & sync | Registers source items into the virtual library and keeps the virtual catalogue up to date. |
| Classification & playlists | Virtual views over the registered items — categories and playlists organize entries without copying media. |
| Three-mode mapping | Maps the source structure into the virtual structure, in one of three modes. |
| Playback outlet | The virtual library that players and users actually browse and play from. |
| Users & permissions | Who can view, manage, and administer the virtual library. |
| Authorization / trial | Controls how long full features remain available and under what authorization. |

**Rule:** The virtual library is a layer over the source library. Changing the virtual view (classification, playlist, mode) does not move or delete the underlying media files.

### 2. Sync Is Append-Only (Additions Only)

```mermaid
flowchart LR
    A["New item appears<br/>in source library"] -->|"sync adds it"| B["Virtual library<br/>gains the item"]
    C["Item removed<br/>from source library"] -->|"sync does NOT<br/>auto-delete"| B
```

- **Additions propagate:** When new media is added to the source library, sync registers it into the virtual library.
- **Sync never subtracts:** Sync does not automatically delete virtual entries just because a source item was removed. This append-only rule prevents accidental catalogue loss from a source-side mistake.
- **Stale entries:** Because of the rule above, an entry whose source media is gone may remain visible until it is cleaned up deliberately. Treat removals as a manual review step, not an automatic sync result.

### 3. Classification and Playlists

```mermaid
flowchart TD
    A["Registered virtual entries"] --> B["Category playlists"]
    A --> C["Curated / smart playlists"]
    B --> D["One shared catalogue,<br/>many virtual views"]
    C --> D
```

- Categories and playlists are **virtual views** over the same registered entries — organizing an item into a playlist does not copy or move the media.
- Classification keeps the playback catalogue browsable even when the source library is large or messy.
- The same entry can appear in a category view and in a playlist at the same time; membership in one view does not remove it from another.

### 4. Three-Mode Mapping

Each mode is a different mapping from the source library structure to the virtual library structure. The underlying media is the same in all three modes; what changes is how it is mapped and presented.

| Mode | Source library | Mapping | Virtual library / playback outlet |
|---|---|---|---|
| Mode 1 | Existing Emby library | Registration mapping (Mode 1) | Virtual catalogue presented in Mode 1 layout |
| Mode 2 | Existing Emby library | Registration mapping (Mode 2) | Virtual catalogue presented in Mode 2 layout |
| Mode 3 | Existing Emby library | Registration mapping (Mode 3) | Virtual catalogue presented in Mode 3 layout |

**Rule:** Choose the mode that matches your source structure and viewing habits. Switching modes changes the mapping/presentation, not the underlying media.

### 5. Playback Outlet

```mermaid
flowchart LR
    A["User browses<br/>virtual library"] --> B["Picks an entry<br/>(category / playlist)"] --> C["Playback resolves<br/>to the source item"] --> D["Plays"]
```

- Users browse and play from the **virtual** library — the playback outlet — not by navigating the raw source structure.
- Playback of a virtual entry resolves back to the corresponding source media item.
- If a virtual entry is stale (see "Sync Is Append-Only"), playback may fail until the entry is reviewed/cleaned up.

### 6. Multi-User and Permissions

- Virtual Library supports multiple users.
- Access is governed by a tiered permission system: different permission levels allow different operations (viewing, managing the catalogue, and administering the system).
- Each user sees and can use the playback outlet according to their permission level.

### 7. Authorization and Trial Rules

- **Trial:** Virtual Library offers a **full-feature trial for 3 months** — all features are available during the trial period.
- **After the trial:** Continued full use requires authorization. Contact support to arrange authorization before the trial ends.
- **Support:** [@VirtualLibrarySupport_bot](https://t.me/VirtualLibrarySupport_bot)
- **Community:** [Telegram group](https://t.me/+zPvwa6XpIU5mYTk1)

No authorization keys, accounts, or private addresses are published in this README.

---

## Install

```bash
docker pull ghcr.io/theone-668/virtual-library:latest
```

## Support and Community

- Support bot: [@VirtualLibrarySupport_bot](https://t.me/VirtualLibrarySupport_bot)
- Community group: https://t.me/+zPvwa6XpIU5mYTk1
