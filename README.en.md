[中文](README.md) | [English](README.en.md)

# Virtual Library — Virtual Media Library

Register your Emby libraries into a virtual film & TV library: three mounting modes (Regular / Full / Midnight), multi-user, smart playlists, one-command Docker install. Stores only IDs and metadata, never files; sync is append-only, and manual deletions leave a marker so items never come back.

Full-feature trial for 3 months, with a 30-day grace period; after expiry it downgrades to the basic edition (advanced features off, basic playback sync only, data never deleted or locked, restored on renewal).

## Install

```bash
docker pull ghcr.io/theone-668/virtual-library:latest
```

## Virtual Library Design Philosophy, Ultimate Experience & Rules, Illustrated

Site-wide three-state view (Regular / Full / Midnight) · 8 top-level forms + Hong Kong/Taiwan, decade and full-quality slices · Smart playlist recommendations & parameter engine · Independent rating center · 30-day cache with four-level self-healing

## 1. The Ideal End Result (The Ultimate Vision)

**VISION 01 · Assets That Live Forever**

### Sources and personal records, completely decoupled

This library holds 0 actual video files — only metadata, TMDB/IMDb/Douban IDs, local offline posters, 1–10 integer scores, pin/rewatch memory, watch history and custom playlists. Switch cloud drives, switch your self-hosted server, or watch an external server vanish and delete its library: your film & TV assets lose nothing and never have to be rebuilt.

**VISION 02 · Zero-Maintenance Smart Cinema**

### Fully automatic classification, flow and privacy isolation

Say goodbye to traditional manual Emby library building: pure-metadata auto-classification that grows dynamically with new titles; erotic/ethics content absolutely isolated into the "Midnight Theatre"; unwatched favorites go to "Watch Later"; finished titles file into the category libraries; 10-point masterpieces or titles marked for rewatch gather in the "Never Tire of Watching" hall of fame.

**VISION 03 · Native Player Mapping**

### Multi-end convergence, one-tap aggregated playback in Vidora

TheOne (New) provides full base coverage, external servers pull favorites in 1 second, Trakt syncs history and ratings, Douban/IMDb/AI import playlists; everything is mapped to Vidora over the standard Emby protocol, auto-generating smart scene collections, showing personal ratings and short reviews inline, and aggregating physical sources across servers for instant playback.

**VISION 04 · Absolute Control & Disaster Recovery**

### Customize, migrate and resurrect at will

Which libraries Vidora's home screen shows, in what order, and one-tap hiding of Midnight in the living room are all freely customizable; posters are cached offline on the NAS; a human-readable portable JSONL snapshot is generated daily, paired with a three-level tombstone anti-backflow system — even on a brand-new NAS, full resurrection takes 1 minute.

## 2. Diagram 1: Four Content Entrances → Core Brain → Vidora Mapping & Console Panorama

- ① Base library · TheOne (New)
- Full archiving: works / seasons & episodes / favorites / watched / playback resume points
- ② Other Emby servers (lightweight favorites sources)
- Ordinary username/password login · pulls only favorites into Watch Later in 1 second
- ③ Trakt full account source
- Individual watch events → timeline · per-episode / want-to-watch / 1–10 scores / playlists
- ④ Douban / IMDb / AI playlist entrance
- Douban profile RSS / Douban lists / IMDb / text / Muse + TMDB scraping
- Virtual Library Core Brain
- NAS Docker · port 18097 · append-only
- Multi-source dedup & merge + local offline posters
- TMDB ID > IMDb ID > Douban ID > title + year
- Smart auto-classification + absolute Midnight isolation
- Grows dynamically from metadata · erotic/ethics → Midnight Theatre
- 1–10 integer scores · pins · frequency · timeline
- Dual-axis slicing for Never Tire of Watching · Midnight-only pinned favorites
- Three-level tombstone anti-backflow + daily JSONL snapshot
- Records are never auto-deleted · downloadable, 1-minute resurrection
- Vidora player (primary consumption end)
- · Standard Emby mounting (your username)
- · Home library order/visibility freely customizable
- · Automatic scene collections + ratings & short reviews shown on detail pages
- · Cross-server playback aggregation by TMDB ID
- Web console (deep curation hub)
- · 7 category filters + 8 sort options + ascending/descending reversal
- · Dual-axis slicing for Never Tire of Watching / private Midnight zone
- · Watch history / batch curation / mapping configuration
- · Backup snapshot management & one-tap incremental restore

## 3. Diagram 2: Mode A Lifecycle + Dual-Track Isolation of "Never Tire of Watching" and "Midnight Theatre"

- Favorite from any entrance
- Vidora / external server / Trakt / Douban
- (unwatched state)
- Position 1: Watch Later
- A focused catch-up inbox
- Temporarily hidden from the regular category libraries
- Clear one, one fewer · no duplicate slots
- Finished / ≥90%
- Smart category libraries
- Chinese-language / Japanese & Korean / Western / Chinese animation…
- Automatically leaves "Watch Later" and is recorded in the timeline
- Per-library pinning 📌 & automatic rewatch counting
- Position 2: Never Tire of Watching
- Only 10-point masterpieces or titles marked "worth rewatching"
- Form × scenario dual-axis slicing · random pick
- Absolutely isolated from Midnight · auto-generated scene collections
- Tombstone recycle bin
- Only manual deletions enter · sync never brings them back
- One-tap restore supported
- Private isolation line · Midnight Theatre (erotic/ethics genres · 18/III/NC-17/R21 ratings · Midnight zone)
- · Home highlights, watch history and the Never Tire of Watching hall are isolated by default, never mixed into normal rewatch playlists
- · Midnight Theatre is a closed loop of its own: dedicated "pinned only 📌 / my high scores / frequently watched (≥2 times) / random pick", with repeat-viewing titles pinned to surface independently
- · "One-tap living-room mode" in Mapping Settings: instantly hides Midnight Theatre from the player home screen, data fully intact
- Never crosses libraries · open and close at will
- Can be hidden in Vidora or moved to the last position
- Internal pinning and watch frequency still apply

## 4. Diagram 3: How Every Web Feature Maps 1:1 into the Vidora Player

- 1. Mapping settings (visibility toggles + reordering + living-room mode)
- Customize which virtual libraries appear on the home screen and in what order
- 2. Score 10 / mark "worth rewatching" / add scenario tags
- Perfect with meals · AV test disc · stress-relief fun · emotional healing · masterpiece savoring · custom
- 3. Pin a title 📌 + write a one-line review + accumulate rewatch count
- Regular categories and Midnight Theatre each support pinning and frequency counting independently
- 4. Manual playlists / Douban / IMDb / Trakt / AI import
- With TMDB/IMDb IDs and local offline HD posters
- Vidora home library list (/emby/Users/{uid}/Views)
- Shown in exactly your configured order; hidden libraries never appear on the player home screen
- Independent "Never Tire of Watching" library + auto-generated smart scene BoxSets/playlists
- "My Playlists" holds custom playlists only; Never Tire of Watching / Favorites have their own sidebar entrances
- Pinned titles surface automatically + personal marks shown on detail pages
- Taglines show "★ My rating 10/10 · watched 3 times", and the overview opens with "[My short review]"
- "My Playlists" collection library + cross-server instant playback
- Matches physical sources on other Emby servers automatically by TMDB / IMDb ID; pick a source and play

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

**1. Pick precisely by Hong Kong/Taiwan / 90s / 4K or Dolby Vision**
Enter "Movies / TV Series / Animation" and combine region, decade, high-score and full-quality dropdowns in the top slice bar; when a combination clicks, tap "+ Save as smart playlist", tune further parameters like runtime/unwatched, and sync it to Vidora's "My Playlists" (custom only; ownership can also place it in other collections).

**2. Finished many titles, too lazy to score each on its detail page**
Tap **"Rating Center"** on the left → you land on the dual-column "rapid catch-up scoring"; one tap on a `1–10` button scores in 0.5 seconds and silently writes back to Trakt; switch to "My Rating Chart" to tap the 1–10 bars or see the "public low score but I love it" contrast list.

**3. In Midnight mode, view Midnight's Watch Later / history / ratings independently**
Switch to **"Midnight"** (or "Full") at the top of the sidebar; every module and count site-wide switches into the pure Midnight view in sync; refreshing the browser stays on the current page; press `Esc` to return to safe Regular mode in 0.1 seconds.

**4. Configure your preferred player home order and sub-playlists**
Tap **"Mapping Settings"** at the bottom left, hold `⋮⋮` and drag to reorder, set the player's 3 Midnight modes in one tap, and hide or delete individual "My Playlists" sub-playlists.

**5. Pick a few useful smart playlists from system recommendations**
Enter the "Custom Playlists" page and check each scenario's real-time hit count under "Smart Playlist Recommendation Templates" (playable high-score unwatched / 4K test / light bedtime viewing / Hong Kong & Taiwan classics…); enable in one tap or save after tweaking parameters.

**6. Troubleshoot works with no source anywhere, or manage multiple lines**
Enter the **"Missing-Source Center"** at the bottom left to watch no-source works and active source watching in one place; in the source pool under "Sync & Configuration" you can speed-test all servers in one tap, pin the fastest node, select which categories each server serves, and switch streaming proxy/302.

**7. The upstream Emby deletes its library and vanishes, or you move to a new NAS**
Permanent assets, offline posters, ratings, short reviews and smart playlists sit untouched on your local NAS; on a new NAS, download the latest zero-key JSONL full-state snapshot and resurrect completely, incrementally, in 1 minute.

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
