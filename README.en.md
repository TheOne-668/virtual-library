[中文](README.md) | [English](README.en.md)

# Virtual Library — Virtual Media Library

Register your Emby libraries into a virtual film & TV library: three mounting modes (Regular / Full / Midnight), multi-user, smart playlists, one-command Docker install. Stores only IDs and metadata, never files; sync is append-only, and manual deletions leave a marker so items never come back.

Full-feature trial for 3 months, with a 30-day grace period; after expiry it downgrades to the basic edition (advanced features off, basic playback sync only, data never deleted or locked, restored on renewal).

## Install

```bash
docker pull ghcr.io/theone-668/virtual-library:latest
```

## Virtual Library Design Philosophy, Ultimate Experience & Rules, Illustrated

![Virtual Library design philosophy, ultimate experience and rules, illustrated](docs/images/guide-overview.png)

Site-wide three-state view (Regular / Full / Midnight) · 8 top-level forms + Hong Kong/Taiwan, decade and full-quality slices · Smart playlist recommendations & parameter engine · Independent rating center · 30-day cache with four-level self-healing

## 1. The Ideal End Result (The Ultimate Vision)

![1. The Ideal End Result (The Ultimate Vision): VISION 01-04](docs/images/guide-vision.png)

## 2. Diagram 1: Four Content Entrances → Core Brain → Vidora Mapping & Console Panorama

![Diagram 1: Four content entrances to core brain to Vidora mapping and console panorama](docs/images/guide-1.png)

## 3. Diagram 2: Mode A Lifecycle + Dual-Track Isolation of "Never Tire of Watching" and "Midnight Theatre"

![Diagram 2: Mode A lifecycle and dual-track isolation](docs/images/guide-2.png)

## 4. Diagram 3: How Every Web Feature Maps 1:1 into the Vidora Player

![Diagram 3: How every web feature maps 1:1 into the Vidora player](docs/images/guide-3.png)

## 5. Core Mechanisms & Design Rules Quick Reference

| Core module | Positioning & design logic | Key rules & effects |
| --- | --- | --- |
| Three-state global view | **Regular / Full / Midnight, unified site-wide** | A permanent three-state switcher at the top of the sidebar (synced with the library top bar, defaults to **Full mode**): **Full mode** includes everything, **Regular mode** shows regular content only, **Midnight mode** shows Midnight content only; it runs through the library, Watch Later, Watching, Subscription Center, playlists, watch history, Rating Center, Missing-Source Center and **Mapping Settings (each mode shows and applies only its corresponding main mapping and sub-playlist collections)**. Press `Esc` anytime to jump back to safe Regular mode in one tap. |
| Watch Later · Watching | **An action queue with dynamic ins and outs** | Works that are subscribed / favorited / Trakt want-to-watch / manually tracked and not yet started enter "Watch Later" automatically (hidden from regular libraries), with source availability identified by source-pool aggregation (exact TMDB ID match); once started they move to "Watching" (not hidden from regular libraries), and a series' next episode advances as **highest watched episode + 1**. **Two-stage favorites (Plan A)**: favorites always apply to the whole work (not a single episode); tapping the heart before watching is only a "want to watch" into Watch Later, and **the temporary want-to-watch heart clears automatically once truly finished**; tapping the heart again after finishing records a "true-love favorite", kept permanently and shown in Vidora's "My Favorites". |
| Rating Center · Never Tire of Watching | **An independent private review & hall-of-fame system** | The sidebar's independent "Rating Center" uses the **1–10 integer scale** 100% interoperable with Trakt (silent two-way write-back): personal profile, interactive 1–10 bar chart, same-band anchor references, dual-column "rapid catch-up scoring" and 5 ranked lists (including public-vs-personal contrast sorting). **10-point regular masterpieces** enter "Never Tire of Watching" automatically; scores 1–9 are decided by the rewatch switch. |
| Smart playlist workbench | **Recommendation templates + full-parameter rules engine** | The old hard-coded redundant collections are streamlined into 8 **scenario recommendation templates** with real-time hit counts and an 18-item **full-parameter visual editor** (category/region/custom year/quality/watch status/public rating/personal rating/runtime/sort/limit/live preview); freely toggle whether each maps into Vidora's "My Playlists" (custom only), set ownership so it also shows in other collections, with drag reordering and per-item visibility. |
| Midnight Theatre | **Dual-track isolation + two-tier quality grading** | Midnight Theatre auto-splits into **Artistic Erotica** (guarded against one-vote 10s; requires ≥100-vote high scores / "Erotic High Scores" / personal ≥8 / manual lock) and **Sensory Category III**, switchable in one tap on the detail page; the player supports 3 controls — "Regular + Midnight coexist / living-room hide Midnight / pure Midnight mode"; classic literary films stay in the regular movie library. |
| Fine-grained main mapping × dual-form arrangement | **Fine categories + flat/collection at will + playlist promotion** | Emby / Vidora main mapping defaults to **fine-grained main libraries** (Chinese-language movies / foreign movies / animated movies, domestic series / Japanese & Korean series / Western series, Chinese animation / Japanese animation, variety / documentary / concerts / children's / Midnight Theatre, with unclassified falling back to foreign movies / Western series / Japanese animation respectively, switchable back to the streamlined 8 categories in one tap); `Midnight Theatre` / `Subscription Center` / `Foreign Movies` / `Chinese-language Movies` support free switching between **"flat category ↔ playlist collection"** forms; the Mapping Settings page has a built-in multi-tab collection arranger to drag-adjust sub-playlist order and visibility across all playlist collections, "My Playlists" holds custom playlists only, custom playlists can set ownership to also show in other collections, and any playlist can be **promoted to a main mapping** in one tap to stand alone on the player home screen. |
| 8 top-level libraries × dynamic slices | **Streamlined structure + multi-dimensional instant discovery** | The Web sidebar and player home screen align 1:1 on **8 top-level forms** (Movies / TV Series / Animation / Variety / Documentary / Concerts / Children's / Midnight Theatre, 14 entrances in the player); inside a library, slice instantly by region (including **Hong Kong + Taiwan HK+TW**) × decade × high score × **full quality (4K/Dolby HDR/1080p/non-4K awaiting upgrade)** and save any slice as a smart playlist in one tap. |
| 30-day cache · four-level self-healing | **Multi-server aggregated playback with zero library-scan pressure** | On-demand cross-server aggregation results are stored key-free for 30 days (7 days when no source), going straight to the list layer after restart; supports **streaming proxy / 302 direct** dual modes and four-level failure self-healing (same-server line switch → cross-server instant switch → forced re-query → silent bad-line removal); same-title concurrency dedup locks + per-server anti-scan rate limiting + real device pass-through; paired with targeted "active source watching" and the **Missing-Source Center** (toggle between all-server missing sources / main-server suspected outage, manual one-tap MoviePilot subscription push with button state feedback: pushing / already subscribed in MP / push failed, tap to retry, auto-recovering after 30 seconds, plus a default-off auto-subscribe toggle with a per-run cap fuse). |
| Extreme performance engine | **SWR snapshots + zero-DB poster serving + site-wide parallelism** | HTTP GZip compression site-wide; the backend has built-in 60-second SWR read-only snapshots of works/history and a zero-deep-copy watch-queue cache (invalidated immediately by any write), with PostgreSQL indexes on high-frequency filter/sort columns; Web static posters hit local disk and are **served with zero DB queries** (7-day strong cache); the frontend eliminates serial waterfalls on first load and page switches, loading everything asynchronously in parallel with async image decoding. |
| Security & disaster recovery | **Three-layer decoupling + zero-key full-state snapshots** | The permanent asset layer is append-only; only manual deletions enter the tombstone recycle bin; posters persist offline locally + TMDB live fallback; daily portable JSONL snapshots cover works, playlist order, smart playlists, person favorites, mappings and non-key source configuration, with strictly 0 key leakage; passwordless intranet Emby mounting must never be forwarded to the public internet. |

## 6. Seven Everyday High-Frequency Scenarios · How to Use Them

![6. Seven Everyday High-Frequency Scenarios - How to Use Them](docs/images/guide-scenes.png)

### Why is "Watch Later" hidden, but "Never Tire of Watching" is not?

- **Watch Later = catch-up inbox**: unwatched titles are gathered at the top for processing, not mixed into the regular libraries; clear one, one fewer, staying tidy.
- **Never Tire of Watching = private hall-of-fame shortcut**: finished, archived gems stay in their original category (e.g. Western Movies) and are also one tap away at home-screen position 2 and in scene collections for revisiting.

### Mounting Info & Security Red Lines

- **Server addresses**: one per mode — Regular `http://<your-NAS-address>:18097/regular`, Full `http://<your-NAS-address>:18097/full`, Midnight `http://<your-NAS-address>:18097/midnight` (on LAN, replace the host with your local address); the old address `http://<your-NAS-address>:18097` keeps working and follows the mapping mode.
- **Login account**: username strictly validated as `your username` (case-insensitive; a wrong username returns 401), intranet password left blank, **never expose directly to the public internet**.
- **Append-only iron rule**: external unfavorites, deletions and server shutdowns never auto-delete the library; historical cold backups are never deleted at any time.

## Support & Community

- Support bot: [@VirtualLibrarySupport_bot](https://t.me/VirtualLibrarySupport_bot)
- Community group: https://t.me/+zPvwa6XpIU5mYTk1
