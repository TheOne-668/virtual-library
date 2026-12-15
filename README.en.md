[中文](README.md) | [English](README.en.md)

# Virtual Library — Virtual Media Library

**Rule:** The virtual library is a layer over the source library. Changing the virtual view (classification, playlist, mode) does not move or delete the underlying media files.

## In short: What it is

- **Virtual Library** is a layer on top of an existing Emby media library. It registers source media into a virtual catalogue, without copying or moving the underlying files.
- **The virtual library is the playback outlet.** Players and users browse and play from the virtual library, not from the raw source structure.
- **Sync is append-only.** New source items are added to the virtual library; items removed from the source are not auto-deleted from the virtual library.
- **Three modes, one source.** The same source library can be mapped into the virtual library in Mode 1, Mode 2, or Mode 3 — the mode only changes mapping/presentation, never the source files.

## System Rules, Illustrated

This section explains how the system is put together and the rules that govern sync, classification, playlists, the three modes, playback, users, and authorization.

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
| Source media library | The existing Emby library that holds the actual media. Virtual Library reads/registers from it; it never moves, copies, or deletes source files. |
| Registration & sync | Registers source items into the virtual library and keeps the virtual catalogue in sync (additions only — see below). |
| Classification & playlists | Virtual views over the registered items — categories and playlists organize entries without touching source files. |
| Three-mode mapping | Maps the source structure into the virtual structure, in one of three modes. |
| Playback outlet | The virtual library that players and users actually browse and play from. |
| Users & permissions | Who can view, manage, and administer the virtual library. |
| Authorization / trial | Controls how long full features remain available and under what authorization. |

### 2. Sync Is Append-Only (Additions Only)

```mermaid
flowchart LR
    A["New item added<br/>to source library"] -->|"sync"| B["Item registered<br/>in virtual library"]
    C["Item removed<br/>from source library"] -->|"sync does NOT<br/>auto-delete"| B
```

- **Additions sync automatically.** When a new item appears in the source library, sync registers it into the virtual library.
- **Removals do not auto-delete.** When an item is removed from the source library, sync does not delete the corresponding virtual entry.
- **Manual cleanup.** Stale virtual entries (whose source media no longer exists) must be reviewed and cleaned up manually.
- **Why:** This prevents accidental loss of the virtual catalogue if the source library is temporarily unavailable or partially rebuilt.

### 3. Classification and Playlists Are Virtual Views

```mermaid
flowchart TD
    A["Registered items<br/>(virtual catalogue)"] --> B["Categories"]
    A --> C["Playlists"]
    B --> D["Browsable virtual views"]
    C --> D
```

- Classification and playlists operate on the **virtual catalogue only**.
- Reorganizing categories or playlists never moves, copies, or deletes source media files.
- The same registered item can appear in multiple categories/playlists at once.

### 4. Three Modes — One Source, Three Mappings

| Mode | Source library | Mapping | Virtual library / playback outlet |
|---|---|---|---|
| Mode 1 | Existing Emby library | Registration mapping (Mode 1) | Virtual catalogue presented in Mode 1 layout |
| Mode 2 | Existing Emby library | Registration mapping (Mode 2) | Virtual catalogue presented in Mode 2 layout |
| Mode 3 | Existing Emby library | Registration mapping (Mode 3) | Virtual catalogue presented in Mode 3 layout |

**Rule:** The mode only changes how the source structure is mapped and presented in the virtual library. The underlying media is the same in all three modes; what changes is how it is mapped and presented.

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
