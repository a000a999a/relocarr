# relocarr — project plan

> Status: **planning, no code yet.**
> Tagline: *hands finished Radarr and Sonarr imports over to your NAS or custom layout, then
> cleans up the download client.*
> A small self-hosted service that takes over the *last step* of a Radarr / Sonarr import:
> it moves finished, already-renamed files from a local staging folder to a remote or
> differently-laid-out media location, then cleans up after itself.

---

## 1. Problem

Radarr and Sonarr are opinionated about where files end up:

* Radarr **always** creates one folder per movie (`<root>/<Movie Folder>/<file>`). The
  *Movie Folder Format* setting cannot be empty, and there is no "flat" mode. This has been
  requested for years ([Radarr #153](https://github.com/Radarr/Radarr/issues/153),
  [#436](https://github.com/Radarr/Radarr/issues/436),
  [#826](https://github.com/Radarr/Radarr/issues/826),
  [#6191](https://github.com/Radarr/Radarr/issues/6191)) and the Servarr FAQ says a flat
  layout is unlikely ever to be supported.
* Sonarr always writes `<Series>/<Season NN>/<file>`; users with an existing library that is
  laid out differently (no season folders, one folder per show, …) have the same problem.
* Both apps import **synchronously into the final location**. When that location is a network
  share (SMB/NFS) that is sometimes offline, imports fail with "root folder not found" or hang
  on free-space checks, and torrents sit around until someone notices.
* Nothing coordinates the download client, the *arr app and the destination: a torrent keeps
  seeding while its file is copied, and cleanup of the torrent and the leftover files is a
  separate, manual (or racy) affair.

No existing project solves this. Related tools
([radarr-folder-organizer](https://github.com/rubasace/radarr-folder-organizer), archived, and
similar scripts) sort movies *into* folders; none take them *out*, and none handle the download
client or an offline destination.

## 2. Goals and non-goals

**Goals**

1. Radarr and Sonarr never touch the final destination. They import into a **local staging
   root folder** and keep doing what they are good at: search, grab, rename, quality decisions.
2. relocarr copies each imported file to the destination using a **configurable layout**
   (flat for movies; the *arr's own `<Series>/<Season N>/` layout for TV), safely and
   verifiably.
3. The download client is **stopped as soon as the download completes**, before anything is
   renamed, copied or deleted, and the torrent and its data are removed once the copy is
   verified.
4. If the destination is offline, nothing is lost or failed: jobs wait and retry.
5. A **web UI** to configure everything, with the download client list fetched from the
   *arr app, and a **preflight page** that checks the *arr configuration so that only one
   automation is moving files.
6. Works with **Radarr and Sonarr** (any number of instances of each) and is designed so other
   *arr apps and download clients can be added by adapter.

**Non-goals (v0.x)**

* Not a downloader, indexer manager or renamer. Radarr/Sonarr rename; we never rename.
* Not a media-server replacement. We only notify (Plex first) after publishing.
* No transcoding, no metadata scraping.
* No support for keeping the movie/episode tracked as "has file" in Radarr/Sonarr (see §11).

## 3. Architecture overview

```
 Download client                *arr app                       relocarr                      Destination
 (Transmission, …)            (Radarr / Sonarr)                                                (SMB / NFS / disk)
        │                            │                              │                               │
  1.    │ torrent completes          │                              │                               │
        │◄────── poll (every ~15 s) ─┼──────────────────────────────┤ 1. detect complete + STOP     │
        │                            │                              │    (only torrents in the      │
        │                            │                              │     *arr queue)               │
  2.    │                            │ import into local STAGING    │                               │
        │                            │ (hardlink + rename)          │                               │
  3.    │                            │ ── webhook "Download" ─────► │ 2. job created / matched      │
  4.    │                            │                              │ 3. copy → .part → verify ────►│ final file
        │                            │                              │    → atomic rename            │
  5.    │                            │ ◄── DELETE file, unmonitor ──┤ 4. reconcile *arr             │
  6.    │ ◄── remove torrent + data ─┼──────────────────────────────┤ 5. cleanup client + staging   │
        │                            │                              │ 6. notify Plex (optional)     │
```

Components:

| Component | Responsibility |
|---|---|
| **Webhook receiver** | Accepts the *arr "Download" (import/upgrade) events, authenticated by a shared secret header. |
| **Client watcher** | Polls each configured download client, finds finished torrents that belong to the *arr queue, stops them. |
| **Job worker** | Persistent state machine (SQLite) that copies, verifies, publishes, reconciles and cleans. |
| **Arr adapters** | `radarr` / `sonarr`: payload parsing, API calls (root folders, download clients, queue, delete file, unmonitor), preflight checks. |
| **Client adapters** | `transmission` first; `is_complete`, `stop`, `remove(delete_data)`, `list`. |
| **Web UI + API** | Setup, preflight, jobs. Server-rendered, no JS build step. |

## 4. Key design decisions

1. **Local staging root folder.** The only way to stop Radarr creating folders on the
   destination is for it to never write there. Staging lives on the same mount as the
   download folder, so the import is an instant hardlink.
2. **Webhook, not a custom script.** Radarr and Sonarr both expose a built-in *Webhook*
   connection with the same event set as custom scripts. No script mounted into the *arr
   container, no long-running script blocking the *arr, and the payload carries the file path,
   client name and torrent hash.
3. **Two-phase per download: seal first, act later.** The client watcher stops the torrent the
   moment it completes (phase A). The copy only starts once the *arr has imported and renamed
   the file (phase B, the webhook). Waiting for the rename is therefore automatic.
4. **Copy, verify, publish, then delete.** Staging → destination is always a copy plus delete
   (different filesystems), so the only question is ordering: copy to a hidden temp name,
   verify, atomically rename to the final name, and only then delete anything.
5. **Delete through the *arr API**, not `unlink`, so the *arr's database stays consistent,
   then unmonitor so it does not re-download. Torrent removal uses the client's own API
   (`remove` with delete-data), not file deletion.
6. **Only touch what the *arr tracks.** The client watcher acts only on torrents whose hash
   appears in the *arr queue. Other torrents on the same client are never stopped or removed.
7. **Adapters from day one.** Download clients and *arr apps sit behind small interfaces so
   qBittorrent, Deluge, SABnzbd, Lidarr, … can be contributed without redesign.

## 5. Job lifecycle

One job per imported media file. A download (`downloadId`) can produce several jobs (season
pack, multi-movie torrent).

| State | Entered when | Action |
|---|---|---|
| `SEALED` | Torrent seen complete | Stop torrent; re-read and confirm it is stopped. Recorded per `downloadId`, before any job exists. |
| `IMPORTED` | Webhook received | Resolve final target path via the layout (§7); create the job. |
| `COPYING` | Target healthy | Copy to `.<name>.part` next to the final name, plus sidecar files (e.g. `.srt`). |
| `VERIFIED` | Copy finished | Compare size (default) or checksum (optional). |
| `PUBLISHED` | Verified | Atomic rename `.part` → final name. Notify media server. |
| `RECONCILED` | Published | `DELETE` file via *arr API (removes the staging file), unmonitor movie / episodes. |
| `CLEANED` | Reconciled **and** removal gate open | Remove torrent + data from the client; prune empty staging folders. |
| `DONE` | Cleaned | Terminal. |
| `NEEDS_ATTENTION` | Unrecoverable / ambiguous | Nothing further is deleted. Shown in the UI. |

**Torrent removal gate** (season packs and partial imports): remove the torrent only when
(a) every job for that `downloadId` is at least `RECONCILED`, **and** (b) the *arr queue entry
for that `downloadId` is `imported` or gone (not `importPending`, `importBlocked`,
`importFailed`), **and** (c) a short settle window has passed with no new webhook for it. If
the gate does not open within a timeout, the torrent stays stopped (never deleted) and the job
is flagged.

**Restart safety:** every transition is persisted before it is acted on and every step is
idempotent (`.part` files are recreated, deletes tolerate "already gone"). A crash mid-copy
resumes from `COPYING`.

## 6. Radarr vs Sonarr differences

| | Radarr | Sonarr |
|---|---|---|
| Webhook event used | `Download` (import; upgrades are `isUpgrade`) | `Download` |
| Identifies media | `movie{id,title,year,tmdbId,folderPath}` | `series{id,title,path,tvdbId}`, `episodes[]` |
| File info | `movieFile{id,relativePath,path}` | `episodeFile` / `episodeFiles[]` (shape to be confirmed by capture) |
| Files per download | Normally 1 | Many (season packs, multi-episode files) → refcount in the removal gate |
| API: delete file | `DELETE /api/v3/moviefile/{id}` | `DELETE /api/v3/episodefile/{id}` |
| API: unmonitor | `PUT /api/v3/movie/editor` `{movieIds, monitored:false}` | `PUT /api/v3/episode/monitor` `{episodeIds, monitored:false}` — **episodes only; the series stays monitored so future episodes still download** |
| Native layout | `<Movie Folder>/<file>` | `<Series>/<Season NN>/<file>` |
| Layout | `flat` (default); `preserve` also allowed | **`preserve`, fixed** — series folder **and** season subfolders are required (see §7) |
| Root folder in the *arr | `<staging>/movies` | `<staging>/tv` |

Everything else (staging, verify, publish, cleanup) is shared code behind an `ArrApp` interface.

## 7. Layouts

The layout maps an imported file to its path under the destination root.

| Mode | Result | Used by |
|---|---|---|
| `flat` | `<target>/<file>` | Radarr (default) |
| `preserve` | `<target>/<path relative to the *arr root folder>`, e.g. `<Series>/<Season N>/<file>` | Sonarr (**fixed, not user-selectable**); optional for Radarr |

A `series-folder` mode (`<Series>/<file>`, no season folder) was considered and **dropped**:
TV on the destination always needs the series folder and the season subfolders.

Rules: the filename is always exactly what the *arr produced (its naming format is the single
source of truth). **relocarr never builds folder names itself**: for `preserve` it copies the
path the *arr produced, relative to the *arr's root folder, so series and season folder names
come from Sonarr's *Series Folder Format* and *Season Folder Format*. Folders are created only
as the layout requires. Every computed path is checked to stay inside the target root.

**Folder-name mismatches with an existing library.** Because folder names come from Sonarr,
they must line up with what already exists on the destination, or relocarr will create a
second folder next to the old one:

* *Season folder format.* Sonarr's default is `Season {season}` (`Season 1`). If the
  destination uses `Season 01` (or anything else), align Sonarr's format **before the first
  import**.
* *Series folder name.* Sonarr's default is `{Series Title}`. An existing folder named
  differently (e.g. `Example.Show.2019`) would gain a new sibling `Example Show/`. Add such shows to
  Sonarr with a **series path under the staging root whose folder name is identical to the
  existing destination folder** (`<staging>/tv/Example.Show.2019`). Do **not** point the series at
  the destination itself, or Sonarr would import there directly and bypass relocarr. New
  episodes then copy into the existing folder.
* *Existing shows that have no season folders* keep their old episodes in the show root; new
  episodes land in `Season N/` beside them. The result is a mixed folder (media-server
  behaviour not yet verified).

From v0.2 the preflight page compares Sonarr's series folder names with the folders already on
the destination and warns about collisions and near-matches before anything is copied.

**Conflicts** (target already exists), per app: `replace` (publish the new file, then delete
the old one, after verification), `skip`, or `keep_both` (suffix). Default: `skip` with the job
flagged, so nothing is overwritten silently.

**Sidecars:** files in the same staging folder that share the media file's stem and have a
configured extension (default `srt`) are copied with it, and get the same layout treatment.

## 8. Download client adapters

Interface (Python `Protocol`): `list_torrents()`, `is_complete(id)`, `stop(id)`,
`get_status(id)`, `remove(id, delete_data)`.

* **v0.1: Transmission** (RPC, session-id handshake, optional basic auth).
* **Later:** qBittorrent, Deluge, then usenet clients (SABnzbd/NZBGet have nothing to stop;
  they only need history cleanup).
* The client *list* is fetched from the *arr (`GET /api/v3/downloadclient`), including host,
  port and URL base. The *arr masks passwords in its API, so credentials are entered once in
  the UI. Clients without an adapter appear greyed out ("not supported yet").
* Per client: **Stop on completion** (default on; warn about private-tracker ratios) and
  **Remove after copy** (default on). A future seeding policy (seed to ratio/time, then
  remove) fits because staging is a hardlink and independent of the seeding copy.

## 9. Web UI

Server-rendered (FastAPI + Jinja + htmx), single container, mobile-friendly. **Visual design
intentionally mirrors Radarr/Sonarr's own look and feel** (decided 2026-10-21) — same dark
theme, sidebar layout, and component conventions, so it feels like a natural extension of the
*arr stack rather than a bolted-on separate tool. Reuse Radarr's actual CSS variables/palette as
a starting point rather than designing a new visual language.

| Page | Contents |
|---|---|
| **Setup wizard** | Add an app: type (Radarr/Sonarr), URL, API key → *Test connection*. |
| **App detail** | **Staging folder**: dropdown of the *arr's root folders, or a button to create one. **Target folder**: text field with a live check (exists, writable, free space, mounted). **Layout** mode (locked to `preserve` for Sonarr). **Download clients**: one row per client fetched from the *arr, with adapter status, credentials, stop/remove toggles, *Test*. |
| **Preflight** | Live checklist of the *arr's settings (§10). Green/red per item, a *Fix* button where it is safe. |
| **Jobs** | Table of jobs with state, size, target path, error, **Retry**, **Skip**, per-job log. Banner when the target is offline. |
| **Settings** | UI login, dry-run toggle, poll interval, sidecar extensions, conflict policy, verify mode, notifications, **per-destination max file size** (optional, blank/0 = unlimited; decided 2026-10-21 — a configurable field, never hardcoded, after the 13.6 GB Shield-wedge incident in §16's spike 9 addendum prompted the user to adopt a personal 4.5 GB ceiling on that destination). A job whose file exceeds the configured max is flagged `NEEDS_ATTENTION` rather than attempted. |

Security: first-run password setup (hashed), session cookie, an explicit
`AUTH_DISABLED` env var for reverse-proxy setups. The webhook endpoint requires a shared
secret in a header (the *arr Webhook connection supports custom headers). Config and secrets
live in the `/config` volume with `0600` permissions and are never logged. Bind to the LAN
only by default.

## 10. Prerequisites and preflight (avoiding two automations)

The core risk is *two* things moving files. The preflight page checks each of these through
the *arr API. The same list is the README's setup guide.

### Radarr

| Setting | Required | Why |
|---|---|---|
| Root folders | Only the staging folder (e.g. `<staging>/movies`). Remove any root folder on the destination. | Otherwise Radarr still writes to the destination itself. |
| Existing movies | Repoint to the staging root **without moving files** (Movie Editor → change root folder → "no, I'll move them"). | Their stored paths would otherwise still point at the destination. |
| Collections and Import Lists | Repoint each one's own `Root Folder` field to the staging root (found independently under Movies → Collections, and Settings → Import Lists). | They store their own root folder separately from individual movies; removing the destination root folder leaves these pointing at a now-missing path (confirmed via Radarr's health check, spike 3, 2026-10-21). |
| Download Client → Completed Download Handling (global, above the client list) | **On** | Unrelated to relocarr itself, but required for Radarr to ever notice a finished download. Found off during spike 3 and had evidently been silently blocking all auto-import. |
| Connect → Webhook | Add one: URL of relocarr, method `POST`, header `X-Relocarr-Token: …`; enable **On Import** and **On Upgrade** (later: **On Rename**). | The trigger. |
| Connect → Plex / Jellyfin / Emby | Disabled | They would scan the staging path, which the media server cannot see. relocarr notifies after publishing. |
| Download client → Remove Completed Downloads | **Off** | relocarr removes the torrent itself. With it on, a stopped torrent that has hit a seed limit is *moved* out of the download folder and removed by the *arr (verified in source, spike 1), which collides with relocarr's cleanup. |
| Media Management → Recycle Bin | Empty | Otherwise API deletes fill the recycle bin instead of freeing staging. |
| Media Management → Use Hardlinks instead of Copy | On | Instant, no extra space, requires staging and downloads on the same mount. |
| Media Management → Rename Movies | On | The naming format now defines the filename on the destination. |
| Import Extra Files | Extensions match relocarr's sidecar list | Sidecars are only copied if the *arr imported them. |

### Sonarr

Same table, with `<staging>/tv` as the root folder and *Rename Episodes* on, plus:

| Setting | Required | Why |
|---|---|---|
| Media Management → Season Folder Format | Must produce the same folder names as the destination already uses | relocarr copies Sonarr's path as-is (§7). Mismatch = duplicate season folders. |
| Media Management → Series Folder Format / per-show path | Folder name under `<staging>/tv` identical to the existing destination folder | Mismatch = duplicate series folders. Existing shows need this mapping (§7). |
| Series → Season Folders | On for every series | Season subfolders are mandatory on the destination. |

### Shared

* relocarr's container must mount the download folder, staging folder and destination at the
  **same paths as the *arr containers** (v0.1 has no path mapping).
* Staging must not be inside the destination or vice versa; relocarr refuses to start otherwise.
* Nothing else may write to the staging root. relocarr only deletes inside it, and never
  above it.

## 11. Known limitations (by design)

* **No automatic quality upgrades.** After the copy, the movie/episode is unmonitored and has
  no file in the *arr, so it will never be upgraded. To replace a file, re-monitor the item and
  let it download again; the conflict policy handles the existing destination file.
* **The *arr no longer shows the file** (it will look "missing"/unmonitored). Availability in
  request apps (Seerr/Overseerr) must come from the media server sync. To be verified.
* **Stop-on-completion ends seeding immediately**, which can violate a torrent client's own seeding
  requirements. It is a per-client toggle with a warning.

A possible v2 that keeps the *arr in sync (a symlink "shadow library" in staging) is
deliberately out of scope: more moving parts, and upgrade edge cases.

## 12. Robustness

* **Offline destination:** health probe immediately before *each* copy attempt — never a fixed-
  interval poll (e.g. a 60-min cron ping) decoupled from actual attempts, considered and
  rejected 2026-10-21. A ping/port-open check is not sufficient on its own: the 2026-09-19
  incident showed the Shield answering ping and SMB's port being open while the CIFS mount was
  still wedged with no protocol reply, so pure reachability would have reported healthy while
  writes failed. The probe must do real I/O: mount not stale, a small write+delete (not just
  stat/list), and enough free space. On failure, back off exponentially per job (e.g. 1 → 2 → 4
  → 8 min, capped at 30 min) and re-probe right before the next attempt, so a destination that
  recovers is noticed within one backoff interval, not up to an hour late. Imports into staging
  are unaffected while a destination is down. A staging free-space guard raises a UI banner.
* **Half-copied files:** copy goes to a hidden `.part` name so media servers ignore it; renamed
  atomically only after verification. Stale `.part` files are cleaned on startup.
* **Verification:** size by default; optional checksum (reads the file back over the network,
  so it doubles traffic).
* **Copy mechanism: `rsync` (invoked locally as a subprocess), not a hand-rolled read/write
  loop — decided 2026-10-21.** For a plain local-path-to-mounted-share copy, rsync does its own
  internal buffered read/write (it's delta-transfer based, not a `sendfile`/`copy_file_range`
  zero-copy path), so it stays compatible with spike 9's finding without reintroducing the
  risky I/O path. Chosen over hand-rolling this because it gets real transfer features for
  free that the original 13.6 GB Shield-wedge incident (§16, spike 9 addendum) showed the value
  of: `--partial` (and `--partial-dir` for the hidden in-progress name, replacing a bespoke
  `.part` implementation) means an interrupted transfer resumes instead of restarting from
  zero, `--checksum`/`-c` is a mature, already-correct implementation of the optional-checksum
  verification mode above, and progress/rate can be parsed from its own output for the Jobs UI.
  relocarr's job worker shells out to it and parses exit code + stderr for transient-error
  classification, rather than catching I/O exceptions directly in Python.
* **Unreliable destinations:** treat mid-copy I/O errors (`EFAULT`, `EIO`, `ESTALE`, timeouts,
  and rsync's corresponding non-zero exit codes) as transient: retry with backoff (rsync's own
  `--partial` means a retry resumes rather than restarting), never leave a partial file under
  the final name, and include a small write test in the health probe.
* **Concurrency:** one copy at a time per destination by default (configurable).
* **Path safety:** `realpath` checks on every delete; refuse anything outside the staging root;
  never follow symlinks out of it.
* **Dry-run:** logs every action it would take and performs none. Strongly recommended for a
  first run.
* **Idempotency:** duplicate webhooks (retries) are de-duplicated by `(app, fileId, downloadId)`.

## 13. Tech stack

* Python 3.12, FastAPI, Jinja2 + htmx, `httpx`, SQLite (`sqlite3`/SQLAlchemy Core), `pydantic`
  settings, `pytest`, `rsync` (system package in the Docker image — the actual copy mechanism,
  see §12).
* One Docker image (non-root, PUID/PGID, healthcheck), a `/config` volume, one port.
* MIT license.

Proposed layout:

```
relocarr/
├── README.md  PLAN.md  LICENSE  Dockerfile  docker-compose.example.yml  pyproject.toml
├── docs/            radarr-setup.md  sonarr-setup.md  clients.md  troubleshooting.md
├── src/relocarr/
│   ├── main.py  config.py  db.py
│   ├── arr/         base.py  radarr.py  sonarr.py        # API client, payloads, preflight
│   ├── clients/     base.py  transmission.py             # download-client adapters
│   ├── jobs/        machine.py  worker.py  gate.py       # state machine, removal gate
│   ├── transfer/    layout.py  copier.py  safety.py
│   ├── notify/      plex.py
│   └── web/         routes.py  templates/  static/
└── tests/
```

## 14. Testing

* **Unit:** layout mapping, path-safety, state machine with fake client/app/target, removal
  gate (season-pack cases), conflict policies.
* **Contract:** recorded real Radarr/Sonarr webhook payloads and API responses replayed
  against the adapters; a mock Transmission RPC server.
* **Integration:** docker-compose with real Radarr, Sonarr and Transmission plus a local
  target directory; simulate an offline destination by unmounting/permissions.
* **Manual:** a documented checklist for real trackers/shares before each release.

## 15. Roadmap

| Version | Scope |
|---|---|
| **v0.1 (MVP)** — **implemented 2026-10-21/22**, see below | Radarr + Sonarr, Transmission, webhook receiver, staging → destination with the `flat` and `preserve` layouts, size verification, retry when offline, reconcile + cleanup, removal gate, UI (setup, app detail, preflight, jobs), dry-run, Docker image. |
| **v0.2** | Preflight check for Sonarr series/season folder collisions against the destination, Plex library scan, conflict/replace handling, *On Rename* handling, `adopt` command to flatten/import existing per-movie folders on the destination, path mapping, checksum verification, notifications (webhook/ntfy). **Deregister Plex** -- a way to clear the stored connection from Settings → Plex (currently add/edit only, §19; no delete). **Jellyfin quality lookup** -- mirror the Plex integration (§19: background-cached index of each file's real resolution/codec/bitrate, matched by filename) for users running Jellyfin instead of/alongside Plex -- distinct from the existing Jellyfin/Emby *notifications* item under v0.3 below, which is about telling the media server to rescan, not reading quality info from it. Both added to the roadmap 2026-10-25, explicitly not started yet. |
| **v0.3** | qBittorrent (and Deluge) adapter, seeding policy (seed to ratio/time before removal), Jellyfin/Emby notifications, usenet clients. |
| **Later** | Lidarr/Readarr, multiple destinations, optional shadow-library mode. |
| **Distribution (post-MVP, not before)** | AUR package (added to roadmap 2026-10-21) — once v0.1 has an actual tagged release to package. Precedent: Radarr/Sonarr themselves have native AUR packages as an alternative to their Docker images, running as a systemd service rather than wrapping the container. GitHub release + the `docker-compose.yml`/`install.sh` build-from-source flow (§17) remain the primary distribution path; AUR is an additional one for Arch users, not a replacement. |

### v0.1 implementation status (2026-10-21/22)

Built in one continuous session after the spikes above, culminating in an autonomous overnight
continuation. Repo: https://github.com/a000a999a/relocarr, 6 commits (`8ecd2a2` through
`7283cef`), 93 passing tests. Every v0.1 roadmap item above is implemented and exercised by
tests; most were additionally smoke-tested live against the real local Radarr instance (adding
the app, configuring target/layout/download-client through the actual forms, running the real
Preflight page — which caught and fixed a genuine leftover misconfiguration from the manual
migration earlier the same night) and the real Docker image (built, run, non-root/PUID-PGID
confirmed via `/proc/1/status`, healthcheck confirmed transitioning to healthy).

**Not yet done, deliberately left for the user:** an actual end-to-end run with `dry_run` turned
off against the real Shield. Every individual piece has been verified against real systems, but
no one has yet pointed a running relocarr instance at production with dry-run off and watched a
real file move through the whole pipeline unattended. Recommended first step once reviewed:
leave `dry_run` on, add the real webhook connection in Radarr pointing at a running relocarr
instance, and watch the dry-run log output for a real import before flipping it off.

Two real bugs were found and fixed *by* the process of building this, not just by writing
tests: an rsync exit-code-23 ambiguity (shared between genuine transient failures and a simple
missing source file — distinguished by rsync's `[sender]` error tag, see §12), and a real-world
Radarr Plex-notification misconfiguration from earlier tonight's manual walkthrough (`onUpgrade`
and `onMovieFileDeleteForUpgrade` were still enabled, caught by the new Preflight page and fixed
live via the API).

## 16. Spikes to run before writing real code

Each of these is an assumption that has **not** been verified yet.

1. Does Radarr/Sonarr still import a **stopped**, fully-downloaded torrent, and does the queue
   report it as importable? (Determines whether stop-on-completion can precede the import.)
2. Capture **real webhook payloads**: Radarr import and upgrade; Sonarr single episode,
   multi-episode file, season pack. Confirm field names, especially `episodeFile(s)`,
   `downloadClient`, `downloadId`, `deletedFiles`.
3. Does the *arr accept a root folder that is a sibling of the download client's folder, with
   no health warnings? Do hardlinks work from the download folder to staging (same bind mount)?
4. Transmission RPC: session-id handshake, auth, stop status codes, and what `remove` with
   delete-data does when the data is hardlinked into staging.
5. Queue `trackedDownloadState` values during and after import (input for the removal gate).
6. Media-server behaviour: Plex matching for the chosen filenames, and request-app (Seerr)
   availability once the *arr holds no file.
7. Sonarr `preserve` layout with season packs and multi-episode files, including season/series
   folder-name mismatches against an existing library (§7) and a show that mixes old flat
   episodes with new `Season N/` folders.
8. Behaviour of empty movie/series folders left in staging after `DELETE …/file`.
9. Characterise the destination's copy failures (see "New finding" below): does `cp`
   (`copy_file_range`) fail where a plain read/write loop succeeds, and what do the share
   server's logs say?

### Spike results

**Spike 1: stopped torrents are imported. PASS** (2026-09-19, Radarr 6.3, Sonarr 4.0)

* *Source.* Radarr's `TransmissionBase` maps `LeftUntilDone == 0` with status `Stopped`,
  `Seeding` or `SeedingWait` to `Completed`. Sonarr's block is identical (diffed; only the
  error-message formatting differs).
* *Live system.* Four torrents were stopped at 100 %. Radarr reported them as `completed`
  (`trackedDownloadState`: `importPending` / `importing`) and ran its import pipeline through
  the decision step to the file copy, so the stopped state does not block import. A failed
  import stays `importPending` with a "Failed to import movie" message, so the removal gate
  (§5) stays closed, as designed.
* *Import mode.* `CanMoveFiles = RemoveCompleted && HasReachedSeedLimit && Stopped`. With
  Remove Completed off the *arr never moves the file; it hardlinks or copies. This is why that
  setting is required off (§10).
* *Not yet proven end-to-end.* No import of a stopped torrent has *completed* yet, because the
  copies failed at the destination (below). Re-verify once the staging root exists (spike 3).
  The torrents were stopped by Transmission's own limits, not by relocarr; the client state
  (`status 0`) is the same either way.

**New finding: the destination is unreliable.** In the retained Radarr logs there are 1213
`System.IO.IOException: Bad address` errors during the copy to the CIFS mount, the kernel logs
`CIFS: VFS: reconnect tcon failed rc = -2`, and one destination file was left partial (about
1.2 GB of 1.79 GB) before being rolled back and retried. The root cause is **not established**;
a share/connection problem is the leading suspect. Design impact: §12 now requires
retry-on-transient-error, `.part` files and no reliance on `sendfile`/`copy_file_range`, and
spike 9 was added. **Update (2026-09-19 21:40):** the failure is on the destination *server*: while testing, a fresh SMB connection to it got a TCP connect but no protocol reply, its Plex port refused connections, and the local CIFS mount wedged (unkillable writers). Radarr had not imported anything to it since the Aug 24 migration. A test write of mine (a 1.7 GB `dd`) coincided with the wedge, so large test writes to that share should be avoided until it is healthy. This is also a strong argument for the staging design: imports would
succeed locally and only the ferry step would retry.

**Spike 3: staging root as a sibling of the download client's folder. PASS** (2026-10-21,
Radarr 6.4.4, real production library)

* The Shield outage (started 2026-10-04) resolved on its own; while bringing Radarr/Sonarr back
  up, the real staging migration from §10 was done by hand against the live instances instead
  of a throwaway test, so this spike got verified as a side effect: `/mnt/nvidia` was removed as
  Radarr's and Sonarr's only root folder and replaced with
  `/home/user/Downloads/transmission/relocarr/{movies,tv}` — a subfolder of the same
  `~/Downloads/transmission` tree Transmission downloads into, same filesystem.
* Radarr's own health check (`RootFolderCheck`/download-client-path check) stayed clean for this
  layout — no warning about the root folder being inside/beside the download client's working
  directory.
* `Use Hardlinks instead of Copy` was already on. Three real completed downloads (all
  movies, one with an `.srt` sidecar) were auto-imported by Radarr
  after `enableCompletedDownloadHandling` was turned on (it had been off, unrelated to this
  migration but was silently blocking all auto-import) — each file landed in staging with link
  count 2, confirming an actual hardlink, not a copy, and zero extra disk space used.
* Existing movies/series were repointed to the new root via `Movie Editor`-equivalent (API
  `PUT /movie` and `PUT /series`) with move disabled; files already on the Shield were
  confirmed untouched afterward. Radarr additionally required repointing two *Collections* and
  one *Import List* (Plex Watchlist) that had their own independent `rootFolderPath` pointing at
  `/mnt/nvidia` — not mentioned in §10, add to the prerequisites checklist.
* Sonarr currently tracks **zero series** (library is empty) — spike 3 only covers the Radarr
  side end-to-end; the equivalent Sonarr import-into-staging path is unverified.

**Spike 7 (partial): real folder-naming mismatch confirmed.** Auditing the Shield's existing
`/mnt/nvidia/series/` during the Sonarr migration (2026-10-21) found inconsistent layout across
shows, not just a theoretical risk: *Show A* uses `Season 1`, `Season 2`,
`Season 12` — matching Sonarr's current default `seasonFolderFormat` (`Season {season}`)
exactly — but *Show B* has **no season folders at all**, episodes sit flat in the
series root (`Show B 1x01.mkv`, …). Re-adding Show B to Sonarr today would create
a `Season 3/` folder next to the old flat files per §7's predicted "mixed folder" case. No
series are currently being re-added to Sonarr (deliberately held back) until relocarr or a
preflight check can catch this per-show before import.

**Spike 2 (partial): real Radarr webhook payload captured.** (2026-10-21, Radarr 6.4.4)

* A throwaway webhook listener was pointed at via a temporary Connect → Webhook entry
  (`On Import`/`On Upgrade`/`On Rename`), reached from inside the Radarr container at its
  Docker bridge gateway IP (`172.18.0.1`), not `localhost` — the container has its own network
  namespace (`arr-stack_lan-net`). Both the webhook connection and listener were removed after;
  samples saved to `docs/webhook-samples/`.
* Captured a real `eventType: "Download"` payload by adding *Example Film* to Radarr and
  running a Manual Import against its already-downloaded file
  (`radarr-manual-import-no-downloadid-2026-10-21.txt`). Confirms top-level shape: `movie`,
  `remoteMovie`, `movieFile` (with nested `mediaInfo` and `sourcePath` — the original download
  path before the hardlink), `isUpgrade`, `customFormatInfo`, `release`, `eventType`,
  `instanceName`.
* **Important gap found:** this manually-imported payload has **no `downloadId` or
  `downloadClient` field at all.** Cross-checked against Radarr's History API
  (`/api/v3/history/movie`) for the three *real* download-triggered imports done earlier the
  same day (spike 3) — those DO carry `downloadId` (the Transmission torrent hash, e.g.
  `0123456789ABCDEF0123456789ABCDEF01234567`) and `downloadClient`/`downloadClientName`
  (sample saved as `radarr-history-real-download-with-downloadid-2026-10-21.json`; history's
  `eventType` for this is `downloadFolderImported`, not `Download` — the webhook and history
  feeds use different event-name vocabularies for the same event, parse accordingly).
  **Design impact:** `downloadId` must be treated as optional in the job model. A webhook
  without one (manual import, or any import not driven by the tracked download queue) cannot
  participate in the removal gate (§5), since there is no torrent to correlate against or
  remove — these need a simpler, gate-skipping path straight to cleanup.
* **Still not captured:** a genuine webhook fired by an actual queue-driven download (only
  verified indirectly via History, since the three real imports happened before the webhook
  was wired up) and any Sonarr payload (single episode, multi-episode file, season pack) —
  Sonarr currently has zero tracked series, so there's nothing to generate one from yet.

**Spike 4: Transmission RPC. PASS** (2026-10-21, Transmission 6.0.1 via rpc-version 6.0.1)

* *Session handshake.* Confirmed exactly per spec: an initial request gets `409 Conflict` with
  an `X-Transmission-Session-Id` header; resending with that header as a request header
  succeeds. No separate auth challenge observed (Radarr/Sonarr's client config has blank
  username/password, so this instance has auth disabled — session-id CSRF protection is
  independent of that and always required).
* *Status semantics.* `torrent-get` status `0` = stopped. Found that `isFinished` stayed
  `false` on all 5 torrents even at `percentDone: 1.0` and status stopped — `isFinished` tracks
  "seeding finished by hitting a ratio/idle limit", not "download complete". **Design impact:**
  relocarr's completion check must be `percentDone == 1.0`, not `isFinished`; stopping must be
  done explicitly via `torrent-stop`, never inferred from this flag.
* *Hash casing mismatch.* Transmission's `hashString` is lowercase
  (`0123456789abcdef0123456789abcdef01234567`); Radarr's `downloadId` for the same torrent
  (confirmed via History API, spike 2) is uppercase
  (`0123456789ABCDEF0123456789ABCDEF01234567`). **Design impact:** the client/arr correlation
  by hash must be case-insensitive.
* *`torrent-stop` with no `ids` is not reliable for "all torrents".* Tested live (2026-10-21):
  calling `torrent-stop` with an empty `arguments: {}` (no `ids` key) returned `"success"` but
  left an actively-seeding torrent (status 6) untouched; only passing explicit `ids: [...]`
  stopped it. **Design impact:** the client adapter's `stop(id)` must always pass the specific
  torrent id — never rely on an "ids omitted = all" shortcut, despite some RPC docs implying
  that behavior.
* *`remove` with `delete-local-data` on a hardlinked file — the actual question this spike was
  added for.* Tested for real on a live, already-imported download (Sidecar Movie, torrent
  id 5): confirmed link count 2 beforehand (one in `~/Downloads/transmission/radarr/…`, one in
  staging), called `torrent-remove` with `delete-local-data: true`. Result: the Downloads-side
  original was deleted, the torrent was delisted from Transmission, and **the staging copy
  survived completely intact**, link count now 1. Confirms the core safety assumption behind
  the whole design — removing the torrent's data can never touch a file relocarr has already
  published, because hardlinks are independent references to the same inode.

**Spike 5 (partial): queue trackedDownloadState. PASS for the success path, failure states not
observed** (2026-10-21, Radarr 6.4.4, real grab of a movie)

* While actively downloading, `/api/v3/queue` reports `trackedDownloadState: "downloading"`,
  `trackedDownloadStatus: "ok"`, plus `downloadId` (uppercase, matches Transmission's hash
  case-insensitively per spike 4), `downloadClient: "Transmission"`, `outputPath`, `sizeleft`.
* Polled every 20s (both a background logger and a `Monitor` watch, independently) through the
  entire download. The import step — `downloading` → queue entry gone — happened **inside a
  single 20s poll window**: neither poll caught an intermediate `importPending`/`importing`
  state. **Design impact:** relocarr's own queue-state polling cannot assume it will observe
  transient import states for a fast/local import; it must treat "entry disappeared from the
  queue" and "History shows `downloadFolderImported` for this `downloadId`" as the
  authoritative success signal, not a specific transient state value. The removal gate's
  "`imported` or gone" condition (§5) holds: the entry was simply gone once Radarr's own history
  confirmed `downloadFolderImported` at the same timestamp (20:29:00Z).
* **Not observed:** `importPending` (sustained), `importBlocked`, `importFailed` — this spike
  only exercised a clean successful download. Would need a deliberately broken scenario (e.g. a
  file Radarr can't match, or a destination write failure) to see those; not attempted here.
* Confirmed (again) hardlink import worked correctly: link count 2 on the new file in staging.

**Spike 8: empty folders after `DELETE …/file`. PASS** (2026-10-21, Radarr 6.4.4, real movie —
Movie B)

* Ran the real §5 `RECONCILED` step against a live staged movie: `DELETE /api/v3/moviefile/18`
  (HTTP 200) followed by unmonitoring via `PUT /api/v3/movie/editor`
  (`{"movieIds":[15],"monitored":false}`, confirmed `monitored: false` in the response).
* The per-movie folder (`Movie B2007/`) **survived, empty** — matches the
  "Delete empty movie folders" setting being off (confirmed unchecked earlier in the Radarr UI
  walkthrough).
* Also triggered an explicit `RescanMovie` command afterward: the empty folder still survived.
  **Confirms Radarr never prunes empty folders on its own, under any setting combination tested
  here, even on a manual rescan** — pruning empty staging folders (§5 `CLEANED` step, §12) is
  entirely relocarr's own responsibility, not something that can be delegated to a Radarr
  setting. The original download in `~/Downloads/transmission/radarr/` was left untouched by
  this step, as expected — torrent cleanup is a separate action (spike 4).

**Spike 9 (partial): destination copy behavior on a healthy Shield. PASS for the success path**
(2026-10-21)

* Before testing, confirmed the Shield is actually healthy now (it was not, back on
  2026-09-19): ping to the Shield <1.5ms, SMB port 445 open, Plex port 32400 open, CIFS mount
  reads fine, 678G free of 5.5T.
* Tested both candidate copy methods with a known checksum, to the real §9 question (does `cp`
  fail where a plain read/write loop succeeds): `cp` of a 500MB file — succeeded, 12s
  (~43 MB/s), checksum matched. A plain Python read/write loop (4MB chunks) of a 2GB file —
  succeeded, 84.5s (~25.4 MB/s), checksum matched exactly.
* **Conclusion: the original 1213 `IOException: Bad address` failures (spike 1's "New finding")
  were caused by the destination server itself being unhealthy at the time, not by `cp`'s
  `copy_file_range`/`sendfile` I/O path specifically** — on a healthy share, `cp` works fine.
  §12's design decision (retry-on-transient-error, `.part` files, plain read/write loop) stays
  correct regardless — a healthy share today doesn't guarantee one tomorrow, and the whole point
  of the staging design is tolerating exactly this kind of destination flakiness — but this
  spike did not reproduce an actual transient-error scenario to test the retry path itself.
  That would require deliberately degrading the share, not attempted here.

**Spike 9 addendum: reproduced the wedge for real, on a large file.** (2026-10-21, ~21:17–21:47)

* While ferrying the real staging backlog to the Shield as a stopgap (4 clean titles succeeded,
  one with 52 `.srt` sidecars — all
  verified by size, one additionally by checksum after an unrelated operator race condition),
  a `cp` of a 13.6 GB file (a 2026 movie) wedged the Shield mid-transfer.
* Symptoms matched the 2026-09-19 incident exactly: `ls /mnt/nvidia/` started returning
  `Host is down` for the *entire* mount, while `ping` to the Shield kept succeeding
  (<1.5 ms) throughout and the relocarr host itself stayed fully responsive. The `cp` process landed in
  **D state** (uninterruptible kernel sleep) — confirmed via `ps`, un-killable even with
  `SIGKILL` — and stayed wedged for 30+ minutes (a background watch hit its cap still blocked,
  never recovered on its own within that window).
* **Pattern: both wedge incidents (2026-09-19's 1.7 GB `dd`, this 13.6 GB `cp`) involved a
  single large sustained write.** The three smaller real transfers earlier the same evening
  (2.35–2.8 GB each) all completed cleanly. This is circumstantial but consistent across both
  incidents on two different dates — worth treating as a real lead, not coincidence. Root cause
  still not established (could be an SMB timeout/buffer setting, a resource limit on the Shield
  itself, thermal throttling, anything) — characterizing it further would need deliberately
  reproducing it with controlled file sizes, not attempted here.
* **Resolved as a relocarr feature, not left to the operator:** rather than chase the root
  cause, the user set a personal policy of never sending files >4.5 GB to this Shield, and
  abandoned that movie entirely (deleted from Radarr with `deleteFiles=true`, staging content
  and orphaned Downloads folder removed). **Decided 2026-10-21:** relocarr enforces this as a
  configurable **per-destination max file size** field on the Settings page (§9) — never
  hardcoded. A job whose file exceeds the configured limit is flagged `NEEDS_ATTENTION` instead
  of attempted, so a doomed large copy never gets a chance to wedge the destination again.
* **Process hygiene lesson (unrelated to the Shield):** while copying one of the titles, a background `cp` was
  accidentally started twice (once via a bare shell `&`, once via the properly-tracked backgrounding
  mechanism) — two writers to the same destination file concurrently. Caught before completion,
  the duplicate was killed, and the result was checksum-verified clean. **Never background a copy
  manually outside the tracked mechanism** — it breaks the "one copy at a time per destination"
  invariant from this section without any visibility that it happened.

## 17. Reference deployment (shipped, 2026-10-23)

A prebuilt image is published to `ghcr.io/a000a999a/relocarr` on every `vX.Y.Z` tag push (see
`.github/workflows/release.yml`, added 2026-12-16), tagged both with that version and `latest`.
`docker-compose.yml` carries both `image: ghcr.io/a000a999a/relocarr:${RELOCARR_VERSION:-latest}`
and `build: .` side by side (2026-12-16) -- the published image is the default, `build: .` stays
only so this repo's own dev clone can still build+test local changes before they're ever pushed,
via `docker compose build` / `./install.sh --build`. `install.sh` is interactive: it prompts for
the staging/target roots, optionally an existing Docker network to join by name (so relocarr can
reach Radarr/Sonarr/Transmission by container hostname — left blank, it falls back to the default
bridge network and the *arr apps are reached by host IP instead), PUID/PGID, and the port, pins
`RELOCARR_VERSION` in `.env` to the version string read straight out of this checkout's own
`src/relocarr/__init__.py` (so a fresh install is reproducible -- the exact image for the release
you cloned, not whatever `:latest` happens to be by install time), then writes `.env` and runs
`docker compose pull && docker compose up -d` -- no build toolchain needed on the install host at
all, unless `--build` is passed explicitly (development only; needs the full repo, not just
`docker-compose.yml` + `.env`). The two root paths are bind-mounted source==target
(`${DOWNLOADS_PATH}:${DOWNLOADS_PATH}`, `${MEDIA_PATH}:${MEDIA_PATH}`) since relocarr has to see
each file at the exact path the *arr reports it at in the webhook payload — see `.env.example`.

**No `git clone` needed for a normal install (2026-12-16).** `install.sh` is now runnable entirely
on its own: if `docker-compose.yml` isn't present (no local repo), it fetches the deploy version
straight from `main` (`curl ... | sed '/^    build: \.$/d'` -- a single source of truth, the repo
root's own `docker-compose.yml`, mechanically stripped of its `build: .` line rather than
maintained as a second, driftable file) and the version pin falls back from reading
`src/relocarr/__init__.py` to querying GitHub's tags API directly for the highest `vMAJOR.MINOR.
PATCH` (same approach the System page's own update-check already uses -- the tags API, not
`/releases/latest`, since not every tag gets a formal Release). `--build` now fails fast with a
clear message ("clone the full repo instead") if `Dockerfile` isn't present, rather than failing
confusingly later inside `docker compose build`. End result matches the goal exactly: a real
install ends up with just `docker-compose.yml` + `.env` + `config/`, nothing else. Verified
(read-only / non-destructive, deliberately never ran a real `docker compose up -d` against this --
`container_name: relocarr` is hardcoded and would collide with the real production container):
the fetch+strip one-liner in an empty scratch directory (confirmed `build: .` gone, `image:` line
intact), the tags-API fallback resolving to `1.11.1` (the real current highest tag), and `docker
compose config` in that scratch directory with a fake `.env` resolving to exactly `image: ghcr.io/
a000a999a/relocarr:1.11.1`, no `build:` section at all, correct bind mounts.

Re-running `install.sh` with no flags reuses the existing `.env`, pulls the image again, and
restarts without touching configured apps/jobs (the SQLite DB lives in the bind-mounted `./config`,
untouched by a container recreate). `--reconfigure` re-asks every question (backs up the old
`.env` first); `--reset-db` wipes just the database for a true from-scratch reconfigure (backs it
up first too). Verified against the real production deployment: stopped the old hand-run
`docker run` container, ran `install.sh --reconfigure` with the real values, confirmed both
configured apps and all job history survived untouched, container healthy, scheduler polling
normally.

Suggested layout on disk: downloads in `/downloads/<client>/<category>`, staging in
`/downloads/<client>/staging/movies` and `/downloads/<client>/staging/tv` (same mount as the
downloads so hardlinks work), destination on the network share.

## 18. Open questions

* No authentication on the web UI (added 2026-10-29). Settings -> Plex and each App Detail
  page render their secrets (Plex token, Radarr/Sonarr API keys) as plain `type="text"`
  inputs with the real value pre-filled, and there is no login gating any page at all --
  "UI login" in §9's Settings table was only ever a line item, never implemented. Combined
  with `docker-compose.yml` publishing 8686 on `0.0.0.0` (not localhost-only), anyone who can
  reach the host on the LAN can open those pages and read the secrets directly from the page
  source, masked input or not. Deliberately left as-is: matches the existing household trust
  model -- Radarr/Sonarr on this same host both have Forms-based login available but configured
  `AuthenticationRequired: DisabledForLocalAddresses`, i.e. no login prompt for anyone on the
  LAN either, only for external access. If this is ever revisited, two separable pieces: (1)
  cheap -- mask the three secret inputs as `type="password"` with a show-toggle, purely
  cosmetic, doesn't stop anyone who can already load the page; (2) real fix -- a single-user
  login (session cookie) gating every page, matching Radarr/Sonarr's own Forms auth.

* Ship a `docker-compose` "full demo" stack (Radarr + Sonarr + Transmission + relocarr, all
  preconfigured) for contributors, on top of the basic single-service compose file that now
  ships in §17?
* Should the UI be able to create the *arr Webhook connection automatically, or only verify it?
  (Leaning: automatic, with a confirmation.)
* Publish a prebuilt image (GHCR) once v0.1 has settled, so `install.sh` doesn't need to build
  from source on every machine?
* Check why the System page's "Apps configured" count only shows 2 when Transmission and Plex
  are also configured (added 2026-10-25). RESOLVED 2026-10-25 (`baa5940`): the count was only
  ever counting Radarr/Sonarr apps by design (Transmission/Plex aren't rows in that table) --
  expanded the About card to show all three (Radarr/Sonarr count, download client count, Plex
  connected status) instead of one misleadingly-labelled number.
* Check where the "smaller than current file" redownload threshold is configured/stored --
  user recalls it may be <10% (added 2026-10-25). RESOLVED 2026-10-25 (`814b215`): it was a
  hardcoded constant (`MIN_SIZE_REDUCTION_RATIO`, 5%), not configurable anywhere. Made it a
  per-app setting on the App Detail page (Radarr only), with the old constant as the default
  when left blank.
* Revisit "Find completed torrents still in Transmission" -- user's original intent: analyze
  whether the movie file was actually transferred to target, then clean up orphan torrent
  records in Transmission. Needs a fresh look at what the current logic actually checks vs.
  that intent (added 2026-10-25). RESOLVED in two parts: `baa5940` (2026-10-25) added a
  live-verification check against the current library scan before offering a torrent as
  deletable (previously trusted a job's stale DONE state even if the target file was later
  removed); `58cfadf` (2026-10-28) fixed the deeper issue -- jobs created by the
  reconciliation tool always left `download_id` NULL, so cleanup-torrents could never
  correlate them to a real torrent at all. Both real movies from the original report (jobs
  91/116) confirmed fixed live, plus a retroactive fix applied to all 30 previously-affected
  jobs.
* **Item 4 -- Plex posters + deep link.** RESOLVED 2026-10-28 (one day before the stated
  2026-10-29 gate -- user explicitly asked to proceed early, confirmed via AskUserQuestion).
  Both the Library page's size-bucket file list and the duplicate-review page now show each
  file's real poster, pulled from Plex (via `PlexClient.fetch_poster`, Plex's own
  `/photo/:/transcode` endpoint for a resized ~3KB image rather than the ~3MB original) and
  proxied through a new `/plex/poster/{rating_key}` route -- confirmed live the X-Plex-Token
  genuinely 401s without it, so the image is proxied server-side rather than linked to
  directly, keeping the token out of page source/browser history. The poster links to that
  movie's own page in Plex Web (`build_plex_web_url`, format confirmed live against this
  project's own server: `<base>/web/index.html#!/server/<machineIdentifier>/details?key=
  /library/metadata/<ratingKey>`). When Plex isn't configured, a "Plex integration needed"
  placeholder shows instead -- no fallback to Radarr's poster, per the original spec.
  `PlexClient.build_quality_index()` now also captures each item's `ratingKey`;
  `PlexQualityCache` gained `base_url`/`machine_identifier`, refreshed every check cycle
  alongside the existing quality index. Version bumped 1.0.1 -> 1.1.0, README gained a Plex
  integration section. 9 new/updated tests (plex.py: machine identifier, poster transcode,
  deep-link URL; routes: the proxy route's configured/unreachable/success paths, both pages'
  placeholder-vs-poster rendering), 320 tests passing.
* **Item 5 -- file transfers destabilizing the Shield.** RESOLVED 2026-10-28. Root cause
  confirmed live via ADB logcat (see item 8): a sustained large-file write (a 3.01GB movie
  transfer triggered this) arrives at the Shield faster than it can flush to
  its own storage, piling up `com.nvidia.shield.smbserver`'s write buffers in RAM until
  Android's OOM killer kills smbd outright (confirmed in logcat, 20:41:00) -- which yanks the
  CIFS mount out from under relocarr's in-flight rsync process, wedging it in unkillable
  D-state (ps showed the sender process stuck in D for 34 minutes, 19:33-20:07, matching the
  exact symptom from the original `cp`/`dd` wedges in PLAN.md §16 -- confirms this was never
  rsync-specific). Fixed in `transfer/copier.py`: `rsync_copy()` now passes `--bwlimit=10M`,
  capping the write rate below whatever threshold triggers the OOM kill. Also confirmed live
  (not assumed) that relocarr's pipeline is already fully sequential -- `scheduler.py`/
  `worker.py` use plain synchronous `for` loops, `copier.py` calls blocking
  `subprocess.run()`, no concurrency primitive anywhere in the codebase -- so only one write
  buffer can ever exist at a time regardless of batch size, which is the other half of why
  this class of OOM can't recur. Verified live: re-triggered the identical file that wedged
  earlier -- completed cleanly with zero wedge/`disk_health` warnings over the whole transfer
  (vs. multiple within 4 minutes previously), landed at the correct byte-for-byte size.
  Shield-side RAM measurement during the fix's validation: 59MB before the fix (immediately
  OOM-killed) vs. 1.36GB stable throughout, even under two simultaneous Plex streams running
  at the same time as the throttled transfer. 312 tests passing.
* **Item 6 -- half-transferred files left behind after Shield reboots caused by item 5.**
  RESOLVED 2026-10-28. Confirmed hypothesis: `transfer/copier.py`'s `rsync_copy()` uses no
  `--temp-dir`/suffix option, so any interrupted transfer leaves rsync's own default hidden
  temp file (`.<name>.<6-char-random>`) behind, with nothing in relocarr ever cleaning it up
  even once a transfer later succeeds via a retry. Found and classified all 15 leftover files
  on the real Shield (~22.9GB): 7 were pure waste (a correctly-sized final file already
  existed for that movie from a later successful retry) -- deleted. 1 (Example Movie A) was
  actually a *complete*, correctly-sized transfer that just never got renamed off its temp
  name -- renamed to finish it rather than deleted, recovering a movie that looked "missing"
  despite its job showing DONE. The remaining 6 were all the same movie (Example Movie B) and
  genuinely incomplete with no complete copy anywhere -- left alone, since none is usable;
  this one needs a fresh redownload, not a filename fix, and is really part of items 5/7/8
  below rather than a cleanup item. See item 10 for preventing recurrence.
* **Item 7 -- check whether the new Plex integration itself is contributing to the item 5
  instability.** RESOLVED 2026-10-28. Confirmed NOT Plex: root cause was relocarr's own
  large-write-triggered OOM kill of smbd (item 5), unrelated to Plex's background
  quality-check loop. Plex's own connection attempts failing (`Connection refused`) during the
  incident were a downstream symptom of smbd being killed, not a cause. Safe to re-enable Plex
  (Settings -> Plex) now that item 5's actual fix is deployed.
* **Item 8 -- would enabling ADB over Wi-Fi on the Shield's developer settings help diagnose
  items 5/6/7?** RESOLVED 2026-10-28. Yes -- enabled and directly responsible for finding item
  5's root cause: logcat showed Android's OOM killer killing `com.nvidia.shield.smbserver` at
  the exact moment of the wedge.
* **Item 9 -- Sonarr redownload support.** The per-app "minimum size reduction" threshold
  (App Detail page, `min_redownload_reduction_pct`) only does anything for Radarr -- the whole
  Redownload feature (`_classify_redownload`, `RadarrApp.find_smaller_release`, the grab/delete
  flow) is Radarr-only; there's no Sonarr equivalent in the codebase at all (matches the
  existing "Sonarr has zero tracked series by design" note elsewhere in this file). User wants
  the setting adapted to Sonarr too -- in practice this means building real Sonarr redownload
  support (episode-level "find a smaller release" logic mirroring Radarr's), not just unhiding
  a UI field. Meaningfully bigger scope than the Radarr version; not started. (added 2026-10-28)
* **Item 10 -- stop rsync's interrupted-transfer temp files from being orphaned permanently.**
  RESOLVED 2026-10-28. Root cause was behind item 6: `rsync_copy()` in `transfer/copier.py`
  relied on rsync's default temp-file behaviour (hidden dot-prefix + a *freshly random* suffix
  on every invocation), so a retried transfer never resumed or replaced its own previous
  attempt's temp file -- it just left another one behind under a different random name, with
  nothing cleaning these up even after a later attempt succeeded. Fixed via
  `--partial-dir=.rsync-partial` (implies `--partial`) -- keeps an interrupted transfer's
  in-progress bytes under a *stable* name (keyed to the destination's own filename) instead of
  a fresh random suffix per attempt, so a retry finds and resumes its own prior attempt, and
  rsync itself removes the partial-dir entry on success -- no manual cleanup needed on
  relocarr's side. 2 new tests confirm the stable name and that a pre-existing partial-dir
  entry is correctly consumed and removed on success.
* **Item 11 -- restart recovery: auto self-heal vs. manual UI button.** User asked about
  adding a "restart container" button to the System page for when relocarr's background
  scan/health checks wedge on a dead mount. Compared two approaches (not yet built, not yet
  decided): (a) automatic self-healing -- extend the existing library-scan loop to detect an
  unreachable-to-reachable transition and call `os._exit(1)`, relying on the already-configured
  `restart: unless-stopped` to bring the container back; needs a debounce/cooldown so a flapping
  mount doesn't restart-loop, and has to account for multiple apps/roots recovering at different
  times -- more effort, touches shared background-loop code. (b) a manual button -- a single new
  route + confirm dialog, same `os._exit(1)` exit mechanism, no Docker socket needed since
  `restart: unless-stopped` already handles the actual restart; much less effort, self-contained.
  **Open question raised, not yet answered:** whether the web UI itself could ever be unreachable
  during a wedge, which would make a manual button useless exactly when needed. Current
  understanding (not fully verified): the System/Library pages already read from background
  caches (disk_health.py, library.py) rather than calling blocking filesystem calls directly on
  the request path (see §18 history above, and PLAN.md's disk_health/library-scan entries) -- so
  the web server itself should stay responsive even when the background scan is stuck. Only a
  genuinely synchronous blocking FS call made directly inside a request handler (not yet audited
  for one) would break this. Needs a check across routes.py for any remaining direct
  `shutil.disk_usage()`/`os.stat()`-type call on the request path (the earlier "known remaining
  gap" note on `_check_target_folder` in routes.py is one already-flagged candidate) before
  trusting a manual button as the recovery path. Not started. (added 2026-10-28)
* **Item 12 -- Radarr/Sonarr queue fetch silently truncated to 10 records, real
  torrents never sealed.** RESOLVED 2026-10-28, same day, raised fresh (not pre-recorded).
  User noticed 3 torrents stuck seeding indefinitely (0 peers, 100% done) and asked whether
  stopping seeding depends on Radarr by design before any code changed. Confirmed two separate
  things: (1) the Radarr-queue dependency in `seal_completed_downloads` IS intentional --
  relocarr deliberately only stops a torrent whose hash has ever appeared in that app's own
  *arr queue, so it never touches a download it isn't tracking (e.g. someone else's torrent on
  a shared Transmission instance) -- and sealing already runs before the copy pipeline every
  tick, so the ordering was already correct. (2) the real bug: `RadarrApp.get_queue()` /
  `SonarrApp.get_queue()` called `/api/v3/queue` with no `pageSize` -- confirmed live, Radarr
  defaults to `pageSize: 10` when it's omitted, and the real queue had 47 entries, so only the
  first 10 were ever visible to relocarr, every single poll, since this code existed. Any
  download sitting beyond that page could never be recorded in `seen_downloads` and could never
  be sealed -- not a brief race (the known one `seen_downloads` was already built for), a
  permanent blind spot that gets worse as the queue grows. The 3 stuck torrents were grabbed by
  Radarr 4 days earlier and sat in the 47-deep queue the whole time, invisible to every poll.
  Fixed: both `get_queue()` methods now page through `totalRecords` instead of trusting a
  single request/page size to always be enough -- confirmed live, relocarr's own `get_queue()`
  now returns the full 47 entries, not 10. **Known limitation, not fixable after the fact:**
  the 3 torrents that caused this report had already been imported and dropped out of Radarr's
  live queue entirely by the time the fix deployed -- confirmed live, their hashes are no
  longer in the queue at all -- so they can never be seen/sealed by relocarr even post-fix; the
  fix only prevents this for any download still actively in the queue at poll time. Those 3
  need a manual stop in Transmission if desired. Version bumped 1.1.0 -> 1.1.1. 3 new tests
  (single-page unchanged, real multi-page pagination, infinite-loop safety on a malformed
  totalRecords), 323 passing.
* **Item 13 -- sealing (stopping a completed torrent) could be blocked for minutes by a
  throttled copy backlog.** RESOLVED 2026-10-28, same day, found live right after item 12's
  fix deployed: a different torrent finished and sat seeding for 2+ minutes despite its hash
  being correctly seen in Radarr's queue (item 12's pagination fix working as intended).
  Root cause: `seal_completed_downloads` used to run as the first step of the SAME synchronous
  tick as job processing (`run_once`, which advances every eligible job's full copy+verify
  inline, one `subprocess.run()` rsync call per job, strictly sequential by design). Once
  copies started being throttled (`--bwlimit=10M`, item 5's fix), a backlog of even 2-3 large
  files could keep that one tick blocked for 5-10+ minutes, during which sealing for any
  newly-completed torrent couldn't run again until the whole backlog finished. Fixed: sealing
  now runs on its own independent background loop (`run_seal_forever`/`_seal_tick` in
  `jobs/scheduler.py`), decoupled entirely from job processing (`run_forever`/`_tick`, now
  copy-only via `run_app_tick`). Both loops share the same configured poll interval but run
  concurrently -- confirmed safe (not a repeat of the Shield-OOM risk): everything either loop
  does is a lightweight Radarr/Sonarr/Transmission API call or its own sqlite3 connection,
  never a second simultaneous large file write, which is the actual thing the single-copy-at-
  a-time design exists to prevent. Verified live: a torrent completed while a different job's
  throttled copy was 32 seconds into an active rsync, the independent seal loop stopped it
  within the next ~15s poll regardless, confirmed via Transmission (`status: 0`) and the
  `downloads` table. Version bumped 1.1.1 -> 1.1.2. 2 new/updated tests (seal-only, and
  job-processing-without-sealing), 325 passing.
* **Item 14 -- rsync transfer rate limit made configurable (Settings -> General), plus two
  "All apps" filter 422s found along the way.** RESOLVED 2026-10-29. User wanted the
  `--bwlimit` value from item 5's fix (hardcoded 10 MB/s) user-adjustable -- their own real
  destination can likely sustain more, and different users' destinations have different
  RAM/storage headroom (worked example given: ~1.4GB RAM used uncapped = OOM, ~250MB at 25
  MB/s = likely safe, scales roughly linearly with write speed). Originally asked for per-app
  (App Config), then explicitly redirected mid-implementation to Settings -> General instead
  -- global, not per-app, since it protects whatever's actually receiving the writes, not the
  *arr app driving them, and several apps can point at the same destination. New
  `bwlimit_mbps` global setting (DEFAULT_SETTINGS, default "10"), threaded through
  `run_app_tick -> run_once -> advance_copy -> rsync_copy` as a plain optional parameter at
  each layer; `scheduler._bwlimit_mbps()` parses it defensively (blank/non-numeric/zero/
  negative all fall back to None, so a bad value can never reach rsync as a literal "0" --
  rsync's own `--bwlimit=0` means *uncapped*, the exact risk this setting exists to prevent).
  Verified live: saved 25 via the real route, confirmed parsed correctly against the real
  production DB.

  While testing this live, found (and fixed) two pre-existing, unrelated 422 bugs: `/log`'s
  `log_app_id` and `/jobs`'s `app_id` were both typed `int | None` -- FastAPI/Pydantic refuses
  to coerce an empty string to an optional int, so each page's own "All apps" filter dropdown
  (`<option value="">`) 422'd on every single submit combined with any other filter. Both
  retyped to `str | None`, parsed by hand (blank/invalid -> None, same defensive pattern as
  `bwlimit_mbps` above). Confirmed exhaustively via `grep ': int | None = None'` across
  routes.py that no other route shares this pattern. Verified live against the exact failing
  URLs from the user's own screenshot.

  Version bumped 1.1.2 -> 1.2.0 (new setting = feature, not just a fix). 8 new/updated tests,
  333 passing.
## 19. Post-v0.1 feature additions (2026-10-24/25)

Built in production against the real deployment (§17), not from the roadmap above — each one
driven by a real operational problem hit while actually running the v0.1 pipeline day to day.

**Redownload (Log page).** The Log page's size-filtered file list can trigger Radarr to replace
an oversized file with a smaller one at the same quality — per file or in bulk. Deliberately
**not** a blind `MoviesSearch`: Radarr's own auto-pick only ever replaces a file it judges a
quality *upgrade*, so left to itself it finds nothing for "smaller, same quality." Instead uses
Radarr's interactive search (`GET /api/v3/release`, the same list its manual-search UI shows),
overriding only the "existing file meets cutoff" rejection, and ranks candidates to match how they
were actually being picked by hand: zero-seeder releases excluded outright, then ranked by
seeder health (≥10 seeders beats anything below, but the best-seeded option still wins if
nothing clears that bar), then resolution, then seeder count, then smallest size
(`arr/radarr.py`'s `find_smaller_release`). Nothing is downloaded if nothing smaller turns up.
Once a smaller file lands, any older/larger file sharing the same (title, year) is removed
automatically (`library.py`'s `remove_larger_duplicates`), closing the gap left by Radarr's own
file tracking not knowing about a pre-relocarr duplicate.

**Log page: file age and poster (2026-10-25).** The same filtered file list now shows each
file's modification time (Linux has no true file-birth-time field via plain `os.stat()`; for a
file written once and never touched again, mtime is close enough) and a poster thumbnail pulled
from Radarr's own movie index (the TMDB-hosted `remoteUrl`, so the browser loads it directly, no
Radarr auth needed) — both to make it obvious at a glance whether a file was recently
redownloaded, without having to click into Radarr to check.

**Jobs page maintenance tools (2026-10-25).** Three manual fallbacks, each covering a gap the
automatic pipeline (§5's removal gate, the webhook-driven job setup) can leave behind in
practice:

- *Find completed torrents still in Transmission* — the removal gate only removes a torrent once
  every job sharing that download reaches `RECONCILED`; a stuck sibling, a torrent removed from
  Transmission out-of-band, or no download client configured each leave it seeding indefinitely
  with nothing left to retrigger the gate.
- *Find transferred movies on source* — same gap, from the file's side: a `DONE` job whose
  staging file is still on disk (Radarr's own `delete_file` API normally removes it during
  `RECONCILED`, but not reliably in every case). Still-seeding files are removed through
  Transmission (stopped first); everything else is deleted directly.
- *Find & trigger missed transfers to target folder (i.e. your Plex library)* — confirmed live,
  2026-10-25: a missed webhook delivery (no
  retry on Radarr's side) left movies Radarr had fully imported with **no relocarr job at all**,
  never copied to the target — 31 found on the first run. Scans Radarr's live movie list
  directly (not relocarr's own job history, which is exactly what's incomplete here) for a file
  with no matching job and backfills one, computed the same way the webhook handler would have.
  `download_id` is left `NULL` for these (no reliable way to recover which torrent produced a
  file from Radarr's movie API alone), so they rely on the two tools above as their own fallback
  if a torrent is still sitting around for one of them.

**System page: Disk Space total line + actual folder usage (2026-10-29).** The existing table
only ever showed each path's whole-filesystem free/total (`disk_health.py`'s `DiskSpaceCache`) —
four near-duplicate rows when staging/target land on just two physical disks, and no way to tell
how much of a shared disk any one app's folder specifically accounts for. Two additions:

- *Total line.* A summary row above the per-app table: Total / Used / Free, deduped by
  filesystem (`st_dev`, captured alongside each `shutil.disk_usage()` call) rather than by path —
  confirmed live that two apps' staging folders sharing one disk under different subfolders
  (e.g. `.../relocarr/movies` and `.../relocarr/tv`) report identical free/total from
  `disk_usage()`, so summing every row naively double-counts that disk. A manually-seeded cache
  entry missing `dev` (existing tests, an older in-memory snapshot) falls back to deduping by
  path instead of raising.
- *Used by this folder.* A new column showing each staging/target folder's own actual content
  size — a real recursive walk (`compute_folder_usage`), not derived from the mount-level
  numbers above. Explicitly **not** folded into the existing 60s `DiskSpaceCache` loop: a full
  walk over the Shield's network-mounted target costs the same order of magnitude as
  `library.py`'s movie scan, and the user only wants this as a once-a-day figure, not tracked
  continuously — so it's its own cache (`FolderUsageCache`) and background loop
  (`run_folder_usage_scan_forever`, `FOLDER_SCAN_INTERVAL_SECONDS = 86400`), same
  cache-plus-timeout shape as every other wedge-prone scan in this app (`FOLDER_SCAN_TIMEOUT_SECONDS
  = 300`, generous for a full walk vs. `library.py`'s 60s file-stat-only scan). The System page
  route stays read-only against both caches, same as before — no live filesystem call on page
  load either way.

Version bumped 1.2.0 -> 1.3.0. 13 new tests, 346 passing.

**GPU recode, Library page, user-selected (2026-12-07, redesigned same day).** First built as an
automatic pre-step on every `IMPORTED` job (see git history for that version) — reverted before
ever shipping to users once a real concern surfaced: auto-transcoding every AV1 import by default
takes the decision away from the person who actually has to live with the quality/size tradeoff,
and conflates two different jobs (routine import vs. a deliberate "shrink this file" choice).
Redesigned as a manual tool instead, modeled directly on the existing Redownload feature rather
than invented from scratch: the Library page's size-bucket line gains a parallel "AV1-coded
(GPU recode candidates)" filter (`?av1_only=true`, library.py's `_annotate_av1` — see below), and
its filtered file table (any filter, not just the AV1 one) gains a second bulk-action button,
"Recode checked files below (GPU)", alongside Redownload — both read the same checkboxes via one
shared `<form>` and two `formaction`-targeted submit buttons. Settings → General's `transcode_av1`
checkbox no longer transcodes anything by itself; it only gates whether this filter/button exist
at all and whether the background queue (below) does anything. Motivated by a real
playback-device decode gap, not added speculatively: an AV1-coded file lands fine in the library
but a hardware-constrained playback device (no AV1 decode, HEVC decode only) can't play it
smoothly — this also doubles as a GPU-based alternative to Redownload for shrinking an
already-fine file, instead of re-downloading a smaller release.

Checking a file and submitting queues a `recode_jobs` row (`POST /log/recode-bulk`) — fast, so
safe to run inline in the request, unlike the GPU encode itself (minutes per file). A new
background loop, `jobs/recode.py`'s `run_recode_queue_forever`, pulls one `QUEUED` row at a time
(never concurrently — confirmed live, 2026-12-06: NVENC's total throughput is shared across
concurrent streams, not added to, so two encodes running at once summed to the same ~11x realtime
one alone achieved) and runs it through `transfer/transcode.py`'s pipeline: NVENC availability
probe, a bitrate budget computed from the source's *actual* non-video (audio+subtitle+cover-art)
byte footprint — confirmed necessary live, 2026-12-06, against a batch of 17 real AV1 movies: a
flat per-audio-stream reserve badly underestimated 3 subtitle-heavy releases (one carried 41
subtitle tracks, 53% of its total size between audio and subtitles combined), overshooting the
"output must not exceed source size" requirement by up to 33% before this fix — then the encode,
then a hard, non-configurable verification gate: duration must match, the output codec must
actually be `hevc`, and the output must not be larger than the source. Only after all three pass
is the original replaced in place. Unlike the original automatic version, a failure here is
recorded as FAILED on the `recode_jobs` row, not silently passed through — a file the user
deliberately picked deserves a real reported outcome, not a silent no-op; the original file is
still always left untouched on any failure, exactly as before ("zero data loss" still outranks
"smaller file" every time, it's just visible instead of hidden). Results and in-progress state
show on the Library page's new "Recent recodes" table, the same pattern as "Recent transfers".

`library.py`'s `_annotate_av1` populates the `is_av1` flag the filter and opportunity count read:
only runs (an ffprobe subprocess per new/changed file) while `transcode_av1` is enabled, and caps
new probes per scan cycle (`MAX_AV1_PROBES_PER_SCAN`) so a cold cache against a large library
can't blow the existing scan timeout — an unprobed file just catches up over a later cycle.
Results are cached by (path, mtime, size) across cycles, so an unchanged file is never re-probed.
New-probe candidates are spent largest-file-first (`size_bytes` is already free from
`scan_movie_files`'s own `stat()` calls) rather than whatever order the directory walk produced —
added 2026-12-07 after a cold cache (post-restart) otherwise spent its whole capped budget on
arbitrary small files before ever reaching the ones recoding actually matters for.

**Recode action generalized beyond AV1, opportunity filter stays AV1-only (2026-12-07, same
day).** Prompted by the user noticing Redownload can't help when no smaller release exists at all
— GPU recode is then the only lever left, and restricting it to AV1 sources left every other
inefficiently-coded file (old H.264 rips, etc.) with no path to a smaller file either. First
attempt widened the Library page's opportunity filter itself to "any non-HEVC codec," but the
user pushed back: that filter exists to find a specific thing (files an AV1-only-incapable
playback device can't decode), and a generic "not HEVC" filter is both noisier than that and
redundant with the size filters, which already cover the whole library for free (no ffprobe
needed) and are what matters for choosing a recode candidate by potential space savings anyway.
Settled scope: **the AV1 filter/count/probing machinery above stays exactly AV1-specific** —
`_annotate_av1`/`is_av1`/`MAX_AV1_PROBES_PER_SCAN` all keep their original meaning, unchanged from
before this day's generalization work. What actually generalized is the **recode action itself**:
`/log/recode-bulk`'s enqueue gate uses a new, broader check, `transfer/transcode.py`'s
`is_recode_eligible`/`get_video_codec` (any codec other than HEVC) — so checking a non-AV1 file
from the ordinary size filters and hitting "Recode checked files below (GPU)" works correctly,
entirely independent of whether that file ever shows up in the AV1 filter. This split is also why
no extra plumbing was needed for it: the recode-bulk route already did its own fresh eligibility
check per file at submit time rather than trusting the scan's cached flag, so broadening that one
check was sufficient on its own.

AV1 sources keep the existing non-video-byte-footprint bitrate budget (tuned specifically around
AV1's audio/subtitle footprint quirk — see above); every other newly-eligible codec uses a new CQ
(constant-quality) mode instead, since that budget math doesn't generalize to arbitrary sources.
CQ mode (`-rc vbr -cq N`, NVENC's closest equivalent to libx264/libx265's CRF) lets the encoder
pick bitrate per scene to hit a fixed quality target instead of the caller computing one; a new
Settings → General field, "Recode quality" (`recode_cq`, default 28, parsed defensively by
`parse_cq`), controls it. A maxrate cap derived from the source's own average bitrate
(`compute_cq_maxrate_bps`, ratio 0.9) rides along as a secondary safety net, not the real sizing
lever — it just stops a pathological high-complexity encode from burning GPU time heading toward a
result `verify_transcode` would reject anyway. `jobs/recode.py`'s `process_recode_job` picks the
sizing strategy by probing the source codec first (`get_video_codec`); the encode and hard
duration/codec/size verification gate are unchanged and apply identically regardless of which
sizing mode produced the file.

**What happens to the original also now depends on the source codec (2026-12-07, same day,
confirmed live after the user asked how to compare old vs. new before trusting a CQ value).** An
AV1 source still replaces the original in place once verified, exactly as this feature's very
first version always did. A non-AV1 (CQ-mode) source instead gets its output written to a *new*
sibling `.mkv` file (`_final_destination_for_kept_output`), leaving the original completely
untouched either way, success or failure — CQ mode's quality target is a human judgment call in a
way AV1's bitrate-budget math wasn't treated as, so the user explicitly wanted a chance to compare
before committing, rather than trusting the automatic duration/codec/size verification alone (that
verification checks correctness, not perceived visual quality, which it has no way to judge).
Naming keeps the source's exact stem so `library.py`'s `parse_title_year` still groups the pair as
reviewable duplicates on `/log/duplicates` — already-existing functionality, no changes needed
there. The one edge case this can't cleanly solve: a source that's already `.mkv` would collide
with itself under "same stem, `.mkv` extension," so that case falls back to an explicitly-suffixed
sibling name (`"{stem} (GPU recode).mkv"`) instead, at the disclosed cost of not auto-grouping on
`/log/duplicates` (its differently-shaped stem no longer parses to the same (title, year) — no
filename is both distinct and `parse_title_year`-compatible in this one case). If even that
fallback name is taken, the job fails outright rather than overwriting anything unrelated. New
`recode_jobs.new_path` column (nullable, `_ensure_column`-migrated) records where the output
actually landed — equal to `path` for the AV1/replaced case, the new sibling name otherwise; the
Library page's "Recent recodes" table shows it as the primary filename with a small "original
kept: ..." note whenever it differs from `path`.

Known constraints (by design, not oversights — candidates for a future roadmap item if demand
shows up):

* **NVIDIA NVENC only.** No AMD (VAAPI/AMF) or Intel (QSV) backend, and no CPU-only (`libx265`)
  fallback. `hevc_nvenc_available()` is a runtime capability probe (actually opens the encoder
  against a throwaway clip, not just a `grep` of `ffmpeg -encoders`), checked when a queued job
  actually runs, not at enqueue time.
* **Encoder settings are fixed**, not exposed via Settings: preset `p7`, tune `hq`, rate control
  `vbr`, 1.3x/2.0x maxrate/bufsize multipliers. Only the safety margin (default 0.85) and the
  feature flag itself are configurable (Settings → General) — more knobs for an opt-in feature
  whose whole value is "safe and bounded" felt like more ways to misconfigure it than value
  added, for a first cut.
* **Target codec is fixed at HEVC** — any other codec (AV1, H.264, VP9, ...) is eligible as a
  recode source via `/log/recode-bulk`'s own check, even though the Library page's dedicated
  opportunity filter only surfaces AV1 specifically (see "Recode action generalized beyond AV1"
  above). The output is always HEVC; a configurable target codec wasn't built speculatively.
* **No GPU device selection setting** — deliberately deferred to the standard
  `NVIDIA_VISIBLE_DEVICES`/`NVIDIA_DRIVER_CAPABILITIES` Docker/NVIDIA conventions rather than a
  relocarr-specific one, so it composes with however a user already manages multi-GPU Docker
  hosts instead of relocarr inventing its own.
* **Stock Debian `ffmpeg` (now in the Dockerfile) only covers the common case** — a reasonably
  modern NVIDIA driver (roughly ≥610). An older/datacenter GPU on a frozen driver branch
  reporting an older NVENC API version (confirmed live against a Tesla V100 on driver
  580.196.07, reporting NVENC API 13.0 against a required 13.1) needs a custom-compiled ffmpeg
  pinned to a matching `nv-codec-headers` tag instead — see `docs/av1-transcode.md` for the
  recipe. Deliberately not baked into the default image: it would be dead weight (and an
  unredistributable-license surprise, `--enable-nonfree`) for every user who doesn't need it.

Modules: `transfer/transcode.py` (the encode/verify pipeline — AV1's bitrate-budget path
unchanged, CQ-mode path and codec detection added for the generalization), `jobs/recode.py` (the
queue + its background loop, now branching on source codec), new `recode_jobs` table (`db.py`).
Tests: `tests/test_transcode.py`, `tests/test_recode.py`, plus wiring tests in
`tests/test_library.py` (`_annotate_av1`, including probe-priority), `tests/test_log_page.py`
(the AV1 filter, the generalized recode-bulk eligibility check, both bulk buttons, and the Recent
recodes table).

Version bumped 1.4.0 -> 1.5.0 (new setting = feature, not just a fix). 15 new tests, 381 passing.
Redesigned same day (automatic → manual, user-selected) before ever being used in production;
version bumped again 1.5.0 -> 1.6.0. 24 new/changed tests, 396 passing. Recode action generalized
beyond AV1 same day (any non-HEVC source, CQ mode); version bumped again 1.6.0 -> 1.7.0. 20
new/changed tests, 416 passing. Same day, after live use surfaced two follow-ups: new-probe order
changed to largest-file-first (caught a cold-cache-after-restart case that could spend the whole
probe budget on small files first), and the opportunity filter's scope corrected back to
AV1-only, per the user's explicit call — a generic "not HEVC" filter was noisier than the already-
free size filters for finding a non-AV1 candidate, and this filter's actual job is finding the
AV1-specific playback-decode gap, not general discovery; version bumped again 1.7.0 -> 1.8.0. 418
passing (same count — this pass renamed tests back and added one for probe ordering, net zero).
Same day, after the user asked how to compare a recode's result against the original before
trusting a new CQ value: non-AV1 output now lands as a new sibling `.mkv` file instead of replacing
the original, reviewable via the existing /log/duplicates tool; AV1 keeps replacing in place, by
the user's explicit choice; version bumped again 1.8.0 -> 1.9.0.

First real production use (2026-12-07) surfaced that the feature, despite being fully built and
tested against mocked encoder calls, had never actually reached a real GPU: `docker-compose.yml`
requested no `nvidia` runtime or device at all, so every real job failed immediately. Fixed
(`NVIDIA_VISIBLE_DEVICES`/device reservation added), which then surfaced two further real-GPU-only
bugs no mock could catch: the availability probe's 64x64 test frame is below HEVC NVENC's minimum
encode size on this hardware (fixed, bumped to 160x120), and a blanket `-map 0` tried to carry an
older .mp4's extra non-av/sub "data" stream (tx3g timed text) into Matroska, which flatly refuses
it -- fixed by mapping video/audio/subtitle streams explicitly instead. Separately, the "Recent
recodes" table's App column showed Radarr/Sonarr's name even though neither ever touches a recode
job -- `app_id` there only ever meant "whose library," not "who did this" -- changed to show `GPU`
instead, the user's own framing of GPU recode as its own actor alongside Radarr/Sonarr rather than
something either of them does.

That same framing motivated two bigger changes the same day. First: recode had no equivalent to
the transfer pipeline's own rsync/bwlimit throttle, so a direct in-place encode read and wrote the
same RAM-constrained SMB NAS at full GPU speed for the whole encode -- the exact unthrottled
sustained-write pattern `bwlimit_mbps` exists to prevent, and a real contention risk against
whatever's streaming from the same NAS at the time. `process_recode_job` now stages the source
onto local disk first (reusing `copier.rsync_copy`, same `bwlimit_mbps` setting as the import
pipeline), encodes entirely against local disk, then stages the result back -- bounding the NAS's
exposure to two short, throttled transfers instead of the encode's full duration (`parse_bwlimit_
mbps` moved from scheduler.py to copier.py, now shared by both). Second: GPU recode jobs now show
up directly on the Queue page (`/jobs`) alongside Radarr/Sonarr's own pipeline, normalized into the
same table (tagged `GPU` in the App column, a `FAILED` badge styled like `NEEDS_ATTENTION`, a
kept-original/savings note under Target) rather than a separate table on `/log` -- the GPU/Radarr/
Sonarr-are-all-just-actors framing applied to reporting as well as execution. The old "Recent
recodes" table on `/log` was removed as redundant.

Modules: `transfer/copier.py` (`parse_bwlimit_mbps`, now public), `transfer/transcode.py` (probe
frame size, explicit stream mapping), `jobs/recode.py` (stage-down/encode/stage-up), `jobs/
scheduler.py` (reuses the shared parser), `web/routes.py` (`/jobs` merges and normalizes both job
types), `web/templates/jobs.html` (shared rendering), `docker-compose.yml` (GPU device reservation).
Version bumped again 1.9.0 -> 1.10.0. 425 passing.

**GPU made opt-in infrastructure, not baked into every install (2026-12-08), fixing a regression
from the device-reservation fix above.** That fix added `deploy.resources.reservations.devices`
(driver: nvidia) and the `NVIDIA_VISIBLE_DEVICES`/`NVIDIA_DRIVER_CAPABILITIES` env vars directly
to the base `docker-compose.yml`, unconditionally -- verified it worked *with* a GPU present, but
never checked it still worked *without* one. It doesn't: Compose evaluates a `driver: nvidia`
device reservation at container start regardless of whether anything in the app actually uses it,
so any host with no NVIDIA Container Toolkit registered would fail `docker compose up`/
`./install.sh` outright, even for someone who never touches GPU recode (off by default in
Settings either way). Caught by the user asking directly whether GPU should really be mandatory.

Fixed by moving the GPU block out of `docker-compose.yml` entirely, into the same
`docker-compose.override.yml` Compose already picks up automatically for the (also optional) *arr
network join -- `install.sh` now asks a new question ("Pass an NVIDIA GPU through to this
container?", persisted as `ENABLE_GPU` in `.env`) and only writes the GPU block into the override
file if the answer is yes, combining it with the network block in the same file when both apply
(two independent optional pieces of the one `relocarr` service, not two competing override files).
Added a `docker info | grep -i nvidia` sanity check, same spirit as the existing network-exists
check, so a yes answer without the Container Toolkit actually installed fails fast with a clear
message instead of an opaque Compose error. `ENABLE_GPU` added to `.env.example`. A host with no
GPU at all now needs zero special configuration -- GPU passthrough and the recode feature flag are
two independent opt-ins, neither implying the other, matching how the feature was always described
in the README even though the infrastructure hadn't actually matched that description until now.

**GPU recode staging folder made user-configurable (2026-12-09).** Before this, the local-disk
staging dir used to copy a file off the NAS, encode it locally, and copy it back (see the
rsync/`bwlimit_mbps` throttling change above) was hardcoded as `{config_dir}/recode-staging` --
fine as a default, since `./config` is always local disk, but with no way to point recoding at a
different local disk (e.g. a dedicated fast SSD) without editing code. Added `recode_staging_dir`
to Settings -> General, alongside the feature's other knobs (AV1 safety margin, non-AV1 CQ):
empty keeps the existing default, a filled-in path overrides it via the new `jobs/recode.
resolve_staging_dir` helper. Deliberately NOT modeled as a new "app" in Settings -> App Config --
that section is for external services with their own API keys/base URLs (Radarr, Sonarr, Plex,
download clients); this is a single global local-disk path consumed by the recode worker, the
same shape as `bwlimit_mbps` and the other General settings, not a per-app concern. The override
path still has to be reachable inside the container (mounted as a volume) and on local disk, not
the NAS -- documented in the README and the settings page itself, not enforced in code, since
there's no reliable way to verify "is this actually local disk" from inside a container.
Version bumped 1.10.1 -> 1.11.0. 432 passing.

**GHCR release workflow added (2026-12-16), first step toward a real "installable product" --
see Section 17.** New `.github/workflows/release.yml`: on every `vX.Y.Z` tag push, builds the
existing `Dockerfile` and pushes `ghcr.io/a000a999a/relocarr` tagged both with that version and
`latest`. Deliberately scoped to just the image build/publish -- `docker-compose.yml` still says
`build: .` and `install.sh` still clones+builds from source; switching those over, and slimming
the deploy directory down to just compose+`.env`+`config/` instead of a full git checkout, is a
separate follow-up, not started. No version bump for this change (CI/infra only, no app code
touched).

**`docker-compose.yml`/`install.sh` switched to the published image (2026-12-16), second step --
see Section 17 for the full detail.** `docker-compose.yml` gained `image: ghcr.io/a000a999a/
relocarr:${RELOCARR_VERSION:-latest}` alongside the existing `build: .` (kept deliberately, so this
dev clone can still build+test local changes via `./install.sh --build` before they're ever
pushed/tagged). `install.sh`'s final step changed from `docker compose up -d --build` to
`docker compose pull && docker compose up -d` by default, and now pins `RELOCARR_VERSION` in
`.env` to the version read straight out of `src/relocarr/__init__.py` at install time, so a fresh
install reproducibly gets that exact release's image rather than silently tracking whatever
`:latest` happens to be later. `RELOCARR_VERSION` added to `.env.example`. Verified: `docker
compose config` resolves the image reference correctly with and without `RELOCARR_VERSION` set
(falls back to `latest`), `bash -n install.sh` clean, 432 tests still passing (no app code
touched). **Still not done, same gap noted in Section 17:** the deploy directory remains a full
git checkout, not a slim compose+`.env`+`config/` folder -- a real first-time installer still has
to clone the whole repo even though `install.sh` itself no longer needs the source tree to run.

**Version bumped 1.11.0 -> 1.11.1 (2026-12-16), specifically to make the switch above actually
work end-to-end.** `v1.11.0` predates `release.yml`'s existence, so it was never built by it --
confirmed live by running `docker compose pull` in the dev clone: `ghcr.io/a000a999a/relocarr:
latest` didn't exist at all (`failed to resolve reference ... not found`), meaning `install.sh`'s
new default path would fail for every single installer right now. GitHub also refused a
`workflow_dispatch` run against the old `v1.11.0` ref directly (the workflow file didn't exist at
that commit, so the trigger isn't registered there) -- and moving an already-published tag to a
new commit isn't something to do casually. A real tag push is what actually exercises the
on-tag-push trigger, so: bumped `VERSION` (no app code changed, purely to make the install/deploy
pipeline itself real), tagged `v1.11.1`, pushed commit + tag for real. First genuine automated
publish; `manual-<sha>` from the workflow_dispatch test earlier never touched `:latest`, by
design. 432 tests passing.

**Deploy directory slimmed down, final step of the "installable product" push -- see Section 17
for the full detail (2026-12-16).** `install.sh` now works standalone: fetches `docker-compose.yml`
from GitHub (stripped of `build: .`) if it's not already present, and falls back from reading
`src/relocarr/__init__.py` to GitHub's tags API when pinning `RELOCARR_VERSION`, so it no longer
needs the source tree at all for a normal install -- only `--build` does, and that now fails with
a clear message rather than a confusing one if `Dockerfile` is missing. README's Install section
switched from `git clone` + `./install.sh` to `mkdir` + `curl install.sh` + `./install.sh`, with
`git clone` kept as the explicit `--build`/development path. No app code touched, no version bump.
Deliberately tested read-only/non-destructively rather than end-to-end against this host's own
`docker compose up -d` -- `container_name: relocarr` is hardcoded, and a real run from a scratch
directory would have collided with and disrupted the actual production container.

**Version bumped 1.11.1 -> 1.12.0 (2026-12-16), release for the slim-install change above.**
Minor bump (new capability -- installing without a full `git clone` -- not a bug fix), tagged
`v1.12.0`. 432 tests passing.

**v1.12.0's own release build failed on a Docker Hub rate limit pulling `python:3.12-slim`
without credentials (2026-12-16) -- fixed by authenticating to Docker Hub in `release.yml` (needs repo
secrets `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN`, added by the user).** Confirmed the real cause by
re-running the failed job and reading its logs line by line rather than guessing: `429 Too Many
Requests` the first two retries, then `401 Unauthorized: incorrect username or password` on a
third -- both are docker.io's unauthenticated-pull token endpoint rejecting the request, just two
different failure shapes of the same underlying throttle, confirmed by checking the step list
(`gh run view --log`, counted step names) and finding only ONE `docker/login-action` ran (ghcr.io)
even after the Docker Hub login step existed on `main` -- **a workflow re-run uses the workflow
file frozen at the triggering commit, not whatever's on `main` now**, same lesson as the
`v1.11.0`-predates-`release.yml` incident above. A new tag pointing at a commit that actually
contains the fix is the only way to exercise it for real. Tagged `v1.12.1` for exactly this.
